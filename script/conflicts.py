"""What a roster breaks of the department's rules (script/rules.py), whoever made it: the optimizer, the
operator's own changes, or a swap. Three uses:

- doctor_facts: what the rules' columns in the roster of doctors say about single doctors (who must not
  be together with whom, another distance, limit of hours, ...), also what script/assign.py builds its model from.
- RosterCheck.problems: everything a finished roster breaks, for the 割当 tab's warnings and the log.
- RosterCheck.for_doctor: what putting one doctor into one slot would break, for the lists of who could
  take a slot, those with the fewest problems first.

Nothing here decides anything: problems are only ever shown.
"""
import collections, re
import numpy as np, pandas as pd

from script.helper import cell_text, active_members
from script.rules import PERIOD_COLUMNS, parse_date, split_date_duty

# One thing wrong. kind: one of DICT_KIND. level: 'hard' (a rule that is to be kept) | 'soft' (one to keep if possible).
# keys: the slots it is about, () if the whole month. id_member: whose problem it is, None for the slot's
Problem = collections.namedtuple('Problem', 'kind level keys id_member text')
# In a word or two, for a list of doctors
DICT_KIND = {'who': '対象外', 'answer': '回答', 'qualification': '資格', 'overlap': '兼務できない枠', 'distance': '間隔が近い', 'same': '同じ先生の決まり',
             'count': '回数の上限', 'short': '回数の下限', 'hours': '時間外の上限', 'weekend': '休みの週末', 'company': '顔ぶれの決まり'}


###############################################################################
# What the roster of doctors says about single doctors
###############################################################################
# gap: {close rule: {id_member: days}} of those with a distance of their own. pairs: {pairs rule: [(a, b), ...]}.
# who: [(the doctors `who`, the doctors `by`)] per mix rule. hours, weekends: {id_member: limit}, without
# those who have none. period: {id_member: (first date or None, last date or None)}.
# unknown: [text], names in a pairs column that nobody has
DoctorFacts = collections.namedtuple('DoctorFacts', 'gap pairs who hours weekends period unknown')


def _plain_name(text):
    return re.sub(r'\s', '', cell_text(text))


def _cells(d_member, column):
    """[(id_member, name, cell text)] of one column; blank where the roster is from before it existed."""
    l_cell = d_member[column] if column in d_member.columns else [''] * len(d_member)
    return [(int(i), name, cell_text(cell)) for i, name, cell in zip(d_member['id_member'], d_member['name_jpn_full'], l_cell)]


def _numbers(d_member, column, label):
    """{id_member: number} of the cells that aren't blank. ValueError naming one that isn't a number."""
    dict_number = {}
    for i, name, text in _cells(d_member, column):
        if text not in ('', '-'):
            try:
                dict_number[i] = float(text)
            except ValueError:
                raise ValueError('名簿の {} の「{}」（{} 列）:「{}」は数として読めません'.format(name, label, column, text)) from None
    return dict_number


def doctor_facts(rules, d_member):
    """DoctorFacts of a roster of doctors (active ones). ValueError, naming the cell, if one can't be read."""
    dict_label = {key: label for key, label, _ in rules.member_columns()}
    l_id = [int(i) for i in d_member['id_member']]
    gap = {key: _numbers(d_member, 'gap_' + key, dict_label['gap_' + key]) for key, c in rules.close.items() if c['by_member']}

    dict_id, l_unknown = {}, []
    for column in ('name_jpn_full', 'name_jpn'):
        for i, name in zip(l_id, d_member[column]):
            dict_id[_plain_name(name)] = i
    pairs = {}
    for key, rule in rules.pairs.items():
        set_pair = set()
        for i, name, text in _cells(d_member, key):
            for other in re.split(r'[、,，・/\n]+', text):
                if _plain_name(other) in ('', '-'):
                    continue
                j = dict_id.get(_plain_name(other))
                if j is None:
                    l_unknown.append('{} の「{}」欄の「{}」'.format(name, rule['name'], other.strip()))
                elif j != i:
                    set_pair.add((min(i, j), max(i, j)))
        pairs[key] = sorted(set_pair)

    who = [tuple({int(m['id_member']) for _, m in d_member.iterrows() if rules.matches_who(m, x[field])} for field in ('who', 'by'))
           for x in rules.data['mix']]

    def limits(setting, field):
        if not setting:
            return {}
        dict_own = _numbers(d_member, setting['column'], dict_label[setting['column']])
        return {i: n for i, n in ((i, dict_own.get(i, setting[field])) for i in l_id) if n is not None}

    period = {}
    if rules.general['use_period']:
        for column, label, place in zip(PERIOD_COLUMNS, ('入職日', '最終勤務日'), (0, 1)):
            for i, name, text in _cells(d_member, column):
                try:
                    date = parse_date(text)
                except ValueError as err:
                    raise ValueError('名簿の {} の「{}」: {}'.format(name, label, err)) from None
                if date is not None:
                    period.setdefault(i, [None, None])[place] = date
    return DoctorFacts(gap, pairs, who, limits(rules.hours, 'limit'), limits(rules.weekend, 'min'),
                       {i: tuple(l) for i, l in period.items()}, l_unknown)


def in_period(facts, id_member, day):
    """Whether a doctor works here on a day (datetime.date)."""
    first, last = facts.period.get(id_member, (None, None))
    return (first is None or day >= first) and (last is None or day <= last)


def month_weekends(rules, d_cal):
    """The month's weekends, also those only partly in it: [(name, [(date, duty), ...])], the duties that
    spoil each (rules.weekend). Days outside the month are numbered on: 0 is the last one before it."""
    l_duty = rules.weekend['duties'] or rules.l_duty
    l_weekend = []
    date_first, wday_first, n_day = 1, int(d_cal.sort_values('date')['wday'].iloc[0]), int(d_cal['date'].max())
    for sat in range(date_first + (5 - wday_first) % 7 - 7, n_day + 1, 7):
        if sat + 1 >= 1:
            l_weekend.append((sat, [(sat - 1, duty) for duty in rules.weekend['friday']] + [(date, duty) for date in (sat, sat + 1) for duty in l_duty]))
    return l_weekend


###############################################################################
# Qualifications
###############################################################################
def backup_problem(rules, qualified, dict_slot, date, backup):
    """What is wrong with a back-up duty (duties[].backup_for) on one day, as script/assign.py
    would have it: taken by a qualified doctor if nobody in its main duties is qualified, else by
    nobody. dict_slot: {slot: [id_member, ...]}. Returns None, 'oc_needed' or 'oc_unneeded'."""
    key, set_qualified = '{}_{}'.format(date, backup), qualified[rules.duty[backup]['backup_without']]
    l_main = [m for main in rules.duty[backup]['backup_for'] for m in dict_slot.get('{}_{}'.format(date, main), [])]
    if key not in dict_slot or not l_main:
        return None
    if set_qualified & set(l_main):
        return 'oc_unneeded' if dict_slot[key] else None
    return None if set_qualified & set(dict_slot[key]) else 'oc_needed'


def slot_problems(rules, qualified, dict_slot, key):
    """The problems of one slot that depend on who has which qualification: {(code, subject)}.
    Codes of the back-up duties it is part of, and 'need' per missing duties[].need."""
    date, duty = split_date_duty(key)
    l_backup = [duty] if duty in rules.backups else rules.backup_of(duty)
    set_problem = {(backup_problem(rules, qualified, dict_slot, date, backup), backup) for backup in l_backup}
    for q, n in rules.duty[duty]['need'].items() if duty in rules.duty else ():
        if dict_slot.get(key) and sum(m in qualified[q] for m in dict_slot[key]) < n:
            set_problem.add(('need', q))
    return {(code, subject) for code, subject in set_problem if code}


def problem_text(rules, code, subject, key):
    if code == 'need':
        return '{}が {} 名必要ですが、足りなくなります'.format(
            rules.qualification[subject]['name'], rules.duty[split_date_duty(key)[1]]['need'][subject])
    name, label = rules.qualification[rules.duty[subject]['backup_without']]['name'], rules.label[subject]
    if code == 'oc_needed':
        return '{}が不在になるため、{}（{}）が必要です'.format(name, label, name)
    duty = split_date_duty(key)[1]
    main = duty if duty != subject else rules.duty[subject]['backup_for'][0]
    return '{}が{}になるため、{}は不要になります'.format(rules.label[main], name, label)


def qualified_doctors(rules, d_member):
    return {q: {i for i, flag in rules.flags(d_member, q).items() if flag} for q in rules.qualification}


###############################################################################
# A whole roster
###############################################################################
class RosterCheck:
    """Checks rosters of one month. d_cal, d_slot: helper.py::read_slots. d_member: the roster of doctors.
    dict_previous: helper.py::prep_assign_previous. d_lim_hard: helper.py::split_lim's limits. dict_cap:
    {id_member: most duties}, from the survey. dict_thr: {close rule: {'thr_hard', 'thr_soft'}} if other than
    the rules'. availability: {slot: {id_member: answer}}. dict_leader: ect_leader.py::read_leaders."""

    def __init__(self, rules, year, month, d_cal, d_slot, d_member, dict_previous=None, d_lim_hard=None, dict_cap=None,
                 dict_thr=None, availability=None, dict_leader=None):
        self.rules, self.year, self.month, self.n_day = rules, year, month, int(d_cal['date'].max())
        d_active = active_members(d_member)
        self.l_member = [int(i) for i in d_active['id_member']]
        self.dict_name = {int(i): name for i, name in zip(d_member['id_member'], d_member['name_jpn'])}
        self.dict_duty = {int(m['id_member']): set(rules.member_duties(m)) for _, m in d_member.iterrows()}
        self.facts = doctor_facts(rules, d_active)
        self.qualified = qualified_doctors(rules, d_member)
        self.dict_previous = dict_previous or {}
        self.d_lim_hard, self.dict_cap, self.availability = d_lim_hard, dict_cap or {}, availability or {}
        self.dict_thr = dict_thr or {key: {'thr_hard': c['forbid_days'], 'thr_soft': c['avoid_days']} for key, c in rules.close.items()}
        self.l_key = d_slot['date_duty'].tolist()
        self.dict_leader = {day: leader for day, leader in (dict_leader or {}).items() if leader['team']}
        column_team = rules.leader['team'] if rules.leader else ''
        self.dict_team = {int(i): cell_text(team) for i, team in zip(d_member['id_member'], d_member[column_team])} if column_team in d_member.columns else {}
        self.dict_hours = rules.slot_hours(d_slot, d_cal) if rules.hours else {}
        self.dict_class = {key: [k for k, flag in zip(d_slot['date_duty'], d_slot['class_' + key]) if flag] for key in rules.classes}
        self.l_weekend = month_weekends(rules, d_cal) if rules.weekend else []
        self.l_forbid = rules.forbidden_groups()
        self.l_avoid = [group for _, group in rules.overlap_groups('avoid')]
        self.l_same = rules.overlap_groups('same')

    def label(self, key):
        """'1/14 当直', also for days of the month before (0 and less) and after."""
        date, duty = split_date_duty(key)
        day = pd.Timestamp(self.year, self.month, 1) + pd.Timedelta(days=date - 1)
        return '{}/{} {}'.format(day.month, day.day, self.rules.duty_label(duty))

    def labels(self, l_key):
        return '、'.join(self.label(key) for key in l_key)

    def describe(self, problem):
        """A Problem as one line: who, what, which slots."""
        name = self.dict_name.get(problem.id_member, '')
        return (name + '：' if name else '') + problem.text + ('（{}）'.format(self.labels(problem.keys)) if problem.keys else '')

    def _by_doctor(self, dict_slot):
        """{id_member: {(date, duty)}}, the end of the month before included."""
        dict_taken = collections.defaultdict(set)
        for (date, duty), l_id in self.dict_previous.items():
            for m in l_id:
                dict_taken[m].add((date, duty))
        for key, l_id in dict_slot.items():
            for m in l_id:
                dict_taken[m].add(split_date_duty(key))
        return dict_taken

    def problems(self, dict_slot):
        """Everything this roster ({slot: [id_member, ...]}) breaks, as Problems in date order."""
        rules, l_found = self.rules, []
        dict_taken = self._by_doctor(dict_slot)

        def add(kind, level, l_key, m, text):
            l_found.append(Problem(kind, level, tuple(l_key), m, text))

        def key_of(date_duty):
            return '{}_{}'.format(*date_duty)

        # Who may take the slot at all, and what they answered
        for key, l_id in dict_slot.items():
            date, duty = split_date_duty(key)
            if duty not in rules.duty:
                continue
            for m in l_id:
                if m not in self.dict_duty:
                    continue
                without = rules.duty[duty]['backup_without'] if duty in rules.backups else ''
                if duty not in self.dict_duty[m]:
                    add('who', 'hard', [key], m, '職名か資格が、この枠の担当に合いません')
                elif without and m not in self.qualified[without]:
                    add('who', 'hard', [key], m, rules.qualification[without]['name'] + 'ではありません')
                if rules.leader and duty == rules.leader['duty'] and date in self.dict_leader and self.dict_team.get(m) == self.dict_leader[date]['team']:
                    add('who', 'hard', [key], m, 'リーダー（{}先生）と同じチームです'.format(self.dict_leader[date]['name']))
                if not in_period(self.facts, m, pd.Timestamp(self.year, self.month, date).date()):
                    add('who', 'hard', [key], m, '在籍している期間の外です')
                # Who isn't asked about a duty has no answer for it
                answer = self.availability.get(key, {}).get(m) if self.availability and duty in self.dict_duty[m] else 1
                if not answer:
                    add('answer', 'hard', [key], m, '「不可」の回答です' if answer == 0 else '回答がありません')
                elif answer < 1:
                    add('answer', 'soft', [key], m, '「できれば避けたい」の回答です')
            for code, subject in sorted(slot_problems(rules, self.qualified, dict_slot, key)):
                if code == 'need':
                    add('qualification', 'hard', [key], None, rules.qualification[subject]['name'] + 'が足りません')
                elif duty in rules.backups:
                    add('qualification', 'hard', [key], None, rules.label[subject] + ('が必要な日です' if code == 'oc_needed' else 'は不要な日です'))

        for m in sorted(dict_taken):
            if m not in self.dict_duty:
                continue
            taken = dict_taken[m]
            self._check_overlaps(m, taken, add, key_of)
            self._check_distance(m, taken, add, key_of)
            self._check_counts(m, {key_of(t) for t in taken if t[0] >= 1}, add)
        if self.d_lim_hard is not None:
            for m in self.l_member:
                if not any(date >= 1 for date, _ in dict_taken.get(m, ())):
                    self._check_counts(m, set(), add)

        for _, group in self.l_same:
            for date in range(1, self.n_day + 1):
                l_key = [key for key in (key_of((date + offset, duty)) for duty, offset in group) if dict_slot.get(key)]
                for a, b in zip(l_key, l_key[1:]):
                    set_a, set_b = set(dict_slot[a]), set(dict_slot[b])
                    if not (set_a <= set_b or set_b <= set_a):
                        add('same', 'hard', [a, b], None, '同じ先生にする決まりです')
        self._check_company(dict_slot, dict_taken, add, key_of)
        for m, n_free in self.facts.weekends.items():
            taken = dict_taken.get(m, set())
            n = sum(not taken & set(l_day) for _, l_day in self.l_weekend)
            if n < n_free:
                add('weekend', 'hard' if rules.weekend['mode'] == 'forbid' else 'soft', [], m, '休みの週末が {} 回です（{:g} 回以上の決まり）'.format(n, n_free))
        return sorted(dict.fromkeys(l_found), key=lambda p: (p.level != 'hard', split_date_duty(p.keys[0])[0] if p.keys else 99, p.id_member or 0))

    def _check_overlaps(self, m, taken, add, key_of):
        for level, l_group, text in (('hard', self.l_forbid, 'いっしょには担当できない枠です'), ('soft', self.l_avoid, 'なるべくいっしょに担当しない枠です')):
            for group in l_group:
                for date in {date - offset for date, duty in taken for duty_group, offset in group if duty == duty_group}:
                    l = [(date + offset, duty) for duty, offset in group if (date + offset, duty) in taken]
                    if len(l) > 1 and any(d >= 1 for d, _ in l):
                        add('overlap', level, [key_of(t) for t in sorted(l)], m, text)

    def _check_distance(self, m, taken, add, key_of):
        """Duties closer together than the rules on distance ask for. Slots one doctor takes together count
        once, with the first of them."""
        def unit(date, duty):
            for i, (_, group) in enumerate(self.l_same):
                for duty_together, offset in group:
                    if duty_together == duty:
                        return i, date - offset
            return date, duty
        for key_rule, c in self.rules.close.items():
            l_taken = sorted(t for t in taken if t[1] in c['duties'])
            set_seen = set()
            for level, thr in (('hard', int(self.facts.gap.get(key_rule, {}).get(m, self.dict_thr[key_rule]['thr_hard']))),
                               ('soft', self.dict_thr[key_rule]['thr_soft'])):
                for date_start in dict.fromkeys(date for date, _ in l_taken):
                    l = [t for t in l_taken if date_start <= t[0] < date_start + thr]
                    if len({unit(*t) for t in l}) > c['max'] and any(d >= 1 for d, _ in l) and not any(set(l) <= s for s in set_seen):
                        set_seen.add(frozenset(l))
                        add('distance', level, [key_of(t) for t in l], m, '「{}」の間隔が{}です'.format(c['name'], '近すぎます。{} 日に {} 回までの決まり'.format(thr, c['max'])
                                                                              if level == 'hard' else '近め（{} 日以内）'.format(thr)))

    def _check_counts(self, m, set_key, add):
        rules = self.rules
        if self.d_lim_hard is not None and m in self.d_lim_hard.index:
            for key, c in rules.classes.items():
                low, high = self.d_lim_hard.loc[m, key] if key in self.d_lim_hard.columns else (np.nan, np.nan)
                n = sum(k in set_key for k in self.dict_class[key])
                if not np.isnan(high) and n > high:
                    add('count', 'hard', [], m, '「{}」が上限（{:.0f} 回）を {:.0f} 回超えます'.format(c['name'], high, n - high))
                elif not np.isnan(low) and n < low:
                    add('short', 'hard', [], m, '「{}」が下限（{:.0f} 回）に {:.0f} 回足りません'.format(c['name'], low, low - n))
        if m in self.dict_cap and len(set_key) > self.dict_cap[m]:
            add('count', 'hard', [], m, '希望調査の回答では、この月は {} 回までです'.format(self.dict_cap[m]))
        if m in self.facts.hours:
            hours = sum(self.dict_hours.get(key, 0) for key in set_key)
            if hours > self.facts.hours[m] + 1e-6:
                add('hours', 'hard' if rules.hours['mode'] == 'forbid' else 'soft', [], m,
                    '時間外の見込みが {:g} 時間です（上限 {:g} 時間）'.format(round(hours, 1), self.facts.hours[m]))

    def _check_company(self, dict_slot, dict_taken, add, key_of):
        """Doctors who are to be together or not (pairs), and who may be on duty with whom (mix)."""
        rules = self.rules
        for key_rule, rule in rules.pairs.items():
            level, l_duty = 'hard' if rule['mode'] in ('forbid', 'same') else 'soft', set(rule['duties'])
            apart = rule['mode'] in ('forbid', 'avoid')
            for a, b in self.facts.pairs[key_rule]:
                name = '{}先生と{}先生'.format(self.dict_name[a], self.dict_name[b])
                if rule['scope'] == 'slot':
                    l_place = [[key] for key in dict_slot if split_date_duty(key)[1] in l_duty]
                else:
                    l_place = [[key_of((date, duty)) for duty in rules.sort_duties(l_duty)] for date in range(1, self.n_day + 1)]
                for l_key in l_place:
                    l_a, l_b = [[key for key in l_key if m in dict_slot.get(key, ())] for m in (a, b)]
                    if apart and l_a and l_b:
                        add('company', level, list(dict.fromkeys(l_a + l_b)), None, '{}がいっしょです（{}）'.format(name, rule['name']))
                    elif not apart and len(l_a) != len(l_b) and (rule['scope'] == 'day' or self._n_most(l_key[0]) > 1):
                        add('company', level, l_a + l_b, None, '{}がそろっていません（{}）'.format(name, rule['name']))
        for rule, (set_who, set_by) in zip(rules.data['mix'], self.facts.who):
            level = 'hard' if rule['mode'] == 'forbid' else 'soft'
            for date in range(1, self.n_day + 1):
                l_key = [key_of((date, duty)) for duty in rule['duties'] if dict_slot.get(key_of((date, duty)))]
                l_here = [m for key in l_key for m in dict_slot[key] if m in set_who]
                if rule['max'] is not None and len(l_here) > rule['max']:
                    add('company', level, l_key, None, '「{}」の人数（{} 名まで）を超えます'.format(rule['name'], rule['max']))
                if rule['by'] and l_here:
                    l_key_by = [key_of((date, duty)) for duty in rule['by_duties'] or rule['duties']]
                    if not any(m in set_by for key in l_key_by for m in dict_slot.get(key, ())):
                        add('company', level, l_key, None, '「{}」に必要な先生がいません'.format(rule['name']))

    def _n_most(self, key):
        """The most doctors a slot's duty takes on any day."""
        return max(high for _, high in self.rules.staff_range(split_date_duty(key)[1]))

    def for_doctor(self, dict_slot, key, id_member, instead_of=None, before=None):
        """What would be wrong, and isn't yet, with this doctor in a slot, in place of another one:
        Problems. before: problems(dict_slot), to work it out once for many doctors."""
        return self._new_problems(dict_slot, key, [m for m in dict_slot.get(key, []) if m not in (instead_of, id_member)] + [id_member], id_member, before)

    def _new_problems(self, dict_slot, key, l_id, id_member, before):
        before = self.problems(dict_slot) if before is None else before
        return [p for p in self.problems({**dict_slot, key: l_id})
                if p not in before and (p.id_member is None or p.id_member == id_member) and p.kind != 'short']

    def who_could(self, dict_slot, key, l_fixed=(), n_seat=1):
        """Who could take a slot of n_seat doctors, those in l_fixed staying and the others as far as there is room:
        [(id_member, [Problem, ...])] of every doctor here not in l_fixed, those with the fewest problems and
        then with the fewest other duties first."""
        l_other = list(l_fixed) + [m for m in dict_slot.get(key, []) if m not in l_fixed]
        n_duty = collections.Counter(m for k, l_id in dict_slot.items() if k != key for m in l_id)
        dict_before, l_doctor = {}, []
        for m in self.l_member:
            if m in l_fixed:
                continue
            l_rest = [other for other in l_other if other != m][:n_seat - 1]
            if tuple(l_rest) not in dict_before:
                dict_before[tuple(l_rest)] = self.problems({**dict_slot, key: l_rest})
            l_doctor.append((m, self._new_problems(dict_slot, key, l_rest + [m], m, dict_before[tuple(l_rest)])))
        return sorted(l_doctor, key=lambda d: (sum(p.level == 'hard' for p in d[1]), len(d[1]), n_duty[d[0]], self.dict_name[d[0]]))

    def why_nobody(self, dict_slot, key):
        """Why a slot has nobody: how many doctors can't take it for which reason, or who could."""
        l_doctor = [(m, [p for p in l if p.level == 'hard']) for m, l in
                    self.who_could(dict_slot, key, dict_slot.get(key, []), len(dict_slot.get(key, [])) + 1)]
        l_doctor = [(m, l) for m, l in l_doctor if not any(p.kind == 'who' for p in l)]
        l_free = [self.dict_name[m] for m, l in l_doctor if not l]
        if l_free:
            return '入れる先生がいます：' + '、'.join(l_free)
        if not l_doctor:
            return '担当できる先生が名簿にいません'
        count = collections.Counter({0: '不可', None: '回答なし'}[self.availability.get(key, {}).get(m)] if l[0].kind == 'answer' else DICT_KIND[l[0].kind]
                                    for m, l in l_doctor)
        return '担当できる {} 名の内訳：{}'.format(len(l_doctor), '、'.join('{} {} 名'.format(*item) for item in count.most_common()))
