
"""The 回答状況 step: who has answered the survey, reminders, closing it, and turning the answers into
the availability matrix the optimizer works from (availability.csv: one row per slot, one column
per doctor, 0 不可 / 0.5 できれば避けたい, where the rules ask about it / 1 可 / 2 希望). Reads either survey script/form.py makes."""
import base64
from email.mime.text import MIMEText
import numpy as np, pandas as pd
from script.helper import read_form_response, read_member, active_members, load_email_template, load_drive_config
from script.check import check_availability_duty, check_availability_member
from script.parameter import str_email_button_html, dict_jpnday
from script.drive_io import (
    get_services, prep_drive_paths, read_csv, write_csv, read_json, check_form_exists, find_file_id, month_folder_path,
    SCOPE_DRIVE_FORMS_GMAIL, n_retry_api,
)
from script.progress import format_local
from script.form import form_filename, weekly_label
from script.rules import month_rules, as_flag
from script.webform import (
    read_webform_spec, read_webform_responses, read_webform_tokens, draft_personal_emails, member_url, norm_id_member, survey_base_url,
    read_pin_members, set_webform_closed, FILENAME_INDEX,
)

# Form-answer text -> availability code, shared by both places below that turn a raw response
# column into 0/1/2 (the weekly-pattern grid and the per-date-override grid parse the same three
# choices -- see script/form.py::availability_choices).
_DICT_AVAILABILITY_CODE = {'不可': 0, 'できれば避けたい': 0.5, '可': 1, '希望': 2}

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
    return month_folder_path(year_plan, month_plan) + '/' + form_filename(year_plan, month_plan)


def _which_survey(services, dp, year_plan, month_plan):
    """(spec_webform or None, path_form) -- which survey "Ask" made for this month. The web app
    leaves webform.json in the month folder, the Google Form mode a form_<yyyymm> form. Both at
    once is ambiguous, neither means there is nothing to read: both raise."""
    spec_webform = read_webform_spec(services.drive, dp.id_month)
    has_form = find_file_id(services.drive, dp.id_month, form_filename(year_plan, month_plan)) is not None
    if spec_webform is not None and has_form:
        raise RuntimeError(
            'この月のフォルダに、個人ページの調査（webform.json）と Google Form（' + form_filename(year_plan, month_plan)
            + '）の両方があります。使わないほうを Drive で削除してから、もう一度実行してください。')
    if spec_webform is None and not has_form:
        raise RuntimeError('この月の希望調査はまだ公開されていません（「調査」タブで公開します）。')
    return spec_webform, _form_path(year_plan, month_plan)


def _read_responses(services, dp, rules, year_plan, month_plan):
    """Every response so far, whichever survey: (spec_webform, path_form, d_member, d_cal_duty,
    d_head, d_availability) -- d_head/d_availability row-aligned, one row per response (a
    Google Form may hold several per doctor; the web app holds each doctor's latest), d_head
    with a unixtime column added."""
    spec_webform, path_form = _which_survey(services, dp, year_plan, month_plan)
    d_member = read_member(services.drive, services.sheets, dp.id_config, year_plan, month_plan, rules)
    d_cal_duty = read_csv(services.drive, dp.id_month, 'duty.csv')
    if spec_webform is not None:
        d_head, d_availability = read_webform_responses(services.drive, dp.id_month, d_cal_duty, d_member, rules)
    else:
        d_head, d_availability = _parse_form_responses(services, path_form, d_cal_duty, rules)
    d_head['unixtime'] = [pd.Timestamp(t).timestamp() for t in d_head['timestamp']]
    return spec_webform, path_form, d_member, d_cal_duty, d_head, d_availability


def _targets(spec_webform, d_member):
    """The doctors this month's survey asks: the web app's spec members, or (Google Form) every
    active doctor. DataFrame id_member/name_jpn_full/email."""
    d = active_members(d_member)[['id_member', 'name_jpn_full', 'email']]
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


def survey_status(config, year_plan, month_plan):
    """Read-only: who has answered so far. {'mode': 'webapp'|'form', 'is_open', 'deadline',
    'rows': [{'id_member', 'name', 'answered', 'submitted_at', 'n_want', 'n_ng', 'request', 'url', 'has_pin'}],
    'n_target', 'n_answer', 'title', 'n_reluctant'} -- one row per doctor the survey asks, latest answer each.
    url: their own page (None for a Google Form)."""
    services = get_services(config, SCOPE_DRIVE_FORMS_GMAIL)
    dp = prep_drive_paths(config, services, year_plan, month_plan, prefix_dir='', make_data_dir=False)
    rules = month_rules(dp)
    spec_webform, path_form, d_member, _, d_head, d_availability = _read_responses(services, dp, rules, year_plan, month_plan)
    dict_url, set_pin = {}, set()
    if spec_webform is not None:
        dict_config = load_drive_config(services.drive, dp.id_config)
        if dict_config.get('url_page') or dict_config.get('url_webapp'):
            dict_url = {i: member_url(survey_base_url(dict_config), token)
                        for i, token in read_webform_tokens(services.drive, dp.id_config).items()}
        set_pin = read_pin_members(services.drive, dp.id_config)

    dict_latest = {}
    for i in d_head.sort_values('unixtime').index:
        dict_latest[d_head.loc[i, 'name_jpn_full']] = i
    l_row = []
    for _, member in _targets(spec_webform, d_member).iterrows():
        i = dict_latest.get(member['name_jpn_full'])
        row = {'id_member': norm_id_member(member['id_member']), 'name': member['name_jpn_full'], 'answered': i is not None,
               'submitted_at': '', 'n_want': None, 'n_ng': None, 'n_reluctant': None, 'request': '',
               'url': dict_url.get(norm_id_member(member['id_member'])), 'has_pin': norm_id_member(member['id_member']) in set_pin}
        if i is not None:
            values = d_availability.loc[i]
            request = d_head.loc[i, 'request']
            row.update(submitted_at=format_local(d_head.loc[i, 'timestamp']),
                       n_want=int((values == 2).sum()), n_ng=int((values == 0).sum()), n_reluctant=int((values == 0.5).sum()),
                       request='' if pd.isna(request) else str(request))
        l_row.append(row)
    n_answer = sum(r['answered'] for r in l_row)
    return {'mode': 'webapp' if spec_webform is not None else 'form',
            'is_open': _is_open(services, dp, year_plan, month_plan, spec_webform, path_form),
            'deadline': _load_deadline(services.drive, dp.id_month),
            'rows': l_row, 'n_target': len(l_row), 'n_answer': n_answer, 'ask_reluctant': rules.general['ask_reluctant'],
            'title': '{}年{}月 {}'.format(year_plan, month_plan, rules.general['survey_name'])}


def set_survey_open(config, year_plan, month_plan, is_open):
    """Reopen (is_open=True) or close this month's survey without collecting."""
    services = get_services(config, SCOPE_DRIVE_FORMS_GMAIL)
    dp = prep_drive_paths(config, services, year_plan, month_plan, prefix_dir='', make_data_dir=False)
    spec_webform, path_form = _which_survey(services, dp, year_plan, month_plan)
    _set_survey_closed(services, dp.id_config, year_plan, month_plan, spec_webform, path_form, not is_open)


def draft_reminder(config, year_plan, month_plan):
    """Draft (never send) a reminder to the doctors who haven't answered yet: one personal draft
    each with their own URL (web app), or one Bcc'd draft (Google Form). Wording from
    dutyshift/template/reminder.json; deadline the one "Ask" saved. Leaves the survey as it is."""
    services = get_services(config, SCOPE_DRIVE_FORMS_GMAIL)
    dp = prep_drive_paths(config, services, year_plan, month_plan, prefix_dir='', make_data_dir=False)
    spec_webform, path_form, d_member, _, d_head, _ = _read_responses(services, dp, month_rules(dp), year_plan, month_plan)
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
    dict_field = {'deadline': str_deadline, 'year': year_plan, 'month': month_plan}

    if spec_webform is not None:
        url_base = survey_base_url(load_drive_config(services.drive, dp.id_config))
        dict_token = read_webform_tokens(services.drive, dp.id_config)
        d_missing['token'] = d_missing['id_member'].map(norm_id_member).map(dict_token)
        l_name_no_url = d_missing.loc[d_missing['token'].isna(), 'name_jpn_full'].tolist()
        if l_name_no_url:
            print('[注意] 個人ページの URL がない先生（「調査」タブで公開し直すと発行されます）: ' + '、'.join(l_name_no_url))
        d_missing = d_missing.loc[~d_missing['token'].isna(), :].copy()
        d_missing['name'] = d_missing['name_jpn_full']
        d_missing['url'] = [member_url(url_base, token) for token in d_missing['token']]
        draft_personal_emails(services, dp.id_template, 'reminder', d_missing, **dict_field)
    else:
        l_mail_missing = [m for m in d_missing['email'] if m]
        if not l_mail_missing:
            print('未回答の先生のメールアドレスがないため、リマインダーは作成しません。')
            return
        id_form = check_form_exists(services.drive, path_form)
        str_responder_uri = services.forms.forms().get(formId=id_form).execute(num_retries=n_retry_api).get('responderUri')
        dict_email = load_email_template(services.drive, dp.id_template, 'reminder')
        str_button = str_email_button_html.format(url=str_responder_uri, label=dict_email['button_label'])
        str_body = dict_email['body'].format(button=str_button, **dict_field)
        message = MIMEText(str_body, 'html')
        message['bcc'] = ', '.join(l_mail_missing)
        message['subject'] = dict_email['subject'].format(**dict_field)
        str_raw = base64.urlsafe_b64encode(message.as_bytes()).decode()
        services.gmail.users().drafts().create(userId='me', body={'message': {'raw': str_raw}}).execute()
        print('リマインダーの下書きを作成しました（宛先 {} 名、Bcc、未送信）。'.format(len(l_mail_missing)))
    print('完了しました。')


def collect_availability(config, year_plan, month_plan):
    """Close the survey, then read its answers into availability.csv & co. Closing first makes
    what's collected final: nobody can change an answer afterwards and believe it counts.
    set_survey_open(..., True) reopens it if needed (e.g. to take a late answer, then collect
    again)."""
    print('[1/3] 回答の受付を締め切っています...')
    services = get_services(config, SCOPE_DRIVE_FORMS_GMAIL)
    dp = prep_drive_paths(config, services, year_plan, month_plan, prefix_dir='clct')
    rules = month_rules(dp)
    spec_webform, path_form = _which_survey(services, dp, year_plan, month_plan)
    _set_survey_closed(services, dp.id_config, year_plan, month_plan, spec_webform, path_form, True)

    print('[2/3] 回答を読み込んでいます...')
    spec_webform, path_form, d_member, d_cal_duty, d_head, d_answer = _read_responses(services, dp, rules, year_plan, month_plan)
    l_missing = [name for name in _targets(spec_webform, d_member)['name_jpn_full'] if name not in set(d_head['name_jpn_full'])]
    if l_missing:
        print('未回答のまま締め切った先生: ' + '、'.join(l_missing))

    # Each doctor's latest answer. info.csv: what they answered besides the calendar;
    # d_availability: one row per slot asked about, one column per doctor, NaN where there is no
    # answer
    dict_id = dict(zip(d_member['name_jpn_full'], d_member['id_member']))
    d_head = d_head.assign(id_member=d_head['name_jpn_full'].map(dict_id)).dropna(subset=['id_member'])
    d_head = d_head.sort_values('unixtime', kind='stable').drop_duplicates('id_member', keep='last').sort_values('id_member')
    d_info = d_head[['id_member', 'name_jpn_full'] + list(rules.questions) + ['request']].astype({'id_member': int}).reset_index(drop=True)
    d_availability = d_answer.loc[d_head.index].T
    d_availability.columns = d_info['id_member'].tolist()

    d_request = d_info.loc[~d_info['request'].isna()]
    if len(d_request):
        print('ご意見・ご要望:')
        for name, request in zip(d_request['name_jpn_full'], d_request['request']):
            print('  {}: {}'.format(name, request))
    dict_row = {int(m['id_member']): m for _, m in d_member.iterrows()}
    for key in (k for k in rules.questions if k in rules.qualification):   # asked about, and in the roster too
        q = rules.questions[key]
        for id_member, answer in zip(d_info['id_member'], d_info[key]):
            if not pd.isna(answer) and bool(answer) != as_flag(dict_row[id_member][key]):
                print('[確認] {} の「{}」が、回答では「{}」、名簿では「{}」です（割当には名簿を使います）。'.format(
                    dict_row[id_member]['name_jpn_full'], q['label'], *[q['yes'] if flag else q['no'] for flag in (answer, not answer)]))

    # Only answers about duties a doctor may take as the roster is now count: a Google Form asks by
    # section, and a title or qualification may have changed since the web app's page was made
    dict_duty = {id_member: set(rules.member_duties(dict_row[id_member])) for id_member in d_availability.columns}
    d_slot = read_csv(services.drive, dp.id_month, 'date_duty.csv')
    l_asked = set(d_cal_duty['duty'])
    for duty in l_asked:
        l_key = [key for key in d_availability.index if key.endswith('_' + duty)]
        d_availability.loc[l_key, [m for m in d_availability.columns if duty not in dict_duty[m]]] = np.nan

    # Ratio of available members
    d_ratio = pd.DataFrame({'total': d_availability.count(axis=1), 'available': (d_availability > 0).sum(axis=1)})
    d_ratio['ratio'] = d_ratio['available'] / d_ratio['total']

    # Anything without an answer counts as 不可. That is normal for slots a doctor isn't asked about;
    # say so for the others: a page that didn't have the slot, say, because the doctor became a
    # candidate for the duty, or the survey was published again, after they answered.
    l_blank = [(m, duty) for m in d_availability.columns for duty in rules.sort_duties(dict_duty[m] & l_asked)
               if d_availability.loc[[key for key in d_availability.index if key.endswith('_' + duty)], m].isna().any()]
    if l_blank:
        print('[注意] 回答のない枠があり、その枠を「不可」として扱う先生: ' + '、'.join(
            '{}（{}）'.format(dict_row[m]['name_jpn_full'], '・'.join(rules.label[duty] for m_blank, duty in l_blank if m_blank == m))
            for m in dict.fromkeys(m for m, _ in l_blank)))
    d_availability = d_availability.fillna(0)

    # Duties the survey didn't ask about (Google Form, or a web-app month from before it did): the
    # answer for the duty they go by on the same day, e.g. 午前日直 for ECT当番
    l_copy, l_unknown = [], []
    for date, duty in zip(d_slot['date'], d_slot['duty']):
        source = '{}_{}'.format(date, rules.duty[duty]['form_same_as']) if duty in rules.duty and duty not in l_asked else None
        if source in d_availability.index:
            l_can = [duty in dict_duty[m] for m in d_availability.columns]
            l_copy.append(d_availability.loc[source].where(l_can, 0).rename('{}_{}'.format(date, duty)))
        elif source is not None:
            l_unknown.append(rules.slot_label(month_plan, '{}_{}'.format(date, duty)))
    if l_copy:
        d_availability = pd.concat([d_availability, pd.DataFrame(l_copy)])
    if l_unknown:
        print('[注意] 調査でたずねていないため、全員「不可」として扱う枠: ' + '、'.join(l_unknown))
    d_availability = d_availability.reindex(d_slot['date_duty']).fillna(0).rename_axis(None)

    print('[3/3] 結果を保存しています...')
    for id_folder in dp.l_id_write:
        write_csv(services.drive, id_folder, 'availability.csv', d_availability, index=True)
        write_csv(services.drive, id_folder, 'availability_ratio.csv', d_ratio, index=True)
        write_csv(services.drive, id_folder, 'info.csv', d_info, index=False)
        write_csv(services.drive, id_folder, 'member.csv', d_member, index=False)
        write_csv(services.drive, id_folder, 'availability_duty.csv', check_availability_duty(d_member, d_availability), index=True)
        write_csv(services.drive, id_folder, 'availability_member.csv', check_availability_member(d_member, d_availability), index=False)
    print('完了しました。')


def _parse_form_responses(services, path_form, d_cal_duty, rules):
    """Google Form responses as (d_head, d_availability), row-aligned, one row per response:
    d_head has name_jpn_full, timestamp, request and one True/False/NaN column per question,
    d_availability one 0/0.5/1/2/NaN column per date_duty (weekly pattern applied, then per-date
    answers on top). script/webform.py::read_webform_responses returns the same shape for the web
    app."""
    d_src = read_form_response(services, path_form)
    l_col = d_src.columns.tolist()

    def answers(match, dict_code):
        """One value per response: what it gave in any of the columns matching (every section of the
        form has its own), NaN if left blank."""
        s_value = pd.Series(np.nan, index=d_src.index, dtype=object)
        for idx_col in [idx_col for idx_col, col in enumerate(l_col) if match(col)]:
            # combine_first keeps s_value wherever this column's answer isn't one of dict_code's
            # (e.g. left blank), overwriting it only where recognized.
            s_value = d_src.iloc[:, idx_col].map(dict_code).combine_first(s_value)
        return s_value

    # A weekday's answer, then an explicit per-date one over it wherever there is one. The weekly
    # pattern doesn't cover weekday holidays.
    dict_weekly = {(wday, duty): answers(lambda col: '[' + weekly_label(rules, wday, duty) + ']' in col, _DICT_AVAILABILITY_CODE)
                   for wday in dict_jpnday for duty in rules.l_duty}
    dict_availability = {}
    for _, row in d_cal_duty.iterrows():
        s_value = answers(lambda col: '[' + row['title_date_duty'] + ']' in col, _DICT_AVAILABILITY_CODE)
        if not row['holiday_wday'] and (row['wday'], row['duty']) in dict_weekly:
            s_value = s_value.combine_first(dict_weekly[row['wday'], row['duty']])
        dict_availability['{}_{}'.format(row['date'], row['duty'])] = s_value.astype(float)
    d_availability = pd.DataFrame(dict_availability, index=d_src.index)

    d_head = d_src[['お名前（敬称略）', 'Timestamp']].copy()
    d_head.columns = ['name_jpn_full', 'timestamp']
    d_head['name_jpn_full'] = [str(name).replace('　', ' ') for name in d_head['name_jpn_full']]
    for key, q in rules.questions.items():
        d_head[key] = answers(lambda col: col == q['label'], {q['yes']: True, q['no']: False})
    d_head['request'] = d_src[[col for col in l_col if 'ご要望' in col][0]]
    return d_head, d_availability
