"""Stage 1 of the optimization: how many duties of each kind every doctor should get this month,
so that the scores (script/rules.py's axes) come out as even as possible, this month's and added
up, within the roster's limits. Stage 2 (script/assign.py) then finds who takes which slot.

Two steps (plan_counts): first every ordinary duty, then the back-up duties (on-call for a doctor
without a qualification, duties[].backup_for). How many of those are needed follows from who gets
the ordinary ones.

Each step (optimize_count) looks for a good plan by trial (Search), then hands it to an exact model
(PuLP/CBC) to prove that there is none better, or find it. The model alone isn't enough: where many
doctors are in the same position, as in a department's first month, a great many plans are equally
good, and it takes minutes or hours to get through them.
"""
import collections, fractions, functools, math
import numpy as np, pandas as pd
from pulp import LpProblem, LpVariable, LpStatus, LpSolutionIntegerFeasible, lpSum, value

from script.helper import make_solver, SOLVER_TIME_LIMIT

# One slot as both stages see it. key: '<date>_<duty>'. lo, hi: how many doctors it gets (what the
# rules ask for, less what nobody can do this month). can: who may get it; pins: who has to.
# need: {qualification: how many of them must have it}. backup: one of the duties needed only when
# nobody in its main duties is qualified. classes: the classes of duties it counts toward.
# scores: {axis: score}
Slot = collections.namedtuple('Slot', 'key date duty lo hi can pins need backup classes scores')

# What the count optimization needs to know about the doctors. d_lim_hard, d_lim_soft:
# helper.py::split_lim, lower limits nobody could reach already lowered. dict_compare:
# helper.py::score_groups. d_score_past: helper.py::past_score. qualified: {qualification:
# {id_member, ...}}
Doctors = collections.namedtuple('Doctors', 'l_member d_lim_hard d_lim_soft dict_compare d_score_past qualified')

# What can be handed out several times this month without scores and counts telling the difference: a
# slot, or several that one doctor takes together (bundles). kind: what makes them alike. classes:
# {class: how many duties of it}. scores: {axis: score}. covers: {kind of back-up duty: how many of
# them it may make necessary}. lo, hi: seats in total. need: {qualification: how many of the seats must
# go to doctors who have it}. n_slot: how many such. most: {id_member: how many of them the doctor
# can take}
Group = collections.namedtuple('Group', 'kind classes scores covers lo hi need n_slot most')

COST_UNFILLED, COST_LIMIT, COST_OPTIONAL = 10000, 1000, 10
# Of plans that are equally even, the one that shares out each class of duties most evenly among all
# doctors (also those not compared with each other), and asks the least of those who can take few:
# the others are the likeliest to fail in stage 2
COST_TIE = 1e-7
N_TRIAL = 10000       # how long Search goes on, in moves looked at (about 2 s for 30 doctors)
# Seconds for the exact model; fewer where limits have to be broken, when the best plan is hard to
# prove and the operator is asked to look at the limits anyway
TIME_LIMIT_PROOF, TIME_LIMIT_BROKEN = 20, 5


def units(l_key, l_link):
    """{slot: a slot standing for it}: slots one doctor takes together (l_link) share one."""
    dict_parent = {key: key for key in l_key}

    def find(key):
        while dict_parent[key] != key:
            key = dict_parent[key]
        return key
    for a, b in l_link:
        if a in dict_parent and b in dict_parent:
            dict_parent[find(b)] = find(a)
    return {key: find(key) for key in l_key}


def bundles(l_slot, l_link):
    """What one doctor takes at once: [(slots, lo, hi, need)]. l_link: assign.py::link_slots. Of linked
    slots for different numbers of doctors, the larger one's other seats are on their own (and what
    these need is left to stage 2)."""
    dict_unit, dict_slots = units([s.key for s in l_slot], l_link), {}
    for s in l_slot:
        dict_slots.setdefault(dict_unit[s.key], []).append(s)
    l_bundle = []
    for l in dict_slots.values():
        l = sorted(l, key=lambda s: -s.hi)
        for i, s in enumerate(l):
            lo_smaller, hi_smaller = (l[i + 1].lo, l[i + 1].hi) if i + 1 < len(l) else (0, 0)
            if s.hi > hi_smaller:
                need = collections.Counter()
                if l[0].hi == l[-1].hi and s.lo:
                    for other in l:
                        need |= collections.Counter(other.need)   # the larger number of each
                l_bundle.append((l[:i + 1], min(max(0, s.lo - lo_smaller), s.hi - hi_smaller), s.hi - hi_smaller, need))
    return l_bundle


def count_groups(l_slot, l_link, rules):
    """The month's slots as Groups: (those of ordinary duties, those of back-up duties)."""
    l_class = [key for key, c in rules.classes.items() if c['target'] == 'even']

    def features(l):
        return tuple(sum(key in s.classes for s in l) for key in l_class), tuple(sum(s.scores[axis] for s in l) for axis in rules.axes)
    dict_backup = {s.key: features([s]) + (rules.duty[s.duty]['backup_without'],) for s in l_slot if s.backup}

    dict_kind = {}
    for bundle in bundles(l_slot, l_link):
        l = bundle[0]
        backup = l[0].backup
        if backup:
            kind = dict_backup[l[0].key]
        else:
            l_covered = ['{}_{}'.format(s.date, duty) for s in l for duty in rules.backup_of(s.duty)]
            kind = features(l) + (tuple(sorted(collections.Counter(dict_backup[key] for key in l_covered if key in dict_backup).items())),)
        dict_kind.setdefault((backup, kind), []).append(bundle)

    l_main, l_backup = [], []
    for (backup, kind), l_bundle in dict_kind.items():
        most = collections.Counter(m for l, _, _, _ in l_bundle for m in l[0].can if all(m in s.can for s in l))
        group = Group(kind, {key: n for key, n in zip(l_class, kind[0]) if n}, dict(zip(rules.axes, kind[1])), {} if backup else dict(kind[2]),
                      sum(lo for _, lo, _, _ in l_bundle), sum(hi for _, _, hi, _ in l_bundle),
                      dict(sum((need for _, _, _, need in l_bundle), collections.Counter())), len(l_bundle), most)
        (l_backup if backup else l_main).append(group)
    return l_main, l_backup


###############################################################################
# One step in numbers
###############################################################################
# One score to keep even. c: how much it matters. base: what every doctor has of it already. score:
# per group of slots. l_set: the doctors compared with each other, as positions. same: the same as a
# matrix. axis, total: which score, this month's or added up
Term = collections.namedtuple('Term', 'axis total c base score l_set same')


class CountProblem:
    """What one step has to decide, as arrays: one row per doctor, one column per group of slots. A
    plan X has the number of seats each doctor gets of each group.

    d_count, d_score: what every doctor already has from the step before, per class and axis.
    l_class_open: classes that still get duties in a later step, whose lower limit can't be asked
    for yet."""

    def __init__(self, l_group, doctors, rules, dict_c_current, dict_c_total, d_count, d_score, l_class_open=()):
        self.l_group, self.l_member = l_group, doctors.l_member
        self.l_class = [key for key, c in rules.classes.items() if c['target'] == 'even' and any(key in g.classes for g in l_group)]
        n_member, n_group, n_class = len(self.l_member), len(l_group), len(self.l_class)
        self.most = np.array([[g.most.get(m, 0) for g in l_group] for m in self.l_member], dtype=int).reshape(n_member, n_group)
        self.lo, self.hi = np.array([g.lo for g in l_group], dtype=int), np.array([g.hi for g in l_group], dtype=int)
        self.in_class = np.array([[g.classes.get(key, 0) for g in l_group] for key in self.l_class], dtype=float).reshape(n_class, n_group)

        # [(group, who has the qualification, seats that must go to them)]
        self.l_need = []
        for i, g in enumerate(l_group):
            for q, n in g.need.items():
                has = np.array([m in doctors.qualified[q] for m in self.l_member], dtype=bool)
                self.l_need.append((i, has, min(n, int(self.most[has, i].sum()))))

        # Limits, and the doctors' own targets, as what is left of them; infinite where there are none
        done = d_count[self.l_class].to_numpy()
        is_open = np.array([key in l_class_open for key in self.l_class], dtype=bool)

        def limits(d):
            a = np.array([[d.loc[m, key] for key in self.l_class] for m in self.l_member], dtype=float).reshape(n_member, n_class, 2)
            return (np.where(np.isnan(a[..., 0]) | is_open, -np.inf, a[..., 0]) - done, np.where(np.isnan(a[..., 1]), np.inf, a[..., 1]) - done)
        self.low, self.high = limits(doctors.d_lim_hard)
        self.wish_low, self.wish_high = limits(doctors.d_lim_soft)
        self.wish_high[:, is_open] = np.inf
        self.weight_wish = float(rules.general['weight_wish'])
        self.scarcity = 1 / np.maximum(self.most, 1)

        self.l_term, dict_row = [], {m: i for i, m in enumerate(self.l_member)}
        for axis in rules.axes:
            score = np.array([g.scores[axis] for g in l_group], dtype=float)
            if not score.any():
                continue
            l_set = [np.array([dict_row[m] for m in l]) for l in doctors.dict_compare[axis].values() if len(l) > 1]
            same = np.zeros((n_member, n_member))
            for i in l_set:
                same[np.ix_(i, i)] = 1
            np.fill_diagonal(same, 0)
            base = d_score[axis].to_numpy()
            dict_past = dict(zip(doctors.d_score_past['id_member'], doctors.d_score_past[axis]))
            past = np.array([dict_past.get(m, 0) for m in self.l_member], dtype=float)
            self.l_term += [Term(axis, total, c, b, score, l_set, same) for total, c, b in (
                (False, dict_c_current[axis], base), (True, dict_c_total[axis], base + past)) if c and l_set]

    def n_lacking(self, X):
        """Seats that must go to doctors with a qualification, but don't."""
        return sum(max(0, n - X[has, g].sum()) for g, has, n in self.l_need)

    def broken(self, X):
        """By how much a plan misses limits and seats that must be filled."""
        cnt = X @ self.in_class.T
        return (np.maximum(0, cnt - self.high) + np.maximum(0, self.low - cnt)).sum() + np.maximum(0, self.lo - X.sum(0)).sum() \
            + self.n_lacking(X)

    def cost(self, X):
        cost = _row_costs(self, np.vstack([X, self.hi - X.sum(0)])).sum() + COST_UNFILLED * self.n_lacking(X)
        for term in self.l_term:
            score = term.base + X @ term.score
            cost += term.c * (np.abs(score[:, None] - score[None, :]) * term.same).sum() / 2
        return cost


def _row_costs(p, X):
    """What a plan costs but for its scores, per doctor. X has one row more: the seats nobody gets."""
    cnt, n_free = X[:-1] @ p.in_class.T, p.hi - p.lo
    l_cost = COST_LIMIT * (np.maximum(0, cnt - p.high) + np.maximum(0, p.low - cnt)).sum(1) \
        + p.weight_wish * (np.maximum(0, cnt - p.wish_high) + np.maximum(0, p.wish_low - cnt)).sum(1) \
        + COST_TIE * ((cnt ** 2).sum(1) + (X[:-1] * p.scarcity).sum(1))
    cost_nobody = (COST_OPTIONAL * np.minimum(X[-1], n_free) + COST_UNFILLED * np.maximum(0, X[-1] - n_free)).sum()
    return np.append(l_cost, cost_nobody)


###############################################################################
# By trial
###############################################################################
class Search:
    """Improves a plan in small steps -- a doctor hands a seat to another, or two trade one each --
    for as long as that helps, then jumps away from the best plan so far and tries again."""

    def __init__(self, problem):
        self.p = problem
        self.n_row, self.n_group = problem.most.shape[0] + 1, problem.most.shape[1]
        self.most = np.vstack([problem.most, problem.hi])   # the last row: seats nobody gets
        self.l_term = [(t.c, np.append(t.base, 0), t.score, np.pad(t.same, (0, 1))) for t in problem.l_term]
        # Who gains a qualified doctor for the group: +1 where one without hands a seat to one with
        self.l_need = [(g, np.append(has, False), n) for g, has, n in problem.l_need]
        self.l_gain = [has[None, :].astype(int) - has[:, None] for _, has, _ in self.l_need]
        # Sets of doctors compared with each other, but not with everybody: to move duties between
        dict_set = {tuple(i): i for t in problem.l_term for i in t.l_set if len(i) < self.n_row - 1}
        self.l_set = list(dict_set.values())
        self.l_move = [(g, h) for g in range(self.n_group) for h in [None] + list(range(g + 1, self.n_group))]
        self.n_trial, self.random = 0, np.random.RandomState(1)

    def change(self, X, g, h):
        """What it would cost for the doctor of each row to hand a seat of group g to the one of each
        column, and unless h is None, to get one of h back."""
        self.n_trial += 1
        step = np.zeros(self.n_group, dtype=int)
        step[g] = -1
        if h is not None:
            step[h] = 1
        l_cost = _row_costs(self.p, X)
        D = (_row_costs(self.p, X + step) - l_cost)[:, None] + (_row_costs(self.p, X - step) - l_cost)[None, :]
        for c, base, score, same in self.l_term:
            d = step @ score
            if d:
                s = base + X @ score
                diff = s[:, None] - s[None, :]
                size = np.abs(diff)
                up, down = (np.abs(diff + d) - size) * same, (np.abs(diff - d) - size) * same
                both = (np.abs(diff + 2 * d) - size) * same - up - down.T   # the two are compared themselves
                D += c * (up.sum(1)[:, None] + down.sum(1)[None, :] + both)
        for (group, has, n), gain in zip(self.l_need, self.l_gain):
            if group in (g, h):
                n_lacking = n - X[has, group].sum()
                D += COST_UNFILLED * (np.maximum(0, n_lacking - (gain if group == g else -gain)) - max(0, n_lacking))
        possible = (X[:, g] > 0)[:, None] & (X[:, g] < self.most[:, g])[None, :]
        if h is not None:
            possible &= (X[:, h] < self.most[:, h])[:, None] & (X[:, h] > 0)[None, :]
        D[~possible] = np.inf
        np.fill_diagonal(D, np.inf)
        return D

    def descend(self, X):
        """Take the best step of each kind in turn until none helps."""
        i_move, n_idle = 0, 0
        while n_idle < len(self.l_move):
            g, h = self.l_move[i_move]
            D = self.change(X, g, h)
            i, j = np.unravel_index(np.argmin(D), D.shape)
            if D[i, j] < -1e-9:
                X[i, g] -= 1
                X[j, g] += 1
                if h is not None:
                    X[i, h] += 1
                    X[j, h] -= 1
                n_idle = 0
            else:
                i_move, n_idle = (i_move + 1) % len(self.l_move), n_idle + 1
        return X

    def _hand_over(self, X, g, is_giver, is_taker):
        l_giver, l_taker = np.flatnonzero(is_giver & (X[:, g] > 0)), np.flatnonzero(is_taker & (X[:, g] < self.most[:, g]))
        if len(l_giver) and len(l_taker):
            i, j = self.random.choice(l_giver), self.random.choice(l_taker)
            X[i, g] -= 1
            X[j, g] += 1

    def jump(self, X):
        """A few seats at random, or many between the doctors of one set and the rest."""
        if self.l_set and self.random.randint(2):
            is_in = np.zeros(self.n_row, dtype=bool)
            is_in[self.l_set[self.random.randint(len(self.l_set))]] = True
            for g in self.random.permutation(self.n_group)[:self.random.randint(1, self.n_group + 1)]:
                is_giver = is_in if self.random.randint(2) else ~is_in
                for _ in range(self.random.randint(1, 2 + min(is_in.sum(), (~is_in).sum()))):
                    self._hand_over(X, g, is_giver, ~is_giver)
        else:
            everybody = np.ones(self.n_row, dtype=bool)
            for _ in range(self.random.randint(2, 7)):
                self._hand_over(X, self.random.randint(self.n_group), everybody, everybody)
        return X

    def tidy(self, X):
        """The best plan near X."""
        return self.descend(np.vstack([X, self.p.hi - X.sum(0)]))[:-1]

    def run(self):
        """The best plan found."""
        X = np.zeros((self.n_row, self.n_group), dtype=int)
        X[-1] = self.p.hi
        best = self.descend(X)
        cost = self.p.cost(best[:-1])
        while self.n_trial < N_TRIAL:
            X = self.descend(self.jump(best.copy()))
            cost_new = self.p.cost(X[:-1])
            if cost_new < cost - 1e-9:
                best, cost = X, cost_new
        return best[:-1]


###############################################################################
# Exactly
###############################################################################
def _unit(l_score):
    """The largest number every score is a multiple of."""
    l = [fractions.Fraction(float(score)).limit_denominator(1000) for score in l_score if score]
    denominator = functools.reduce(lambda a, b: a * b // math.gcd(a, b), [x.denominator for x in l])
    return functools.reduce(math.gcd, [int(x * denominator) for x in l]) / denominator


def _spreads(base, cap, unit, k_min, k_max):
    """{k: the smallest possible sum of differences between any two doctors} after k units of a score
    in all went to them (base: what they have; cap: the most units each can get). Giving each unit
    to whoever has least, of those who can still get one, is the best there is."""
    score, n_left, dict_spread = np.array(base, dtype=float), np.array(cap), {}
    weight = 2 * np.arange(len(score)) - len(score) + 1
    for k in range(k_max + 1):
        if k >= k_min:
            dict_spread[k] = float(weight @ np.sort(score))
        if k < k_max:
            i = np.argmin(np.where(n_left > 0, score, np.inf))
            score[i] += unit
            n_left[i] -= 1
    return dict_spread


def _add_bounds(prob, p, term_vars):
    """Tell the model how even each score can be at best, for every total the doctors compared may
    get. Follows from the rest, but the model takes very long to find out by itself.
    term_vars: [(term, set of doctors, {row: score variable}, variable of the sum of differences)]"""
    for n_bound, (term, i_set, dv_score, v_sum) in enumerate(term_vars):
        unit = _unit(term.score)
        cap = np.rint((np.minimum(p.most, p.hi) @ term.score) / unit).astype(int)
        is_in = np.zeros(len(cap), dtype=bool)
        is_in[i_set] = True
        k_min = max(0, int(round(p.lo @ term.score / unit)) - cap[~is_in].sum())
        k_max = min(int(round(p.hi @ term.score / unit)), cap[is_in].sum())
        if k_min > k_max:
            continue
        dict_spread = _spreads(term.base[i_set], cap[i_set], unit, k_min, k_max)
        if k_min == k_max:
            prob += (v_sum >= dict_spread[k_min] - 1e-9)
            continue
        dv_total = {k: LpVariable('k_{}_{}'.format(n_bound, k), cat='Binary') for k in dict_spread}
        prob += (lpSum(dv_total.values()) == 1)
        prob += (lpSum(dv_score[i] for i in i_set) - float(term.base[i_set].sum()) == lpSum(unit * k * v for k, v in dv_total.items()))
        prob += (v_sum >= lpSum(spread * dv_total[k] for k, spread in dict_spread.items()))


def solve_exactly(p, X_start, relax, time_limit):
    """The step as a MILP (but for COST_TIE). X_start: a plan to begin with. relax=True: limits may be
    broken, and seats left over, at a high cost. Returns (status, X, proven): status as in PuLP; X
    None without a solution."""
    n_member, n_group = p.most.shape
    prob = LpProblem('count')
    l_cost = []

    # Every doctor's share of every group: no more than they can take
    dv_n = [[LpVariable('n_{}_{}'.format(i, g), 0, int(p.most[i, g]), 'Integer') for g in range(n_group)] for i in range(n_member)]
    for g in range(n_group):
        n_seat = lpSum(dv_n[i][g] for i in range(n_member))
        if relax:
            v_unfilled = LpVariable('unfilled_{}'.format(g), 0)
            l_cost.append(COST_UNFILLED * v_unfilled)
            n_seat = n_seat + v_unfilled
        if p.lo[g] == p.hi[g]:
            prob += (n_seat == int(p.lo[g]))
        else:
            prob += (n_seat >= int(p.lo[g]))
            prob += (n_seat <= int(p.hi[g]))
            l_cost.append(COST_OPTIONAL * (int(p.hi[g]) - n_seat))   # seats that may stay empty are still planned for

    for i_need, (g, has, n) in enumerate(p.l_need):
        v_lacking = LpVariable('lacking_{}'.format(i_need), 0) if relax else 0
        l_cost.append(COST_UNFILLED * v_lacking)
        prob += (lpSum(dv_n[i][g] for i in np.flatnonzero(has)) + v_lacking >= n)

    # The roster's limits
    for k, key in enumerate(p.l_class):
        for i in range(n_member):
            cnt = lpSum(p.in_class[k, g] * dv_n[i][g] for g in range(n_group) if p.in_class[k, g])
            low, high = p.low[i, k], p.high[i, k]
            v_over = LpVariable('over_{}_{}'.format(k, i), 0) if relax and (np.isfinite(low) or np.isfinite(high)) else 0
            if relax:
                l_cost.append(COST_LIMIT * v_over)
            if low == high and not relax:
                prob += (cnt == float(low))
            else:
                if np.isfinite(high):
                    prob += (cnt <= float(high) + v_over)
                if np.isfinite(low):
                    prob += (cnt >= float(low) - v_over)
            if p.weight_wish and (np.isfinite(p.wish_low[i, k]) or np.isfinite(p.wish_high[i, k])):
                v_wish = LpVariable('wish_{}_{}'.format(k, i), 0)
                l_cost.append(p.weight_wish * v_wish)
                if np.isfinite(p.wish_high[i, k]):
                    prob += (v_wish >= cnt - float(p.wish_high[i, k]))
                if np.isfinite(p.wish_low[i, k]):
                    prob += (v_wish >= float(p.wish_low[i, k]) - cnt)

    # How uneven the scores are: the sum of differences between any two doctors compared with each
    # other. One variable per *ordered* pair. Each is >= 0 and minimized, so it settles at
    # max(0, s_0 - s_1) and the two directions of a pair sum to |s_0 - s_1|.
    #
    # Halving this to one variable per *unordered* pair (with both `d >= s_0 - s_1` and
    # `d >= s_1 - s_0`) gives an identical objective value and half the variables, and was
    # tried: it made CBC roughly 2x *slower* (n_member=50: 42s -> 93s, same seed), because it
    # puts each variable in two rows instead of one and destroys the singleton-row structure
    # presolve was exploiting. Keep the redundant-looking ordered pairs.
    term_vars = []
    for i_term, term in enumerate(p.l_term):
        for i_set, l_row in enumerate(term.l_set):
            dv_score = {}
            for i in l_row:
                dv_score[i] = LpVariable('score_{}_{}'.format(i_term, i))
                prob += (dv_score[i] == float(term.base[i]) + lpSum(float(term.score[g]) * dv_n[i][g] for g in range(n_group) if term.score[g]))
            l_diff = []
            for i in l_row:
                for j in l_row:
                    if i != j:
                        v_diff = LpVariable('diff_{}_{}_{}'.format(i_term, i, j), 0)
                        prob += (v_diff >= dv_score[i] - dv_score[j])
                        l_diff.append(v_diff)
            v_sum = LpVariable('sum_{}_{}'.format(i_term, i_set), 0)
            prob += (v_sum == lpSum(l_diff))
            l_cost.append(float(term.c) * v_sum)
            term_vars.append((term, l_row, dv_score, v_sum))
    _add_bounds(prob, p, term_vars)
    prob.setObjective(lpSum(l_cost))

    if X_start is not None:
        for i in range(n_member):
            for g in range(n_group):
                dv_n[i][g].setInitialValue(int(X_start[i, g]))
    # Nothing is lost by stopping short of the smallest difference between two plans
    gap = 0.4 * min([term.c * _unit(term.score) for term in p.l_term] + ([p.weight_wish] if p.weight_wish else []), default=1)
    prob.solve(make_solver(time_limit=time_limit, gap=gap, warm_start=X_start is not None))
    if LpStatus[prob.status] != 'Optimal':
        return LpStatus[prob.status], None, False
    # Integer variables, but CBC hands their values back as floats that can sit a hair either side
    # of the integer (2.9999999): round here, at the one place they leave the solver.
    X = np.array([[round(value(v) or 0) for v in l] for l in dv_n], dtype=int).reshape(n_member, n_group)
    return 'Optimal', X, prob.sol_status != LpSolutionIntegerFeasible


def optimize_count(p, time_limit=SOLVER_TIME_LIMIT):
    """Solve one step (a CountProblem). Returns (cost, X, kept, proven): kept is False if the limits
    can't all be met and are broken as little as possible; proven whether no plan is better."""
    time_limit = min(time_limit, TIME_LIMIT_PROOF)
    search = Search(p)
    X_found = search.run()
    kept = p.broken(X_found) == 0
    status, X, proven = solve_exactly(p, X_found if kept else None, False, time_limit)
    if X is None and not kept:
        # Nobody has found a plan that keeps the limits; the model knows for sure only if 'Infeasible'
        _, X, proven = solve_exactly(p, X_found, True, min(time_limit, TIME_LIMIT_BROKEN))
    elif X is not None:
        kept = True
    l_plan = [x for x in (None if X is None else search.tidy(X), X_found) if x is not None and (not kept or p.broken(x) == 0)]
    X = min(l_plan, key=p.cost)
    return p.cost(X), X, kept, proven


def _tally(l_group, d_n, l_column, weight_of):
    """d_n (seats per group) summed up into l_column: weight_of(group, column) each."""
    return pd.DataFrame({column: sum([d_n[i] * weight_of(g, column) for i, g in enumerate(l_group)], pd.Series(0.0, index=d_n.index))
                         for column in l_column}, index=d_n.index, columns=l_column)


def _explain(l_group, doctors, rules, d_count):
    """Why the limits can't all be met, as far as sums per class of duties tell."""
    l_text = []
    for key, c in rules.classes.items():
        l = [g for g in l_group if key in g.classes]
        if c['target'] != 'even' or not l:
            continue
        n_low, n_high, n_most, n_least = sum(g.lo * g.classes[key] for g in l), sum(g.hi * g.classes[key] for g in l), 0, 0
        for m in doctors.l_member:
            low, high = doctors.d_lim_hard.loc[m, key]
            n_can = sum(g.most.get(m, 0) * g.classes[key] for g in l)
            n_most += n_can if np.isnan(high) else min(high - d_count.loc[m, key], n_can)
            n_least += 0 if np.isnan(low) else max(0, low - d_count.loc[m, key])
        if n_most < n_low:
            l_text.append('「{}」は {} 回分ありますが、担当できる回数（名簿の上限と回答から）は、合わせて {:.0f} 回です。'.format(c['name'], n_low, n_most))
        if n_least > n_high:
            l_text.append('「{}」は {} 回分しかありませんが、名簿の下限は、合わせて {:.0f} 回です。'.format(c['name'], n_high, n_least))
    return l_text


def plan_counts(l_slot, l_link, doctors, rules, dict_c_current, dict_c_total, time_limit=SOLVER_TIME_LIMIT):
    """Both steps. l_link: the slots that go together (assign.py::link_slots). Returns (d_target,
    d_score_current, d_score_total, losses): the count of every class each doctor should get
    (NaN: no target), and the scores that makes. Limits that can't all be met are broken as little
    as possible, with a message."""
    l_class = list(rules.classes)
    l_even = [key for key in l_class if rules.classes[key]['target'] == 'even']
    l_main, l_backup = count_groups(l_slot, l_link, rules)
    d_count = pd.DataFrame(0.0, index=doctors.l_member, columns=l_even)
    d_score = pd.DataFrame(0.0, index=doctors.l_member, columns=list(rules.axes))
    d_n_main, losses = None, []

    for step, l_group in (('main', l_main), ('backup', l_backup)):
        if step == 'backup':
            # Needed on every day nobody qualified is in the main duties
            l_needed = []
            for g in l_group:
                n_covered = sum(d_n_main.loc[sorted(doctors.qualified[g.kind[2]] & set(doctors.l_member)), i].sum() * main.covers[g.kind]
                                for i, main in enumerate(l_main) if g.kind in main.covers)
                n_seat = int(round(max(0, g.n_slot - n_covered) * g.lo / g.n_slot))
                l_needed.append(g._replace(lo=n_seat, hi=n_seat))
            l_group = l_needed
        if not l_group:
            losses.append(0.0)
            continue
        l_class_open = [key for key in l_even if step == 'main' and any(key in g.classes for g in l_backup)]
        problem = CountProblem(l_group, doctors, rules, dict_c_current, dict_c_total, d_count, d_score, l_class_open)
        loss, X, kept, proven = optimize_count(problem, time_limit)
        if not kept:
            print('  [注意] 名簿の回数の上限・下限を、すべては守れません。なるべく近い回数で続けます。')
            for text in _explain(l_group, doctors, rules, d_count):
                print('         ' + text)
        if not proven:
            print('  これより均等な回数がないことまでは、確認できていません（計算を途中で打ち切りました）。')
        d_n = pd.DataFrame(X.astype(float), index=doctors.l_member)
        losses.append(loss)
        d_count = d_count + _tally(l_group, d_n, l_even, lambda g, key: g.classes.get(key, 0))
        d_score = d_score + _tally(l_group, d_n, list(rules.axes), lambda g, axis: g.scores[axis])
        if step == 'main':
            d_n_main = d_n

    d_target = pd.DataFrame(np.nan, index=doctors.l_member, columns=l_class)
    for key in l_class:
        if key in l_even:
            d_target[key] = d_count[key]
        elif rules.classes[key]['target'] == 'low':
            d_target[key] = [low for low, _ in doctors.d_lim_hard[key]]
    d_score_past = doctors.d_score_past.set_index('id_member').reindex(doctors.l_member)[list(rules.axes)].fillna(0)
    return d_target, d_score, d_score + d_score_past, losses
