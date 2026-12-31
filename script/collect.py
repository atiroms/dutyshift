
import base64
from email.mime.text import MIMEText
import numpy as np, pandas as pd
import datetime
from script.helper import read_form_response, read_member, load_email_template, load_drive_config, duty_jpn_labels
from script.check import check_availability_duty, check_availability_member
from script.parameter import str_email_button_html, dict_duty_info
from script.drive_io import (
    get_services, prep_drive_paths, read_csv, write_csv, read_json, check_form_exists, find_file_id,
    SCOPE_DRIVE_FORMS_GMAIL, n_retry_api,
)
from script.progress import format_local
from script.form import form_filename
from script.webform import (
    read_webform_spec, read_webform_responses, read_webform_tokens, draft_personal_emails, member_url, norm_id_member, survey_base_url,
    set_webform_closed, FILENAME_INDEX,
)

# Form-answer text -> availability code, shared by both places below that turn a raw response
# column into 0/1/2 (the weekly-pattern grid and the per-date-override grid parse the same three
# choices -- see script/form.py::l_availability_choice).
_DICT_AVAILABILITY_CODE = {'不可': 0, '可': 1, '希望': 2}

def _set_survey_closed(services, id_config, year_plan, month_plan, spec_webform, path_form, close):
    """Close (or reopen) this month's survey, whichever kind "Ask" made."""
    state = '締め切りました' if close else '受付中にしました'
    if spec_webform is not None:
        changed = set_webform_closed(services.drive, id_config, year_plan, month_plan, close)
        print('回答の受付を' + state + '。' if changed else ('回答の受付はすでに' + ('締切済みです。' if close else '受付中です。')))
        return
    id_form = check_form_exists(services.drive, path_form)
    services.forms.forms().setPublishSettings(formId=id_form, body={
        "publishSettings": {"publishState": {"isPublished": True, "isAcceptingResponses": not close}},
        "updateMask": "publishState",
    }).execute(num_retries=n_retry_api)
    print('Google Form の回答受付を' + state + '。')


def _form_path(year_plan, month_plan):
    # Matches the "dutyshift/result/<year>/<month>/form_<yyyymm>" convention prepare_form
    # creates the form under.
    return ('/dutyshift/result/' + str(year_plan) + '/' + str(month_plan).zfill(2) + '/'
            + form_filename(year_plan, month_plan))


def _which_survey(services, dp, year_plan, month_plan):
    """(spec_webform or None, path_form) -- which survey "Ask" made for this month. The web app
    leaves webform.json in the month folder, the Google Form mode a form_<yyyymm> form. Both at
    once is ambiguous, neither means there is nothing to read: both raise."""
    spec_webform = read_webform_spec(services.drive, dp.id_month)
    has_form = find_file_id(services.drive, dp.id_month, form_filename(year_plan, month_plan)) is not None
    if spec_webform is not None and has_form:
        raise RuntimeError(
            'This month has both a web-app survey (webform.json) and a Google Form (' + form_filename(year_plan, month_plan)
            + ') in its Drive folder -- trash the one not in use, then try again.')
    if spec_webform is None and not has_form:
        raise RuntimeError('この月の希望調査はまだ公開されていません（「調査」タブで公開します）。')
    return spec_webform, _form_path(year_plan, month_plan)


def _read_responses(services, dp, year_plan, month_plan, dict_jpnday):
    """Every response so far, whichever survey: (spec_webform, path_form, d_member, d_cal_duty,
    d_head, d_availability) -- d_head/d_availability row-aligned, one row per response (a
    Google Form may hold several per doctor; the web app holds each doctor's latest), d_head
    with a unixtime column added."""
    d_member = read_member(services.drive, services.sheets, dp.id_config, year_plan, month_plan)
    d_cal_duty = read_csv(services.drive, dp.id_month, 'duty.csv')
    spec_webform, path_form = _which_survey(services, dp, year_plan, month_plan)
    if spec_webform is not None:
        d_head, d_availability = read_webform_responses(services.drive, dp.id_month, d_cal_duty, d_member)
    else:
        d_head, d_availability = _parse_form_responses(services, path_form, d_cal_duty, dict_jpnday)
    d_head['unixtime'] = d_head['timestamp'].apply(
        lambda x: datetime.datetime.strptime(x, '%Y-%m-%dT%H:%M:%S.%fZ').timestamp())
    return spec_webform, path_form, d_member, d_cal_duty, d_head, d_availability


def _targets(spec_webform, d_member):
    """The doctors this month's survey asks: the web app's spec members, or (Google Form) every
    active doctor. DataFrame id_member/name_jpn_full/email."""
    d = d_member.loc[d_member['active'] == True, ['id_member', 'name_jpn_full', 'email']].copy()
    if spec_webform is not None:
        set_id = {norm_id_member(m['id_member']) for m in spec_webform['members']}
        d = d.loc[d['id_member'].map(norm_id_member).isin(set_id), :]
    return d.reset_index(drop=True)


def _is_open(services, dp, year_plan, month_plan, spec_webform, path_form):
    if spec_webform is not None:
        index = read_json(services.drive, dp.id_config, FILENAME_INDEX, default=None) or {}
        l_month = index.get('months', [])
        ym = '{:04d}{:02d}'.format(year_plan, month_plan)
        entry = next((m for m in l_month if m['ym'] == ym), None)
        return entry is not None and l_month[0]['ym'] == ym and not entry.get('closed_at')
    try:
        form = services.forms.forms().get(formId=check_form_exists(services.drive, path_form)).execute(num_retries=n_retry_api)
        return bool(form.get('publishSettings', {}).get('publishState', {}).get('isAcceptingResponses'))
    except Exception:
        return None


def _load_deadline(service_drive, id_month):
    return (read_json(service_drive, id_month, 'deadline.json', default=None) or {}).get('str_deadline')


def survey_status(config, year_plan, month_plan, dict_jpnday):
    """Read-only: who has answered so far. {'mode': 'webapp'|'form', 'is_open', 'deadline',
    'rows': [{'id_member', 'name', 'answered', 'submitted_at', 'n_want', 'n_ng', 'request'}],
    'n_target', 'n_answer'} -- one row per doctor the survey asks, latest answer each."""
    services = get_services(config, SCOPE_DRIVE_FORMS_GMAIL)
    dp = prep_drive_paths(config, services, year_plan, month_plan, prefix_dir='', make_data_dir=False)
    spec_webform, path_form, d_member, _, d_head, d_availability = _read_responses(services, dp, year_plan, month_plan, dict_jpnday)

    dict_latest = {}
    for i in d_head.sort_values('unixtime').index:
        dict_latest[d_head.loc[i, 'name_jpn_full']] = i
    l_row = []
    for _, member in _targets(spec_webform, d_member).iterrows():
        i = dict_latest.get(member['name_jpn_full'])
        row = {'id_member': norm_id_member(member['id_member']), 'name': member['name_jpn_full'], 'answered': i is not None,
               'submitted_at': '', 'n_want': None, 'n_ng': None, 'request': ''}
        if i is not None:
            values = d_availability.loc[i]
            request = d_head.loc[i, 'request']
            row.update(submitted_at=format_local(d_head.loc[i, 'timestamp']),
                       n_want=int((values == 2).sum()), n_ng=int((values == 0).sum()),
                       request='' if pd.isna(request) else str(request))
        l_row.append(row)
    n_answer = sum(r['answered'] for r in l_row)
    return {'mode': 'webapp' if spec_webform is not None else 'form',
            'is_open': _is_open(services, dp, year_plan, month_plan, spec_webform, path_form),
            'deadline': _load_deadline(services.drive, dp.id_month),
            'rows': l_row, 'n_target': len(l_row), 'n_answer': n_answer}


def set_survey_open(config, year_plan, month_plan, is_open):
    """Reopen (is_open=True) or close this month's survey without collecting."""
    services = get_services(config, SCOPE_DRIVE_FORMS_GMAIL)
    dp = prep_drive_paths(config, services, year_plan, month_plan, prefix_dir='', make_data_dir=False)
    spec_webform, path_form = _which_survey(services, dp, year_plan, month_plan)
    _set_survey_closed(services, dp.id_config, year_plan, month_plan, spec_webform, path_form, not is_open)


def draft_reminder(config, year_plan, month_plan, dict_jpnday):
    """Draft (never send) a reminder to the doctors who haven't answered yet: one personal draft
    each with their own URL (web app), or one Bcc'd draft (Google Form). Wording from
    dutyshift/template/reminder.json; deadline the one "Ask" saved. Leaves the survey as it is."""
    services = get_services(config, SCOPE_DRIVE_FORMS_GMAIL)
    dp = prep_drive_paths(config, services, year_plan, month_plan, prefix_dir='', make_data_dir=False)
    spec_webform, path_form, d_member, _, d_head, _ = _read_responses(services, dp, year_plan, month_plan, dict_jpnday)
    str_deadline = _load_deadline(services.drive, dp.id_month)
    if not str_deadline:
        raise RuntimeError('回答締切が記録されていません（「調査」タブで公開したときに保存されます）。')
    if _is_open(services, dp, year_plan, month_plan, spec_webform, path_form) is False:
        print('[注意] 回答の受付は締め切られています。リマインダーを送る前に、受付を再開してください。')

    set_answered = set(d_head['name_jpn_full'])
    d_missing = _targets(spec_webform, d_member)
    d_missing = d_missing.loc[~d_missing['name_jpn_full'].isin(set_answered), :]
    if len(d_missing) == 0:
        print('全員が回答済みです。リマインダーは作成しません。')
        return
    print('未回答:', ', '.join(d_missing['name_jpn_full']))
    id_template = dp.cache.get_or_create(services.drive, 'dutyshift/template')

    if spec_webform is not None:
        url_base = survey_base_url(load_drive_config(services.drive, dp.id_config))
        dict_token = read_webform_tokens(services.drive, dp.id_config)
        d_missing['token'] = d_missing['id_member'].map(norm_id_member).map(dict_token)
        l_name_no_url = d_missing.loc[d_missing['token'].isna(), 'name_jpn_full'].tolist()
        if l_name_no_url:
            print('[WARNING] No survey URL was issued to (re-run "Ask" to issue one):', ', '.join(l_name_no_url))
        d_missing = d_missing.loc[~d_missing['token'].isna(), :].copy()
        d_missing['name'] = d_missing['name_jpn_full']
        d_missing['url'] = [member_url(url_base, token) for token in d_missing['token']]
        draft_personal_emails(services, id_template, 'reminder', d_missing, str_deadline)
    else:
        l_mail_missing = [m for m in d_missing['email'].tolist() if isinstance(m, str) and m]
        id_form = check_form_exists(services.drive, path_form)
        str_responder_uri = services.forms.forms().get(formId=id_form).execute(num_retries=n_retry_api).get('responderUri')
        dict_email = load_email_template(services.drive, id_template, 'reminder')
        str_button = str_email_button_html.format(url=str_responder_uri, label=dict_email['button_label'])
        str_body = dict_email['body'].format(button=str_button, deadline=str_deadline)
        message = MIMEText(str_body, 'html')
        message['bcc'] = ', '.join(l_mail_missing)
        message['subject'] = dict_email['subject'].format(deadline=str_deadline)
        str_raw = base64.urlsafe_b64encode(message.as_bytes()).decode()
        services.gmail.users().drafts().create(userId='me', body={'message': {'raw': str_raw}}).execute()
        print('リマインダーの下書きを作成しました（宛先 {} 名、Bcc、未送信）。'.format(len(l_mail_missing)))
    print('Done')


def collect_availability(config, year_plan, month_plan, dict_jpnday):
    """Close the survey, then read its answers into availability.csv & co. Closing first makes
    what's collected final: nobody can change an answer afterwards and believe it counts.
    set_survey_open(..., True) reopens it if needed (e.g. to take a late answer, then collect
    again)."""
    print('[1/3] 回答の受付を締め切っています...')
    services = get_services(config, SCOPE_DRIVE_FORMS_GMAIL)
    dp = prep_drive_paths(config, services, year_plan, month_plan, prefix_dir='clct')
    spec_webform, path_form = _which_survey(services, dp, year_plan, month_plan)
    _set_survey_closed(services, dp.id_config, year_plan, month_plan, spec_webform, path_form, True)

    print('[2/3] 回答を読み込んでいます...')
    spec_webform, path_form, d_member, d_cal_duty, d_availability_head, d_availability = \
        _read_responses(services, dp, year_plan, month_plan, dict_jpnday)
    dict_l_availability = dict.fromkeys(d_availability.columns)

    # Check missing members
    l_member_ans = list(set(d_availability_head['name_jpn_full'].tolist()))
    l_member_missing = [m for m in _targets(spec_webform, d_member)['name_jpn_full'] if m not in l_member_ans]
    str_member_missing = ', '.join(l_member_missing)
    l_mail_missing = d_member[d_member['name_jpn_full'].isin(l_member_missing)]['email'].tolist()
    str_mail_missing = ', '.join(str(m) for m in l_mail_missing)

    # Concatenate
    d_availability = pd.concat([d_availability_head, d_availability], axis=1)
    d_availability = pd.merge(d_availability, d_member[['name_jpn_full', 'id_member']], on='name_jpn_full')

    # Pick up newest of each member
    l_id_member = sorted(list(set(d_availability['id_member'].tolist())))
    l_d_availability = []
    for id_member in l_id_member:
        d_availability_temp = d_availability[d_availability['id_member'] == id_member]
        d_availability_temp = d_availability_temp.sort_values(by=['unixtime'], ascending=False)
        d_availability_temp = d_availability_temp.iloc[0]
        l_d_availability.append(d_availability_temp)
    d_availability = pd.DataFrame(l_d_availability)

    # Index
    d_availability.index = d_availability['id_member'].tolist()
    d_info = d_availability[['id_member','name_jpn_full','designation','assign_twice', 'request']].copy()
    d_availability = d_availability[['id_member','name_jpn_full'] + list(dict_l_availability.keys())]

    # Print missing
    if len(l_member_missing) > 0:
        print('未回答のまま締め切った先生:', str_member_missing)

    # Print info
    d_info_print = d_info.loc[~d_info['request'].isna(), :]
    if len(d_info_print) > 0:
        print('Requests:')
        for index, row in d_info_print.iterrows():
            print(row['name_jpn_full'], row['request'])

    # Print designation inconsistency
    for member in d_info['id_member'].tolist():
        designation_form = d_info.loc[d_info['id_member'] == member, 'designation'].tolist()[0]
        if ~np.isnan(designation_form):
            designation_src = d_member.loc[d_member['id_member'] == member, 'designation'].tolist()[0]
            if designation_form != designation_src:
                print('Inconsistent designation status, ID:', member, designation_form, designation_src)

    d_availability.set_index('id_member', inplace=True)
    d_availability.drop(['name_jpn_full'], axis=1, inplace=True)
    d_availability = d_availability.T

    d_availability.columns = [int(col) for col in d_availability.columns]

    # ECT: only its candidates' answers count, and a candidate whose page had no ECT slots (made
    # one after the survey was published) is unavailable -- said out loud, since they couldn't
    # have answered.
    has_ect = 'ect' in d_cal_duty['duty'].tolist()
    if has_ect:
        l_date_duty_ect = [date_duty for date_duty in d_availability.index if date_duty.endswith('_ect')]
        dict_ect = {int(i): name for i, name in d_member.loc[d_member['ect_subleader'] == True, ['id_member', 'name_jpn_full']].to_numpy()}
        d_availability.loc[l_date_duty_ect, [i for i in d_availability.columns if i not in dict_ect]] = np.nan
        l_no_ect = [i for i in d_availability.columns if i in dict_ect and d_availability.loc[l_date_duty_ect, i].isna().any()]
        if l_no_ect:
            print('[注意] ECT当番の回答がないため、その枠を「不可」として扱う先生:', ', '.join(dict_ect[i] for i in l_no_ect))

    # Ratio of available members
    d_availability_ratio = pd.DataFrame(index=d_availability.index, columns=['total','available','ratio'])
    d_availability_ratio['total'] = d_availability.count(axis=1)
    d_availability_ratio['available'] = d_availability.replace(2,1).sum(axis=1)
    d_availability_ratio['ratio'] = d_availability_ratio['available'] / d_availability_ratio['total']

    d_date_duty = read_csv(services.drive, dp.id_month, 'date_duty.csv')
    d_availability.fillna(0, inplace=True)
    if not has_ect:
        # The survey didn't ask about ECT (Google Form, or a web-app month from before it did):
        # take the same day's 'am' answer.
        l_date_ect = d_date_duty.loc[d_date_duty['duty'] == 'ect', 'date'].tolist()
        d_availability_ect = d_availability.loc[[str(date_ect) + '_am' for date_ect in l_date_ect], :]
        d_availability_ect.index = ([str(date_ect) + '_ect' for date_ect in l_date_ect])
        d_availability = pd.concat([d_availability, d_availability_ect], axis=0)
    d_availability = d_availability.loc[d_date_duty['date_duty'], :]
    l_member = [col for col in d_availability.columns.to_list() if col != 'date_duty']
    d_availability = d_availability[l_member]

    # Availability per duty and availability per member
    d_availability_duty = check_availability_duty(d_member, d_availability)
    d_availability_member = check_availability_member(d_member, d_availability)

    print('[3/3] 結果を保存しています...')
    for id_folder in dp.l_id_write:
        write_csv(services.drive, id_folder, 'availability.csv', d_availability, index=True)
        write_csv(services.drive, id_folder, 'availability_ratio.csv', d_availability_ratio, index=True)
        write_csv(services.drive, id_folder, 'info.csv', d_info, index=False)
        write_csv(services.drive, id_folder, 'member.csv', d_member, index=False)
        write_csv(services.drive, id_folder, 'availability_duty.csv', d_availability_duty, index=True)
        write_csv(services.drive, id_folder, 'availability_member.csv', d_availability_member, index=False)

    print('Done')
    return str_member_missing, str_mail_missing, d_availability, d_info, d_member


def _parse_form_responses(services, path_form, d_cal_duty, dict_jpnday):
    """Google Form responses as (d_head, d_availability), row-aligned, one row per response:
    d_head has name_jpn_full/timestamp/designation/assign_twice/request, d_availability one
    0/1/2/NaN column per date_duty (weekly pattern applied, then per-date answers on top).
    script/webform.py::read_webform_responses returns the same shape for the web app."""
    dict_duty_jpn = duty_jpn_labels(dict_duty_info)
    d_availability_src = read_form_response(services, path_form)
    l_col = d_availability_src.columns.tolist()

    # Collect weekly pattern
    dict_l_weekly = {}
    for key_day, item_day in dict_jpnday.items():
        for key_duty, item_duty in dict_duty_jpn.items():
            col_dayduty = item_day + '　' + item_duty
            l_col_dayduty = [idx_col for idx_col, col in enumerate(l_col) if ('[' + col_dayduty + ']') in col]
            if len(l_col_dayduty) > 0:
                s_availability = pd.Series(np.nan, index=d_availability_src.index)
                for idx_col in l_col_dayduty:
                    # combine_first keeps s_availability wherever this column's answer isn't one
                    # of 不可/可/希望 (e.g. left blank), overwriting it only where recognized --
                    # same as the old per-cell if/elif it replaces.
                    s_availability = d_availability_src.iloc[:, idx_col].map(_DICT_AVAILABILITY_CODE).combine_first(s_availability)
                dict_l_weekly[str(key_day) + '_' + key_duty] = s_availability.tolist()
    d_weekly = pd.DataFrame(dict_l_weekly)

    # Apply weekly pattern to list of date_duty
    dict_l_availability = {}
    for _, row in d_cal_duty.iterrows(): # Iterate over date_duty's
        title_date_duty = row['title_date_duty']
        date_duty = str(row['date']) + '_' + row['duty']
        #l_col_date_duty = [idx_col for col in l_col if ('[' + title_date_duty + ']') in col]
        l_col_date_duty = [idx_col for idx_col, col in enumerate(l_col) if ('[' + title_date_duty + ']') in col]
        day = row['wday']
        duty = row['duty']
        holiday_wday = row['holiday_wday']
        # Apply weekly pattern
        if not holiday_wday:
            s_availability = d_weekly[str(day) + '_' + duty]
        else:
            s_availability = pd.Series(np.nan, index=d_availability_src.index)
        # Apply irregular pattern (an explicit per-date override wins over the weekly pattern
        # wherever it's answered -- see the combine_first comment above)
        for idx_col in l_col_date_duty: # Iterate over columns of specific date_duty in columns of d_availability_src
            s_availability = d_availability_src.iloc[:, idx_col].map(_DICT_AVAILABILITY_CODE).combine_first(s_availability)
        dict_l_availability[date_duty] = s_availability.tolist()

    d_availability = pd.DataFrame(dict_l_availability)

    d_availability_head = d_availability_src[['お名前（敬称略）', 'Timestamp']].copy()
    d_availability_head.columns = ['name_jpn_full', 'timestamp']

    # Designation
    l_designation = [np.nan] * d_availability_src.shape[0]
    for idx_col in [idx_col for idx_col, col in enumerate(l_col) if '指定医' in col]:
        l_designation_src = d_availability_src.iloc[:, idx_col].tolist()
        for idx, designation_src in enumerate(l_designation_src):
            if designation_src == '指定医':
                l_designation[idx] = True
            elif designation_src == '非指定医':
                l_designation[idx] = False
    d_availability_head['designation'] = l_designation

    # Two assignments per month
    l_assign_twice = [np.nan] * d_availability_src.shape[0]
    col = [col for col in l_col if '月2回' in col][0]
    l_assign_twice_src = d_availability_src[col].tolist()
    for idx, assign_twice_src in enumerate(l_assign_twice_src):
        if assign_twice_src == '可':
            l_assign_twice[idx] = True
        elif assign_twice_src == '不可':
            l_assign_twice[idx] = False
    d_availability_head['assign_twice'] = l_assign_twice

    # Request
    col = [col for col in l_col if 'ご要望' in col][0]
    l_request = d_availability_src[col].tolist()
    d_availability_head['request'] = l_request

    return d_availability_head, d_availability
