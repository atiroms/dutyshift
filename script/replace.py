"""Shift swaps on the operator's side: read the doctors' requests, check them against the roster,
and apply the ones chosen in the 交代 tab."""
import calendar
import numpy as np, pandas as pd
from script.helper import (
    read_form_response, load_drive_config, read_roster, roster_by_slot, read_slots, past_score, previous_month, prep_assign_previous, save_results,
    release_manual_assign,
)
from script.drive_io import (
    get_services, prep_drive_paths, read_csv, read_member_matrix_csv, read_member_keyed_csv,
    resolve_folder_id, find_file_id, list_month_folders, month_folder_path, SCOPE_DRIVE_FORMS,
)
from script.conflicts import RosterCheck
from script.swap import read_swap_requests, publish_swap, pairing_warnings, overlap_warnings, company_warnings, utc_now_iso
from script.ect_leader import read_leaders
from script.progress import mark_progress
from script.rules import month_rules, slot_of, split_date_duty
from script.versions import write_note


# The old standing swap-request Google Form, and what its choices mean. Only ever used by the
# department the default rules come from.
PATH_REPLACE_FORM = 'result/replacement/replacement'
DICT_REPLACE_DUTY = {'午前日直': 'am', '午後日直': 'pm', '休日日直': 'day', '当直': 'night', '日直オンコール': 'ocday',
                     '当直オンコール': 'ocnight', 'ECT当番': 'ect'}


L_COL_REQUEST = ['date_duty', 'ymd', 'year', 'month', 'date', 'duty', 'duty_label', 'name_jpn_full', 'timestamp',
                 'source', 'id_member_web', 'id_member_from', 'requester', 'comment', 'consent', 'link']
DICT_CONSENT = {'yes': '相手の先生は承諾済みです', 'waiting': '相手の先生の承諾がまだです', 'no': '相手の先生が辞退しています'}


def _read_form_requests(services):
    """Every answer to the standing swap-request Google Form, in L_COL_REQUEST's columns."""
    d_replace = read_form_response(services, PATH_REPLACE_FORM)
    d_replace = d_replace[['Timestamp', '交代する日付', '交代する業務', '交代後の担当者（敬称略）']]
    d_replace.columns = ['timestamp', 'ymd', 'duty_label', 'name_jpn_full']
    d_replace = d_replace.assign(**{part: [int(ymd.split('-')[i]) for ymd in d_replace['ymd']]
                                    for i, part in enumerate(['year', 'month', 'date'])},
                                 duty=d_replace['duty_label'].map(DICT_REPLACE_DUTY), source='form',
                                 id_member_web=np.nan, id_member_from=np.nan, requester='', comment='', consent='', link='')
    d_replace['date_duty'] = ['{}_{}'.format(date, label if pd.isna(duty) else duty)
                              for date, duty, label in zip(d_replace['date'], d_replace['duty'], d_replace['duty_label'])]
    return d_replace[L_COL_REQUEST]


def read_replacement_requests(config, l_month):
    """Every swap request, oldest first (L_COL_REQUEST's columns): from the doctors' personal
    pages, for l_month's (year, month)s (script/swap.py), and from the standing Google Form (not
    month-specific) for as long as config.json has a url_replace_form. date_duty: the seat (of the
    form, the slot). name_jpn_full: the requested new doctor; blank = leave the seat empty."""
    services = get_services(config, SCOPE_DRIVE_FORMS)
    l_frame = []
    id_config = resolve_folder_id(services.drive, 'config')
    if load_drive_config(services.drive, id_config).get('url_replace_form'):
        l_frame.append(_read_form_requests(services))
    for year, month in l_month:
        l_frame.append(pd.DataFrame(
            [{**{k: r[k] for k in L_COL_REQUEST if k in r}, 'source': 'web', 'id_member_web': r['id_member']}
             for r in read_swap_requests(config, year, month)], columns=L_COL_REQUEST))
    d_replace = pd.concat(l_frame, ignore_index=True)
    d_replace['timestamp'] = pd.to_datetime(d_replace['timestamp'], utc=True)
    return d_replace.sort_values(by='timestamp', kind='stable').reset_index(drop=True)


def _neighbor_roster(services, dp, year_plan, month_plan):
    """{slot: [id_member, ...]} of the last day of the month before and the 1st of the month after,
    numbered on from this month (0, and this month's length + 1); whichever have a roster."""
    n_day = calendar.monthrange(year_plan, month_plan)[1]
    prev = previous_month(year_plan, month_plan)
    following = (year_plan, month_plan + 1) if month_plan < 12 else (year_plan + 1, 1)
    l_folder = list_month_folders(services.drive, dp.id_root)
    roster = {}
    for (year, month), date, date_here in [(prev, calendar.monthrange(*prev)[1], 0), (following, 1, n_day + 1)]:
        if '{}{:02d}'.format(year, month) not in l_folder:
            continue
        id_month = resolve_folder_id(services.drive, month_folder_path(year, month))
        if find_file_id(services.drive, id_month, 'assign_date_duty.csv') is None:
            continue
        for key, l_id in roster_by_slot(read_roster(services.drive, id_month)).items():
            if split_date_duty(key)[0] == date and l_id:
                roster['{}_{}'.format(date_here, split_date_duty(key)[1])] = l_id
    return roster


def _swap_warnings(services, dp, rules, year_plan, month_plan, d_change, d_member, d_roster):
    """{seat: text}: which of the department's rules applying d_change breaks. Only ever a warning:
    the operator decides."""
    if len(d_change) == 0:
        return {}
    l_date = [int(d) for d in d_change.loc[d_change['duty'] == rules.leader['duty'], 'date']] if rules.leader else []
    dict_leader = read_leaders(services.sheets, load_drive_config(services.drive, dp.id_config), rules, year_plan,
                               month_plan, l_date, d_member) if l_date else {}
    l_dict = [pairing_warnings(rules, d_change, d_member, d_roster),
              overlap_warnings(rules, d_change, d_member, d_roster,
                               _neighbor_roster(services, dp, year_plan, month_plan), dict_leader)]
    if rules.pairs or rules.data['mix'] or rules.hours or rules.weekend or rules.general['use_period']:
        d_cal, d_slot = read_slots(dp, rules)
        l_dict.append(company_warnings(RosterCheck(rules, year_plan, month_plan, d_cal, d_slot, d_member, prep_assign_previous(
            dp, year_plan, month_plan, quiet=True)), d_change, d_roster))
    return {seat: '。'.join(d[seat] for d in l_dict if seat in d) for seat in dict.fromkeys(seat for d in l_dict for seat in d)}


def _find_seat(row, d_roster, is_web):
    """The roster row a request is about: (its date_duty, None), (None, why there is none), or
    (None, None) if the roster already reflects it. A slot's doctors may have been listed in
    another order since the request, so a seat is found by who held it then."""
    d_slot = d_roster.loc[[slot_of(seat) == slot_of(row['date_duty']) for seat in d_roster['date_duty']]] if not pd.isna(row['duty']) else []
    if len(d_slot) == 0:
        return None, 'この日にこの業務の枠がありません'
    l_id = [None if pd.isna(i) else int(i) for i in d_slot['id_member']]
    id_new = None if pd.isna(row['id_member']) else int(row['id_member'])
    if is_web:
        id_from = None if pd.isna(row['id_member_from']) else int(row['id_member_from'])
        if id_from not in l_id:
            return (None, None) if id_new in l_id else (None, '申請後に担当者が変わっています')
    elif len(l_id) > 1:
        return None, '複数の先生が担当する枠のため、だれの交代か分かりません'
    else:
        id_from = l_id[0]
    if id_new == id_from:
        return None, None
    if id_new in l_id and id_new is not None:
        return None, 'すでにこの枠の担当です'
    return d_slot['date_duty'].tolist()[l_id.index(id_from)], None


def check_replacement(config, year_plan, month_plan, d_request=None):
    """The swap requests for this month not applied yet, one row per seat -- the latest request
    wins. L_COL_REQUEST's columns plus id_member/name_jpn (new doctor), name_jpn_src (current
    doctor), ok (can be applied), note (why not, or what applying does), pair (the same text for the two
    rows of an exchange, which only go together; '' otherwise). d_request:
    read_replacement_requests()'s result, to read the requests once for several months."""
    services = get_services(config, SCOPE_DRIVE_FORMS)
    dp = prep_drive_paths(config, services, year_plan, month_plan, prefix_dir='', make_data_dir=False)
    d_roster = read_roster(services.drive, dp.id_month)
    rules = month_rules(dp)

    d_member = read_csv(services.drive, dp.id_month, 'member.csv')
    dict_name = dict(zip(d_member['id_member'], d_member['name_jpn']))
    dict_id = {str(n).replace('　', ' '): i for n, i in zip(d_member['name_jpn_full'], d_member['id_member'])}
    dict_holder = dict(zip(d_roster['date_duty'], d_roster['id_member']))

    d_replace = read_replacement_requests(config, [(year_plan, month_plan)]) if d_request is None else d_request
    d_replace = d_replace[(d_replace['year'] == year_plan) & (d_replace['month'] == month_plan)].copy()
    d_replace['name_jpn_full'] = d_replace['name_jpn_full'].fillna('').astype(str).str.strip().str.replace('　', ' ')
    # Latest request per seat wins, whichever way it came in
    d_replace = d_replace.drop_duplicates(subset=['date_duty'], keep='last')

    l_row, set_applied = [], set()
    for _, row in d_replace.iterrows():
        row = row.to_dict()
        row['pair'] = '' if not row['link'] else '{}/{}/{}'.format(row['requester'], row['timestamp'], '/'.join(sorted([row['date_duty'], row['link']])))
        is_web = row['source'] == 'web'
        row['id_member'] = row['id_member_web'] if is_web else dict_id.get(row['name_jpn_full'], np.nan)
        row['id_member'] = np.nan if pd.isna(row['id_member']) else float(row['id_member'])
        row['name_jpn'] = dict_name.get(row['id_member'], np.nan)
        row['ok'], row['note'], row['name_jpn_src'] = True, '', np.nan
        seat, problem = _find_seat(row, d_roster, is_web)
        holder = dict_holder.get(seat or row['date_duty'], np.nan)
        if not pd.isna(holder):
            row['name_jpn_src'] = dict_name.get(holder, str(int(holder)))
        if row['name_jpn_full'] and pd.isna(row['name_jpn']) and not (problem and holder is np.nan):
            row['ok'], row['note'] = False, '名簿にない名前です: ' + row['name_jpn_full']
        elif problem:
            row['ok'], row['note'] = False, problem
        elif seat is None:
            set_applied.add(row['pair'])
            continue  # already applied
        else:
            row['date_duty'] = seat
            row['note'] = '担当なしにします' if pd.isna(row['id_member']) else ''
        l_row.append(row)

    # The two halves of an exchange are applied together or not at all
    for row in l_row:
        l_other = [other for other in l_row if other is not row and other['pair'] == row['pair']]
        if row['pair'] and row['ok'] and not any(other['ok'] for other in l_other) and not (not l_other and row['pair'] in set_applied):
            row['ok'], row['note'] = False, '交換するもう一方の枠（{}）を変更できません'.format(rules.slot_label(month_plan, slot_of(row['link']))) \
                if l_other else '交換するもう一方の枠（{}）に、別の申請があります'.format(rules.slot_label(month_plan, slot_of(row['link'])))
    for row in l_row:
        if row['ok']:
            row['note'] = '。'.join(text for text in (('{} との交換です'.format(rules.slot_label(month_plan, slot_of(row['link']))) if row['pair'] else ''),
                                                     DICT_CONSENT.get(row['consent'], ''), row['note']) if text)

    l_col = L_COL_REQUEST + ['id_member', 'name_jpn', 'name_jpn_src', 'ok', 'note', 'pair']
    d_replace_checked = pd.DataFrame(l_row, columns=l_col).reset_index(drop=True)

    dict_warning = _swap_warnings(services, dp, rules, year_plan, month_plan,
                                  d_replace_checked.loc[d_replace_checked['ok'] == True], d_member, d_roster)
    for idx, row in d_replace_checked.iterrows():
        warning = dict_warning.get(row['date_duty']) if row['ok'] else None
        if warning:
            d_replace_checked.loc[idx, 'note'] = '。'.join([t for t in [row['note'], warning] if t])
    print('{}年{}月: 未反映の交代 {} 件（うち適用できないもの {} 件）'.format(
        year_plan, month_plan, len(d_replace_checked), int((d_replace_checked['ok'] == False).sum())))
    return d_replace_checked


def check_swap_rules(config, year_plan, month_plan, d_replace_checked):
    """Warnings (_swap_warnings) for applying exactly these swaps: ['7/14 当直: ...', ...]."""
    services = get_services(config, SCOPE_DRIVE_FORMS)
    dp = prep_drive_paths(config, services, year_plan, month_plan, prefix_dir='', make_data_dir=False)
    d_member = read_csv(services.drive, dp.id_month, 'member.csv')
    rules = month_rules(dp)
    return _format_warnings(rules, month_plan, _swap_warnings(
        services, dp, rules, year_plan, month_plan, d_replace_checked, d_member, read_roster(services.drive, dp.id_month)))


def _format_warnings(rules, month_plan, dict_warning):
    return ['{}: {}'.format(rules.slot_label(month_plan, seat), text) for seat, text in dict_warning.items()]


def _read_limits(service_drive, id_month):
    """lim_hard.csv as written by the 割当 step: cells '[1, 3]' as [1.0, 3.0]."""
    d_lim = read_member_keyed_csv(service_drive, id_month, 'lim_hard.csv')
    return d_lim.applymap(lambda cell: [float(x) for x in str(cell)[1:-1].split(',')])


def replace_assignment(config, year_plan, month_plan, d_replace_checked=None):
    """Apply swaps (rows of check_replacement's result that are ok) to the month's roster, and work
    out its counts and scores anew. Without any: just the latter."""
    services = get_services(config, SCOPE_DRIVE_FORMS)
    dp = prep_drive_paths(config, services, year_plan, month_plan, prefix_dir='rplc')
    rules = month_rules(dp)
    d_member = read_csv(services.drive, dp.id_month, 'member.csv')
    d_member['name_jpn_full'] = d_member['name_jpn_full'].str.replace('　', ' ')
    d_roster = read_roster(services.drive, dp.id_month)

    if d_replace_checked is not None:
        if 'ok' in d_replace_checked.columns:
            d_replace_checked = d_replace_checked.loc[d_replace_checked['ok'] == True]
        for warning in _format_warnings(rules, month_plan, _swap_warnings(
                services, dp, rules, year_plan, month_plan, d_replace_checked, d_member, d_roster)):
            print('[注意] ' + warning)
        for _, row in d_replace_checked.iterrows():
            d_roster.loc[d_roster['date_duty'] == row['date_duty'], ['id_member', 'status']] = [
                row['id_member'], 'unnecessary' if np.isnan(row['id_member']) else 'assigned']

    rewrite_roster(services, dp, rules, year_plan, month_plan, d_roster, '交代を適用', d_member, utc_now_iso())
    print('完了しました。')


def rewrite_roster(services, dp, rules, year_plan, month_plan, d_roster, what, d_member=None, changed_at=None, event='replaced'):
    """Make d_roster the month's roster: save it with its counts and scores worked out anew. what: for
    the list of versions (script/versions.py). changed_at: script/swap.py::build_swap_spec. event: what the
    progress panel takes it for, a change ('replaced') or a new roster ('assigned')."""
    d_member = read_csv(services.drive, dp.id_month, 'member.csv') if d_member is None else d_member
    d_cal, d_slot = read_slots(dp, rules)
    d_score_past = read_csv(services.drive, dp.id_month, 'score_past.csv')
    if not set(rules.axes) <= set(d_score_past.columns):   # the rules have a new axis since
        d_score_past = past_score(dp, [int(i) for i in d_member['id_member']], rules, year_plan, month_plan)
    save_results(dp, rules, d_roster, d_slot, d_cal, d_member, read_member_matrix_csv(services.drive, dp.id_month, 'availability.csv'),
                 read_member_keyed_csv(services.drive, dp.id_month, 'lim_exact.csv'), _read_limits(services.drive, dp.id_month), d_score_past)
    release_manual_assign(services.drive, dp.id_month, d_roster)
    write_note(dp, what)
    mark_progress(services.drive, dp.id_month, event)
    publish_swap(services, dp, year_plan, month_plan, changed_at=changed_at)
