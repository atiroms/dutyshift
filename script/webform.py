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
  everything needed to render that month's page -- its dates and duties, the per-section duty
  sets (script/parameter.py::l_form_section, the same sections the Google Form uses), which
  section and duties each doctor answers (ect_subleader doctors get ECT on top of their
  section's), and each doctor's starting answer: every slot their weekly
  schedule rules out is pre-set to 不可, everything else to 可 (see "Weekly schedule" below).
- dutyshift/result/<year>/<month>/webform_response/<id_member>.json -- written by the web app on
  every submission (latest only; webform_response/history/ keeps every submission), read here
  by "Collect" (read_webform_responses).

Weekly schedule: the "weekly" tab of dutyshift/config/member (the roster Google Sheet), kept by
the admin -- one row per doctor (id_member, 氏名, 職名, then 月AM, 月PM, 月当直, ..., 日当直).
A cell is blank (available), "×" (unavailable every week), or "×第1,3" (unavailable on the 1st
and 3rd such weekday of the month only). Weekday holidays ignore it. Doctors don't see it; they
only see, and correct, the calendar it pre-fills.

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

from script.helper import duty_order, duty_jpn_labels, load_email_template
from script.parameter import (
    dict_duty_info, dict_title_duty, l_form_section, l_title_ask_designation, l_title_ask_assign_twice,
    str_email_button_html,
)
from script.drive_io import (
    read_json, write_json, write_csv, check_gdrive_folder, list_folder_files, read_json_by_id,
    read_gsheet, list_gsheet_tabs,
)

FILENAME_WEBFORM = 'webform.json'
FILENAME_INDEX = 'webform_index.json'
NAME_RESPONSE_FOLDER = 'webform_response'
VERSION_WEBFORM = 1

WEEKLY_TAB = 'weekly'
WEEKLY_DOW = ['月', '火', '水', '木', '金', '土', '日']
WEEKLY_SLOTS = ['AM', 'PM', '当直']
# Which weekly-schedule slots a duty needs free: a holiday 日直 spans both AM and PM.
DICT_DUTY_SLOTS = {'ect': ['AM'], 'am': ['AM'], 'pm': ['PM'], 'day': ['AM', 'PM'], 'ocday': ['AM', 'PM'],
                   'night': ['当直'], 'emnight': ['当直'], 'ocnight': ['当直']}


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
        raise KeyError(
            "dutyshift/config/config.json has no 'url_webapp' -- deploy the web app in gas/ "
            "(see gas/README.md) and put its /exec URL there.")
    return url


def member_url(url_base, token):
    return f'{url_base}?t={token}'


def parse_weekly_cell(value):
    """One weekly-schedule cell -> None (available), 'all' (unavailable every week), or a
    frozenset of week-of-month numbers (1 = the month's first such weekday). Raises ValueError
    on anything else, so a typo can't silently turn into "available"."""
    text = re.sub(r'\s', '', str(value if value is not None else ''))
    if text in ('', '可', '○'):
        return None
    match = re.fullmatch(r'[×xX✕✖](?:第([0-9,，、・]+)週?)?', text)
    if not match:
        raise ValueError(f'unrecognized weekly-schedule cell {value!r} (use blank, "×" or "×第1,3")')
    if not match.group(1):
        return 'all'
    set_week = frozenset(int(w) for w in re.split(r'[,，、・]', match.group(1)) if w)
    if not set_week or not set_week <= {1, 2, 3, 4, 5}:
        raise ValueError(f'weekly-schedule cell {value!r}: weeks must be 1-5')
    return set_week


def read_weekly_schedule(service_sheets, service_drive, id_config):
    """The admin's weekly schedule ("weekly" tab of config/member) as {id_member: {(wday, slot):
    'all' | frozenset(weeks)}} -- only unavailable slots are present. Returns None if the tab
    doesn't exist. Raises ValueError (naming the doctor and column) on an unparseable cell."""
    if WEEKLY_TAB not in list_gsheet_tabs(service_sheets, service_drive, id_config, 'member'):
        return None
    d_weekly = read_gsheet(service_sheets, service_drive, id_config, 'member', WEEKLY_TAB, header=0)
    dict_weekly = {}
    for _, row in d_weekly.iterrows():
        if row.get('id_member') in (None, ''):
            continue
        id_member = norm_id_member(row['id_member'])
        dict_slot = {}
        for wday, dow in enumerate(WEEKLY_DOW):
            for slot in WEEKLY_SLOTS:
                col = dow + slot
                try:
                    cond = parse_weekly_cell(row.get(col))
                except ValueError as err:
                    raise ValueError(f'weekly tab, {row.get("氏名", id_member)} {col}: {err}') from None
                if cond is not None:
                    dict_slot[(wday, slot)] = cond
        dict_weekly[id_member] = dict_slot
    return dict_weekly


def initial_unavailable(dict_slot, l_day, l_duty):
    """date_duty keys (among l_day's dates and l_duty's duties) that dict_slot -- one doctor's
    read_weekly_schedule entry -- rules out. Weekday holidays are never ruled out."""
    set_duty = set(l_duty)
    l_key = []
    for day in l_day:
        if day['holiday_wday']:
            continue
        nth = (day['date'] - 1) // 7 + 1
        for duty in day['duties']:
            if duty not in set_duty:
                continue
            for slot in DICT_DUTY_SLOTS[duty]:
                cond = dict_slot.get((day['wday'], slot))
                if cond == 'all' or (cond and nth in cond):
                    l_key.append(f"{day['date']}_{duty}")
                    break
    return l_key


def read_webform_spec(service_drive, id_month):
    """This month's webform.json, or None if "Ask" ran in Google Form mode (or not at all)."""
    return read_json(service_drive, id_month, FILENAME_WEBFORM, default=None)


def build_webform_spec(year_plan, month_plan, d_cal, d_cal_duty, d_member, str_deadline, dict_weekly=None):
    """Build webform.json's content. dict_weekly is read_weekly_schedule's result (None: no
    weekly tab -- every doctor starts all-可). Returns (spec, l_title_unmapped,
    l_name_no_schedule) -- l_title_unmapped lists active doctors' title_short values no
    l_form_section entry covers (those doctors get no URL, same as they'd be missing from the
    Google Form's name dropdown); l_name_no_schedule the doctors with no weekly-tab row."""
    dict_order = duty_order(dict_duty_info)
    dict_jpn = duty_jpn_labels(dict_duty_info, include_ect=True)
    dict_short = dict(zip(dict_duty_info['duty'], dict_duty_info['duty_short']))

    def sort_duty(l_duty):
        return sorted(l_duty, key=lambda duty: dict_order[duty])

    l_day = []
    for _, row in d_cal.iterrows():
        date = int(row['date'])
        d_dd = d_cal_duty.loc[d_cal_duty['date'] == date, :]
        l_day.append({
            'date': date,
            'wday': int(row['wday']),
            'holiday': bool(row['holiday']),
            # A weekday holiday: the weekly schedule doesn't apply, so it starts all-可 (the
            # Google Form asks these by hand, in its required "祝日" grid).
            'holiday_wday': bool(row['holiday']) and int(row['wday']) <= 4,
            'label': row['title_date'],
            'duties': sort_duty(d_dd['duty'].tolist()),
        })

    l_section = []
    dict_section_title = {}
    for idx, (str_section, l_title_section) in enumerate(l_form_section):
        l_duty_section = sort_duty(set().union(*[set(dict_title_duty[title]) for title in l_title_section]))
        l_section.append({
            'name': str_section,
            'duties': l_duty_section,
            'ask_designation': any(title in l_title_ask_designation for title in l_title_section),
            'ask_assign_twice': any(title in l_title_ask_assign_twice for title in l_title_section),
        })
        for title in l_title_section:
            dict_section_title[title] = idx

    d_member_active = d_member.loc[d_member['active'] == True, :]
    l_title_unmapped = sorted(set(
        d_member_active.loc[~d_member_active['title_short'].isin(dict_section_title.keys()), 'title_short'].tolist()))
    l_member, l_name_no_schedule = [], []
    for _, row in d_member_active.iterrows():
        if row['title_short'] not in dict_section_title:
            continue
        id_member = norm_id_member(row['id_member'])
        idx_section = dict_section_title[row['title_short']]
        # ECT当番 is a matter of the person, not the title, so it can't be part of the section.
        l_duty_member = sort_duty(l_section[idx_section]['duties'] + (['ect'] if row['ect_subleader'] == True else []))
        if dict_weekly is not None and id_member not in dict_weekly:
            l_name_no_schedule.append(row['name_jpn_full'])
        l_member.append({
            'id_member': id_member,
            'name': row['name_jpn_full'],
            'section': idx_section,
            'duties': l_duty_member,
            # Starting answer: these date_duty keys 不可, every other one of the doctor's 可.
            'unavailable': initial_unavailable((dict_weekly or {}).get(id_member, {}), l_day, l_duty_member),
        })

    spec = {
        'version': VERSION_WEBFORM,
        'year': int(year_plan),
        'month': int(month_plan),
        'title': f'{year_plan}年{month_plan}月 当直希望調査',
        'description': 'なるべく「不可」を少なくしていただくようにお願いします',
        'deadline': str_deadline,
        'created_at': datetime.datetime.now().isoformat(timespec='seconds'),
        'duty_labels': {duty: dict_jpn[duty] for duty in dict_jpn},
        'duty_short': {duty: dict_short[duty] for duty in dict_jpn},
        'days': l_day,
        'sections': l_section,
        'members': l_member,
    }
    return spec, l_title_unmapped, l_name_no_schedule


def read_webform_tokens(service_drive, id_config):
    """{id_member: token} for every doctor ever issued one (webform_index.json)."""
    index = read_json(service_drive, id_config, FILENAME_INDEX, default=None) or {}
    return {norm_id_member(m['id_member']): m['token'] for m in index.get('members', [])}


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
        print('[NOTE] This month had been closed by "Collect" -- it is open for answers again.')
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
        print('[WARNING] ' + ym + ' is not registered in ' + FILENAME_INDEX + ' -- re-run "Ask" to publish it.')
        return False
    if bool(entry.get('closed_at')) == closed:
        return False
    if closed:
        entry['closed_at'] = datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    else:
        entry.pop('closed_at', None)
    write_json(service_drive, id_config, FILENAME_INDEX, index)
    return True


def publish_webform(services, dp, url_base, year_plan, month_plan, d_cal, d_cal_duty, d_member, str_deadline):
    """Write this month's webform.json, register the month (and any new doctor's token) in
    webform_index.json -- which also makes it the month open for answers -- and write
    webform_links.csv, an owner-side list of every doctor's URL (e.g. for re-sending one by
    hand). Returns (spec, d_link)."""
    dict_weekly = read_weekly_schedule(services.sheets, services.drive, dp.id_config)
    if dict_weekly is None:
        print(f'[WARNING] config/member has no "{WEEKLY_TAB}" tab -- every doctor starts with all slots 可.')
    spec, l_title_unmapped, l_name_no_schedule = build_webform_spec(
        year_plan, month_plan, d_cal, d_cal_duty, d_member, str_deadline, dict_weekly)
    if l_name_no_schedule:
        print('[WARNING] No weekly-schedule row (starting with all slots 可):', ', '.join(l_name_no_schedule))
    if l_title_unmapped:
        print('[WARNING] Active doctor(s) with a title_short not covered by l_form_section (left out of the survey):', l_title_unmapped)
    write_json(services.drive, dp.id_month, FILENAME_WEBFORM, spec)
    dict_token, n_new, ym_open = update_webform_index(services.drive, dp.id_config, spec)

    dict_email = dict(zip(d_member['id_member'].map(norm_id_member), d_member['email']))
    d_link = pd.DataFrame([
        {'id_member': m['id_member'], 'name': m['name'], 'email': dict_email.get(m['id_member']),
         'url': member_url(url_base, dict_token[m['id_member']])}
        for m in spec['members']])
    for id_folder in dp.l_id_write:
        write_csv(services.drive, id_folder, 'webform_links.csv', d_link, index=False)
    print(f'Published web-app survey for {len(spec["members"])} doctor(s); '
          f'{n_new} new personal URL(s) issued, the rest unchanged from earlier months.')
    if ym_open == f'{year_plan}{str(month_plan).zfill(2)}':
        print('This month is now open for answers; earlier months are read-only.')
    else:
        print(f'[WARNING] A newer month ({ym_open}) is already published, so this month stays '
              'read-only -- doctors can view it but not answer.')
    return spec, d_link


def draft_personal_emails(services, id_template, name_template, d_recipient, str_deadline):
    """Draft (never send) one email per row of d_recipient (columns name/email/url), each linking
    to that doctor's own (permanent) URL. The template (dutyshift/template/<name_template>.json) is the same
    one the Google Form mode Bcc's to everyone; here it may additionally use {name}."""
    dict_email = load_email_template(services.drive, id_template, name_template)
    n_draft = 0
    for _, row in d_recipient.iterrows():
        email = row['email']
        if not (isinstance(email, str) and email.strip()):
            print('[WARNING] No email on file for', row['name'], '-- no draft (URL is in webform_links.csv).')
            continue
        str_button = str_email_button_html.format(url=row['url'], label=dict_email['button_label'])
        str_body = dict_email['body'].format(button=str_button, deadline=str_deadline, name=row['name'])
        message = MIMEText(str_body, 'html')
        message['to'] = email.strip()
        message['subject'] = dict_email['subject'].format(deadline=str_deadline, name=row['name'])
        str_raw = base64.urlsafe_b64encode(message.as_bytes()).decode()
        services.gmail.users().drafts().create(userId='me', body={'message': {'raw': str_raw}}).execute()
        n_draft += 1
    print('Drafted', n_draft, 'personal email(s) (not sent).')


def _bool_or_nan(value):
    return value if isinstance(value, bool) else np.nan


def read_webform_responses(service_drive, id_month, d_cal_duty, d_member):
    """Every doctor's latest web-app submission, shaped like script/collect.py's Google Form
    parse: (d_head, d_availability), row-aligned. d_head has name_jpn_full/timestamp/designation/
    assign_twice/request; d_availability has one 0/1/2 (NaN: not asked) column per date_duty in
    d_cal_duty's order. The web app stores each doctor's final per-date answers (weekly schedule
    already applied as the starting values), so no schedule logic is needed here."""
    l_date_duty = [str(date) + '_' + duty for date, duty in zip(d_cal_duty['date'], d_cal_duty['duty'])]
    l_col_head = ['name_jpn_full', 'timestamp', 'designation', 'assign_twice', 'request']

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
            print('[WARNING] Response from an id_member not in this month\'s roster, ignored:', file['name'])
            continue
        request = (resp.get('request') or '').strip()
        l_head.append({
            'name_jpn_full': dict_name[id_member],
            'timestamp': resp['submitted_at'],
            'designation': _bool_or_nan(resp.get('designation')),
            'assign_twice': _bool_or_nan(resp.get('assign_twice')),
            'request': request if request else np.nan,
        })
        dict_availability = resp.get('availability', {})
        l_availability.append([float(dict_availability[dd]) if dict_availability.get(dd) in (0, 1, 2) else np.nan
                               for dd in l_date_duty])

    d_head = pd.DataFrame(l_head, columns=l_col_head)
    d_availability = pd.DataFrame(l_availability, columns=l_date_duty, dtype=float)
    return d_head, d_availability
