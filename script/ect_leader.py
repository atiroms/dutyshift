"""Who leads a duty on each day, to keep the leader's own team out of it: the 指導医 of ECT当番 in the
default rules. Which duty that is, and which columns of the roster hold a doctor's team and the
weekday they lead, is in the rules (script/rules.py, `leader`; without it nothing here is used).

The leader of a weekday is the doctor with that weekday (0 = Monday) in the roster's leader column.
For the weekdays in leader.sheet_days it comes from a Google Sheet other people keep instead
(config.json's `id_ect_leader`), read fresh every time. That sheet has one tab per fiscal year and
weekday (FY2026水曜日, FY2026木曜日), written by hand in one of two ways, both understood on either
tab:

- a row per date: 2026年4月16日 | 佐藤 | →鈴木（4/14変更記載）. Whoever follows the last arrow,
  in the comment or else in the name cell, is the leader.
- a standing rule in the header (基本：1、３週高橋、2、4、５週田中 -- which such weekday of the
  month) with rows only for the exceptions.

A day whose leader can't be told never stops anything: it comes back with a `problem` to show,
and no team is excluded that day.
"""
import datetime, re, unicodedata

from script.drive_io import n_retry_api
from script.helper import active_members
from script.parameter import dict_jpnday

KEY_CONFIG = 'id_ect_leader'

_RE_DATE = re.compile(r'\s*(\d{4})\D+(\d{1,2})\D+(\d{1,2})\D*$')
_RE_RULE = re.compile(r'([1-5](?:[、,・][1-5])*)週([^、,・0-9]+)')
_RE_ARROW = re.compile('[→⇒➡]')
# What may follow a name without being part of a longer one: "佐藤7.15修正", "佐藤変更", "鈴木(..."
_RE_AFTER_NAME = re.compile(r'(?:先生)?(?:$|変更|修正|[^一-龥々ぁ-んァ-ヶー])')


def tab_name(date):
    year_fiscal = date.year if date.month >= 4 else date.year - 1
    return 'FY{}{}曜日'.format(year_fiscal, dict_jpnday[date.weekday()])


def _norm(value):
    return re.sub(r'\s', '', unicodedata.normalize('NFKC', '' if value is None else str(value)))


def _wday_leader(value):
    """The roster's leader cell (2, '2', 2.0, '水' or '-') as a weekday, or None."""
    text = _norm(value)
    for wday, name in dict_jpnday.items():
        if text in (name, name + '曜', name + '曜日'):
            return wday
    try:
        return int(float(text))
    except ValueError:
        return None


def _find_member(text, wday, d_active, column):
    """The one active doctor whose (sur)name text starts with. Same-named doctors are told apart
    by the roster's leader column. None if nobody or still ambiguous."""
    l_hit = []
    for idx, row in d_active.iterrows():
        full = str(row['name_jpn_full']).replace('　', ' ')
        l_key = [_norm(k) for k in (full, full.split(' ')[0], row['name_jpn'])]
        l_len = [len(k) for k in l_key if k and text.startswith(k) and _RE_AFTER_NAME.match(text[len(k):])]
        if l_len:
            l_hit.append((max(l_len), idx))
    l_idx = [idx for n, idx in l_hit if n == max(l_hit)[0]]
    if len(l_idx) > 1:
        l_idx = [idx for idx in l_idx if _wday_leader(d_active.loc[idx, column]) == wday]
    return d_active.loc[l_idx[0]] if len(l_idx) == 1 else None


def leader_text(l_row, date):
    """What one tab (rows of cell strings) says about date: (the text naming the leader, None),
    or (None, why there is none)."""
    entry, dict_rule = None, {}
    for row in l_row:
        l_cell = [_norm(c) for c in row] + [''] * 3
        match = _RE_DATE.match(l_cell[0])
        if match:
            if tuple(int(x) for x in match.groups()) == (date.year, date.month, date.day):
                entry = l_cell
            continue
        for cell in l_cell:
            if cell.startswith('基本'):
                for weeks, name in _RE_RULE.findall(cell):
                    dict_rule.update({int(w): name for w in re.findall('[1-5]', weeks)})
    if entry is None:
        name = dict_rule.get((date.day - 1) // 7 + 1)
        return (name, None) if name else (None, '記載がありません')
    source = entry[2] if _RE_ARROW.search(entry[2]) else entry[1]
    text = _RE_ARROW.split(source)[-1]
    return (text, None) if text else (None, '担当者が決まっていません（「' + source + '」）')


def _leader(member, column_team):
    team = str(member[column_team]).strip()
    return {'name': member['name_jpn'], 'team': None if team in ('', '-', 'None', 'nan') else team, 'problem': None}


def _no_leader(problem):
    return {'name': None, 'team': None, 'problem': problem}


def _read_tabs(service_sheets, id_sheet, l_tab):
    """{tab: rows}, only for the tabs that exist."""
    resp = service_sheets.spreadsheets().get(
        spreadsheetId=id_sheet, fields='sheets.properties(title)').execute(num_retries=n_retry_api)
    set_title = {s['properties']['title'] for s in resp.get('sheets', [])}
    l_tab = [t for t in l_tab if t in set_title]
    if not l_tab:
        return {}
    resp = service_sheets.spreadsheets().values().batchGet(
        spreadsheetId=id_sheet, ranges=["'{}'".format(t) for t in l_tab]).execute(num_retries=n_retry_api)
    return {t: r.get('values', []) for t, r in zip(l_tab, resp['valueRanges'])}


def read_leaders(service_sheets, dict_config, rules, year, month, l_date, d_member):
    """{day of month: {'name', 'team' (None: nobody to exclude), 'problem' (None, or why the
    leader is unknown)}} for l_date's days; {} if the rules name no led duty. d_member: the
    month's roster."""
    if rules.leader is None:
        return {}
    column, column_team = rules.leader['column'], rules.leader['team']
    d_active = active_members(d_member)
    for key in (column, column_team):
        if key not in d_active.columns:
            d_active[key] = '-'
    dict_date = {int(d): datetime.date(year, month, int(d)) for d in l_date}

    def from_sheet(date):
        return dict_jpnday[date.weekday()] in rules.leader['sheet_days']
    l_tab = sorted({tab_name(d) for d in dict_date.values() if from_sheet(d)})
    dict_tab, problem_read = {}, None
    if l_tab:
        id_sheet = dict_config.get(KEY_CONFIG)
        if not id_sheet:
            problem_read = 'config.json に ' + KEY_CONFIG + ' がありません'
        else:
            try:
                dict_tab = _read_tabs(service_sheets, id_sheet, l_tab)
            except Exception as err:
                problem_read = 'リーダー表を読めません（{}）'.format(type(err).__name__)

    dict_leader = {}
    for day, date in sorted(dict_date.items()):
        wday = date.weekday()
        if not from_sheet(date):
            d_lead = d_active.loc[d_active[column].map(_wday_leader) == wday]
            dict_leader[day] = _leader(d_lead.iloc[0], column_team) if len(d_lead) else _no_leader('名簿の ' + column + ' 列に登録がありません')
            continue
        tab = tab_name(date)
        if problem_read or tab not in dict_tab:
            dict_leader[day] = _no_leader(problem_read or 'リーダー表に ' + tab + ' タブがありません')
            continue
        text, problem = leader_text(dict_tab[tab], date)
        member = None if problem else _find_member(text, wday, d_active, column)
        if member is None:
            dict_leader[day] = _no_leader(problem or '名簿と照合できません（「' + text + '」）')
        else:
            dict_leader[day] = _leader(member, column_team)
    return dict_leader


def print_leaders(dict_leader, rules, year, month):
    if not dict_leader:
        return
    print('  {}のリーダー（同じチームの先生はその日の担当から外します）:'.format(rules.label[rules.leader['duty']]))
    for day, leader in dict_leader.items():
        label = '{}/{}({})'.format(month, day, dict_jpnday[datetime.date(year, month, day).weekday()])
        if leader['problem']:
            print('    [注意] {} 不明: {}。チームによる除外なしで進めます。'.format(label, leader['problem']))
        else:
            print('    {} {}（{}）'.format(label, leader['name'], 'チーム ' + leader['team'] if leader['team'] else 'チームなし、除外なし'))
