"""The 割当 step: decide who takes which slot.

Stage 1 (script/count.py) decides how many duties of each kind every doctor should get; stage 2,
here, finds the assignment that comes closest to it within the department's rules
(script/rules.py), with PuLP/CBC. optimize_count_and_assign runs both and saves the result.
"""
import calendar, collections, datetime
import numpy as np, pandas as pd
from pulp import LpProblem, LpVariable, LpStatus, lpSum, value

from script.conflicts import RosterCheck, doctor_facts, in_period, month_weekends
from script.count import Slot, Doctors, plan_counts, units
from script.helper import (
    make_solver, warn_if_not_proven_optimal, SOLVER_TIME_LIMIT, read_member, active_members, split_lim, score_groups,
    past_score, read_slots, parse_slots, read_manual_assign, prep_assign_previous, save_results, print_candidates, load_drive_config,
    read_roster, roster_by_slot, answer_caps,
)
from script.ect_leader import read_leaders, print_leaders
from script.drive_io import (
    get_services, prep_drive_paths, resolve_folder_id, list_month_folders, month_folder_path, read_csv, write_csv, read_json, write_json,
    read_member_matrix_csv, SCOPE_DRIVE_FORMS,
)
from script.progress import mark_progress
from script.rules import builtin_rules, month_rules, parse_staff, seat_key, split_date_duty
from script.swap import publish_swap
from script.versions import Found, roster_figures, save_found, write_note

FILENAME_PARAMS = 'solver_params.json'

# The optimizer's settings, on top of what the rules say. Shown in the 割当 tab; what a run used is
# kept in the month folder's solver_params.json, which the tab starts from the next time
# (month_params).
PARAMS_DEFAULT = {
    'c_assign_suboptimal': 0.00001,    # a slot given to a doctor who answered 可, not 希望
    'c_cnt_deviation': 0.1,            # one duty more or less than the doctor's target
    # One duty beyond the roster's limit (type_limit 'soft'). Above c_cnt_deviation: overshooting a
    # stated limit is worse than missing the target.
    'c_cnt_limit': 1.0,
    'c_closeduty': 0.00001,            # duties close to each other, or an overlap to avoid
    'c_fill': 0.2,                     # a seat left empty that may stay empty ("1-2" doctors)
    'c_reluctant': 0.001,              # a slot given to a doctor who answered △, できれば避けたい
    'c_rule': 0.001,                   # one of the rules' "if possible": pairs, mix, weekend, weight_halves
    'n_candidate': 1,                  # how many different rosters to make, to choose from
    'type_limit': 'soft',              # the roster's limits: 'hard' | 'soft' | 'ignore'
    'time_limit': SOLVER_TIME_LIMIT,
    'l_date_duty_fulltime': [],        # slots needing a doctor of a title marked full-time
    'l_date_duty_skip_manual': [],     # slots to leave open
    'dict_staff': {},                  # {slot: '2'}: how many doctors, other than usual
}
# A back-up duty fixed by hand on a day that doesn't need it: avoid needing it, above all else
COST_BACKUP_UNNEEDED = 10
# Likewise a rule on who is on duty with whom that doctors fixed by hand break: make up for it if possible
COST_PIN_BREAKS = 10
HOURS_PER_DUTY = 10   # hours beyond the limit of overtime that weigh as much as one duty beyond a limit
# Of several rosters to choose from, each differs from the others in this share of its seats at least
SHARE_DIFFERENT = 0.1
# On top of c_cnt_deviation, per duty beyond the first a doctor is off target: of rosters missing the
# targets by as much in total, the one that spreads it over more doctors. Too small to change the total
COST_FAR_OFF = 0.01


def rule_params(rules):
    """The settings the 割当 tab takes over from the rules: each axis's weights and each rule on
    the distance between duties."""
    return {'dict_c_diff_score_current': {key: float(a['weight_month']) for key, a in rules.axes.items()},
            'dict_c_diff_score_total': {key: float(a['weight_total']) for key, a in rules.axes.items()},
            'dict_closeduty_thresholds': {key: {'thr_hard': int(c['forbid_days']), 'thr_soft': int(c['avoid_days'])}
                                          for key, c in rules.close.items()}}


# Settings that are about single days: good for the month they were made for only
L_PARAM_DAY = ['l_date_duty_fulltime', 'l_date_duty_skip_manual', 'dict_staff']


def seed_params(rules, record=None, same_month=False):
    """What the 割当 tab starts from: PARAMS_DEFAULT and the rules' values, or what an earlier run
    used (record: its solver_params.json; same_month: it was this month's). Values the rules give are
    only carried over while the rules still say what they said then (record['base'], or the built-in
    rules for a record from before there was one), so that a change in the 設定 tab takes effect."""
    params = {**PARAMS_DEFAULT, **rule_params(rules)}
    if record:
        params.update({key: record[key] for key in PARAMS_DEFAULT if key in record and (same_month or key not in L_PARAM_DAY)})
        base = record.get('base') or rule_params(builtin_rules())
        for name, dict_rule in rule_params(rules).items():
            params[name] = {key: record.get(name, {}).get(key, v) if base.get(name, {}).get(key) == v else v
                            for key, v in dict_rule.items()}
    return params


def month_params(config, year_plan, month_plan, rules):
    """(what the 割当 tab's settings start from, where that is from): this month's last run, else
    the last month that has a record, else the defaults."""
    services = get_services(config, SCOPE_DRIVE_FORMS)
    ym = '{:04d}{:02d}'.format(year_plan, month_plan)
    l_month = [m for m in list_month_folders(services.drive, resolve_folder_id(services.drive, '')) if m <= ym]
    for month in sorted(l_month, reverse=True)[:4]:
        id_month = resolve_folder_id(services.drive, month_folder_path(int(month[:4]), int(month[4:])))
        record = read_json(services.drive, id_month, FILENAME_PARAMS, default=None)
        if record:
            return seed_params(rules, record, same_month=month == ym), \
                'この月の前回の実行で使った値' if month == ym else '{}月の値'.format(int(month[4:]))
    return seed_params(rules), '既定の値'


###############################################################################
# What the month asks for, and who can do it
###############################################################################
def prep_slots(rules, d_slot, d_member, d_availability, dict_pin, params, dict_leader, year, month, facts, dict_keep=None):
    """Every slot the model fills, as script/count.py's Slots, and dict_open: {slot: seats nobody
    can take}, for all of them. Prints what the operator should know.

    A doctor can take a slot they answered 可/希望 for, if their title and qualifications allow,
    unless the day's leader is from their team. A doctor fixed to a slot by hand (dict_pin: {slot:
    [id_member, ...]}) gets it whatever the rules say. dict_keep, likewise: who stays where they are
    in the present roster, as far as there is room, without a word about it. facts:
    conflicts.py::doctor_facts."""
    label = lambda key: rules.slot_label(month, key)
    dict_name = dict(zip(d_member['id_member'], d_member['name_jpn']))
    dict_duty = {m['id_member']: set(rules.member_duties(m)) for _, m in d_member.iterrows()}
    qualified = {q: {i for i, flag in rules.flags(d_member, q).items() if flag} for q in rules.qualification}
    dict_team = dict(zip(d_member['id_member'], d_member[rules.leader['team']])) if rules.leader else {}
    l_key = d_slot['date_duty'].tolist()

    l_skip, l_unknown = parse_slots(params['l_date_duty_skip_manual'], rules, l_key)
    if l_skip:
        print('  割り当てない枠: ' + '、'.join(label(key) for key in l_skip))
    if l_unknown:
        print('  [注意] 「割り当てない枠」の次の指定は、どの枠にも当てはまりません: ' + '、'.join(l_unknown))

    l_slot, dict_open, l_nobody, l_short, l_override = [], {}, [], [], []
    set_held = {'{}_{}'.format(date, duty) for date, duty in zip(d_slot['date'], d_slot['duty'])} - set(l_skip)
    for _, row in d_slot.iterrows():
        key, duty, backup = row['date_duty'], row['duty'], row['duty'] in rules.backups
        cnt_min, cnt_max = int(row['cnt_min']), int(row['cnt_max'])
        if key in l_skip:
            dict_open[key] = max(cnt_min, 1)
            continue
        if cnt_max == 0:
            set_held.discard(key)   # not held, by the 割当 tab's own setting for this month
            continue
        l_hand = [m for m in dict_pin.get(key, []) if m in dict_name]
        l_pin = l_hand + [m for m in (dict_keep or {}).get(key, []) if m in dict_name and m not in l_hand][:max(cnt_max - len(l_hand), 0)]
        day = datetime.date(year, month, int(row['date']))
        team = (dict_leader.get(row['date']) or {}).get('team') if rules.leader and duty == rules.leader['duty'] else None

        def problem(m):
            """Why the rules keep a doctor from this slot, or None."""
            if duty not in dict_duty[m]:
                return '担当の対象ではありません'
            if backup and m not in qualified[rules.duty[duty]['backup_without']]:
                return rules.qualification[rules.duty[duty]['backup_without']]['name'] + 'ではありません'
            if team is not None and dict_team[m] == team:
                return 'リーダーと同じチームです'
            if not in_period(facts, m, day):
                return '在籍している期間の外です'
            return None
        l_can = [m for m in dict_name if d_availability.at[key, m] > 0 and problem(m) is None]
        for m in l_pin:
            reason = problem(m) or (None if d_availability.at[key, m] > 0 else '「不可」または回答なしです')
            if reason and m in l_hand:
                l_override.append('{}：{}（{}）'.format(label(key), dict_name[m], reason))
            if m not in l_can:
                l_can.append(m)

        # Fewer doctors than the slot wants: the seats nobody can take stay open. Likewise a seat for
        # a qualification nobody available has.
        dict_need, n_reserved = {}, 0
        for q, n in rules.duty[duty]['need'].items():
            n_can = sum(m in qualified[q] for m in l_can)
            dict_need[q] = min(n, n_can)
            if n_can < n and l_can:
                n_reserved = max(n_reserved, n - n_can)
                l_short.append('{}（{}が {} 名必要、担当できるのは {} 名）'.format(label(key), rules.qualification[q]['name'], n, n_can))
        n_high = max(min(cnt_max - n_reserved, len(l_can)), len(l_pin), 0)
        n_low = max(min(cnt_min, n_high), len(l_pin))
        for q, n in dict_need.items():   # seats already fixed to doctors without it can't be used for it
            dict_need[q] = min(n, n_high - sum(m not in qualified[q] for m in l_pin))
            if dict_need[q] < n:
                l_override.append('{}：{}が {} 名必要ですが、固定した先生で枠が埋まります'.format(label(key), rules.qualification[q]['name'], n))
        if backup:
            # With nobody to take it, the seat is still asked for when needed: that is what sends the
            # main duty to a qualified doctor
            n_high = max(n_high, 1)
            n_low = max(n_low, min(cnt_min, 1))
        elif not l_can:
            l_nobody += [key] * (cnt_min > 0)
            dict_open[key] = cnt_min
            set_held.discard(key)
            continue
        elif n_low < cnt_min and not n_reserved:
            l_short.append('{}（{} 名必要、担当できるのは {} 名）'.format(label(key), cnt_min, len(l_can)))
        l_slot.append(Slot(key, int(row['date']), duty, n_low, n_high, tuple(l_can), tuple(l_pin), dict_need, backup,
                           frozenset(k for k in rules.classes if row['class_' + k]), {a: float(row['score_' + a]) for a in rules.axes}))

    # A back-up duty without any main duty that day stays empty
    l_slot = [s for s in l_slot if not s.backup or s.pins
              or any('{}_{}'.format(s.date, main) in set_held for main in rules.duty[s.duty]['backup_for'])]
    dict_used = {key: [dict_name[m] for m in l if m in dict_name] for key, l in dict_pin.items() if key in set_held}
    if any(dict_used.values()):
        print('  固定した枠: ' + '、'.join('{} {}'.format(label(key), '・'.join(l)) for key, l in dict_used.items() if l))
    l_unused = ['{} {}'.format(label(key), dict_name.get(m, 'ID {}'.format(m))) for key, l in dict_pin.items() for m in l
                if key not in set_held or m not in dict_name]
    if l_unused:
        print('  [注意] 割り当てない枠か、在籍中の先生ではないため、使わない固定: ' + '、'.join(l_unused))
    if l_override:
        print('  [注意] 決まりに合いませんが、固定のとおり割り当てます:')
        for text in l_override:
            print('         ' + text)
    if l_nobody:
        print('  [注意] 担当できる先生がいない枠: ' + '、'.join(label(key) for key in l_nobody))
    if l_short:
        print('  [注意] 担当できる先生が足りない枠（足りない分は未定にします）: ' + '、'.join(l_short))
    return l_slot, dict_open, qualified


def reachable_limits(d_lim_hard, l_slot, rules, d_member):
    """d_lim_hard with each limit brought within reach: a lower one no higher than the number of
    slots the doctor can take, an upper one no lower than what is fixed by hand."""
    d = d_lim_hard.copy()
    dict_name, l_text, l_over = dict(zip(d_member['id_member'], d_member['name_jpn'])), [], []
    for key, c in rules.classes.items():
        n_can = collections.Counter(m for s in l_slot if key in s.classes for m in s.can)
        n_pin = collections.Counter(m for s in l_slot if key in s.classes for m in s.pins)
        l_cell = []
        for m, (low, high) in zip(d.index, d_lim_hard[key]):
            if low > n_can[m]:
                l_text.append('{}（{}：下限 {} 回、担当できる枠 {}）'.format(dict_name[m], c['name'], low, n_can[m]))
            if high < n_pin[m]:
                l_over.append('{}（{}：上限 {} 回、固定 {} 枠）'.format(dict_name[m], c['name'], high, n_pin[m]))
            l_cell.append([low, high] if np.isnan(low) else [min(low, n_can[m]), max(high, n_pin[m])])
        d[key] = l_cell
    if l_text:
        print('  [注意] 名簿の下限の回数に届かない先生: ' + '、'.join(l_text))
    if l_over:
        print('  [注意] 固定した枠だけで名簿の上限の回数を超える先生: ' + '、'.join(l_over))
    return d


def fixed_doctors(l_slot, l_link):
    """{slot: the doctors sure to be in it}: those fixed by hand, in the slot itself or in one whose
    doctors are all in this one (l_link)."""
    dict_size, dict_fixed = {s.key: (s.lo, s.hi) for s in l_slot}, {s.key: set(s.pins) for s in l_slot}
    l_in = l_link + [(small, large) for large, small in l_link if dict_size[large] == dict_size[small]]
    n_before = -1
    while sum(map(len, dict_fixed.values())) != n_before:
        n_before = sum(map(len, dict_fixed.values()))
        for key, key_other in l_in:
            dict_fixed[key] |= dict_fixed[key_other]
    return dict_fixed


def tied_slots(rules, l_slot, n_day):
    """The slots a "same doctor" rule ties together: [(rule, Slot, Slot)], the first for at least as
    many doctors as the second. Not across months."""
    dict_slot, l_tie = {s.key: s for s in l_slot}, []
    for o, group in rules.overlap_groups('same'):
        for date in range(1, n_day + 1):
            l_key = ['{}_{}'.format(date + offset, duty) for duty, offset in group]
            l = sorted([dict_slot[key] for key in l_key if key in dict_slot], key=lambda s: (-s.hi, -s.lo))
            l_tie += [(o, large, small) for large, small in zip(l, l[1:])]
    return l_tie


def link_slots(rules, l_slot, n_day, month, qualified):
    """Of tied_slots, those the model ties together, [(slot, slot)], all doctors of the second being in
    the first: all but where the doctors fixed by hand leave no room for it."""
    dict_slot, l_link = {s.key: s for s in l_slot}, []

    def has_room(key, set_fixed):
        s = dict_slot[key]
        n_reserved = max([n - len(set_fixed & qualified[q]) for q, n in s.need.items()], default=0)
        return set_fixed <= set(s.can) and len(set_fixed) + max(n_reserved, 0) <= s.hi
    for o, large, small in tied_slots(rules, l_slot, n_day):
        l_new = l_link + [(large.key, small.key)]
        if all(has_room(key, set_fixed) for key, set_fixed in fixed_doctors(l_slot, l_new).items() if set_fixed):
            l_link = l_new
        else:
            print('  [注意] 固定した先生に合わせて、「{}」を {} では守りません。'.format(o['name'], rules.slot_label(month, large.key)))
    return l_link


###############################################################################
# The model
###############################################################################
# What build_assign_model builds the model from. l_link: link_slots. d_target: count.py::plan_counts.
# fulltime: the doctors of full-time titles; l_fulltime: the slots that need one. dict_cap:
# {id_member: most duties this month}, from the survey's questions. dict_previous:
# helper.py::prep_assign_previous. dict_thr: {close rule: {'thr_hard', 'thr_soft'}}. facts:
# conflicts.py::doctor_facts. dict_hours: {slot: hours of overtime}. l_weekend: conflicts.py::month_weekends.
# set_hand: the slots the operator fixed somebody to (pins of the others: kept from the present roster)
AssignData = collections.namedtuple('AssignData', 'rules l_slot l_link doctors d_target d_availability fulltime l_fulltime '
                                                  'dict_cap dict_previous dict_thr n_day facts dict_hours l_weekend set_hand')

# `cost` is the real objective, its parts (unweighted) in dict_part, held separately from whatever
# objective is set on `prob`, so that the recovery in solve() can swap objectives on a model
# already built. x: {(slot, id_member): variable}. dict_unfilled, dict_lacking: {slot: variable}, empty
# unless built with elastic=True. dict_close: {(rule, first day, id_member): variable}. l_lifted: the
# rules not kept because of doctors fixed by hand, for print_lifted: [(what, id_member or None for
# everybody, [slot, ...])], a slot of the month before having day 0 or below.
AssignModel = collections.namedtuple('AssignModel', 'prob x dict_part cost dict_unfilled dict_lacking dict_close l_lifted')


def build_assign_model(data, params, elastic=False):
    """Build (but do not solve) the Stage-2 MILP.

    elastic=True gives every slot seats that may stay unfilled, letting the model express "this
    slot cannot be filled by anyone" instead of simply being infeasible. Where doctors fixed by hand
    take all the seats, it may also lack the qualified (or full-time) doctor it needs. Used only by
    solve()'s recovery."""
    rules, l_member, qualified = data.rules, data.doctors.l_member, data.doctors.qualified
    d_lim_hard, type_limit = data.doctors.d_lim_hard, params['type_limit']
    dict_slot = {s.key: s for s in data.l_slot}
    dict_fixed = fixed_doctors(data.l_slot, data.l_link)
    dict_pin = {m: {key for key, set_fixed in dict_fixed.items() if m in set_fixed} for m in l_member}
    prob = LpProblem('assign')

    # One binary per slot and doctor who can take it; 1 from the start where fixed by hand
    x = {(s.key, m): LpVariable('x_{}_{}'.format(s.key, m), int(m in s.pins), 1, 'Integer') for s in data.l_slot for m in s.can}

    def taken(l_key, m):
        """The variables of these slots for one doctor."""
        return [x[key, m] for key in l_key if (key, m) in x]

    ###############################################################################
    # Doctors per slot
    ###############################################################################
    dict_unfilled, dict_lacking, l_excess = {}, {}, []
    if elastic:
        dict_unfilled = {s.key: LpVariable('unfilled_' + s.key, 0, max([s.hi, 1] + list(s.need.values())), 'Integer')
                         for s in data.l_slot}
        dict_lacking = {s.key: LpVariable('lacking_' + s.key, 0) for s in data.l_slot if s.pins or s.need or s.key in data.l_fulltime}
    for s in data.l_slot:
        n_doctor, v_unfilled = lpSum(x[s.key, m] for m in s.can), dict_unfilled.get(s.key, 0)
        if not s.backup:
            if s.lo == s.hi:
                prob += (n_doctor + v_unfilled == s.hi) if elastic else (n_doctor == s.hi)
            else:
                prob += (n_doctor + v_unfilled <= s.hi)
                if s.lo:
                    prob += (n_doctor + v_unfilled >= s.lo)
            v_used = 1
            if s.need and not s.lo:   # may stay empty: the qualification is only needed if it doesn't
                v_used = LpVariable('used_' + s.key, cat='Binary')
                prob += (n_doctor <= s.hi * v_used)
            for q, n in s.need.items():
                if n > 0:
                    prob += (lpSum(x[s.key, m] for m in s.can if m in qualified[q]) + v_unfilled + dict_lacking.get(s.key, 0) >= n * v_used)
            continue

        # A back-up duty is taken exactly when somebody is in its main duties but nobody with the
        # qualification. (Only doctors who have it can take the back-up duty: see prep_slots.)
        # Fixed by hand on a day that doesn't need it, it costs COST_BACKUP_UNNEEDED, which makes
        # the main duties go to doctors without the qualification if at all possible.
        q = rules.duty[s.duty]['backup_without']
        l_main = [dict_slot[key] for key in ('{}_{}'.format(s.date, main) for main in rules.duty[s.duty]['backup_for']) if key in dict_slot]
        l_with = [x[main.key, m] for main in l_main for m in main.can if m in qualified[q]]
        l_without = [x[main.key, m] for main in l_main for m in main.can if m not in qualified[q]]
        n_main, v_excess = sum(main.hi for main in l_main), 0
        if s.pins:
            v_excess = LpVariable('excess_' + s.key, 0)
            l_excess.append(v_excess)
        if n_main <= 1 and s.lo == s.hi == 1:
            prob += (n_doctor + v_unfilled - v_excess == lpSum(l_without))
            continue
        v_needed = LpVariable('needed_' + s.key, cat='Binary')
        v_empty = LpVariable('empty_' + s.key, cat='Binary')
        n_in_main = lpSum(l_with) + lpSum(l_without)
        prob += (n_in_main <= n_main * (1 - v_empty))
        prob += (n_in_main >= 1 - v_empty)
        prob += (lpSum(l_with) <= n_main * (1 - v_needed))
        prob += (lpSum(l_with) + v_needed + v_empty >= 1)
        prob += (v_needed + v_empty <= 1)
        prob += (n_doctor + v_unfilled >= s.lo * v_needed)
        prob += (n_doctor - v_excess <= s.hi * v_needed)

    # Slots that need a full-time doctor
    for key in data.l_fulltime:
        if key in dict_slot:
            prob += (lpSum(x[key, m] for m in dict_slot[key].can if m in data.fulltime)
                     + dict_unfilled.get(key, 0) + dict_lacking.get(key, 0) >= 1)

    ###############################################################################
    # Duties per doctor
    ###############################################################################
    # Overshooting a doctor's range (only possible with type_limit 'soft') and missing their target
    # are two terms with their own weights: the first is a much worse outcome than the second.
    l_over_limit, l_off_target, l_far_off = [], [], []
    for key, c in rules.classes.items():
        l_key = [s.key for s in data.l_slot if key in s.classes]
        # Who is compared with somebody on a score these duties count toward: without limits of
        # their own, only they are held to the target
        set_compared = {m for axis, a in rules.axes.items() if any(dict_slot[k].scores[axis] for k in l_key)
                        for l in data.doctors.dict_compare[axis].values() for m in l}
        for m in l_member:
            low, high = d_lim_hard.loc[m, key]
            target = data.d_target.loc[m, key]
            has_limit = not np.isnan(low)
            has_target = not np.isnan(target) and (has_limit or m in set_compared)
            l_taken = taken(l_key, m)
            if not (has_limit or has_target) or not (l_taken or target):
                continue
            n_taken = lpSum(l_taken)
            if has_limit and type_limit == 'hard' and l_taken:
                if low == high:
                    prob += (n_taken == low)
                    continue
                prob += (n_taken >= low)
                prob += (n_taken <= high)
            elif has_limit and type_limit == 'soft':
                v_over = LpVariable('over_{}_{}'.format(key, m), 0)
                prob += (v_over >= n_taken - high)
                prob += (v_over >= low - n_taken)
                l_over_limit.append(v_over)
            if has_target:
                v_off = LpVariable('off_{}_{}'.format(key, m), 0)
                prob += (v_off >= n_taken - target)
                prob += (v_off >= target - n_taken)
                l_off_target.append(v_off)
                v_far = LpVariable('far_{}_{}'.format(key, m), 0)
                prob += (v_far >= v_off - 1)
                l_far_off.append(v_far)

    # What the doctor answered about how many they can take
    l_lifted = []
    for m, n in data.dict_cap.items():
        l_taken = taken(dict_slot, m)
        if len(l_taken) > n:
            prob += (lpSum(l_taken) <= max(n, len(dict_pin[m])))
        if len(dict_pin[m]) > n:
            l_lifted += [('希望調査の回答では、この月は {} 回までです'.format(n), m, [key]) for key in dict_slot if key in dict_pin[m]]

    ###############################################################################
    # Duties going together
    ###############################################################################
    def in_model(date, duty):
        key = '{}_{}'.format(date, duty)
        return key if key in dict_slot else None

    # The same doctor in all of them. Of slots of different sizes, the smaller one's doctors are all in
    # the larger
    for key_large, key_small in data.l_link:
        large, small = dict_slot[key_large], dict_slot[key_small]
        for m in dict.fromkeys(large.can + small.can):
            v_large, v_small = lpSum(taken([key_large], m)), lpSum(taken([key_small], m))
            if (large.lo, large.hi) == (small.lo, small.hi):
                prob += (v_large == v_small)
            else:
                prob += (v_small <= v_large)
    dict_unit = units(list(dict_slot), data.l_link)

    def unit_before(date, duty):
        """What stands for a duty of the month before, likewise."""
        for i, (_, group) in enumerate(rules.overlap_groups('same')):
            for duty_together, offset in group:
                if duty_together == duty:
                    return i, date - offset
        return date, duty

    # At most one of them for one doctor; or, if "avoid", one preferably. Slots the operator fixed to
    # this very doctor are allowed, for that doctor only -- two different doctors lift nothing.
    # Day 0 is the last day of the month before.
    l_avoided = []
    l_rule = [(group, None) for group in rules.forbidden_groups()] \
        + [(group, float(o['weight'])) for o, group in rules.overlap_groups('avoid')]
    for group, weight in l_rule:
        for date in range(data.n_day + 1):
            l_key = [key for key in (in_model(date + offset, duty) for duty, offset in group) if key]
            l_previous = [(date + offset, duty) for duty, offset in group if (date + offset, duty) in data.dict_previous]
            if len(l_key) + len(l_previous) < 2:
                continue
            for m in l_member:
                l_taken, l_fixed = taken(l_key, m), [key for key in l_key if key in dict_pin[m]]
                l_before = ['{}_{}'.format(*key) for key in l_previous if m in data.dict_previous[key]]
                n_free = max(1 - len(l_before), len(l_fixed))
                if weight is None and l_fixed and len(l_before) + len(l_fixed) > 1:
                    l_lifted.append(('いっしょには担当できない枠です', m, l_before + l_fixed))
                if len(l_taken) <= n_free:
                    continue
                if weight is None:
                    prob += (lpSum(l_taken) <= n_free)
                else:
                    v_avoid = LpVariable('avoid_{}'.format(len(l_avoided)), 0)
                    prob += (v_avoid >= lpSum(l_taken) - n_free)
                    l_avoided.append(weight * v_avoid)

    # No more than `max` of them within so many days, hard and soft. A stretch where the operator
    # fixed more than that by hand, e.g. the New Year holidays, is typically one with too few
    # doctors to keep the distance: there the rule is lifted for everybody. Slots one doctor takes
    # together count once.
    dict_tied = units(list(dict_slot), [(large.key, small.key) for _, large, small in tied_slots(rules, data.l_slot, data.n_day)])
    dict_close, l_close = {}, []
    for key_rule, c in rules.close.items():
        # Doctors with a distance of their own in the roster go by that one
        dict_gap = {m: int(thr) for m, thr in data.facts.gap.get(key_rule, {}).items()}
        l_thr = [(data.dict_thr[key_rule]['thr_hard'], True, [m for m in l_member if m not in dict_gap])] \
            + [(thr, True, [m for m in l_member if dict_gap.get(m) == thr]) for thr in sorted(set(dict_gap.values()))] \
            + [(data.dict_thr[key_rule]['thr_soft'], False, l_member)]
        for thr, hard, l_member_rule in l_thr:
            for date_start in range(2 - thr, data.n_day + 1) if thr > 0 else ():
                l_day = range(date_start, date_start + thr)
                l_key = [key for date in l_day for key in (in_model(date, duty) for duty in c['duties']) if key]
                l_previous = [(date, duty) for date in l_day for duty in c['duties'] if (date, duty) in data.dict_previous]
                # Of slots taken together, the largest stands for all
                dict_first = {}
                for key in sorted(l_key, key=lambda key: -dict_slot[key].hi):
                    dict_first.setdefault(dict_unit[key], key)
                l_pinned = [key for key in l_key if dict_fixed[key]]
                if len(dict_first) + len(l_previous) <= c['max']:
                    continue
                if len({dict_tied[key] for key in l_pinned if key in data.set_hand}) > c['max']:
                    if hard:
                        l_lifted += [('この前後では「{}」の間隔の決まりを守りません'.format(c['name']), None, [key]) for key in l_pinned]
                    continue
                for m in l_member_rule:
                    l_taken = taken(dict_first.values(), m)
                    l_before = [key for key in l_previous if m in data.dict_previous[key]]
                    n_previous = len({unit_before(*key) for key in l_before})
                    if hard:
                        l_fixed = [key for key in l_pinned if key in dict_pin[m]]
                        n_fixed = len({dict_unit[key] for key in l_fixed})
                        n_free = max(c['max'] - n_previous, n_fixed)
                        if l_fixed and n_previous + n_fixed > c['max']:
                            l_lifted.append(('「{}」の間隔の決まりに合いません'.format(c['name']), m,
                                             ['{}_{}'.format(*key) for key in l_before] + l_fixed))
                        if len(l_taken) > n_free:
                            prob += (lpSum(l_taken) <= n_free)
                    elif l_taken and len(l_taken) + n_previous > c['max']:
                        v_close = LpVariable('close_{}_{}_{}'.format(key_rule, date_start + 100, m), 0)
                        prob += (v_close >= lpSum(l_taken) + n_previous - c['max'])
                        dict_close[key_rule, date_start, m] = v_close
                        l_close.append(float(c['weight']) * v_close)

    l_soft, l_broken = _add_company(prob, data, taken, dict_pin)
    l_over_limit += [(1 / HOURS_PER_DUTY) * v for v in _add_hours(prob, data, taken, dict_pin)]

    ###############################################################################
    # What to keep small
    ###############################################################################
    dict_part = {
        'c_assign_suboptimal': lpSum(v for (key, m), v in x.items() if data.d_availability.at[key, m] < 2),
        'c_cnt_deviation': lpSum(l_off_target),
        'c_cnt_limit': lpSum(l_over_limit),
        'c_closeduty': lpSum(l_close) + lpSum(l_avoided),
        'c_fill': lpSum(s.hi - lpSum(x[s.key, m] for m in s.can) for s in data.l_slot if s.hi > s.lo and not s.backup),
        'c_reluctant': lpSum(v for (key, m), v in x.items() if 0 < data.d_availability.at[key, m] < 1),
        'c_rule': lpSum(l_soft),
    }
    cost = lpSum(params[name] * part for name, part in dict_part.items()) \
        + COST_FAR_OFF * params['c_cnt_deviation'] * lpSum(l_far_off) + COST_BACKUP_UNNEEDED * lpSum(l_excess) \
        + COST_PIN_BREAKS * lpSum(l_broken)
    prob.setObjective(cost)
    return AssignModel(prob, x, dict_part, cost, dict_unfilled, dict_lacking, dict_close, l_lifted)


# Every rule below holds as long as nobody is on duty, so that leaving seats empty (the elastic model)
# always gets around it. Only doctors fixed by hand can break one; that costs COST_PIN_BREAKS instead.

def _add_hours(prob, data, taken, dict_pin):
    """The limit of overtime per doctor. Returns the hours beyond it, as variables."""
    l_over = []
    for m, limit in data.facts.hours.items():
        l_hour = [(key, data.dict_hours[key]) for s in data.l_slot for key in [s.key] if data.dict_hours[key] and m in s.can]
        if sum(hours for _, hours in l_hour) <= limit:
            continue
        n_hour = lpSum(hours * taken([key], m)[0] for key, hours in l_hour)
        if data.rules.hours['mode'] == 'forbid':
            prob += (n_hour <= max(limit, sum(hours for key, hours in l_hour if key in dict_pin[m])))
        else:
            v_over = LpVariable('hours_{}'.format(m), 0)
            prob += (v_over >= n_hour - limit)
            l_over.append(v_over)
    return l_over


def _add_company(prob, data, taken, dict_pin):
    """Who is on duty with whom (the rules' pairs and mix), weekends off, and both halves of the month.
    Returns (what "if possible" rules miss, what rules broken by doctors fixed by hand miss)."""
    rules, facts, l_soft, l_broken = data.rules, data.facts, [], []
    dict_slot = {s.key: s for s in data.l_slot}

    def slack(hard, is_broken, weight):
        """0, or a variable for how far the rule is missed."""
        if hard and not is_broken:
            return 0
        v_miss = LpVariable('miss_{}'.format(len(l_soft) + len(l_broken)), 0)
        (l_broken if hard else l_soft).append(v_miss if hard else float(weight) * v_miss)
        return v_miss

    def day_slots(date, l_duty):
        return [key for key in ('{}_{}'.format(date, duty) for duty in l_duty) if key in dict_slot]

    for key_rule, rule in rules.pairs.items():
        hard, apart = rule['mode'] in ('forbid', 'same'), rule['mode'] in ('forbid', 'avoid')
        if rule['scope'] == 'slot':
            l_place = [[s.key] for s in data.l_slot if s.duty in rule['duties'] and s.hi > 1]
        else:
            l_place = [l for l in (day_slots(date, rule['duties']) for date in range(1, data.n_day + 1)) if l]
        for a, b in facts.pairs[key_rule]:
            for l_key in l_place:
                l_a, l_b = taken(l_key, a), taken(l_key, b)
                n_pin_a, n_pin_b = [sum(key in dict_pin[m] for key in l_key) for m in (a, b)]
                if apart and l_a and l_b:
                    v_miss = slack(hard, n_pin_a and n_pin_b, rule['weight'])
                    for v_a in l_a:
                        for v_b in l_b:
                            prob += (v_a + v_b <= 1 + v_miss)
                elif not apart and (l_a or l_b):
                    v_miss = slack(hard, n_pin_a != n_pin_b, rule['weight'])
                    prob += (lpSum(l_a) - lpSum(l_b) <= v_miss)
                    prob += (lpSum(l_b) - lpSum(l_a) <= v_miss)

    for rule, (set_who, set_by) in zip(rules.data['mix'], facts.who):
        hard = rule['mode'] == 'forbid'
        for date in range(1, data.n_day + 1):
            l_key = day_slots(date, rule['duties'])
            l_who = [v for m in sorted(set_who) for v in taken(l_key, m)]
            n_pin = sum(key in dict_pin[m] for m in set_who for key in l_key)
            if rule['max'] is not None and len(l_who) > rule['max']:
                prob += (lpSum(l_who) <= rule['max'] + slack(hard, n_pin > rule['max'], rule['weight']))
            if rule['by'] and l_who:
                l_key_by = day_slots(date, rule['by_duties'] or rule['duties'])
                n_by = lpSum(v for m in sorted(set_by) for v in taken(l_key_by, m))
                is_broken = n_pin and not any(key in dict_pin[m] for m in set_by for key in l_key_by)
                v_miss = slack(hard, is_broken, rule['weight'])
                for v_who in l_who:
                    prob += (v_who <= n_by + v_miss)

    for m, n_free in facts.weekends.items():
        l_free = []
        for sat, l_day in data.l_weekend:
            if any(m in data.dict_previous.get(day, ()) or '{}_{}'.format(*day) in dict_pin[m] for day in l_day):
                continue
            l_taken = taken([key for key in ('{}_{}'.format(*day) for day in l_day) if key in dict_slot], m)
            v_free = 1
            if l_taken:
                v_free = LpVariable('free_{}_{}'.format(m, sat + 10), cat='Binary')
                for v_taken in l_taken:
                    prob += (v_taken <= 1 - v_free)
            l_free.append(v_free)
        n_free = min(int(n_free), len(l_free))
        if n_free > sum(not isinstance(v, LpVariable) for v in l_free):
            prob += (lpSum(l_free) + slack(rules.weekend['mode'] == 'forbid', False, 1) >= n_free)

    if rules.general['weight_halves']:
        for m in data.doctors.l_member:
            l_half = [taken([s.key for s in data.l_slot if (s.date <= data.n_day // 2) == first], m) for first in (True, False)]
            if any(l_half):
                v_miss = slack(False, False, rules.general['weight_halves'])
                prob += (lpSum(l_half[0]) - lpSum(l_half[1]) <= 1 + v_miss)
                prob += (lpSum(l_half[1]) - lpSum(l_half[0]) <= 1 + v_miss)
    return l_soft, l_broken


def solve(data, params, solver):
    """Build and solve the model. If the rules can't all be kept: first treat the doctors' limits as
    a wish, then leave as few seats as possible unfilled. Returns the solved AssignModel, or None
    if even that fails."""
    model = build_assign_model(data, params)
    model.prob.solve(solver)

    # A per-member count limit that cannot be met is by far the most common cause of
    # infeasibility, and demoting it from a constraint to a penalty is almost always what the
    # operator wants -- so try that before the more drastic recovery below.
    if LpStatus[model.prob.status] == 'Infeasible' and params['type_limit'] == 'hard':
        print('  [注意] 回数の上限・下限を必ず守る（hard）設定では解がありません。「なるべく守る」（soft）でやり直します。')
        params = {**params, 'type_limit': 'soft'}
        model = build_assign_model(data, params)
        model.prob.solve(solver)

    if LpStatus[model.prob.status] == 'Infeasible':
        # Let the solver name the seats that cannot be filled, instead of searching for them by
        # trial and error. Two passes rather than one big-M penalty term: pass 1 minimises only
        # what stays unfilled, pass 2 re-optimises the real objective subject to that minimum.
        # That is exactly lexicographic, so no penalty weight has to be calibrated against the
        # other objective terms -- and a big-M picked even slightly too small would silently drop
        # duties that could in fact have been filled. As few seats as possible, and rather a
        # back-up duty than the duty itself. A seat stays open for a qualified doctor rather than
        # going to one who isn't.
        print('  [注意] すべての枠を埋められません。埋められない枠が最も少なくなる割当を探します…')
        model = build_assign_model(data, params, elastic=True)
        n = len(model.dict_unfilled) + 1
        v_unfilled = lpSum((n if s.backup else n + 1) * model.dict_unfilled[s.key] for s in data.l_slot) \
            + (n + 2) * lpSum(model.dict_lacking.values())
        model.prob.setObjective(v_unfilled)
        model.prob.solve(solver)
        if LpStatus[model.prob.status] == 'Optimal':
            n_unfilled = int(round(value(v_unfilled) or 0))
            # addConstraint, not `+=`: AssignModel is a namedtuple, so `model.prob += ...` would be an
            # assignment back into an immutable field rather than an in-place model update.
            model.prob.addConstraint(v_unfilled <= n_unfilled)
            model.prob.setObjective(model.cost)
            model.prob.solve(solver)
    if LpStatus[model.prob.status] != 'Optimal':
        print('  [エラー] 割り当てられませんでした（{}）。固定した枠と「常勤の先生を必ず入れる枠」を確認してください。'.format(
            LpStatus[model.prob.status]))
        return None
    warn_if_not_proven_optimal(model.prob, '割当')
    return model


def next_roster(model, data, l_before, solver):
    """Solve the model once more, for the best roster that differs from all of l_before ({(slot, id_member),
    ...} each) in SHARE_DIFFERENT of the seats that aren't fixed. False if there is none."""
    dict_pin = {s.key: s.pins for s in data.l_slot}
    l_free = [(key, m) for key, m in l_before[-1] if m not in dict_pin[key]]
    n_different = max(2, int(round(SHARE_DIFFERENT * len(l_free))))
    if len(l_free) < n_different:
        return False
    model.prob.addConstraint(lpSum(model.x[pair] for pair in l_free) <= len(l_free) - n_different)
    model.prob.solve(solver)
    return LpStatus[model.prob.status] == 'Optimal'


###############################################################################
# The whole step
###############################################################################
def extract_roster(model, rules, d_slot, l_slot, dict_open, year_plan, month_plan, l_member, qualified):
    """The solved model as the month's roster: one row per doctor of each slot, and a row with the
    status 'skipped' for each seat that should be filled but isn't ('unnecessary' if none should). A
    seat is also left open for a doctor with a qualification the slot needs but hasn't got."""
    dict_slot = {s.key: s for s in l_slot}
    dict_taken = {key: [m for m in l_member if (key, m) in model.x and (value(model.x[key, m]) or 0) > 0.5] for key in dict_slot}
    l_row = []
    for _, row in d_slot.iterrows():
        key, l_id = row['date_duty'], dict_taken.get(row['date_duty'], [])
        if key not in dict_slot:
            n_open = dict_open.get(key, 0)
        else:
            n_open = max(0, int(row['cnt_min']) - len(l_id))
            if l_id:
                n_lacking = max([n - sum(m in qualified[q] for m in l_id) for q, n in rules.duty[row['duty']]['need'].items()], default=0)
                n_open = max(n_open, min(n_lacking, int(row['cnt_max']) - len(l_id)))
            if dict_slot[key].backup:
                l_main = [m for main in rules.duty[row['duty']]['backup_for'] for m in dict_taken.get('{}_{}'.format(row['date'], main), [])]
                if not l_main or any(m in qualified[rules.duty[row['duty']]['backup_without']] for m in l_main):
                    n_open = 0
        l_seat = [(m, 'assigned') for m in l_id] + [(np.nan, 'skipped')] * n_open or [(np.nan, 'unnecessary')]
        l_row += [(seat_key(key, n), year_plan, month_plan, row['date'], row['duty'], m, status) for n, (m, status) in enumerate(l_seat)]
    return pd.DataFrame(l_row, columns=['date_duty', 'year', 'month', 'date', 'duty', 'id_member', 'status'])


def extract_closeduty(model, rules, dict_thr, d_roster, d_member):
    """The duties that ended up closer together than the rules prefer: id_member, name_jpn, date_duty."""
    set_close = set()
    for (key, date_start, m), v_close in model.dict_close.items():
        if (value(v_close) or 0) > 0.5:
            set_close |= {(m, date, duty) for date in range(date_start, date_start + dict_thr[key]['thr_soft'])
                          for duty in rules.close[key]['duties']}
    d = d_roster.loc[[(m, date, duty) in set_close for m, date, duty in zip(d_roster['id_member'], d_roster['date'], d_roster['duty'])]]
    d = pd.merge(d[['id_member', 'date', 'date_duty']], d_member[['id_member', 'name_jpn']], on='id_member', how='left')
    d['id_member'] = d['id_member'].astype(int)
    return d.sort_values(['id_member', 'date'], kind='stable').reset_index(drop=True)[['id_member', 'name_jpn', 'date_duty']]


def print_lifted(model, rules, dict_name, year_plan, month_plan):
    """The rules build_assign_model didn't keep because of doctors fixed by hand."""
    def label(key):
        date, duty = split_date_duty(key)
        day = datetime.date(year_plan, month_plan, 1) + datetime.timedelta(days=date - 1)
        return rules.slot_label(day.month, '{}_{}'.format(day.day, duty))
    dict_text = {}
    for what, m, l_key in sorted(model.l_lifted, key=lambda lifted: (lifted[1] is None, split_date_duty(lifted[2][0])[0])):
        dict_text.setdefault((dict_name.get(m, '全員'), what), []).append('と'.join(label(key) for key in l_key))
    if dict_text:
        print('  [注意] 固定した枠に合わせて、守らない決まりがあります:')
    for (name, what), l_text in dict_text.items():
        print('         {}：{}（{}）'.format(name, '、'.join(dict.fromkeys(l_text)), what))


def kept_doctors(rules, d_roster, scope):
    """What stays of the present roster when only part of it is made anew: {slot: [id_member, ...]}. scope:
    {'days': [...]}, those days are made anew; {'members': [...]}, those doctors' duties; {}: only the
    seats nobody has."""
    set_day, set_member = set(scope.get('days', ())), set(scope.get('members', ()))
    dict_keep = {}
    for key, l_id in roster_by_slot(d_roster).items():
        date, duty = split_date_duty(key)
        l_stay = [m for m in l_id if m not in set_member] if date not in set_day and duty in rules.duty else []
        if l_stay:
            dict_keep[key] = l_stay
    return dict_keep


def optimize_count_and_assign(config, year_plan, month_plan, params, scope=None):
    """Run both stages and save the roster. params: see PARAMS_DEFAULT and rule_params (missing ones
    are filled in). scope: which part of the present roster to make anew (kept_doctors), None for
    all. Of several rosters (params' n_candidate) the best is saved, and all of them for the operator to
    choose from (script/versions.py). True if there is a result."""
    services = get_services(config, SCOPE_DRIVE_FORMS)
    dp = prep_drive_paths(config, services, year_plan, month_plan, prefix_dir='asgn')
    rules = month_rules(dp)
    params = {**PARAMS_DEFAULT, **rule_params(rules), **params}
    for name, dict_rule in rule_params(rules).items():
        params[name] = {key: params[name].get(key, v) for key, v in dict_rule.items()}
    solver = make_solver(time_limit=params['time_limit'])

    ###############################################################################
    # What there is to assign, and who can do it
    ###############################################################################
    print('[1/4] 名簿と回答を確認しています...')
    d_member_all = read_member(services.drive, services.sheets, dp.id_config, year_plan, month_plan, rules)
    d_member = active_members(d_member_all)
    l_member = d_member['id_member'].tolist()
    facts = doctor_facts(rules, d_member)
    if facts.unknown:
        print('  [注意] 名簿の先生の組み合わせに、だれか分からない名前があります: ' + '、'.join(facts.unknown))
    d_lim_hard, d_lim_soft = split_lim(d_member, rules)
    d_score_past = past_score(dp, l_member, rules, year_plan, month_plan)

    d_cal, d_slot = read_slots(dp, rules)
    for text, staff in params['dict_staff'].items():
        l_key, l_unknown = parse_slots([text], rules, d_slot['date_duty'].tolist())
        if l_unknown:
            print('  [注意] 「人数を変える枠」の次の指定は、どの枠にも当てはまりません: ' + text)
        d_slot.loc[d_slot['date_duty'].isin(l_key), ['cnt_min', 'cnt_max']] = parse_staff(staff) or (0, 0)
    d_availability_all = read_member_matrix_csv(services.drive, dp.id_month, 'availability.csv')
    l_no_answer = [m['name_jpn'] for _, m in d_member.iterrows() if m['id_member'] not in d_availability_all.columns and rules.member_duties(m)]
    if l_no_answer:
        print('  [注意] 回答がないため、割り当てない先生: ' + '、'.join(l_no_answer))
    # A slot or doctor with no answer recorded at all is treated as unavailable, the safe direction
    d_availability = d_availability_all.reindex(index=d_slot['date_duty'], columns=l_member).fillna(0)

    # Who leads each day: their team stays out of that day's duty
    dict_leader = {}
    if rules.leader:
        l_date = d_slot.loc[d_slot['duty'] == rules.leader['duty'], 'date'].tolist()
        dict_leader = read_leaders(services.sheets, load_drive_config(services.drive, dp.id_config), rules,
                                   year_plan, month_plan, l_date, d_member)
        print_leaders(dict_leader, rules, year_plan, month_plan)

    dict_hand, dict_keep = read_manual_assign(services.drive, dp.id_month), {}
    if scope is not None:
        dict_keep = kept_doctors(rules, read_roster(services.drive, dp.id_month), scope)
        print('  いまの割当のうち {} 件を、そのまま残します。'.format(sum(map(len, dict_keep.values()))))
    l_slot, dict_open, qualified = prep_slots(rules, d_slot, d_member, d_availability, dict_hand, params, dict_leader,
                                              year_plan, month_plan, facts, dict_keep)
    if not l_slot:
        print('  [エラー] 割り当てられる枠がありません。')
        return False

    ###############################################################################
    # Stage 1: how many each
    ###############################################################################
    print('[2/4] 1人あたりの回数を決めています...')
    n_day = calendar.monthrange(year_plan, month_plan)[1]
    l_link = link_slots(rules, l_slot, n_day, month_plan, qualified)
    doctors = Doctors(l_member, reachable_limits(d_lim_hard, l_slot, rules, d_member), d_lim_soft, score_groups(d_member, rules),
                      d_score_past, qualified)
    d_target, d_score_current, d_score_total, l_loss = plan_counts(
        l_slot, l_link, doctors, rules, params['dict_c_diff_score_current'], params['dict_c_diff_score_total'], params['time_limit'])
    print('  完了（点数の偏り: ' + ' ＋ '.join('{:.3g}'.format(loss) for loss in l_loss) + '）')

    ###############################################################################
    # Stage 2: who takes what
    ###############################################################################
    print('[3/4] 担当を割り当てています...')
    l_fulltime, l_unknown = parse_slots(params['l_date_duty_fulltime'], rules, d_slot['date_duty'].tolist())
    if l_unknown:
        print('  [注意] 「常勤の先生を必ず入れる枠」の次の指定は、どの枠にも当てはまりません: ' + '、'.join(l_unknown))
    set_fulltime = {m for m, title in zip(l_member, d_member['title_short']) if rules.title.get(title, {}).get('fulltime')}
    dict_cap = answer_caps(rules, read_csv(services.drive, dp.id_month, 'info.csv'), l_member)
    dict_previous = prep_assign_previous(dp, year_plan, month_plan)
    data = AssignData(rules, l_slot, l_link, doctors, d_target, d_availability, set_fulltime, l_fulltime, dict_cap, dict_previous,
                      params['dict_closeduty_thresholds'], n_day, facts, rules.slot_hours(d_slot, d_cal) if rules.hours else {},
                      month_weekends(rules, d_cal) if rules.weekend else [], {key for key, l_id in dict_hand.items() if l_id})
    model = solve(data, params, solver)
    if model is None:
        return False
    dict_cost_name = {'c_assign_suboptimal': '「可」への割当', 'c_cnt_deviation': '目標回数とのずれ', 'c_cnt_limit': '上限・下限の超過',
                      'c_closeduty': '近い担当', 'c_fill': '空けた枠', 'c_reluctant': '「できれば避けたい」枠', 'c_rule': '組み合わせなどの「なるべく」'}

    def print_cost(what):
        dict_cost = {name: params[name] * (value(part) or 0) for name, part in model.dict_part.items()}
        print('  {}（評価: 合計 {:.3g} ＝ {}）'.format(what, value(model.cost) or 0, ' ＋ '.join(
            '{} {:.3g}'.format(dict_cost_name[name], cost) for name, cost in dict_cost.items() if cost or name not in ('c_reluctant', 'c_rule'))))
    print_cost('完了')
    for text, dict_v in (('埋められなかった枠', model.dict_unfilled), ('必要な資格の先生、常勤の先生を入れられなかった枠', model.dict_lacking)):
        l_key = [key for key, v in dict_v.items() if round(value(v) or 0)]
        if l_key:
            print('  [注意] {}: {}'.format(text, '、'.join(rules.slot_label(month_plan, key) for key in l_key)))
    print_lifted(model, rules, dict(zip(l_member, d_member['name_jpn'])), year_plan, month_plan)

    # The best roster and, if asked for, others to choose from
    check = RosterCheck(rules, year_plan, month_plan, d_cal, d_slot, d_member_all, dict_previous, d_lim_hard, dict_cap, params['dict_closeduty_thresholds'])
    l_found, l_taken = [], []
    while True:
        # id_member is an explicit column (never the CSV's own row index)
        d_roster = extract_roster(model, rules, d_slot, l_slot, dict_open, year_plan, month_plan, l_member, qualified)
        l_found.append(Found(d_roster, extract_closeduty(model, rules, params['dict_closeduty_thresholds'], d_roster, d_member),
                             roster_figures(check, d_roster, d_slot, d_availability, d_target)))
        l_taken.append({pair for pair, v in model.x.items() if (value(v) or 0) > 0.5})
        if len(l_found) >= int(params['n_candidate']):
            break
        print('  別の案（{} つめ）を探しています...'.format(len(l_found) + 1))
        if not next_roster(model, data, l_taken, solver):
            print('  これ以上、別の案はありません。')
            break
        print_cost('完了')
    d_roster, d_closeduty, _ = l_found[0]
    l_broken = [p for p in check.problems(roster_by_slot(d_roster)) if p.kind in ('company', 'weekend', 'hours')]
    if l_broken:
        print('  [注意] 守れなかった決まり:')
        for p in l_broken:
            print('         ' + check.describe(p))

    ###############################################################################
    # Save
    ###############################################################################
    print('[4/4] 結果を保存しています...')
    # Everything a run writes lands together here, once both stages have succeeded
    d_group = d_member[['id_member'] + ['grp_' + axis for axis in rules.axes]].rename(columns=lambda c: c[4:] if c.startswith('grp_') else c)
    for id_folder in dp.l_id_write:
        for name, d in [('member', d_member_all), ('score_past', d_score_past), ('lim_hard', d_lim_hard), ('lim_soft', d_lim_soft),
                        ('grp_score', d_group), ('lim_exact', d_target), ('score_current_plan', d_score_current),
                        ('score_total_plan', d_score_total), ('closeduty', d_closeduty)]:
            d = d if 'id_member' in d.columns else d.rename_axis('id_member').reset_index()
            write_csv(services.drive, id_folder, name + '.csv', d, index=False)
        write_json(services.drive, id_folder, FILENAME_PARAMS, {**params, 'base': rule_params(rules)})
    d_deviation = save_results(dp, rules, d_roster, d_slot, d_cal, d_member, d_availability_all, d_target, d_lim_hard, d_score_past)
    print_candidates(rules, d_roster, d_slot, d_member, d_availability, d_deviation, d_closeduty, month_plan)
    save_found(dp, l_found)
    write_note(dp, '最適化' if scope is None else '一部を作り直し')
    mark_progress(services.drive, dp.id_month, 'assigned')
    publish_swap(services, dp, year_plan, month_plan)  # only if swap requests are already open
    print('完了しました。')
    return True
