
import numpy as np, pandas as pd
from script.helper import read_form_response, convert_assignment
from script.drive_io import get_services, prep_drive_paths, read_csv, write_csv, read_member_matrix_csv, read_member_keyed_csv, SCOPE_DRIVE_FORMS
from script.progress import mark_progress


def _check_designation_pairing(d_replace_checked, d_member, d_assign_date_duty):
    """For each proposed day/night swap, check whether it still leaves exactly one designated
    physician (`指定医`, d_member['designation']) covering that duty between it and its on-call
    pair (ocday/ocnight) -- the invariant script/assign.py::optimize_assign enforces when a
    schedule is first built (see its l_designation constraint block), which a swap can silently
    break. Returns a list of warning strings; never raises, never blocks -- this whole subsystem
    is human-reviewed before a swap is applied (check_replacement's printed diff, then a
    deliberate call to replace_assignment), so surfacing the problem is the goal here, not
    rejecting the admin's decision.
    """
    l_warning = []
    for _, row in d_replace_checked.iterrows():
        duty = row['duty']
        if duty not in ('day', 'night'):
            continue
        date = row['date']
        id_member_new = row['id_member']
        id_member_src = d_assign_date_duty.loc[
            (d_assign_date_duty['date'] == date) & (d_assign_date_duty['duty'] == duty), 'id_member'].tolist()[0]
        if np.isnan(id_member_new) or np.isnan(id_member_src):
            continue  # slot being cleared, or was unassigned -- no designation comparison to make

        designation_src = bool(d_member.loc[d_member['id_member'] == id_member_src, 'designation'].tolist()[0])
        designation_new = bool(d_member.loc[d_member['id_member'] == id_member_new, 'designation'].tolist()[0])
        if designation_src == designation_new:
            continue  # unchanged -- the pairing invariant a swap could break is unaffected

        date_duty = str(date) + '_' + duty
        date_duty_oc = str(date) + '_oc' + duty
        d_row_oc = d_assign_date_duty.loc[d_assign_date_duty['date_duty'] == date_duty_oc]
        if len(d_row_oc) == 0:
            continue  # no oc pairing exists structurally for this date -- nothing to reconcile

        id_member_oc = d_row_oc['id_member'].iloc[0]
        # An oc slot with nobody assigned is normal (optimize_assign only needs it filled when
        # the day/night doctor ISN'T designated) -- but that means "nobody assigned" must count
        # as "not designated" here, not be skipped, or the riskiest case (a swap makes the
        # day/night doctor non-designated, and oc has nobody because it was never needed before)
        # would be silently missed.
        if np.isnan(id_member_oc):
            designation_oc = False
            name_oc = 'nobody currently assigned'
        else:
            designation_oc = bool(d_member.loc[d_member['id_member'] == id_member_oc, 'designation'].tolist()[0])
            name_oc = d_member.loc[d_member['id_member'] == id_member_oc, 'name_jpn'].tolist()[0]
        name_new = d_member.loc[d_member['id_member'] == id_member_new, 'name_jpn'].tolist()[0]

        if not designation_new and not designation_oc:
            l_warning.append(
                '[WARNING] ' + date_duty + ': swapping to ' + name_new + ' (non-designated) leaves NO designated '
                'physician covering this slot -- its on-call pair ' + date_duty_oc + ' is ' + name_oc +
                '. Consider also assigning/swapping ' + date_duty_oc + '.')
        elif designation_new and designation_oc:
            l_warning.append(
                '[WARNING] ' + date_duty + ': swapping to ' + name_new + ' (designated) means BOTH this and its '
                'on-call pair ' + date_duty_oc + ' (' + name_oc + ', also designated) are now designated -- '
                'redundant; consider reviewing ' + date_duty_oc + '.')
    return l_warning


PATH_REPLACE_FORM = '/dutyshift/result/replacement/replacement'
DICT_REPLACE_DUTY = {'午前日直': 'am', '午後日直': 'pm', '休日日直': 'day', '当直': 'night', '日直オンコール': 'ocday',
                     '当直オンコール': 'ocnight', 'ECT当番': 'ect'}


def read_replacement_requests(config):
    """Every answer to the standing shift-swap request form (not month-specific), oldest first:
    ymd/year/month/date/duty/duty_label/name_jpn_full (the requested new doctor; blank = leave
    the slot empty)."""
    services = get_services(config, SCOPE_DRIVE_FORMS)
    d_replace = read_form_response(services, PATH_REPLACE_FORM)
    d_replace = d_replace.sort_values(by='Timestamp')
    d_replace = d_replace[['交代する日付', '交代する業務', '交代後の担当者（敬称略）']]
    d_replace = d_replace.rename(columns={'交代する日付': 'ymd', '交代する業務': 'duty_label', '交代後の担当者（敬称略）': 'name_jpn_full'})
    d_replace['year'] = [int(ymd.split('-')[0]) for ymd in d_replace['ymd']]
    d_replace['month'] = [int(ymd.split('-')[1]) for ymd in d_replace['ymd']]
    d_replace['date'] = [int(ymd.split('-')[2]) for ymd in d_replace['ymd']]
    d_replace['duty'] = d_replace['duty_label'].map(DICT_REPLACE_DUTY)
    return d_replace.reset_index(drop=True)


def check_replacement(config, year_plan, month_plan, d_request=None):
    """The swap requests for this month not applied yet, one row per (date, duty) -- the
    latest request wins. Columns: ymd/year/month/date/duty/duty_label/name_jpn_full/id_member/
    name_jpn (new doctor), name_jpn_src (current doctor), ok (can be applied), note (why not,
    or what applying does). d_request: read_replacement_requests()'s result, to read the form
    once for several months."""
    services = get_services(config, SCOPE_DRIVE_FORMS)
    dp = prep_drive_paths(config, services, year_plan, month_plan, prefix_dir='', make_data_dir=False)

    d_member = read_csv(services.drive, dp.id_month, 'member.csv')
    d_member['name_jpn_full'] = d_member['name_jpn_full'].str.replace('　', ' ')
    d_assign_date_duty = read_csv(services.drive, dp.id_month, 'assign_date_duty.csv')

    d_replace = read_replacement_requests(config) if d_request is None else d_request
    d_replace = d_replace[(d_replace['year'] == year_plan) & (d_replace['month'] == month_plan)].copy()
    d_replace['name_jpn_full'] = d_replace['name_jpn_full'].fillna('').astype(str).str.strip().str.replace('　', ' ')
    # Latest request per (date, duty) wins
    d_replace = d_replace.drop_duplicates(subset=['ymd', 'duty_label'], keep='last')
    d_replace = pd.merge(d_replace, d_member[['name_jpn_full', 'id_member', 'name', 'name_jpn']], on='name_jpn_full', how='left')

    l_row = []
    for _, row in d_replace.iterrows():
        row = row.to_dict()
        row['ok'], row['note'], row['name_jpn_src'] = True, '', np.nan
        d_slot = d_assign_date_duty.loc[(d_assign_date_duty['date'] == row['date']) & (d_assign_date_duty['duty'] == row['duty'])]
        if pd.isna(row['duty']) or len(d_slot) == 0:
            row['ok'], row['note'] = False, 'この日にこの業務の枠がありません'
            l_row.append(row)
            continue
        id_member_src = d_slot['id_member'].tolist()[0]
        if not np.isnan(id_member_src):
            row['name_jpn_src'] = d_member.loc[d_member['id_member'] == id_member_src, 'name_jpn'].tolist()[0]
        if row['name_jpn_full'] and pd.isna(row['id_member']):
            row['ok'], row['note'] = False, '名簿にない名前です: ' + row['name_jpn_full']
        elif row['id_member'] == id_member_src or (pd.isna(row['id_member']) and np.isnan(id_member_src)):
            continue  # already applied
        elif pd.isna(row['id_member']):
            row['note'] = '担当なしにします'
        l_row.append(row)

    l_col = list(d_replace.columns) + ['name_jpn_src', 'ok', 'note']
    d_replace_checked = pd.DataFrame(l_row, columns=l_col).reset_index(drop=True)

    d_ok = d_replace_checked.loc[d_replace_checked['ok'] == True]
    for warning in _check_designation_pairing(d_ok, d_member, d_assign_date_duty):
        print(warning)
        date_duty = warning.split(' ')[1].rstrip(':')
        for idx in d_replace_checked.index:
            if str(d_replace_checked.loc[idx, 'date']) + '_' + str(d_replace_checked.loc[idx, 'duty']) == date_duty:
                d_replace_checked.loc[idx, 'note'] = (d_replace_checked.loc[idx, 'note'] + ' ' if d_replace_checked.loc[idx, 'note'] else '') \
                    + '指定医の組み合わせを確認してください'
    print('{}年{}月: 未反映の交代 {} 件（うち適用できないもの {} 件）'.format(
        year_plan, month_plan, len(d_replace_checked), int((d_replace_checked['ok'] == False).sum())))
    return d_replace_checked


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
        for warning in _check_designation_pairing(d_replace_checked, d_member, d_assign_date_duty):
            print(warning)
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
    print('Done')
    return d_assign, d_assign_date_print, d_assign_member, d_deviation, d_deviation_summary, d_score_current, d_score_total, d_score_print
