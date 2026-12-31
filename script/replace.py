
import calendar
import numpy as np, pandas as pd
from script.helper import read_form_response, convert_assignment, load_drive_config
from script.drive_io import (
    get_services, prep_drive_paths, read_csv, write_csv, read_member_matrix_csv, read_member_keyed_csv,
    resolve_folder_id, find_file_id, list_month_folders, month_folder_path, SCOPE_DRIVE_FORMS,
)
from script.swap import read_swap_requests, publish_swap, pairing_warnings, overlap_warnings, utc_now_iso, DICT_DUTY_JPN
from script.ect_leader import read_ect_leaders
from script.progress import mark_progress


PATH_REPLACE_FORM = '/dutyshift/result/replacement/replacement'
DICT_REPLACE_DUTY = {'午前日直': 'am', '午後日直': 'pm', '休日日直': 'day', '当直': 'night', '日直オンコール': 'ocday',
                     '当直オンコール': 'ocnight', 'ECT当番': 'ect'}


L_COL_REQUEST = ['ymd', 'year', 'month', 'date', 'duty', 'duty_label', 'name_jpn_full', 'timestamp',
                 'source', 'id_member_web', 'id_member_from', 'requester', 'comment']


def _read_form_requests(services):
    """Every answer to the standing swap-request Google Form, in L_COL_REQUEST's columns."""
    d_replace = read_form_response(services, PATH_REPLACE_FORM)
    d_replace = d_replace[['Timestamp', '交代する日付', '交代する業務', '交代後の担当者（敬称略）']]
    d_replace.columns = ['timestamp', 'ymd', 'duty_label', 'name_jpn_full']
    d_replace = d_replace.assign(**{part: [int(ymd.split('-')[i]) for ymd in d_replace['ymd']]
                                    for i, part in enumerate(['year', 'month', 'date'])},
                                 duty=d_replace['duty_label'].map(DICT_REPLACE_DUTY), source='form',
                                 id_member_web=np.nan, id_member_from=np.nan, requester='', comment='')
    return d_replace[L_COL_REQUEST]


def read_replacement_requests(config, l_month):
    """Every swap request, oldest first (L_COL_REQUEST's columns): from the doctors' personal
    pages, for l_month's (year, month)s (script/swap.py), and from the standing Google Form (not
    month-specific) for as long as config.json has a url_replace_form. name_jpn_full: the
    requested new doctor; blank = leave the slot empty."""
    services = get_services(config, SCOPE_DRIVE_FORMS)
    l_frame = []
    id_config = resolve_folder_id(services.drive, 'dutyshift/config')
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
    """{date_duty: id_member} of the last day of the month before and the 1st of the month after,
    numbered on from this month (0, and this month's length + 1); whichever have a roster."""
    n_day = calendar.monthrange(year_plan, month_plan)[1]
    prev = (year_plan, month_plan - 1) if month_plan > 1 else (year_plan - 1, 12)
    following = (year_plan, month_plan + 1) if month_plan < 12 else (year_plan + 1, 1)
    l_folder = list_month_folders(services.drive, dp.id_root)
    roster = {}
    for (year, month), date, date_here in [(prev, calendar.monthrange(*prev)[1], 0), (following, 1, n_day + 1)]:
        if '{}{:02d}'.format(year, month) not in l_folder:
            continue
        id_month = resolve_folder_id(services.drive, month_folder_path(year, month))
        if find_file_id(services.drive, id_month, 'assign_date_duty.csv') is None:
            continue
        d = read_csv(services.drive, id_month, 'assign_date_duty.csv')
        d = d.loc[(d['date'] == date) & ~d['id_member'].isna()]
        roster.update({'{}_{}'.format(date_here, duty): int(i) for duty, i in zip(d['duty'], d['id_member'])})
    return roster


def _swap_warnings(services, dp, year_plan, month_plan, d_change, d_member, d_assign_date_duty):
    """{date_duty: text}: what applying d_change does to the on-call pairing, and which of the
    optimizer's rules it breaks. Only ever a warning: the operator decides."""
    if len(d_change) == 0:
        return {}
    l_date_ect = [int(d) for d in d_change.loc[d_change['duty'] == 'ect', 'date']]
    dict_ect_leader = read_ect_leaders(services.sheets, load_drive_config(services.drive, dp.id_config), year_plan,
                                       month_plan, l_date_ect, d_member) if l_date_ect else {}
    l_dict = [pairing_warnings(d_change, d_member, d_assign_date_duty),
              overlap_warnings(d_change, d_member, d_assign_date_duty,
                               _neighbor_roster(services, dp, year_plan, month_plan), dict_ect_leader)]
    return {dd: '。'.join(d[dd] for d in l_dict if dd in d) for dd in dict.fromkeys(dd for d in l_dict for dd in d)}


def check_replacement(config, year_plan, month_plan, d_request=None):
    """The swap requests for this month not applied yet, one row per (date, duty) -- the
    latest request wins. L_COL_REQUEST's columns plus id_member/name_jpn (new doctor),
    name_jpn_src (current doctor), ok (can be applied), note (why not, or what applying does).
    d_request: read_replacement_requests()'s result, to read the requests once for several
    months."""
    services = get_services(config, SCOPE_DRIVE_FORMS)
    dp = prep_drive_paths(config, services, year_plan, month_plan, prefix_dir='', make_data_dir=False)

    d_member = read_csv(services.drive, dp.id_month, 'member.csv')
    dict_name = dict(zip(d_member['id_member'], d_member['name_jpn']))
    dict_id = {str(n).replace('　', ' '): i for n, i in zip(d_member['name_jpn_full'], d_member['id_member'])}
    d_assign_date_duty = read_csv(services.drive, dp.id_month, 'assign_date_duty.csv')

    d_replace = read_replacement_requests(config, [(year_plan, month_plan)]) if d_request is None else d_request
    d_replace = d_replace[(d_replace['year'] == year_plan) & (d_replace['month'] == month_plan)].copy()
    d_replace['name_jpn_full'] = d_replace['name_jpn_full'].fillna('').astype(str).str.strip().str.replace('　', ' ')
    # Latest request per slot wins, whichever way it came in
    d_replace['slot'] = d_replace['duty'].fillna(d_replace['duty_label'])
    d_replace = d_replace.drop_duplicates(subset=['ymd', 'slot'], keep='last').drop(columns='slot')

    l_row = []
    for _, row in d_replace.iterrows():
        row = row.to_dict()
        is_web = row['source'] == 'web'
        row['id_member'] = row['id_member_web'] if is_web else dict_id.get(row['name_jpn_full'], np.nan)
        row['id_member'] = np.nan if pd.isna(row['id_member']) else float(row['id_member'])
        row['name_jpn'] = dict_name.get(row['id_member'], np.nan)
        row['ok'], row['note'], row['name_jpn_src'] = True, '', np.nan
        d_slot = d_assign_date_duty.loc[(d_assign_date_duty['date'] == row['date']) & (d_assign_date_duty['duty'] == row['duty'])]
        if pd.isna(row['duty']) or len(d_slot) == 0:
            row['ok'], row['note'] = False, 'この日にこの業務の枠がありません'
            l_row.append(row)
            continue
        id_member_src = d_slot['id_member'].tolist()[0]
        if not np.isnan(id_member_src):
            row['name_jpn_src'] = dict_name[id_member_src]
        if row['name_jpn_full'] and pd.isna(row['name_jpn']):
            row['ok'], row['note'] = False, '名簿にない名前です: ' + row['name_jpn_full']
        elif row['id_member'] == id_member_src or (pd.isna(row['id_member']) and np.isnan(id_member_src)):
            continue  # already applied
        elif is_web and not (row['id_member_from'] == id_member_src
                             or (pd.isna(row['id_member_from']) and np.isnan(id_member_src))):
            row['ok'], row['note'] = False, '申請後に担当者が変わっています'
        elif pd.isna(row['id_member']):
            row['note'] = '担当なしにします'
        l_row.append(row)

    l_col = L_COL_REQUEST + ['id_member', 'name_jpn', 'name_jpn_src', 'ok', 'note']
    d_replace_checked = pd.DataFrame(l_row, columns=l_col).reset_index(drop=True)

    dict_warning = _swap_warnings(services, dp, year_plan, month_plan,
                                  d_replace_checked.loc[d_replace_checked['ok'] == True], d_member, d_assign_date_duty)
    for idx, row in d_replace_checked.iterrows():
        warning = dict_warning.get('{}_{}'.format(row['date'], row['duty'])) if row['ok'] else None
        if warning:
            d_replace_checked.loc[idx, 'note'] = '。'.join([t for t in [row['note'], warning] if t])
    print('{}年{}月: 未反映の交代 {} 件（うち適用できないもの {} 件）'.format(
        year_plan, month_plan, len(d_replace_checked), int((d_replace_checked['ok'] == False).sum())))
    return d_replace_checked


def check_swap_rules(config, year_plan, month_plan, d_replace_checked):
    """Warnings (on-call pairing, duties too close, ECT当番) for applying exactly these swaps: ['7/14 当直: ...', ...]."""
    services = get_services(config, SCOPE_DRIVE_FORMS)
    dp = prep_drive_paths(config, services, year_plan, month_plan, prefix_dir='', make_data_dir=False)
    d_member = read_csv(services.drive, dp.id_month, 'member.csv')
    d_assign_date_duty = read_csv(services.drive, dp.id_month, 'assign_date_duty.csv')
    return _format_warnings(month_plan, _swap_warnings(services, dp, year_plan, month_plan, d_replace_checked, d_member, d_assign_date_duty))


def _format_warnings(month_plan, dict_warning):
    return ['{}/{} {}: {}'.format(month_plan, dd.split('_')[0], DICT_DUTY_JPN[dd.split('_')[1]], text)
            for dd, text in dict_warning.items()]


def replace_assignment(config, year_plan, month_plan, dict_score_duty, d_replace_checked=None):
    services = get_services(config, SCOPE_DRIVE_FORMS)
    dp = prep_drive_paths(config, services, year_plan, month_plan, prefix_dir='rplc')

    ###############################################################################
    # Replace data
    # update d_assign_duty according to d_replace_checked
    ###############################################################################

    # OPTIONAL: specify which replacement to execute
    #li_replace = [0, 1]
    #d_replace_checked = d_replace_checked.loc[li_replace, :]

    d_member = read_csv(services.drive, dp.id_month, 'member.csv')
    d_member['name_jpn_full'] = d_member['name_jpn_full'].str.replace('　',' ')
    d_assign_date_duty = read_csv(services.drive, dp.id_month, 'assign_date_duty.csv')

    if d_replace_checked is not None:
        if 'ok' in d_replace_checked.columns:
            d_replace_checked = d_replace_checked.loc[d_replace_checked['ok'] == True]
        for warning in _format_warnings(month_plan, _swap_warnings(
                services, dp, year_plan, month_plan, d_replace_checked, d_member, d_assign_date_duty)):
            print('[注意] ' + warning)
        for id, row in d_replace_checked.iterrows():
            if np.isnan(row['id_member']):
                d_assign_date_duty.loc[(d_assign_date_duty['date'] == row['date']) & (d_assign_date_duty['duty'] == row['duty']), ['id_member', 'status']] = [row['id_member'], 'unnecessary']
            else:
                d_assign_date_duty.loc[(d_assign_date_duty['date'] == row['date']) & (d_assign_date_duty['duty'] == row['duty']), ['id_member', 'status']] = [row['id_member'], 'assigned']

    d_availability_noskip = read_member_matrix_csv(services.drive, dp.id_month, 'availability.csv')
    d_date_duty = read_csv(services.drive, dp.id_month, 'date_duty.csv')
    d_lim_exact = read_member_keyed_csv(services.drive, dp.id_month, 'lim_exact.csv')
    d_lim_hard = read_member_keyed_csv(services.drive, dp.id_month, 'lim_hard.csv')
    for index in d_lim_hard.index:
        for col in d_lim_hard.columns:
            src = d_lim_hard.loc[index, col]
            src_min = float(src[1:-1].split(', ')[0])
            src_max = float(src[1:-1].split(', ')[1])
            dst = [src_min, src_max]
            d_lim_hard.loc[index, col] = dst

    for id_folder in dp.l_id_write:
        write_csv(services.drive, id_folder, 'assign_date_duty.csv', d_assign_date_duty, index=False)

    d_cal = read_csv(services.drive, dp.id_month, 'calendar.csv')

    d_assign, d_assign_date_print, d_assign_member, d_deviation, d_deviation_summary, d_score_current, d_score_total, d_score_print =\
        convert_assignment(dp, d_assign_date_duty, d_availability_noskip,
                        d_member, d_date_duty, d_cal, dict_score_duty, d_lim_exact, d_lim_hard)

    mark_progress(services.drive, dp.id_month, 'replaced')
    publish_swap(services, dp, year_plan, month_plan, changed_at=utc_now_iso())
    print('Done')
    return d_assign, d_assign_date_print, d_assign_member, d_deviation, d_deviation_summary, d_score_current, d_score_total, d_score_print
