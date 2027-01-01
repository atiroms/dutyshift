"""A department's rules ("設定"): which duties there are, on which days, how many doctors each takes,
who may take them, which may or must go together, how counts are kept even, what the survey asks,
and what the roster sheet looks like. Nothing of this is fixed in code: every pipeline step loads
the month's rules and works from them. Edited in the GUI's 設定 tab (script/gui_rules.py).

On Drive:
- dutyshift/config/rules.json -- the standard rules. Every version saved is also kept in
  config/rules_history/.
- dutyshift/result/<year>/<month>/rules.json -- the rules that month uses, written when its survey
  is published, so that a later change of the standard leaves months under way alone. One saved
  for this month only carries "month_only": true, and publishing keeps it.
A month published before rules existed has no file of its own: it uses the built-in default
(rules_template/utokyo_psychiatry.json), which is what used to be fixed in code.

The content (rules_template/*.json are complete examples; normalize() fills in whatever is left out):

general         title (roster sheet), location (calendar events), survey_name, contact, form_note (the
                text at the top of a Google Form),
                wday_holiday / date_holiday (weekdays and "MM/DD" dates off every week / year),
                score_start (scores add up from {"month": 4} every year, or {"year", "month"}),
                avoid_time_overlap (never two duties at the same time for one doctor), weight_wish (how
                much a doctor's own target in the roster, the 2 of "2(1-3)", counts against evenness;
                0: not at all), weight_halves (how much one doctor's duties are spread evenly over the
                month's first and second half; 0: not at all), use_period (the roster has the days a
                doctor starts and leaves, date_from / date_to, and nobody is on duty outside them);
                the survey: ask_reluctant (a fourth mark, △: can, but would rather not), max_ng_days
                (the most days a doctor may make 不可 on top of their weekly schedule; null: any),
                ask_ng_reason (a field for why), allow_pin (doctors may lock their page with a PIN);
                swap requests: swap_consent (the doctor asked to take over agrees on their own page),
                swap_exchange (two slots can be exchanged in one request; shows a doctor which slots the
                colleague has), swap_days_before (none later than so many days before; null: any time),
                swap_sort (who breaks the fewest rules comes first), page_ics (the page offers the
                doctor's own duties as a calendar file)
duties[]        key, name, short, start, end ("32:30" = 8:30 the next morning), mark (added to the
                name on the sheet), and
    staff           {"月".."日", "祝", "指定日": "1" | "2" | "1-2" | "0-1"}: how many doctors;
                    blank = not held. "指定日": days can be picked by hand when publishing the survey
    weeks           only the 1st, 3rd, ... such weekday of the month (empty: every week)
    replaces        duties not held on a day this one is
    require         qualifications every doctor in it must have
    need            {qualification: how many of the doctors in it must have it}
    backup_for      with backup_without: needed only on days when nobody in these duties has that
                    qualification, and then taken by doctors who do (on-call for a non-specialist)
    weekly          which columns of the weekly schedule rule it out
    form_same_as    Google Form only: not asked about, takes the answer given for this duty
    hours_wd / hours_hd     overtime it counts as, in hours, on weekdays / holidays (null: start to end);
    hours_off       hours less if the next day is a working day, which the doctor then has off
    pay_wd / pay_hd         allowance for it, for the 集計 tab
    code            what it is called in the time sheet the 集計 tab writes (empty: short)
qualifications[] key (= a TRUE/FALSE column of the roster), name, name_not
questions[]     key, label, yes, no: yes/no questions of the survey; max_yes / max_no: how many
                duties a month a doctor answering so may get
titles[]        key (the roster's title_short), section (of the survey), duties, fulltime, questions
classes[]       key (= a column of the roster, the doctor's limit), name, duties ("night",
                "night:wd" weekdays only, "night:hd" holidays only), target: "even" the count
                optimization decides how many each doctor gets, as evenly as possible; "low" aim at
                the doctor's lower limit; "range" just keep to the limits
axes[]          key (grp_<key> in the roster: who is compared with whom), name, weights (score per
                duty, "night:hd" as above), weight_month / weight_total (how much an uneven score
                matters, this month and added up)
overlap[]       name, same_day, next_day, mode: "forbid" at most one of these for one doctor,
                "avoid" if possible, "same" the same doctor takes all of them, "allow" may overlap
close[]         key, name, duties, max of them within forbid_days days (and, if possible, within
                avoid_days days), weight, by_member (the roster's column gap_<key> can give a doctor
                another number of days than forbid_days)
pairs[]         key (= a column of the roster, in which the names of other doctors are written), name,
                duties, scope: "slot" in the same slot, "day" on the same day; mode: "forbid" never
                together, "avoid" if possible not, "prefer" if possible together, "same" always; weight
mix[]           name, who, duties, max, by, by_duties, mode: "forbid" / "avoid" (if possible), weight. Of
                the doctors `who` at most max a day in these duties; and if there are any, somebody of
                `by` the same day in by_duties (empty: the same duties). Who: ["title:resident",
                "qual:specialist", "not:specialist" (without it)], any of them
hours           {limit, column, mode} or null: at most so many hours of overtime (duties[].hours_wd ...) a
                month for one doctor; the roster's column can give a doctor another limit
weekend         {min, column, mode, duties, friday} or null: so many weekends without any of these duties
                (empty: of all) for every doctor; friday: duties that spoil the weekend when held on its
                Friday. The roster's column can give a doctor another number
leader          {duty, column, team, sheet_days} or null: doctors of the team of the day's leader stay
                out of this duty (script/ect_leader.py)
weekly_slots    the weekly schedule's columns per weekday
sheet[]         the roster sheet's columns: name, duties, width. No duties: left blank for hand
                entry. No name: shares the header to its left. None at all: one column per duty
"""
import calendar, copy, datetime, functools, json, os, re, unicodedata

import pandas as pd

from script.drive_io import (
    get_services, resolve_folder_id, check_gdrive_path, month_folder_path, read_json, write_json, find_file_id, create_gdrive_folder,
    SCOPE_DRIVE_FORMS,
)
from script.parameter import dict_jpnday

FILENAME_RULES = 'rules.json'
FILENAME_SLOTS = 'date_duty.csv'   # a month that has it is published
NAME_HISTORY_FOLDER = 'rules_history'
VERSION_RULES = 1

DIR_TEMPLATE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'rules_template')
TEMPLATE_DEFAULT = 'utokyo_psychiatry'

HOLIDAY, PICKED = '祝', '指定日'
L_WDAY = [dict_jpnday[i] for i in range(7)]
L_STAFF_DAY = L_WDAY + [HOLIDAY, PICKED]
OVERLAP_MODES = {'forbid': '禁止', 'avoid': 'なるべく避ける', 'same': '同じ先生にする', 'allow': '重なってもよい'}
PAIR_MODES = {'forbid': 'いっしょにしない', 'avoid': 'なるべくいっしょにしない', 'prefer': 'なるべくいっしょにする', 'same': '必ずいっしょにする'}
PAIR_SCOPES = {'slot': '同じ枠', 'day': '同じ日'}
KEEP_MODES = {'forbid': '必ず守る', 'avoid': 'なるべく守る'}
TARGET_MODES = {'even': '均等に割り振る', 'low': '下限に近づける', 'range': '上限・下限だけ守る'}

_GENERAL = {'title': '', 'location': '', 'survey_name': '当直希望調査', 'contact': '当直係',
            'form_note': 'なるべく「不可」を少なくしていただくようにお願いします',
            'wday_holiday': ['土', '日'], 'date_holiday': [], 'score_start': {'month': 4}, 'avoid_time_overlap': True,
            'weight_wish': 1.0, 'weight_halves': 0.0, 'use_period': False,
            'ask_reluctant': False, 'max_ng_days': None, 'ask_ng_reason': False, 'allow_pin': False,
            'swap_consent': False, 'swap_exchange': False, 'swap_days_before': None, 'swap_sort': False, 'page_ics': False}
_ITEM = {
    'duties': {'key': '', 'name': '', 'short': '', 'start': '08:30', 'end': '17:15', 'staff': {}, 'weeks': [], 'replaces': [],
               'require': [], 'need': {}, 'backup_for': [], 'backup_without': '', 'weekly': [], 'form_same_as': '', 'mark': '',
               'hours_wd': None, 'hours_hd': None, 'hours_off': 0, 'pay_wd': 0, 'pay_hd': 0, 'code': ''},
    'qualifications': {'key': '', 'name': '', 'name_not': ''},
    'questions': {'key': '', 'label': '', 'yes': '可', 'no': '不可', 'max_yes': None, 'max_no': None},
    'titles': {'key': '', 'section': '', 'duties': [], 'fulltime': False, 'questions': []},
    'classes': {'key': '', 'name': '', 'duties': [], 'target': 'even'},
    'axes': {'key': '', 'name': '', 'weights': {}, 'weight_month': 0.001, 'weight_total': 0.01},
    'overlap': {'name': '', 'same_day': [], 'next_day': [], 'mode': 'forbid', 'weight': 1},
    'close': {'key': '', 'name': '', 'duties': [], 'forbid_days': 0, 'avoid_days': 0, 'max': 1, 'weight': 1, 'by_member': False},
    'pairs': {'key': '', 'name': '', 'duties': [], 'scope': 'day', 'mode': 'forbid', 'weight': 1},
    'mix': {'name': '', 'who': [], 'duties': [], 'max': None, 'by': [], 'by_duties': [], 'mode': 'forbid', 'weight': 1},
    'sheet': {'name': '', 'duties': [], 'width': 80},
}
_LEADER = {'duty': '', 'column': 'ect_leader', 'team': 'team', 'sheet_days': []}
_HOURS = {'limit': 80, 'column': 'hours_max', 'mode': 'avoid'}
_WEEKEND = {'min': 1, 'column': 'free_weekends', 'mode': 'avoid', 'duties': [], 'friday': []}
PERIOD_COLUMNS = ('date_from', 'date_to')


###############################################################################
# Reading single values
###############################################################################
def _nfkc(value):
    return unicodedata.normalize('NFKC', '' if value is None else str(value)).strip()


def parse_range(value):
    """'3' -> (3, 3); '1-2', '1--2', '1〜2' -> (1, 2). ValueError on anything else."""
    match = re.fullmatch(r'(\d+)(?:\.0)?(?:\s*[-~〜]+\s*(\d+))?', _nfkc(value))
    if not match:
        raise ValueError('「{}」は人数・回数として読めません（例：1、1-2）'.format(value))
    low = int(match.group(1))
    high = int(match.group(2)) if match.group(2) else low
    if high < low:
        raise ValueError('「{}」は、小さい数を先に書いてください'.format(value))
    return low, high


def parse_staff(value):
    """A duty's staff cell: how many doctors, as (min, max); None where the duty isn't held."""
    if _nfkc(value) in ('', '0', '-'):
        return None
    return parse_range(value)


def parse_time(value):
    """'08:30', '32:30' or '翌8:30' -> minutes from the day's midnight."""
    match = re.fullmatch(r'(翌)?(\d{1,2}):(\d{2})', _nfkc(value))
    if not match or int(match.group(3)) > 59:
        raise ValueError('「{}」は時刻として読めません（例：08:30、翌8:30）'.format(value))
    return (24 * 60 if match.group(1) else 0) + int(match.group(2)) * 60 + int(match.group(3))


def format_time(minutes):
    return '{:02d}:{:02d}'.format(minutes // 60, minutes % 60)


def time_label(value):
    """'32:30' -> '翌08:30'."""
    minutes = parse_time(value)
    return ('翌' if minutes >= 24 * 60 else '') + format_time(minutes % (24 * 60) if minutes >= 24 * 60 else minutes)


def parse_date(value):
    """A date cell of the roster: '2027/4/1', '2027-04-01', or the day number Google Sheets keeps one as.
    None for a blank one."""
    text = _nfkc(value)
    if value is None or text in ('', '-', 'nan', 'NaT'):
        return None
    match = re.match(r'(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})', text)
    try:
        if match:
            return datetime.date(*(int(part) for part in match.groups()))
        if re.fullmatch(r'\d{5}(\.0+)?', text):
            return datetime.date(1899, 12, 30) + datetime.timedelta(days=int(float(text)))
    except ValueError:
        pass
    raise ValueError('「{}」は日付として読めません（例：2027/4/1）'.format(value))


def split_date_duty(date_duty):
    """'14_night' or, for the second doctor of the same slot, '14_night_2' -> (14, 'night')."""
    part = str(date_duty).split('_')
    return int(part[0]), part[1]


def slot_of(date_duty):
    """The slot a roster row belongs to: '14_night_2' -> '14_night'."""
    return '{}_{}'.format(*split_date_duty(date_duty))


def seat_key(date_duty, n):
    """The key of a slot's n-th doctor (from 0): '14_night', '14_night_2', '14_night_3', ..."""
    return date_duty if n == 0 else '{}_{}'.format(date_duty, n + 1)


def split_list(text):
    """'12/29、12/30' -> ['12/29', '12/30']: what somebody typed with 、 , or spaces between."""
    return [part for part in re.split(r'[、,\s]+', _nfkc(text)) if part]


def check_key(kind, key):
    """ValueError if an item of this kind can't have this key. A title's is what the roster says;
    the others also name columns and files."""
    if not key:
        raise ValueError('空欄にはできません')
    if kind != 'titles' and not re.fullmatch(r'[A-Za-z][A-Za-z0-9]*' if kind == 'duties' else r'[A-Za-z][A-Za-z0-9_]*', key):
        raise ValueError('「{}」は使えません（英字で始まる英数字{}にします）'.format(key, '' if kind == 'duties' else 'と _ '))


def as_flag(value):
    """A TRUE/FALSE cell of the roster, also when written as 1, ○ or はい."""
    if isinstance(value, str):
        return _nfkc(value).lower() in ('true', '1', '○', '〇', '◯', 'o', 'yes', 'y', 'はい', '有', 'あり')
    return value is not None and not pd.isna(value) and bool(value)


def _split_qualifier(duty):
    """'night:hd' -> ('night', 'hd'); 'night' -> ('night', None)."""
    key, _, when = duty.partition(':')
    return key, when or None


def _matches(when, holiday):
    return when is None or when == ('hd' if holiday else 'wd')


###############################################################################
# The rules as data: templates, filling in, changing keys, checking
###############################################################################
def template(name=TEMPLATE_DEFAULT):
    with open(os.path.join(DIR_TEMPLATE, name + '.json'), encoding='utf-8') as f:
        return json.load(f)


def list_templates():
    """[(name, label, note)] of rules_template/, the default first."""
    l_name = sorted(f[:-5] for f in os.listdir(DIR_TEMPLATE) if f.endswith('.json'))
    l_name.sort(key=lambda name: name != TEMPLATE_DEFAULT)
    return [(name,) + tuple(template(name).get('template', {}).get(k, '') for k in ('label', 'note')) for name in l_name]


def normalize(data):
    """A complete copy of a rules dict, with every field that was left out filled in."""
    out = {'version': VERSION_RULES,
           'general': {**copy.deepcopy(_GENERAL), **copy.deepcopy(data.get('general') or {})}}
    for name, item_default in _ITEM.items():
        out[name] = [{**copy.deepcopy(item_default), **copy.deepcopy(item)} for item in data.get(name) or []]
    for duty in out['duties']:
        duty['staff'] = {day: _nfkc(duty['staff'].get(day)) for day in L_STAFF_DAY}
        duty['need'] = {q: int(n) for q, n in duty['need'].items() if n}
    out['leader'] = {**_LEADER, **copy.deepcopy(data['leader'])} if data.get('leader') else None
    out['hours'] = {**_HOURS, **copy.deepcopy(data['hours'])} if data.get('hours') else None
    out['weekend'] = {**copy.deepcopy(_WEEKEND), **copy.deepcopy(data['weekend'])} if data.get('weekend') else None
    out['weekly_slots'] = list(data.get('weekly_slots') or ['AM', 'PM', '当直'])
    return out


def _reference_lists(data, kind):
    """Every (container, field) of data naming items of `kind` by key: lists, dicts keyed by them,
    or single keys."""
    l_ref = []
    if kind == 'duties':
        l_ref += [(d, f) for d in data['duties'] for f in ('replaces', 'backup_for', 'form_same_as')]
        l_ref += [(t, 'duties') for name in ('titles', 'classes', 'close', 'pairs', 'mix', 'sheet') for t in data[name]]
        l_ref += [(x, 'by_duties') for x in data['mix']]
        l_ref += [(data['weekend'], f) for f in ('duties', 'friday')] if data['weekend'] else []
        l_ref += [(a, 'weights') for a in data['axes']]
        l_ref += [(o, f) for o in data['overlap'] for f in ('same_day', 'next_day')]
        l_ref += [(data['leader'], 'duty')] if data['leader'] else []
    elif kind == 'qualifications':
        l_ref += [(d, f) for d in data['duties'] for f in ('require', 'need', 'backup_without')]
    elif kind == 'questions':
        l_ref += [(t, 'questions') for t in data['titles']]
    return l_ref


WHO_KINDS = {'title': 'titles', 'qual': 'qualifications', 'not': 'qualifications'}   # mix[].who, by


def _who_lists(data):
    return [(x, f) for x in data['mix'] for f in ('who', 'by')]


def rename_key(data, kind, old, new):
    """Change the key of a duty, qualification or question everywhere it is referred to (the item
    itself excepted). new=None: take the references out."""
    def renamed(key):
        base, _, when = str(key).partition(':')
        if base != old:
            return key
        return None if new is None else new + (':' + when if when else '')

    for container, field in _reference_lists(data, kind):
        value = container[field]
        if isinstance(value, dict):
            container[field] = {renamed(k): v for k, v in value.items() if renamed(k) is not None}
        elif isinstance(value, list):
            container[field] = [renamed(k) for k in value if renamed(k) is not None]
        elif value == old:
            container[field] = new or ''
    for container, field in _who_lists(data):
        l_who = []
        for who in container[field]:
            when, _, key = who.partition(':')
            if WHO_KINDS.get(when) == kind and key == old:
                who = None if new is None else when + ':' + new
            l_who += [who] if who is not None else []
        container[field] = l_who
    if kind == 'duties' and data['leader'] and not data['leader']['duty']:
        data['leader'] = None


def validate(data):
    """What is wrong with a normalized rules dict: [(level, text)], level 'error' (it can't be
    used like this) or 'warning'."""
    l_problem = []

    def error(text): l_problem.append(('error', text))
    def warn(text): l_problem.append(('warning', text))

    dict_kind = {'duties': '枠', 'qualifications': '資格', 'questions': '質問', 'titles': '職名', 'classes': '回数の区分',
                 'axes': '公平さの指標', 'close': '間隔の決まり', 'pairs': '先生の組み合わせ'}
    set_key = {}
    for name, kind in dict_kind.items():
        l_key = [item['key'] for item in data[name]]
        set_key[name] = set(l_key)
        for item in data[name]:
            try:
                check_key(name, item['key'])
            except ValueError as err:
                error('{}「{}」の記号: {}'.format(kind, item.get('name') or item.get('label') or item.get('section') or '（名前なし）', err))
        for key in sorted({k for k in l_key if l_key.count(k) > 1}):
            error('{}の記号「{}」が重複しています'.format(kind, key))

    if not data['duties']:
        error('枠がありません')
        return l_problem
    dict_name = {d['key']: d['name'] or d['key'] for d in data['duties']}
    dict_qual = {q['key']: q['name'] or q['key'] for q in data['qualifications']}

    # Names: the calendar tells duties apart by them, a Google Form the questions
    for name, field in (('duties', 'name'), ('questions', 'label'), ('qualifications', 'name'), ('classes', 'name'), ('axes', 'name')):
        l_name = [item[field].strip() for item in data[name]]
        if '' in l_name:
            error('{}に、名前のないものがあります'.format(dict_kind[name]))
        for text in sorted({n for n in l_name if n and l_name.count(n) > 1}):
            (error if name in ('duties', 'questions') else warn)('{}の名前「{}」が重複しています'.format(dict_kind[name], text))
    for q in data['questions']:
        if not q['yes'].strip() or not q['no'].strip() or q['yes'] == q['no']:
            error('質問「{}」の「はい」と「いいえ」には、別々の言葉を書いてください'.format(q['label']))

    set_unused = set()
    for d in data['duties']:
        label = '枠「{}」'.format(dict_name[d['key']])
        held = False
        for day, text in d['staff'].items():
            try:
                held = parse_staff(text) is not None or held
            except ValueError as err:
                error('{}の{}の人数: {}'.format(label, day, err))
                held = True
        if not held:
            set_unused.add(d['key'])
        try:
            start, end = parse_time(d['start']), parse_time(d['end'])
            if end <= start:
                error(label + 'の終了が開始より前です（翌朝までなら「翌8:30」のように書きます）')
            elif end - start > 48 * 60:
                error(label + 'が 48 時間を超えています')
            if start >= 48 * 60:
                error(label + 'の開始は、翌日の 23:59 までにしてください')
        except ValueError as err:
            error(label + 'の時刻: ' + str(err))
        if any(d[key] is not None and d[key] < 0 for key in ('hours_wd', 'hours_hd', 'hours_off', 'pay_wd', 'pay_hd')):
            error(label + 'の時間数と手当は、0 以上にしてください')
        if any(w not in (1, 2, 3, 4, 5) for w in d['weeks']):
            error(label + 'の「第何週」は 1〜5 です')
        if bool(d['backup_for']) != bool(d['backup_without']):
            error(label + 'の「不在のときだけ必要」は、対象の枠と資格の両方を選んでください')
        if d['key'] in d['backup_for'] or d['key'] in d['replaces']:
            error(label + 'が自分自身を対象にしています')
        for q, n in d['need'].items():
            l_max = [parse_staff(t)[1] for t in d['staff'].values() if _is_staff(t)]
            if l_max and n > min(l_max):
                warn('{}は、{}が {} 名必要ですが、枠の人数がそれより少ない日があります'.format(label, dict_qual.get(q, q), n))
    for d in data['duties']:
        if any(dict_backup['backup_for'] for dict_backup in data['duties'] if dict_backup['key'] in d['backup_for']):
            error('枠「{}」の「不在のときだけ必要」の対象に、それ自体が「不在のときだけ必要」な枠があります'.format(dict_name[d['key']]))

    # References to things that don't exist (any more)
    for kind in ('duties', 'qualifications', 'questions'):
        for container, field in _reference_lists(data, kind):
            value = container[field]
            for key in (value if isinstance(value, (list, dict)) else [value] if value else []):
                if str(key).partition(':')[0] not in set_key[kind]:
                    error('「{}」が、ない{}「{}」を指しています'.format(
                        container.get('name') or container.get('section') or container.get('key') or 'リーダー', dict_kind[kind], key))
    for d in data['duties']:
        for slot in d['weekly']:
            if slot not in data['weekly_slots']:
                error('枠「{}」の週間予定の欄「{}」がありません'.format(dict_name[d['key']], slot))

    # Who takes what
    set_taken = {key for t in data['titles'] for key in t['duties']}
    for d in data['duties']:
        if d['key'] not in set_taken | set_unused:
            warn('枠「{}」を担当できる職名がありません'.format(dict_name[d['key']]))
    if not data['titles']:
        error('職名がありません')
    for t in data['titles']:
        if not t['section']:
            error('職名「{}」の、調査での区分名がありません'.format(t['key']))
        if not t['duties']:
            warn('職名「{}」が担当できる枠がありません'.format(t['key']))

    # Counts
    for c in data['classes']:
        if c['target'] not in TARGET_MODES:
            error('回数の区分「{}」の目標の決め方「{}」は使えません'.format(c['name'] or c['key'], c['target']))
    if not any(c['target'] == 'even' for c in data['classes']):
        warn('「均等に割り振る」回数の区分がありません（担当の回数が均等になりません）')
    set_class = {_split_qualifier(k)[0] for c in data['classes'] for k in c['duties']}
    for d in data['duties']:
        if d['key'] not in set_class:
            warn('枠「{}」は、どの「回数の区分」にも入っていません（名簿で回数を決められません）'.format(dict_name[d['key']]))
    for a in data['axes']:
        if any(not isinstance(w, (int, float)) or w < 0 for w in a['weights'].values()):
            error('公平さの指標「{}」の点数は、0 以上の数にしてください'.format(a['name'] or a['key']))
    set_scored = {_split_qualifier(k)[0] for a in data['axes'] for k, w in a['weights'].items() if w}
    if not set_scored:
        warn('公平さの指標に点数が入っていません（担当の回数が均等になりません）')
    l_column = [key for key, _ in dict.fromkeys((key, kind) for key, _, kind in Rules(data).member_columns())]
    for key in sorted({k for k in l_column if l_column.count(k) > 1}):
        error('名簿に「{}」という列が 2 つできます。資格、回数の区分、リーダー、先生の組み合わせなどの列名が重ならないようにしてください'.format(key))

    # Rules
    set_backup = {d['key'] for d in data['duties'] if d['backup_for']}
    for o in data['overlap']:
        label = '兼務の決まり「{}」'.format(o['name'])
        if o['mode'] not in OVERLAP_MODES:
            error('{}の扱い「{}」は使えません'.format(label, o['mode']))
        if len(o['same_day']) + len(o['next_day']) < 2 or not o['same_day']:
            error(label + 'には、枠が2つ以上（少なくとも1つは「同じ日」に）必要です')
        if o['mode'] == 'same' and set_backup & set(o['same_day'] + o['next_day']):
            error(label + 'の「同じ先生にする」は、「不在のときだけ必要」な枠には使えません')
    for c in data['close']:
        if not c['duties']:
            warn('間隔の決まり「{}」に、枠がありません'.format(c['name']))
        if c['max'] < 1:
            error('間隔の決まり「{}」の回数は 1 以上です'.format(c['name']))
    for x in data['pairs']:
        label = '先生の組み合わせ「{}」'.format(x['name'])
        if x['mode'] not in PAIR_MODES or x['scope'] not in PAIR_SCOPES:
            error(label + 'の扱いが使えません')
        if not x['duties']:
            warn(label + 'に、枠がありません')
        l_most = [max([parse_staff(t)[1] for t in d['staff'].values() if _is_staff(t)], default=0) for d in data['duties'] if d['key'] in x['duties']]
        if x['scope'] == 'slot' and l_most and max(l_most) < 2:
            warn(label + 'は「同じ枠」の決まりですが、2 名以上の枠を選んでいないため、働きません')
    for x in data['mix']:
        label = '顔ぶれの決まり「{}」'.format(x['name'])
        if x['mode'] not in KEEP_MODES:
            error('{}の扱い「{}」は使えません'.format(label, x['mode']))
        if not x['who'] or not x['duties'] or (x['max'] is None and not x['by']):
            warn(label + 'は、対象の先生・枠と、人数の上限か「いっしょに必要な先生」を選ぶまで働きません')
        for who in x['who'] + x['by']:
            when, _, key = who.partition(':')
            if when not in WHO_KINDS or key not in set_key[WHO_KINDS[when]]:
                error('{}が、ない職名か資格「{}」を指しています'.format(label, key or who))
    for name, field, text in (('hours', 'limit', '時間外の上限'), ('weekend', 'min', '休みの週末の数')):
        if data[name]:
            if data[name]['mode'] not in KEEP_MODES:
                error('{}の扱い「{}」は使えません'.format(text, data[name]['mode']))
            if data[name][field] is not None and data[name][field] < 0:
                error(text + 'は 0 以上です')
            if not data[name]['column']:
                error(text + 'の、名簿の列名がありません')
    for key, text in (('max_ng_days', '「不可」にできる日数'), ('swap_days_before', '変更申請の締切の日数')):
        if data['general'][key] is not None and data['general'][key] < 0:
            error(text + 'は 0 以上です')
    set_shown = {key for column in data['sheet'] for key in column['duties']}
    for d in data['duties']:
        if data['sheet'] and d['key'] not in set_shown | set_unused:
            warn('枠「{}」が、勤務表のどの列にもありません'.format(dict_name[d['key']]))
    for date in data['general']['date_holiday']:
        if not re.fullmatch(r'\d{1,2}/\d{1,2}', str(date)):
            error('毎年の休日「{}」は、「12/29」のように書いてください'.format(date))
    if not (1 <= int(data['general']['score_start'].get('month') or 0) <= 12):
        error('点数を数え始める月は 1〜12 です')
    if not data['general']['avoid_time_overlap'] and not any(level == 'error' for level, _ in l_problem):
        rules = Rules(data)
        l_pair = rules.time_overlaps(rules.covered_pairs())
        if l_pair:
            a, b, offset = l_pair[0]
            warn('時間の重なる枠を同じ先生に割り当てることがあります（{}と{}{}{}）'.format(
                dict_name[a], '翌日の' if offset else '', dict_name[b], ' など' if len(l_pair) > 1 else ''))
    return l_problem


def _is_staff(text):
    try:
        return parse_staff(text) is not None
    except ValueError:
        return False


###############################################################################
# The rules in use
###############################################################################
class Rules:
    """A department's rules with the views of them the pipeline needs. data: a rules dict, filled
    in by normalize()."""

    def __init__(self, data, source='', month_only=False):
        self.data = normalize(data)
        self.source, self.month_only = source, month_only   # where load_rules found them
        self.general = self.data['general']
        self.duty = {d['key']: d for d in self.data['duties']}
        self.l_duty = list(self.duty)                       # in the order they are shown
        self.label = {k: d['name'] for k, d in self.duty.items()}
        self.short = {k: d['short'] or d['name'] for k, d in self.duty.items()}
        self.qualification = {q['key']: q for q in self.data['qualifications']}
        self.questions = {q['key']: q for q in self.data['questions']}
        self.title = {t['key']: t for t in self.data['titles']}
        self.classes = {c['key']: c for c in self.data['classes']}
        self.axes = {a['key']: a for a in self.data['axes']}
        self.close = {c['key']: c for c in self.data['close']}
        self.pairs = {x['key']: x for x in self.data['pairs']}
        self.leader, self.hours, self.weekend = self.data['leader'], self.data['hours'], self.data['weekend']
        self.weekly_slots = self.data['weekly_slots']
        self.sheet = self.data['sheet'] or [{**_ITEM['sheet'], 'name': d['name'], 'duties': [k]} for k, d in self.duty.items() if self.is_held(k)]
        # Duties needed only when nobody in their main duties has a qualification
        self.backups = [k for k in self.l_duty if self.duty[k]['backup_for']]

    # ------------------------------------------------------------ duties
    def sort_duties(self, l_duty):
        dict_order = {k: i for i, k in enumerate(self.l_duty)}
        return sorted(l_duty, key=lambda k: dict_order.get(k, len(dict_order)))

    def duty_label(self, duty):
        return self.label.get(duty, duty)

    def slot_label(self, month, date_duty):
        date, duty = split_date_duty(date_duty)
        return '{}/{} {}'.format(month, date, self.duty_label(duty))

    def duty_time(self, duty):
        """(start, end) in minutes from the duty's own midnight."""
        return parse_time(self.duty[duty]['start']), parse_time(self.duty[duty]['end'])

    def duty_hours(self, duty, holiday, next_holiday):
        """Hours of overtime one duty counts as on a day like this, next_holiday: the day after being off."""
        d = self.duty[duty]
        hours = d['hours_hd' if holiday else 'hours_wd']
        if hours is None:
            start, end = self.duty_time(duty)
            hours = (end - start) / 60
        return max(0.0, float(hours) - (0 if next_holiday else float(d['hours_off'] or 0)))

    def duty_pay(self, duty, holiday):
        return float(self.duty[duty]['pay_hd' if holiday else 'pay_wd'] or 0)

    def is_held(self, duty):
        """Whether the duty is ever held: one without any doctors on any day is kept for later."""
        return any(_is_staff(text) for text in self.duty[duty]['staff'].values())

    def backup_of(self, duty):
        """The backup duties of a main duty, e.g. night -> ['ocnight']."""
        return [k for k in self.backups if duty in self.duty[k]['backup_for']]

    # ------------------------------------------------------------ days
    def is_weekly_holiday(self, wday):
        return dict_jpnday[wday] in self.general['wday_holiday']

    def day_kind(self, wday, holiday):
        """Which staff column a day goes by: its weekday, or 祝 for a holiday that isn't off anyway."""
        return HOLIDAY if holiday and not self.is_weekly_holiday(wday) else dict_jpnday[wday]

    def yearly_holidays(self, month):
        """Days of the month that are off every year (general.date_holiday)."""
        l_date = [str(d).split('/') for d in self.general['date_holiday']]
        return sorted(int(d) for m, d in l_date if int(m) == month)

    def staff(self, duty, wday, holiday, picked=False):
        """(min, max) doctors a duty takes on such a day; None if it isn't held. picked: the day
        was picked by hand."""
        staff = self.duty[duty]['staff']
        return parse_staff(staff[self.day_kind(wday, holiday)]) or (parse_staff(staff[PICKED]) if picked else None)

    def staff_range(self, duty):
        """[(min, max)] doctors of the kinds of day a duty is held on."""
        return [parse_staff(text) for text in self.duty[duty]['staff'].values() if parse_staff(text)] or [(0, 0)]

    def can_pick_days(self, duty):
        """Whether the days of a duty are confirmed by hand when the survey is published."""
        return parse_staff(self.duty[duty]['staff'][PICKED]) is not None

    def usual_dates(self, duty, year, month, l_holiday):
        """The days of the month a duty is held on by its weekly pattern."""
        set_holiday, weeks = set(l_holiday), self.duty[duty]['weeks']
        l_date = []
        for date in range(1, calendar.monthrange(year, month)[1] + 1):
            wday = datetime.date(year, month, date).weekday()
            holiday = self.is_weekly_holiday(wday) or date in set_holiday
            if self.staff(duty, wday, holiday) and (not weeks or (date - 1) // 7 + 1 in weeks):
                l_date.append(date)
        return l_date

    def calendar_table(self, year, month, l_holiday, dict_date=None):
        """One row per day: date, wday, wday_jpn, week, holiday, one TRUE/FALSE column per duty,
        title_date ("8/11(火・祝)"). dict_date: {duty: days picked by hand}, instead of the days its
        weekly pattern gives."""
        n_day = calendar.monthrange(year, month)[1]
        l_holiday = sorted(set(l_holiday) | set(self.yearly_holidays(month)))
        d_cal = pd.DataFrame({'date': range(1, n_day + 1)})
        d_cal['wday'] = [datetime.date(year, month, date).weekday() for date in d_cal['date']]
        d_cal['wday_jpn'] = d_cal['wday'].map(dict_jpnday)
        d_cal['week'] = (d_cal['date'] - 1) // 7 + 1
        d_cal['holiday'] = [self.is_weekly_holiday(w) or d in l_holiday for d, w in zip(d_cal['date'], d_cal['wday'])]
        dict_held = {duty: set((dict_date or {}).get(duty, self.usual_dates(duty, year, month, l_holiday))) for duty in self.l_duty}
        for duty in self.l_duty:
            for replaced in self.duty[duty]['replaces']:
                dict_held[replaced] -= dict_held[duty]
        for duty in self.l_duty:
            d_cal[duty] = d_cal['date'].isin(dict_held[duty])
        l_mark = ['・祝' if self.day_kind(w, h) == HOLIDAY else '' for w, h in zip(d_cal['wday'], d_cal['holiday'])]
        d_cal['title_date'] = ['{}/{}({}{})'.format(month, d, j, m) for d, j, m in zip(d_cal['date'], d_cal['wday_jpn'], l_mark)]
        return d_cal

    def slot_table(self, d_cal):
        """One row per slot (a duty on a day): date_duty, date, duty, holiday, and what annotate()
        adds."""
        l_row = [('{}_{}'.format(date, duty), date, duty, bool(holiday)) for duty in self.l_duty
                 for date, holiday, held in zip(d_cal['date'], d_cal['holiday'], d_cal[duty]) if held]
        return self.annotate(pd.DataFrame(l_row, columns=['date_duty', 'date', 'duty', 'holiday']), d_cal)

    def annotate(self, d_slot, d_cal):
        """d_slot (date_duty, date, duty, holiday) with what these rules make of each slot: cnt_min /
        cnt_max doctors, score_<axis> and class_<class>. Slots of a duty the rules no longer have
        are left out. Recomputed whenever the roster is worked on, so changed rules take effect
        for a month whose survey is already out."""
        d_slot = d_slot.loc[d_slot['duty'].isin(self.l_duty), ['date_duty', 'date', 'duty', 'holiday']].reset_index(drop=True)
        dict_wday = dict(zip(d_cal['date'], d_cal['wday']))
        l_staff = [self.staff(duty, dict_wday[date], holiday, picked=True) or (1, 1)
                   for date, duty, holiday in zip(d_slot['date'], d_slot['duty'], d_slot['holiday'])]
        d_slot['cnt_min'] = [low for low, _ in l_staff]
        d_slot['cnt_max'] = [high for _, high in l_staff]
        for axis in self.axes:
            d_slot['score_' + axis] = [self.score(axis, duty, holiday) for duty, holiday in zip(d_slot['duty'], d_slot['holiday'])]
        for key in self.classes:
            d_slot['class_' + key] = [self.in_class(key, duty, holiday) for duty, holiday in zip(d_slot['duty'], d_slot['holiday'])]
        return d_slot

    def slot_hours(self, d_slot, d_cal):
        """{slot: hours of overtime it counts as}. The day after the month's last goes by its weekday."""
        dict_off = {int(date): bool(holiday) for date, holiday in zip(d_cal['date'], d_cal['holiday'])}
        date_last = max(dict_off)
        dict_off[date_last + 1] = self.is_weekly_holiday((int(d_cal.loc[d_cal['date'] == date_last, 'wday'].iloc[0]) + 1) % 7)
        return {key: self.duty_hours(duty, bool(holiday), dict_off.get(int(date) + 1, False))
                for key, date, duty, holiday in zip(d_slot['date_duty'], d_slot['date'], d_slot['duty'], d_slot['holiday'])}

    # ------------------------------------------------------------ counts and scores
    def in_class(self, key, duty, holiday):
        return any(d == duty and _matches(when, holiday) for d, when in map(_split_qualifier, self.classes[key]['duties']))

    def score(self, axis, duty, holiday):
        weights = self.axes[axis]['weights']
        return float(weights.get(duty + (':hd' if holiday else ':wd'), weights.get(duty, 0)) or 0)

    @property
    def scores_by_holiday(self):
        """Whether any score depends on the day being a holiday."""
        return any(':' in duty for a in self.axes.values() for duty in a['weights'])

    def score_start(self, year, month):
        """(year, month) from which the scores up to this month are added up."""
        start = self.general['score_start']
        month_start = int(start['month'])
        return int(start.get('year') or (year if month >= month_start else year - 1)), month_start

    # ------------------------------------------------------------ doctors
    @property
    def sections(self):
        """The survey's sections in order: [(name, [title key, ...])]."""
        dict_section = {}
        for t in self.data['titles']:
            dict_section.setdefault(t['section'], []).append(t['key'])
        return list(dict_section.items())

    def section_duties(self, l_title):
        """What a section of titles is asked about, but for duties taking a qualification: those
        depend on the doctor."""
        return self.sort_duties({k for t in l_title for k in self.title[t]['duties'] if k in self.duty and not self.duty[k]['require']})

    def section_questions(self, l_title):
        set_key = {k for t in l_title for k in self.title[t]['questions']}
        return [q for q in self.data['questions'] if q['key'] in set_key]

    def member_duties(self, member):
        """The duties one doctor (a row of the roster) may take, by title and qualifications."""
        title = self.title.get(member['title_short'])
        if title is None:
            return []
        return self.sort_duties(k for k in title['duties'] if k in self.duty
                                and all(as_flag(member.get(q)) for q in self.duty[k]['require']))

    def flags(self, d_member, key):
        """{id_member: has the qualification}. A roster saved before the column existed: nobody."""
        l_value = d_member[key] if key in d_member.columns else [False] * len(d_member)
        return {int(i): as_flag(v) for i, v in zip(d_member['id_member'], l_value)}

    def member_columns(self):
        """The roster's columns, in the order a new roster gets them: [(key, label, kind)], kind
        'base' | 'flag' (a qualification) | 'limit' | 'group' | 'leader' | 'team'."""
        l_col = [('id_member', '番号', 'base'), ('name_jpn', '略称', 'base'), ('name_jpn_full', '氏名', 'base'),
                 ('email', 'メール', 'base'), ('title_short', '職名', 'base')]
        l_col += [(q['key'], q['name'], 'flag') for q in self.data['qualifications']]
        if self.leader:
            l_col += [(self.leader['team'], 'チーム', 'team'), (self.leader['column'], 'リーダーの曜日', 'leader')]
        l_col += [('active', '在籍', 'base')]
        l_col += [(c['key'], c['name'], 'limit') for c in self.data['classes']]
        l_col += [('grp_' + a['key'], a['name'], 'group') for a in self.data['axes']]
        l_col += [('gap_' + c['key'], c['name'] + 'の間隔（日）', 'number') for c in self.data['close'] if c['by_member']]
        l_col += [(self.hours['column'], '時間外の上限', 'number')] if self.hours else []
        l_col += [(self.weekend['column'], '休みの週末', 'number')] if self.weekend else []
        l_col += [(x['key'], x['name'], 'names') for x in self.data['pairs']]
        l_col += list(zip(PERIOD_COLUMNS, ('入職日', '最終勤務日'), ('date', 'date'))) if self.general['use_period'] else []
        return l_col

    def matches_who(self, member, l_who):
        """Whether a doctor is one of mix[].who / by."""
        def is_one(who):
            when, _, key = who.partition(':')
            return member['title_short'] == key if when == 'title' else as_flag(member.get(key)) == (when == 'qual')
        return any(is_one(who) for who in l_who)

    # ------------------------------------------------------------ duties going together
    def overlap_groups(self, *l_mode):
        """[(rule, [(duty, 0 or 1 day later), ...])] of the overlap rules in these modes."""
        return [(o, [(d, 0) for d in o['same_day']] + [(d, 1) for d in o['next_day']]) for o in self.data['overlap'] if o['mode'] in l_mode]

    def time_overlaps(self, set_covered=()):
        """Pairs of duties held at the same time: [(duty, other, offset)], the other `offset` days
        later. Left out: set_covered, and those an overlap rule allows or gives to one doctor."""
        set_exempt = set(set_covered) | {p for _, group in self.overlap_groups('same', 'allow') for p in _pairs(group)}
        l_pair = []
        for i, a in enumerate(self.l_duty):
            start, end = self.duty_time(a)
            for offset in (0, 1):
                for j, b in enumerate(self.l_duty):
                    if offset == 0 and j <= i:
                        continue
                    start_b, end_b = [t + offset * 24 * 60 for t in self.duty_time(b)]
                    if start < end_b and start_b < end and _pair(a, b, offset) not in set_exempt:
                        l_pair.append((a, b, offset))
        return l_pair

    def covered_pairs(self):
        """Pairs one doctor normally can't get anyway: by a "forbid" overlap rule, or by a rule on
        the distance between duties."""
        set_pair = {p for _, group in self.overlap_groups('forbid') for p in _pairs(group)}
        for c in self.close.values():
            for offset in range(min(c['forbid_days'], 2) if c['max'] == 1 else 0):
                set_pair |= {_pair(a, b, offset) for a in c['duties'] for b in c['duties'] if offset or a != b}
        return set_pair

    def forbidden_groups(self):
        """Every group of duties a doctor may get at most one of, as [(duty, offset), ...]: the
        "forbid" rules, and the other pairs held at the same time. Those also where a rule on the
        distance between duties covers them: that one is lifted around slots fixed by hand."""
        l_group = [group for _, group in self.overlap_groups('forbid')]
        if self.general['avoid_time_overlap']:
            l_group += [[(a, 0), (b, offset)] for a, b, offset in self.time_overlaps({p for group in l_group for p in _pairs(group)})]
        return l_group


def _pair(a, b, offset):
    """A pair of duties, b `offset` days after a, comparable whichever way round it was given."""
    return (min(a, b), max(a, b), 0) if offset == 0 else (a, b, offset)


def _pairs(group):
    return {_pair(a, b, offset_b - offset_a) for a, offset_a in group for b, offset_b in group
            if (a, offset_a) != (b, offset_b) and offset_b >= offset_a}


@functools.lru_cache(maxsize=1)
def builtin_rules():
    return Rules(template(), source='builtin')


###############################################################################
# On Drive
###############################################################################
def load_rules(service_drive, id_config, id_month=None, publish=False):
    """The rules a month goes by: its own, else the built-in default if it was published before
    rules existed, else the standard ones. publish=True, for publishing its survey (again): the
    standard ones, unless the month has some of its own on purpose. Without id_month: the
    standard ones."""
    if id_month is not None:
        data = read_json(service_drive, id_month, FILENAME_RULES, default=None)   # {}: see use_standard_rules
        if data and (data.get('month_only') or not publish):
            return Rules(data, source='month', month_only=bool(data.get('month_only')))
        if data is None and not publish and find_file_id(service_drive, id_month, FILENAME_SLOTS) is not None:
            return builtin_rules()
    data = read_json(service_drive, id_config, FILENAME_RULES, default=None)
    return builtin_rules() if data is None else Rules(data, source='standard')


def month_rules(dp, publish=False):
    """load_rules for the month of a prep_drive_paths result."""
    return load_rules(dp.service_drive, dp.id_config, dp.id_month, publish)


def save_standard_rules(service_drive, id_config, data):
    """Make data the standard rules, and keep a copy in rules_history/."""
    now = datetime.datetime.now()
    record = {**normalize(data), 'saved_at': now.isoformat(timespec='seconds')}
    id_history = create_gdrive_folder(service_drive, id_config, NAME_HISTORY_FOLDER)['id_folder_child']
    write_json(service_drive, id_history, now.strftime('rules_%Y%m%d_%H%M%S.json'), record)
    write_json(service_drive, id_config, FILENAME_RULES, record)


def save_month_rules(service_drive, id_month, data, month_only):
    write_json(service_drive, id_month, FILENAME_RULES,
               {**normalize(data), 'month_only': bool(month_only), 'saved_at': datetime.datetime.now().isoformat(timespec='seconds')})


# ---------------------------------------------------------------- for the GUI, which knows a month by its date
def _month_folders(config, year, month):
    """(services, id of config/, id of the month's folder or None). Nothing is created but config/."""
    services = get_services(config, SCOPE_DRIVE_FORMS)
    found = check_gdrive_path(services.drive, month_folder_path(year, month), quiet=True)
    return services, resolve_folder_id(services.drive, 'config', create=True), found['l_id_folder'][-1] if found['exist'] else None


def rules_state(config, year, month):
    """{'standard': the standard Rules, 'standard_saved_at', 'month': the Rules the month goes by
    already -- published, or saved for it alone; None: the standard ones, once its survey is published --,
    'month_saved_at', 'published'}"""
    services, id_config, id_month = _month_folders(config, year, month)
    data = (read_json(services.drive, id_month, FILENAME_RULES, default=None) if id_month else None) or {}
    published = id_month is not None and find_file_id(services.drive, id_month, FILENAME_SLOTS) is not None
    standard = read_json(services.drive, id_config, FILENAME_RULES, default=None) or {}
    return {'standard': Rules(standard, source='standard') if standard else builtin_rules(), 'standard_saved_at': standard.get('saved_at', ''),
            'month': load_rules(services.drive, id_config, id_month) if published or data.get('month_only') else None,
            'month_saved_at': data.get('saved_at', ''), 'published': published}


def survey_rules(config, year, month):
    """The rules a month's survey goes by when it is published now."""
    services, id_config, id_month = _month_folders(config, year, month)
    return load_rules(services.drive, id_config, id_month, publish=True)


def save_rules(config, data, year=None, month=None):
    """Save the standard rules or, given a month, rules for that month alone."""
    services = get_services(config, SCOPE_DRIVE_FORMS)
    if year is None:
        save_standard_rules(services.drive, resolve_folder_id(services.drive, 'config', create=True), data)
        print('標準の設定を保存しました。これから調査を公開する月に使います。')
    else:
        save_month_rules(services.drive, resolve_folder_id(services.drive, month_folder_path(year, month), create=True), data, True)
        print('{}年{}月の設定を保存しました。'.format(year, month))


def use_standard_rules(config, year, month):
    """Let a month go by the standard rules again: by the present ones if its survey is out, else by
    those of the day it is published."""
    services, id_config, id_month = _month_folders(config, year, month)
    if id_month is None:
        return
    if find_file_id(services.drive, id_month, FILENAME_SLOTS) is not None:
        save_month_rules(services.drive, id_month, load_rules(services.drive, id_config).data, False)
    else:
        write_json(services.drive, id_month, FILENAME_RULES, {})
    print('{}年{}月は、標準の設定を使います。'.format(year, month))
