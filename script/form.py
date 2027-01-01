"""The 調査 step: work out which duties the month has, publish the availability survey -- as the web
app's personal pages (script/webform.py) or as a Google Form, built here -- and draft the
announcement email(s). Duties, titles, sections and questions are the department's rules
(script/rules.py); publishing also fixes them for the month (its own rules.json)."""
import base64, traceback
from email.mime.text import MIMEText
import pandas as pd
from script.helper import (
    prep_calendar, generate_request_update_name_choices, generate_request_update_section_nav,
    member_sheet_name, read_member, active_members, load_drive_config, load_email_template,
)
from script.parameter import str_email_button_html, dict_jpnday
from script.drive_io import (
    get_services, prep_drive_paths, write_csv, write_json, find_file_id, list_gsheet_tabs, SCOPE_DRIVE_FORMS_GMAIL,
    n_retry_api,
)
from script.rules import HOLIDAY, month_rules, save_month_rules, validate
from script.webform import publish_webform, read_webform_spec, draft_personal_emails, survey_base_url

# Grid column choices, shared by every availability grid this module creates (weekly-pattern,
# holiday, and per-date-override grids alike) -- matches what script/collect.py parses
# ('不可'/'できれば避けたい'/'可'/'希望' -> 0/0.5/1/2).
def availability_choices(rules):
    return ['不可'] + (['できれば避けたい'] if rules.general['ask_reluctant'] else []) + ['可', '希望']


def form_filename(year_plan, month_plan):
    """Drive file name of a month's Google Form, inside that month's folder."""
    return 'form_' + str(year_plan) + str(month_plan).zfill(2)


def duty_table(rules, d_cal, d_slot, mode):
    """duty.csv: the slots the survey asks about, in date order -- date, wday, duty, holiday_wday (a
    holiday that isn't off every week), title_date_duty ("8/11(火・祝)当直"). A Google Form can only ask
    by title, so there duties with a form_same_as (ones for particular doctors) are left out;
    script/collect.py tells that by their absence from this file."""
    dict_day = {int(day['date']): day for _, day in d_cal.iterrows()}
    l_row = []
    for date, day in dict_day.items():
        for duty in rules.sort_duties(d_slot.loc[d_slot['date'] == date, 'duty'].tolist()):
            if mode == 'webapp' or not rules.duty[duty]['form_same_as']:
                l_row.append([date, int(day['wday']), duty, rules.day_kind(day['wday'], day['holiday']) == HOLIDAY,
                              day['title_date'] + rules.label[duty]])
    return pd.DataFrame(l_row, columns=['date', 'wday', 'duty', 'holiday_wday', 'title_date_duty'])


def weekly_rows(rules, l_duty):
    """What a Google Form section's weekly-pattern grid asks: [(wday, duty)] of these duties on the
    weekdays they are regularly held."""
    return [(wday, duty) for wday in dict_jpnday for duty in l_duty if rules.staff(duty, wday, False)]


def weekly_label(rules, wday, duty):
    """Its row title, e.g. '月　当直'."""
    return dict_jpnday[wday] + '　' + rules.label[duty]


def prepare_form(config, year_plan, month_plan, l_holiday, dict_date, str_deadline=None, mode='webapp'):
    """Build this month's availability survey and draft the announcement email(s).

    l_holiday: the month's holidays (days off every week needn't be in it). dict_date: {duty: days
    it is held on}, for the duties whose days are confirmed by hand; the others follow the rules.
    mode='webapp': publish webform.json for the Apps Script web app (script/webform.py) and draft
    one personal email per doctor carrying their own URL. mode='form': create a Google Form and
    draft one Bcc'd email to every active doctor (the original flow)."""
    if mode not in ('webapp', 'form'):
        raise ValueError("mode must be 'webapp' or 'form', got " + repr(mode))

    print('[1/3] 日程と枠を準備しています...')
    services = get_services(config, SCOPE_DRIVE_FORMS_GMAIL)
    dp = prep_drive_paths(config, services, year_plan, month_plan, prefix_dir='form')
    rules = month_rules(dp, publish=True)
    l_error = [text for level, text in validate(rules.data) if level == 'error']
    if l_error:
        raise RuntimeError('設定に誤りがあるため、調査を公開できません。「設定」タブで直してください。\n' + '\n'.join(l_error))

    # This month's config/member tab must already exist: the "名簿" tab (script/roster.py::
    # prepare_roster) creates it from the previous month and checks it, so new or departing
    # doctors can be fixed *before* the survey decides who gets asked. Ask no longer copies it
    # forward itself -- that left no moment to edit the roster before it was used.
    name_tab = member_sheet_name(year_plan, month_plan)
    if name_tab not in list_gsheet_tabs(services.sheets, services.drive, dp.id_config, 'member'):
        raise RuntimeError('名簿に ' + name_tab + ' タブがありません。先に「名簿」タブで名簿を用意してください。')
    d_member = read_member(services.drive, services.sheets, dp.id_config, year_plan, month_plan, rules)

    # From here on the month goes by these rules, whatever happens to the standard ones
    for id_folder in dp.l_id_write:
        save_month_rules(services.drive, id_folder, rules.data, rules.month_only)
    d_cal, d_slot = prep_calendar(dp, rules, l_holiday, dict_date, year_plan, month_plan)
    d_cal_duty = duty_table(rules, d_cal, d_slot, mode)
    # The same, per title: what its doctors are asked on weekday holidays and on other days
    dict_l_form = {}
    for title in rules.title:
        d_title = d_cal_duty.loc[d_cal_duty['duty'].isin(rules.section_duties([title]))]
        for suffix, d in (('_holiday', d_title.loc[d_title['holiday_wday']]), ('_others', d_title.loc[~d_title['holiday_wday']])):
            if len(d) > 0:
                dict_l_form[title + suffix] = pd.Series(d['title_date_duty'].tolist())
    for id_folder in dp.l_id_write:
        write_csv(services.drive, id_folder, 'duty.csv', d_cal_duty, index=False)
        write_csv(services.drive, id_folder, 'form.csv', pd.DataFrame(dict_l_form), index=False)

    print('[2/3] ' + ('個人ページを公開しています...' if mode == 'webapp' else 'Google Form を作成しています...'))
    if mode == 'webapp':
        if find_file_id(services.drive, dp.id_month, form_filename(year_plan, month_plan)):
            print('[注意] この月には Google Form もあります。使わないほうを Drive で削除してください（どちらの回答を読むか決められません）。')
        url_base = survey_base_url(load_drive_config(services.drive, dp.id_config))
        _, d_link = publish_webform(services, dp, rules, url_base, year_plan, month_plan,
                                    d_cal, d_cal_duty, d_member, str_deadline)
    else:
        if read_webform_spec(services.drive, dp.id_month) is not None:
            print('[注意] この月には個人ページの調査（webform.json）もあります。使わないほうを Drive で削除してください（どちらの回答を読むか決められません）。')
        str_responder_uri = _create_google_form(services, dp, rules, year_plan, month_plan, d_cal_duty, d_member)
    # For the reminder and the 回答状況 tab (script/collect.py)
    if str_deadline:
        write_json(services.drive, dp.id_month, 'deadline.json', {'str_deadline': str_deadline})

    ###############################################################################
    # Draft (never send) a notification email to active doctors. Best-effort and isolated from
    # everything above -- a Gmail error here (e.g. an insufficient-scope error) must not turn an
    # otherwise-successful form creation into a reported failure.
    ###############################################################################
    print('[3/3] 案内メールの下書きを作成しています...')
    dict_field = {'deadline': str_deadline, 'year': year_plan, 'month': month_plan}
    try:
        if not str_deadline:
            print('回答締切がないため、案内メールは作成しません。')
        elif mode == 'webapp':
            draft_personal_emails(services, dp.id_template, 'announce', d_link, **dict_field)
        else:
            d_active = active_members(d_member)
            l_email_active = [email for email in d_active['email'] if email]
            if len(l_email_active) < len(d_active):
                print('[注意] メールアドレスがないため、宛先に入れなかった先生: ' + '、'.join(d_active.loc[d_active['email'] == '', 'name_jpn_full']))

            if len(l_email_active) == 0:
                print('メールアドレスのある先生がいないため、案内メールは作成しません。')
            else:
                dict_email = load_email_template(services.drive, dp.id_template, 'announce')
                str_button = str_email_button_html.format(url=str_responder_uri, label=dict_email['button_label'])
                str_body = dict_email['body'].format(button=str_button, **dict_field)
                message = MIMEText(str_body, 'html')
                message['bcc'] = ', '.join(l_email_active)
                message['subject'] = dict_email['subject'].format(**dict_field)
                str_raw = base64.urlsafe_b64encode(message.as_bytes()).decode()
                services.gmail.users().drafts().create(userId='me', body={'message': {'raw': str_raw}}).execute()
                print('案内メールの下書きを作成しました（宛先 {} 名、Bcc、未送信）。'.format(len(l_email_active)))
    except Exception:
        print('[注意] 案内メールの下書きを作成できませんでした:')
        print(traceback.format_exc())

    print('完了しました。')


def _create_google_form(services, dp, rules, year_plan, month_plan, d_cal_duty, d_member):
    """Create, build and publish this month's Google Form (mode='form' of prepare_form). Returns
    its responder URL."""
    str_title = '{}年{}月{}'.format(year_plan, month_plan, rules.general['survey_name'])
    str_documenttitle = form_filename(year_plan, month_plan)

    # The form is *copied* from a template form on Drive (dutyshift/config/config.json's
    # id_template_form) instead of being created by forms.create, purely to inherit one setting
    # the API can't touch: "回答のコピーを回答者に送信" (send responders a copy of their response).
    # Forms API v1's FormSettings exposes only quizSettings/emailCollectionType, so that setting
    # can neither be written nor read back through the API -- it's enabled by hand once, on the
    # template, and every month's copy carries it over. Everything else about the form is still
    # built from scratch by the batchUpdate passes below, so the template must be an *empty*
    # form (settings only, no items): each item below is created at an explicit location.index,
    # which pre-existing template items would shift.
    id_template_form = load_drive_config(services.drive, dp.id_config).get('id_template_form')
    if not id_template_form:
        raise RuntimeError(
            'Drive の config/config.json に id_template_form がありません。空の Google Form を作り、'
            '「設定 > 回答 > 回答のコピーを回答者に送信」を「常に送信」にして、そのファイル ID を書いてください。')

    # Checked on the template rather than on the copy so an unusable template fails before
    # leaving a half-built form behind in this month's Drive folder.
    n_item_template = len(services.forms.forms().get(formId=id_template_form).execute(num_retries=n_retry_api).get('items', []))
    if n_item_template > 0:
        raise ValueError('ひな形の Google Form（id_template_form）に質問が {} 件あります。質問のない空のフォームにしてください。'.format(n_item_template))

    # Unlike forms.create, a Drive copy can place the file straight into this month's live Drive
    # folder (dp.id_month, "dutyshift/result/<year>/<month>/"), and sets documentTitle (a Form's
    # Drive file name) in the same call. The respondent-facing info.title/description are the
    # template's until the batchUpdate below overwrites them.
    id_form = services.drive.files().copy(
        fileId=id_template_form,
        body={'name': str_documenttitle, 'parents': [dp.id_month]},
        fields='id').execute()['id']

    # ---- Pass 1: create every item -----------------------------------------------------------
    l_request1 = [
        {"updateSettings": {"settings": {"emailCollectionType": "RESPONDER_INPUT"},
                            "updateMask": "emailCollectionType"}},
        {"updateFormInfo": {"info": {"title": str_title, "description": rules.general['form_note']},
                            "updateMask": "title,description"}},
    ]
    dict_reqidx = {}  # semantic key -> index into l_request1, to read the matching reply back
    n_item = [0]       # running item location.index (list so the closure below can mutate it)

    def add_item(key, item):
        dict_reqidx[key] = len(l_request1)
        l_request1.append({"createItem": {"item": item, "location": {"index": n_item[0]}}})
        n_item[0] += 1

    def choice_item(title, choice_type, l_option, required=True):
        return {"title": title, "questionItem": {"question": {
            "required": required,
            "choiceQuestion": {"type": choice_type, "options": [{"value": v} for v in l_option]},
        }}}

    def grid_item(title, l_row, required=True):
        return {"title": title, "questionGroupItem": {
            "questions": [{"required": required, "rowQuestion": {"title": row}} for row in l_row],
            "grid": {"columns": {"type": "RADIO",
                                 "options": [{"value": v} for v in availability_choices(rules)]}},
        }}

    # Name dropdown -- placeholder options for now; script/helper.py::generate_request_update_name_choices
    # replaces them with this month's active roster in pass 2, once every section's item id (each
    # option's goToSectionId target) is known.
    add_item('name', choice_item('お名前（敬称略）', 'DROP_DOWN', ['(準備中)']))

    set_asked = set(d_cal_duty['duty'])
    for str_section, l_title_section in rules.sections:
        add_item(('section', str_section), {"title": str_section, "pageBreakItem": {}})

        for question in rules.section_questions(l_title_section):
            add_item(('question', str_section, question['key']),
                     choice_item(question['label'], 'RADIO', [question['yes'], question['no']]))

        l_duty_section = rules.sort_duties({duty for title in l_title_section for duty in rules.title[title]['duties']
                                            if not rules.duty[duty]['form_same_as']})
        l_weekly = weekly_rows(rules, l_duty_section)
        if l_weekly:
            add_item(('weekly', str_section), grid_item('週間パターン', [weekly_label(rules, wday, duty) for wday, duty in l_weekly]))

        # What the weekly pattern can't tell: weekday holidays, and duties on days picked by hand
        d_section = d_cal_duty.loc[d_cal_duty['duty'].isin(set_asked & set(l_duty_section))]
        is_special = [bool(holiday) or (wday, duty) not in l_weekly
                      for holiday, wday, duty in zip(d_section['holiday_wday'], d_section['wday'], d_section['duty'])]
        l_row_special = [title for title, special in zip(d_section['title_date_duty'], is_special) if special]
        if l_row_special:
            add_item(('holiday', str_section), grid_item('祝日' if d_section.loc[is_special, 'holiday_wday'].all() else '祝日など', l_row_special))

        l_row_others = [title for title, special in zip(d_section['title_date_duty'], is_special) if not special]
        if l_row_others:
            # Unlike the weekly-pattern/holiday grids, rows here are optional: a doctor is only
            # expected to fill one in when their availability for that specific date deviates
            # from their weekly pattern, not for every date in the month. An unanswered row comes
            # back blank from the Forms API, which script/collect.py's grid parsing already
            # treats as "no override" (NaN) -- same as any other unmatched/blank cell there.
            add_item(('others', str_section), grid_item('日付ごとの指定', l_row_others, required=False))

        # Forms has no "after this section, go to X" setting independent of a choice question's
        # option -- this required single-choice question is the only way to send every
        # respondent straight to the closing survey section instead of falling through into the
        # next section. Its one option's goToSectionId is filled in during pass 2.
        add_item(('confirm', str_section),
                 choice_item('以上で入力は完了です。「次へ」を選択して送信ページへ進んでください。', 'RADIO', ['次へ']))

    add_item('survey_pagebreak', {"title": "アンケート",
                                  "description": "今後の改善のためにご協力をお願いします",
                                  "pageBreakItem": {}})
    add_item('survey_text', {"title": "ご意見、ご要望等",
                             "questionItem": {"question": {"textQuestion": {"paragraph": True}}}})

    result1 = services.forms.forms().batchUpdate(formId=id_form, body={"requests": l_request1}).execute()
    l_reply1 = result1.get('replies', [])

    def itemid(key):
        return l_reply1[dict_reqidx[key]]['createItem']['itemId']

    id_item_name = itemid('name')
    id_item_survey = itemid('survey_pagebreak')
    dict_sectionid_title = {title: itemid(('section', str_section))
                            for str_section, l_title_section in rules.sections for title in l_title_section}

    # ---- Pass 2: wire up navigation now that every item id is known --------------------------
    request_name, l_title_unmapped = generate_request_update_name_choices(
        id_form, services.forms, d_member, dict_sectionid_title, id_item_name)
    if l_title_unmapped:
        print('[注意] 設定にない職名のため、フォームの名前の一覧に入らない先生がいます。職名: ' + '、'.join(l_title_unmapped))
    l_request2 = [request_name]
    for str_section, _ in rules.sections:
        l_request2.append(generate_request_update_section_nav(
            id_form, services.forms, itemid(('confirm', str_section)), id_item_survey))

    services.forms.forms().batchUpdate(formId=id_form, body={"requests": l_request2}).execute()

    # Publish only now, once both passes are done, so no respondent can ever open a half-built
    # form. A copy (like a forms.create'd form) starts out unpublished and doesn't inherit the
    # template's publish state. setPublishSettings needs the live discovery document -- see
    # script/drive_io.py::get_services.
    services.forms.forms().setPublishSettings(formId=id_form, body={
        "publishSettings": {"publishState": {"isPublished": True, "isAcceptingResponses": True}},
        "updateMask": "publishState",
    }).execute(num_retries=n_retry_api)

    # Print responding URL
    str_responder_uri = services.forms.forms().get(formId=id_form).execute(num_retries=n_retry_api).get('responderUri')
    print('フォームの URL: ' + str_responder_uri)
    return str_responder_uri
