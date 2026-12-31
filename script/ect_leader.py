"""Who leads ECT on each day, to keep the leader's own team out of that day's ECT当番.

Wednesdays and Thursdays come from a Google Sheet other people keep (config.json's
`id_ect_leader`), read fresh every time; every other weekday from the roster's `ect_leader`
column. The sheet has one tab per fiscal year and weekday (FY2026水曜日, FY2026木曜日), written by
hand in one of two ways, both understood on either tab:

- a row per date: 2026年4月16日 | 医師07 | →医師58（4/14変更記載）. Whoever follows the last arrow,
  in the comment or else in the name cell, is the leader.
- a standing rule in the header (基本：1、３週医師11、2、4、５週医師40 -- which such weekday of the
  month) with rows only for the exceptions.

A day whose leader can't be told never stops anything: it comes back with a `problem` to show,
and no team is excluded that day.
"""
import datetime, re, unicodedata

from script.drive_io import n_retry_api
from script.parameter import dict_jpnday

KEY_CONFIG = 'id_ect_leader'
L_WDAY_SHEET = [2, 3]  # Wednesday, Thursday

_RE_DATE = re.compile(r'\s*(\d{4})\D+(\d{1,2})\D+(\d{1,2})\D*$')
_RE_RULE = re.compile(r'([1-5](?:[、,・][1-5])*)週([^、,・0-9]+)')
_RE_ARROW = re.compile('[→⇒➡]')
# What may follow a name without being part of a longer one: "医師077.15修正", "医師07変更", "医師58(..."
_RE_AFTER_NAME = re.compile(r'(?:先生)?(?:$|変更|修正|[^一-龥々ぁ-んァ-ヶー])')


def tab_name(date):
    year_fiscal = date.year if date.month >= 4 else date.year - 1
    return 'FY{}{}曜日'.format(year_fiscal, dict_jpnday[date.weekday()])


def _norm(value):
    return re.sub(r'\s', '', unicodedata.normalize('NFKC', '' if value is None else str(value)))


def _wday_leader(value):
    """The roster's ect_leader cell (2, '2', 2.0 or '-') as a weekday, or None."""
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _find_member(text, wday, d_active):
    """The one active doctor whose (sur)name text starts with. Same-named doctors are told apart
    by the roster's ect_leader column. None if nobody or still ambiguous."""
    l_hit = []
    for idx, row in d_active.iterrows():
        full = str(row['name_jpn_full']).replace('　', ' ')
        l_key = [_norm(k) for k in (full, full.split(' ')[0], row['name_jpn'])]
        l_len = [len(k) for k in l_key if k and text.startswith(k) and _RE_AFTER_NAME.match(text[len(k):])]
        if l_len:
            l_hit.append((max(l_len), idx))
    l_idx = [idx for n, idx in l_hit if n == max(l_hit)[0]]
    if len(l_idx) > 1:
        l_idx = [idx for idx in l_idx if _wday_leader(d_active.loc[idx, 'ect_leader']) == wday]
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


def _leader(member):
    team = str(member['team']).strip()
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


def read_ect_leaders(service_sheets, dict_config, year, month, l_date, d_member):
    """{day of month: {'name', 'team' (None: nobody to exclude), 'problem' (None, or why the
    leader is unknown)}} for l_date's days. d_member: the month's roster."""
    d_active = d_member.loc[d_member['active'] == True]
    dict_date = {int(d): datetime.date(year, month, int(d)) for d in l_date}
    l_tab = sorted({tab_name(d) for d in dict_date.values() if d.weekday() in L_WDAY_SHEET})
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
        if wday not in L_WDAY_SHEET:
            d_lead = d_active.loc[d_active['ect_leader'].map(_wday_leader) == wday]
            dict_leader[day] = _leader(d_lead.iloc[0]) if len(d_lead) else _no_leader('名簿に ect_leader の登録がありません')
            continue
        tab = tab_name(date)
        if problem_read or tab not in dict_tab:
            dict_leader[day] = _no_leader(problem_read or 'リーダー表に ' + tab + ' タブがありません')
            continue
        text, problem = leader_text(dict_tab[tab], date)
        member = None if problem else _find_member(text, wday, d_active)
        if member is None:
            dict_leader[day] = _no_leader(problem or '名簿と照合できません（「' + text + '」）')
        else:
            dict_leader[day] = _leader(member)
    return dict_leader


def print_ect_leaders(dict_leader, year, month):
    print('  ECTのリーダー（同じチームの先生はその日のECT当番から外します）:')
    for day, leader in dict_leader.items():
        label = '{}/{}({})'.format(month, day, dict_jpnday[datetime.date(year, month, day).weekday()])
        if leader['problem']:
            print('    [注意] {} 不明: {}。チームによる除外なしで進めます。'.format(label, leader['problem']))
        else:
            print('    {} {}（{}）'.format(label, leader['name'], 'チーム ' + leader['team'] if leader['team'] else 'チームなし、除外なし'))
