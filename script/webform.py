"""Web-app availability survey: the alternative to script/form.py's Google Form.

Each doctor gets one personal URL to a Google Apps Script web app (source in gas/, deployed once
by hand -- see gas/README.md), and keeps using that same URL every month: the page has a month
switcher. Nothing here talks to Apps Script directly; the two sides only share Drive files (all
owner-only -- the web app runs as the owner and only ever hands a doctor their own data).
The same page also takes swap requests once the roster is out: see script/swap.py.

- dutyshift/config/webform_index.json -- written here by "Ask" (update_webform_index):
  every doctor's permanent access token, and every month published so far with the id_member's
  it covers. The newest month in it is the one open for answers; earlier months are read-only.
- dutyshift/result/<year>/<month>/webform.json -- written here by "Ask" (publish_webform):
  everything needed to render that month's page -- its dates and duties, the sections with their
  duties and questions (the department's rules, script/rules.py; the same sections the Google
  Form uses), which section and duties each doctor answers (the duties their title takes, less
  those for which they lack a qualification), and each doctor's starting answer: every slot their
  weekly schedule rules out is pre-set to 不可, everything else to 可 (see "Weekly schedule" below).
- dutyshift/result/<year>/<month>/webform_response/<id_member>.json -- written by the web app on
  every submission (latest only; webform_response/history/ keeps every submission), read here
  by "Collect" (read_webform_responses).
- dutyshift/config/webform_pin.json -- written by the web app: hashes of the PINs doctors locked their
  page with, where the rules allow it. Only ever touched here to drop one somebody forgot (reset_pin).

Weekly schedule: the "weekly" tab of dutyshift/config/member (the roster Google Sheet), kept by
the admin -- one row per doctor (id_member, 氏名, 職名, then one column per weekday and slot of
the rules' weekly_slots: 月AM, 月PM, 月当直, ..., 日当直). Which of a day's slots a duty needs free
is the duty's `weekly`. A cell is blank (available), "×" (unavailable every week), or "×第1,3"
(unavailable on the 1st and 3rd such weekday of the month only). Holidays that aren't off every
week ignore it. Doctors don't see it; they only see, and correct, the calendar it pre-fills.

A doctor's URL is <url_page>?t=<token>: url_page is the static answer page (gas/build_page.py,
hosted on GitHub Pages) that calls the web app as a JSON API; without url_page in
dutyshift/config/config.json it falls back to <url_webapp>?t=<token>, the deployed web app's own
/exec URL serving the page itself (see survey_base_url). A token never changes once issued; to revoke one (e.g. a leaked
link), delete that doctor's entry from webform_index.json's "members" and re-run "Ask" -- they get
a new token, and so a new URL.
"""
import base64, datetime, re, secrets
from email.mime.text import MIMEText
import numpy as np, pandas as pd

from script.helper import load_email_template, active_members, cell_text
from script.parameter import str_email_button_html, dict_jpnday
from script.drive_io import (
    read_json, write_json, write_csv, check_gdrive_folder, list_folder_files, read_json_by_id,
    read_gsheet, list_gsheet_tabs, get_services, resolve_folder_id, SCOPE_DRIVE_FORMS,
)
from script.rules import HOLIDAY, PICKED, parse_staff

FILENAME_WEBFORM = 'webform.json'
FILENAME_INDEX = 'webform_index.json'
FILENAME_PIN = 'webform_pin.json'
NAME_RESPONSE_FOLDER = 'webform_response'
VERSION_WEBFORM = 1

WEEKLY_TAB = 'weekly'

# The page's answer codes, and what they are in availability.csv: the more, the better
DICT_CODE = {0: 0.0, 1: 1.0, 2: 2.0, 3: 0.5}   # 不可, 可, 希望, できれば避けたい


def norm_id_member(id_member):
    """config/member's id_member as a JSON-safe, comparable value: an int when it is integral
    (the sheet hands back 12 or 12.0 depending on formatting), else its str."""
    try:
        f = float(id_member)
        if f.is_integer():
            return int(f)
    except (TypeError, ValueError):
        pass
    return str(id_member)


def survey_base_url(dict_config):
    """The address doctors' links point at, from config.json: `url_page` (the static answer page,
    e.g. on GitHub Pages -- see gas/build_page.py) if set, else the web app's own `url_webapp`.
    Opening url_webapp directly fails for a doctor signed in to several Google accounts (Google
    rewrites it to .../macros/u/1/s/... and shows "ファイルを開くことができません"); the static page
    calls it without cookies instead, so it doesn't."""
    url = dict_config.get('url_page') or dict_config.get('url_webapp')
    if not url:
        raise RuntimeError(
            'Drive の config/config.json に url_webapp がありません。Web アプリを公開し（gas/README.md を参照）、'
            'その URL（…/exec）を書いてください。')
    return url


def member_url(url_base, token):
    return f'{url_base}?t={token}'


def parse_weekly_cell(value):
    """One weekly-schedule cell -> None (available), 'all' (unavailable every week), or a
    frozenset of week-of-month numbers (1 = the month's first such weekday). Raises ValueError
    on anything else, so a typo can't silently turn into "available"."""
    text = re.sub(r'\s', '', cell_text(value))
    if text in ('', '可', '○'):
        return None
    match = re.fullmatch(r'[×xX✕✖](?:第([0-9,、・]+)週?)?', text)
    if not match:
        raise ValueError('「{}」は読めません（空欄、×、×第1,3 のいずれかで書いてください）'.format(value))
    if not match.group(1):
        return 'all'
    set_week = frozenset(int(w) for w in re.split(r'[,、・]', match.group(1)) if w)
    if not set_week or not set_week <= {1, 2, 3, 4, 5}:
        raise ValueError('「{}」は読めません（第何週かは 1〜5 で書いてください）'.format(value))
    return set_week


def weekly_columns(rules):
    """The weekly tab's columns the rules make use of: a duty's `weekly` slots, on the weekdays
    it may be held."""
    l_col = []
    for wday, dow in dict_jpnday.items():
        set_slot = {slot for d in rules.duty.values() if parse_staff(d['staff'][dow]) or parse_staff(d['staff'][PICKED]) for slot in d['weekly']}
        l_col += [dow + slot for slot in rules.weekly_slots if slot in set_slot]
    return l_col


def read_weekly_schedule(service_sheets, service_drive, id_config, rules):
    """The admin's weekly schedule ("weekly" tab of config/member): (dict_weekly, l_missing).
    dict_weekly: {id_member: {(wday, slot): 'all' | frozenset(weeks)}} -- only unavailable slots
    are present; None if the tab doesn't exist. l_missing: the columns the rules use that the tab
    doesn't have (available for everybody). Raises ValueError (naming the doctor and column) on an
    unparseable cell."""
    if WEEKLY_TAB not in list_gsheet_tabs(service_sheets, service_drive, id_config, 'member'):
        return None, []
    d_weekly = read_gsheet(service_sheets, service_drive, id_config, 'member', WEEKLY_TAB, header=0)
    d_weekly.columns = [cell_text(col) for col in d_weekly.columns]
    d_weekly = d_weekly.loc[:, ~d_weekly.columns.duplicated()]
    if 'id_member' not in d_weekly.columns:
        raise ValueError('weekly タブの 1 行目に id_member の列がありません')
    dict_weekly = {}
    for _, row in d_weekly.iterrows():
        if cell_text(row['id_member']) == '':
            continue
        id_member = norm_id_member(row['id_member'])
        dict_slot = {}
        for wday, dow in dict_jpnday.items():
            for slot in rules.weekly_slots:
                col = dow + slot
                try:
                    cond = parse_weekly_cell(row.get(col))
                except ValueError as err:
                    raise ValueError('weekly タブの {} の {}: {}'.format(row.get('氏名', id_member), col, err)) from None
                if cond is not None:
                    dict_slot[(wday, slot)] = cond
        dict_weekly[id_member] = dict_slot
    return dict_weekly, [col for col in weekly_columns(rules) if col not in d_weekly.columns]


def initial_unavailable(rules, dict_slot, l_day, l_duty):
    """date_duty keys (among l_day's dates and l_duty's duties) that dict_slot -- one doctor's
    read_weekly_schedule entry -- rules out. Nothing is ruled out on a holiday that isn't off
    every week."""
    set_duty = set(l_duty)
    l_key = []
    for day in l_day:
        if day['holiday_wday']:
            continue
        nth = (day['date'] - 1) // 7 + 1
        for duty in day['duties']:
            if duty not in set_duty:
                continue
            for slot in rules.duty[duty]['weekly']:
                cond = dict_slot.get((day['wday'], slot))
                if cond == 'all' or (cond and nth in cond):
                    l_key.append(f"{day['date']}_{duty}")
                    break
    return l_key


def read_webform_spec(service_drive, id_month):
    """This month's webform.json, or None if "Ask" ran in Google Form mode (or not at all)."""
    return read_json(service_drive, id_month, FILENAME_WEBFORM, default=None)


def build_webform_spec(rules, year_plan, month_plan, d_cal, d_cal_duty, d_member, str_deadline, dict_weekly=None):
    """Build webform.json's content. dict_weekly is read_weekly_schedule's result (None: no
    weekly tab -- every doctor starts all-可). Returns (spec, l_title_unmapped, l_name_no_duty,
    l_name_no_schedule): active doctors' titles the rules don't know, and doctors without any duty
    to take this month -- neither get a page -- and the doctors with no weekly-tab row."""
    l_day = []
    for _, row in d_cal.iterrows():
        date, wday = int(row['date']), int(row['wday'])
        l_day.append({
            'date': date,
            'wday': wday,
            'holiday': bool(row['holiday']),
            # A holiday that isn't off every week: the weekly schedule doesn't apply, so it starts
            # all-可 (the Google Form asks these by hand, in its required "祝日" grid).
            'holiday_wday': rules.day_kind(wday, row['holiday']) == HOLIDAY,
            'label': row['title_date'],
            'duties': rules.sort_duties(d_cal_duty.loc[d_cal_duty['date'] == date, 'duty'].tolist()),
        })

    # Duties without any slot this month are left out throughout
    set_held = set(d_cal_duty['duty'])
    l_section = []
    for name, l_title in rules.sections:
        l_question = rules.section_questions(l_title)
        l_section.append({
            'name': name,
            'duties': [duty for duty in rules.section_duties(l_title) if duty in set_held],
            'questions': [{k: q[k] for k in ('key', 'label', 'yes', 'no')} for q in l_question],
            # What a gas/Code.gs deployed before 'questions' goes by: the two it knew
            **{'ask_' + key: any(q['key'] == key for q in l_question) for key in ('designation', 'assign_twice')},
        })
    dict_section_title = {title: idx for idx, (_, l_title) in enumerate(rules.sections) for title in l_title}

    l_member, l_title_unmapped, l_name_no_duty, l_name_no_schedule = [], set(), [], []
    for _, row in active_members(d_member).iterrows():
        if row['title_short'] not in dict_section_title:
            l_title_unmapped.add(row['title_short'])
            continue
        l_duty_member = [duty for duty in rules.member_duties(row) if duty in set_held]
        if not l_duty_member:
            l_name_no_duty.append(row['name_jpn_full'])
            continue
        id_member = norm_id_member(row['id_member'])
        if dict_weekly is not None and id_member not in dict_weekly:
            l_name_no_schedule.append(row['name_jpn_full'])
        l_member.append({
            'id_member': id_member,
            'name': row['name_jpn_full'],
            'section': dict_section_title[row['title_short']],
            'duties': l_duty_member,
            # Starting answer: these date_duty keys 不可, every other one of the doctor's 可.
            'unavailable': initial_unavailable(rules, (dict_weekly or {}).get(id_member, {}), l_day, l_duty_member),
        })

    spec = {
        'version': VERSION_WEBFORM,
        'year': int(year_plan),
        'month': int(month_plan),
        'survey_name': rules.general['survey_name'],
        'title': '{}年{}月 {}'.format(year_plan, month_plan, rules.general['survey_name']),
        'deadline': str_deadline,
        'created_at': datetime.datetime.now().isoformat(timespec='seconds'),
        'duty_labels': dict(rules.label),
        'duty_short': dict(rules.short),
        'days': l_day,
        'sections': l_section,
        'members': l_member,
        # What gas/Code.gs offers on the page and checks in the answers; one from before these existed ignores them
        'options': {'reluctant': rules.general['ask_reluctant'], 'max_ng_days': rules.general['max_ng_days'],
                    'ng_reason': rules.general['ask_ng_reason'], 'pin': rules.general['allow_pin']},
    }
    return spec, sorted(l_title_unmapped), l_name_no_duty, l_name_no_schedule


def read_webform_tokens(service_drive, id_config):
    """{id_member: token} for every doctor ever issued one (webform_index.json)."""
    index = read_json(service_drive, id_config, FILENAME_INDEX, default=None) or {}
    return {norm_id_member(m['id_member']): m['token'] for m in index.get('members', [])}


def read_pin_members(service_drive, id_config):
    """The doctors whose page is locked with a PIN: {id_member}."""
    return {norm_id_member(i) for i in (read_json(service_drive, id_config, FILENAME_PIN, default=None) or {}).get('members', {})}


def reset_pin(config, id_member):
    """Take the PIN off a doctor's page, for one who forgot it. Their URL alone then opens it again."""
    services = get_services(config, SCOPE_DRIVE_FORMS)
    id_config = resolve_folder_id(services.drive, 'config')
    data = read_json(services.drive, id_config, FILENAME_PIN, default=None) or {}
    data['members'] = {i: pin for i, pin in data.get('members', {}).items() if norm_id_member(i) != norm_id_member(id_member)}
    write_json(services.drive, id_config, FILENAME_PIN, data)
    print('暗証番号を消しました。URL だけで開けるようになります。')


def update_webform_index(service_drive, id_config, spec):
    """Register spec's month in webform_index.json (replacing an earlier entry for the same
    month) and make sure every doctor in it has a token -- existing tokens are never changed.
    Returns ({id_member: token}, number of tokens newly issued, the newest published yyyymm --
    the one month open for answers)."""
    index = read_json(service_drive, id_config, FILENAME_INDEX, default=None) or {}
    l_member = index.get('members', [])
    dict_entry = {norm_id_member(m['id_member']): m for m in l_member}
    n_new = 0
    for member in spec['members']:
        entry = dict_entry.get(member['id_member'])
        if entry is None:
            entry = {'id_member': member['id_member'], 'token': secrets.token_urlsafe(16)}
            dict_entry[member['id_member']] = entry
            l_member.append(entry)
            n_new += 1
        entry['name'] = member['name']

    ym = f"{spec['year']}{spec['month']:02d}"
    # Re-running "Ask" for a month replaces its entry, which also reopens it if "Collect" closed it.
    if any(m['ym'] == ym and m.get('closed_at') for m in index.get('months', [])):
        print('締め切っていた回答の受付を、再開しました。')
    l_month = [m for m in index.get('months', []) if m['ym'] != ym]
    l_month.append({'ym': ym, 'title': spec['title'], 'deadline': spec['deadline'],
                    'members': [m['id_member'] for m in spec['members']]})
    l_month.sort(key=lambda m: m['ym'], reverse=True)

    write_json(service_drive, id_config, FILENAME_INDEX,
               {'version': VERSION_WEBFORM, 'members': l_member, 'months': l_month})
    dict_token = {member['id_member']: dict_entry[member['id_member']]['token'] for member in spec['members']}
    return dict_token, n_new, l_month[0]['ym']


def set_webform_closed(service_drive, id_config, year_plan, month_plan, closed):
    """Close (closed=True) or reopen this month's web-app survey: a month entry in
    webform_index.json with closed_at no longer takes answers (gas/Code.gs::isOpen_) -- its page
    turns read-only, like an earlier month's. Only the newest published month is ever open, so
    reopening an older one changes nothing on the page. Returns True if the state changed."""
    ym = f'{year_plan}{month_plan:02d}'
    index = read_json(service_drive, id_config, FILENAME_INDEX, default=None) or {}
    entry = next((m for m in index.get('months', []) if m['ym'] == ym), None)
    if entry is None:
        print('[注意] ' + FILENAME_INDEX + ' にこの月（' + ym + '）がありません。「調査」タブで公開し直してください。')
        return False
    if bool(entry.get('closed_at')) == closed:
        return False
    if closed:
        entry['closed_at'] = datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    else:
        entry.pop('closed_at', None)
    write_json(service_drive, id_config, FILENAME_INDEX, index)
    return True


def publish_webform(services, dp, rules, url_base, year_plan, month_plan, d_cal, d_cal_duty, d_member, str_deadline):
    """Write this month's webform.json, register the month (and any new doctor's token) in
    webform_index.json -- which also makes it the month open for answers -- and write
    webform_links.csv, an owner-side list of every doctor's URL (e.g. for re-sending one by
    hand). Returns (spec, d_link)."""
    dict_weekly, l_missing = read_weekly_schedule(services.sheets, services.drive, dp.id_config, rules)
    if dict_weekly is None:
        print('[注意] 名簿に週間スケジュール（{} タブ）がないため、全員、全枠「可」から始まります。'.format(WEEKLY_TAB))
    if l_missing:
        print('[注意] 週間スケジュールにない列（全員「可」として扱います）: ' + '、'.join(l_missing))
    spec, l_title_unmapped, l_name_no_duty, l_name_no_schedule = build_webform_spec(
        rules, year_plan, month_plan, d_cal, d_cal_duty, d_member, str_deadline, dict_weekly)
    if l_name_no_schedule:
        print('[注意] 週間スケジュール未登録（全枠「可」から始まります）: ' + '、'.join(l_name_no_schedule))
    if l_title_unmapped:
        print('[注意] 設定にない職名のため、調査の対象にしない先生がいます。職名: ' + '、'.join(l_title_unmapped))
    if l_name_no_duty:
        print('[注意] 担当できる枠がないため、調査の対象にしない先生: ' + '、'.join(l_name_no_duty))
    write_json(services.drive, dp.id_month, FILENAME_WEBFORM, spec)
    dict_token, n_new, ym_open = update_webform_index(services.drive, dp.id_config, spec)

    dict_email = dict(zip(d_member['id_member'].map(norm_id_member), d_member['email']))
    d_link = pd.DataFrame([
        {'id_member': m['id_member'], 'name': m['name'], 'email': dict_email.get(m['id_member']),
         'url': member_url(url_base, dict_token[m['id_member']])}
        for m in spec['members']], columns=['id_member', 'name', 'email', 'url'])
    for id_folder in dp.l_id_write:
        write_csv(services.drive, id_folder, 'webform_links.csv', d_link, index=False)
    print('{} 名分の個人ページを公開しました（新しい URL {} 件、ほかは前の月までと同じ URL）。'.format(len(spec['members']), n_new))
    if ym_open == f'{year_plan}{month_plan:02d}':
        print('この月の回答の受付を始めました。前の月までのページは閲覧のみになります。')
    else:
        print('[注意] これより後の月（{}年{}月）がすでに公開されているため、この月は閲覧のみで、回答できません。'.format(
            int(ym_open[:4]), int(ym_open[4:])))
    return spec, d_link


def draft_personal_emails(services, id_template, name_template, d_recipient, **dict_field):
    """Draft (never send) one email per row of d_recipient (columns name/email/url), each linking
    to that doctor's own (permanent) URL. The template (dutyshift/template/<name_template>.json) is the same
    one the Google Form mode Bcc's to everyone; here it may additionally use {name}. dict_field: what
    else it may use (deadline, year, month)."""
    dict_email = load_email_template(services.drive, id_template, name_template)
    n_draft = 0
    for _, row in d_recipient.iterrows():
        email = row['email']
        if not (isinstance(email, str) and email.strip()):
            print('[注意] メールアドレスがないため、下書きを作らなかった先生: {}（URL は webform_links.csv にあります）'.format(row['name']))
            continue
        str_button = str_email_button_html.format(url=row['url'], label=dict_email['button_label'])
        str_body = dict_email['body'].format(button=str_button, name=row['name'], **dict_field)
        message = MIMEText(str_body, 'html')
        message['to'] = email.strip()
        message['subject'] = dict_email['subject'].format(name=row['name'], **dict_field)
        str_raw = base64.urlsafe_b64encode(message.as_bytes()).decode()
        services.gmail.users().drafts().create(userId='me', body={'message': {'raw': str_raw}}).execute()
        n_draft += 1
    print('各先生あてのメールの下書きを {} 通作成しました（未送信）。'.format(n_draft))


def read_webform_responses(service_drive, id_month, d_cal_duty, d_member, rules):
    """Every doctor's latest web-app submission, shaped like script/collect.py's Google Form
    parse: (d_head, d_availability), row-aligned. d_head has name_jpn_full, timestamp, request and
    one True/False/NaN column per question of the rules; d_availability has one DICT_CODE value (NaN: not
    asked) column per date_duty in d_cal_duty's order. The web app stores each doctor's final
    per-date answers (weekly schedule already applied as the starting values), so no schedule
    logic is needed here."""
    l_date_duty = [str(date) + '_' + duty for date, duty in zip(d_cal_duty['date'], d_cal_duty['duty'])]

    result = check_gdrive_folder(service_drive, id_month, NAME_RESPONSE_FOLDER)
    l_file = list_folder_files(service_drive, result['id_folder_child']) if result['exist'] else []

    dict_name = dict(zip(d_member['id_member'].map(norm_id_member), d_member['name_jpn_full']))
    l_head, l_availability = [], []
    for file in sorted(l_file, key=lambda f: f['name']):
        if not file['name'].endswith('.json'):
            continue
        resp = read_json_by_id(service_drive, file['id'])
        id_member = norm_id_member(resp.get('id_member'))
        if id_member not in dict_name:
            print('[注意] この月の名簿にいない id_member の回答を無視しました: ' + file['name'])
            continue
        # A gas/Code.gs deployed before 'answers' wrote the two questions it knew at the top level
        dict_answer = {**resp, **(resp.get('answers') or {})}
        request, reason = [(resp.get(key) or '').strip() for key in ('request', 'ng_reason')]
        if reason:
            request = '（不可の理由）' + reason + ('\n' + request if request else '')
        l_head.append({
            'name_jpn_full': dict_name[id_member],
            'timestamp': resp['submitted_at'],
            **{key: dict_answer[key] if isinstance(dict_answer.get(key), bool) else np.nan for key in rules.questions},
            'request': request if request else np.nan,
        })
        dict_availability = resp.get('availability', {})
        l_availability.append([DICT_CODE.get(dict_availability.get(dd), np.nan) for dd in l_date_duty])

    d_head = pd.DataFrame(l_head, columns=['name_jpn_full', 'timestamp'] + list(rules.questions) + ['request'])
    d_availability = pd.DataFrame(l_availability, columns=l_date_duty, dtype=float)
    return d_head, d_availability
