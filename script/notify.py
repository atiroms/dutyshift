"""The 通知・公開 step: the month's roster as a Google Sheet for people to read, the emails about it
(drafted, never sent), and its publication to the shared Google Calendar. What the sheet's columns
are, and the names, hours and place of the duties, is in the department's rules (script/rules.py).
"""
import base64, calendar, collections
from email.mime.text import MIMEText
import pandas as pd, datetime as dt
from script.helper import read_member, active_members, read_roster, assignment_table, load_drive_config, load_email_template
from script.parameter import str_email_button_html, n_retry_calendar
from script.progress import mark_progress
from script.rules import month_rules, slot_of, split_date_duty, parse_time
from script.swap import publish_swap, swap_candidates
from script.drive_io import (
    get_services, prep_drive_paths, read_csv, read_member_matrix_csv, ensure_gsheet_tab, next_gsheet_tab_name,
    get_file_web_link,
    SCOPE_DRIVE_CALENDAR, SCOPE_DRIVE_GMAIL,
)


###############################################################################
# Create the "調整結果" (adjustment result) Google Sheet -- a human-readable duty table for the
# month (tab 'ver.<today>') plus a per-doctor score breakdown (tab 'score', from score_print.csv,
# written by the 割当 step). The look was reverse-engineered from a hand-built reference sheet --
# see git history for the reference this was matched against if it ever needs re-deriving.
#
# The columns are the rules' `sheet`. One without duties is left blank on purpose, for somebody to
# fill in by hand afterward (e.g. a rotation dutyshift doesn't make).
###############################################################################
_COLOR_BORDER = {'red': 0.8509804, 'green': 0.8509804, 'blue': 0.8509804}
_COLOR_HEADER_BG = {'red': 0.34901962, 'green': 0.34901962, 'blue': 0.34901962}
_COLOR_HEADER_FG = {'red': 1, 'green': 1, 'blue': 1}
_COLOR_HOLIDAY_BG = {'red': 0.7176471, 'green': 0.7176471, 'blue': 0.7176471}
_COLOR_UNASSIGNED_FG = {'red': 1, 'green': 0, 'blue': 0}
_WIDTH_DATE = 90   # the first column; the others' widths are in the rules
_BORDER_ALL_SIDES = {side: {'style': 'SOLID', 'width': 1, 'color': _COLOR_BORDER}
                     for side in ('top', 'bottom', 'left', 'right')}


_ZENKAKU_DIGIT = str.maketrans('0123456789', '０１２３４５６７８９')


def _repeat_cell(id_sheet, r0, r1, c0, c1, fmt, fields):
    return {'repeatCell': {
        'range': {'sheetId': id_sheet, 'startRowIndex': r0, 'endRowIndex': r1,
                 'startColumnIndex': c0, 'endColumnIndex': c1},
        'cell': {'userEnteredFormat': fmt},
        'fields': fields,
    }}


def _merge(id_sheet, r0, r1, c0, c1):
    return {'mergeCells': {'range': {'sheetId': id_sheet, 'startRowIndex': r0, 'endRowIndex': r1,
                                     'startColumnIndex': c0, 'endColumnIndex': c1},
                           'mergeType': 'MERGE_ALL'}}


def _build_assignment_requests(id_sheet, l_header, l_width, l_holiday, l_merge):
    """id_sheet: real sheetId of the 'ver.<today>[_N]' tab. l_header: the column headings; a blank
    one shares the cell to its left. l_holiday: whether each day is a holiday (gray row fill).
    l_merge: helper.py::assignment_table's merges, per day."""
    n_row_data = len(l_holiday)
    n_row_total = 2 + n_row_data  # row0 title, row1 header, rows2.. data
    n_col = len(l_header)

    l_request = [
        {'updateSheetProperties': {'properties': {'sheetId': id_sheet, 'gridProperties': {'hideGridlines': True}},
                                   'fields': 'gridProperties.hideGridlines'}},
    ]
    for idx, width in enumerate(l_width):
        l_request.append({'updateDimensionProperties': {
            'range': {'sheetId': id_sheet, 'dimension': 'COLUMNS', 'startIndex': idx, 'endIndex': idx + 1},
            'properties': {'pixelSize': width}, 'fields': 'pixelSize'}})

    # Base look for every header+data cell: font, bottom-aligned text, light-gray border. Applied
    # first so the more specific requests below only need to override what actually differs.
    l_request.append(_repeat_cell(id_sheet, 1, n_row_total, 0, n_col,
        {'textFormat': {'fontFamily': 'Calibri', 'fontSize': 11}, 'verticalAlignment': 'BOTTOM',
         'borders': _BORDER_ALL_SIDES},
        'userEnteredFormat(textFormat,verticalAlignment,borders)'))
    # Title row: bold, larger, centered, no border/background.
    l_request.append(_repeat_cell(id_sheet, 0, 1, 0, n_col,
        {'horizontalAlignment': 'CENTER', 'textFormat': {'fontFamily': 'Calibri', 'fontSize': 18, 'bold': True}},
        'userEnteredFormat(horizontalAlignment,textFormat)'))
    # Header row: dark background, white centered text.
    l_request.append(_repeat_cell(id_sheet, 1, 2, 0, n_col,
        {'backgroundColor': _COLOR_HEADER_BG, 'horizontalAlignment': 'CENTER',
         'textFormat': {'foregroundColor': _COLOR_HEADER_FG, 'fontFamily': 'Calibri', 'fontSize': 11}},
        'userEnteredFormat(backgroundColor,horizontalAlignment,textFormat)'))
    # Data cells: every column but the date one is centered.
    l_request.append(_repeat_cell(id_sheet, 2, n_row_total, 1, n_col,
        {'horizontalAlignment': 'CENTER'}, 'userEnteredFormat.horizontalAlignment'))

    # Title cell, and headings spanning several columns
    l_request.append(_merge(id_sheet, 0, 1, 0, n_col))
    l_named = [i for i, name in enumerate(l_header) if name or i <= 1] + [n_col]
    l_request += [_merge(id_sheet, 1, 2, c0, c1) for c0, c1 in zip(l_named, l_named[1:]) if c1 - c0 > 1]

    # Holiday rows: gray row fill. Neighbouring cells showing the very same duty (a holiday's 日直
    # stands in both the morning's and the afternoon's column) become one.
    for i, (is_holiday, l_span) in enumerate(zip(l_holiday, l_merge)):
        r = 2 + i
        if is_holiday:
            l_request.append(_repeat_cell(id_sheet, r, r + 1, 0, n_col,
                {'backgroundColor': _COLOR_HOLIDAY_BG}, 'userEnteredFormat.backgroundColor'))
        l_request += [_merge(id_sheet, r, r + 1, c0, c1 + 1) for c0, c1 in l_span]

    # Unfilled slots ('(未定)', possibly with a duty's mark): red text. A conditional rule rather
    # than a static format, so it clears itself once someone types a name over it by hand.
    l_request.append({'addConditionalFormatRule': {'index': 0, 'rule': {
        'ranges': [{'sheetId': id_sheet, 'startRowIndex': 2, 'endRowIndex': n_row_total,
                    'startColumnIndex': 1, 'endColumnIndex': n_col}],
        'booleanRule': {
            'condition': {'type': 'TEXT_CONTAINS', 'values': [{'userEnteredValue': '(未定)'}]},
            'format': {'textFormat': {'foregroundColor': _COLOR_UNASSIGNED_FG}}},
    }}})

    return l_request


def _score_table(rules, d_score_print, year_plan, month_plan):
    """The 'score' tab's (values, build_requests): two heading rows over score_print.csv, whose
    columns are id_member, name_jpn and one per axis for this month and for the sum so far."""
    l_axis = [col[len('score_'):] for col in d_score_print.columns if col.startswith('score_') and not col.startswith('score_sigma_')]
    n, l_name = len(l_axis), [rules.axes[axis]['name'] if axis in rules.axes else axis for axis in l_axis]
    year_start, month_start = rules.score_start(year_plan, month_plan)
    if rules.general['score_start'].get('year'):
        title_total = '{}年{}月からの累計'.format(year_start, month_start)
    else:
        title_total = {4: '今年度分', 1: '今年分'}.get(month_start, '{}月からの累計'.format(month_start))
    values = [['', '', '当月分'] + [''] * (n - 1) + [title_total], ['', ''] + l_name * 2, d_score_print.columns.tolist()]
    values += [['' if pd.isna(v) else v for v in row.tolist()] for _, row in d_score_print.iterrows()]

    def build_requests(id_sheet):
        return [{'updateDimensionProperties': {
            'range': {'sheetId': id_sheet, 'dimension': 'COLUMNS', 'startIndex': 0, 'endIndex': 2 + 2 * n},
            'properties': {'pixelSize': 100}, 'fields': 'pixelSize'}}] \
            + ([_merge(id_sheet, 0, 1, 2, 2 + n), _merge(id_sheet, 0, 1, 2 + n, 2 + 2 * n)] if n > 1 else [])
    return values, build_requests


def create_assignment_sheet(config, year_plan, month_plan):
    print('[1/3] 割当と点数を読み込んでいます...')
    services = get_services(config, SCOPE_DRIVE_CALENDAR)
    dp = prep_drive_paths(config, services, year_plan, month_plan, prefix_dir='', make_data_dir=False)
    rules = month_rules(dp)
    d_cal = read_csv(services.drive, dp.id_month, 'calendar.csv')
    d_roster = read_roster(services.drive, dp.id_month)
    d_member = read_csv(services.drive, dp.id_month, 'member.csv')
    d_score_print = read_csv(services.drive, dp.id_month, 'score_print.csv')
    # The shared sheet shows active doctors only
    d_active = active_members(read_member(services.drive, services.sheets, dp.id_config, year_plan, month_plan, rules))
    d_score_print = d_score_print.loc[d_score_print['id_member'].astype(int).isin(d_active['id_member']), :]

    print('[2/3] 勤務表を作成しています...')
    header, rows, l_merge = assignment_table(rules, d_cal, d_roster, dict(zip(d_member['id_member'], d_member['name_jpn'])))
    title = str(month_plan).translate(_ZENKAKU_DIGIT) + '月　' + rules.general['title']

    filename = _assignment_sheet_filename(year_plan, month_plan)
    # A rerun on the same day adds a new tab ('ver.<today>_2', '_3', ...) rather than touching
    # an existing one, which may have been hand-edited since.
    sheet_name_assign = next_gsheet_tab_name(
        services.sheets, services.drive, dp.id_month, filename, 'ver.' + dt.date.today().strftime('%Y%m%d'))
    ensure_gsheet_tab(
        services.sheets, services.drive, dp.id_month, filename, sheet_name_assign, [[title], header] + rows,
        build_requests=lambda id_sheet: _build_assignment_requests(
            id_sheet, header, [_WIDTH_DATE] + [int(column['width']) for column in rules.sheet], d_cal['holiday'].tolist(), l_merge))
    print(filename + ' に ' + sheet_name_assign + ' タブを作成しました。')

    print('[3/3] 点数表を作成しています...')
    values_score, build_score_requests = _score_table(rules, d_score_print, year_plan, month_plan)
    # A purely computed table (no hand-editable columns) -- safe to overwrite in place on rerun,
    # unlike the assignment tab above.
    result_score, _ = ensure_gsheet_tab(
        services.sheets, services.drive, dp.id_month, filename, 'score', values_score,
        build_requests=build_score_requests, overwrite=True)
    print(filename + ' の score タブを' + ('更新' if result_score == 'tab_overwritten' else '作成') + 'しました。')
    mark_progress(services.drive, dp.id_month, 'sheet')
    print('完了しました。')


###############################################################################
# Draft (never send) notification emails linking to the 'assignment_<yyyymm>' Google Sheet
# create_assignment_sheet above creates -- one before publishing (a still-editable draft roster,
# soliciting a last look) and one after (the finalized roster). Both live in the "4. Notify" tab,
# between "Create Assignment Sheet" and "Publish to Calendar" (drop-in) and at the bottom (fixed)
# -- see script/gui.py::build_notify_panel. Neither touches the calendar itself.
###############################################################################
def _assignment_sheet_filename(year_plan, month_plan):
    return 'assignment_{:04d}{:02d}'.format(year_plan, month_plan)


# Where swaps are requested, in words: neither calendar events nor the roster emails carry a link
# for it (a doctor's page link is personal, and these go to everyone).
def _replace_guide(rules, is_open_page):
    """is_open_page: publish_swap's result -- False for a month surveyed by Google Form, whose
    doctors have no personal page for it."""
    return '希望調査と同じ、各先生の個人ページの「変更申請」から' if is_open_page else rules.general['contact'] + 'まで'


def _draft_notification(services, dp, name_template, year_plan, month_plan, url_sheet, l_email_extra=(), **dict_format):
    """Draft (never send) one roster email from dutyshift/template/<name_template>.json, Bcc'd to
    every active doctor and l_email_extra. {button} links to the assignment sheet. There is no
    swap-request link: the wording points doctors to their own page, and a {button_replace} left
    in a template turns into that same guidance as plain text. Also opens swap requests for the
    month on the doctors' pages. Returns whether a draft was made."""
    rules = month_rules(dp)
    dict_email = load_email_template(services.drive, dp.id_template, name_template)
    d_active = active_members(read_member(services.drive, services.sheets, dp.id_config, year_plan, month_plan, rules))
    l_email = [email for email in d_active['email'] if email]
    if len(l_email) < len(d_active):
        print('[注意] メールアドレスがないため、宛先に入れなかった先生: ' + '、'.join(d_active.loc[d_active['email'] == '', 'name_jpn_full']))
    l_email += [email for email in l_email_extra if email not in l_email]
    if not l_email:
        print('[注意] メールアドレスのある宛先がないため、下書きを作成しませんでした。')
        return False

    is_open_page = publish_swap(services, dp, year_plan, month_plan, open_page=True)
    dict_field = dict(year=year_plan, month=month_plan, **dict_format)
    str_body = dict_email['body'].format(
        button=str_email_button_html.format(url=url_sheet, label=dict_email['button_label']),
        button_replace='（変更申請は、' + _replace_guide(rules, is_open_page) + 'お願いします）', **dict_field)
    message = MIMEText(str_body, 'html')
    message['bcc'] = ', '.join(l_email)
    message['subject'] = dict_email['subject'].format(**dict_field)
    str_raw = base64.urlsafe_b64encode(message.as_bytes()).decode()
    services.gmail.users().drafts().create(userId='me', body={'message': {'raw': str_raw}}).execute()
    print('メールの下書きを 1 通作成しました（宛先 {} 名、Bcc、未送信）。'.format(len(l_email)))
    return True


def draft_dropin_notification(config, year_plan, month_plan, str_deadline):
    """Draft the provisional-roster email to active doctors, linking to this month's assignment
    Google Sheet, meant to be sent any time after 'Create Assignment Sheet' and before 'Publish to
    Calendar'. str_deadline (the correction deadline set next to the button, see
    script/gui.py::build_notify_panel) is available to the template as {deadline}. Also opens
    swap requests for this month on the doctors' pages (see _draft_notification)."""
    services = get_services(config, SCOPE_DRIVE_GMAIL)
    dp = prep_drive_paths(config, services, year_plan, month_plan, prefix_dir='', make_data_dir=False)
    url_sheet = get_file_web_link(services.drive, dp.id_month, _assignment_sheet_filename(year_plan, month_plan))
    if not url_sheet:
        print('[注意] 調整結果シートがありません。先に作成してください。')
        return
    if _draft_notification(services, dp, 'dropin', year_plan, month_plan, url_sheet, deadline=str_deadline):
        mark_progress(services.drive, dp.id_month, 'dropin')
    print('完了しました。')


def draft_fixed_notification(config, year_plan, month_plan):
    """Draft the final-roster email to active doctors plus the extra recipients in
    dutyshift/config/config.json's l_email_extra_fixed, linking to this month's assignment Google
    Sheet (see _draft_notification)."""
    services = get_services(config, SCOPE_DRIVE_GMAIL)
    dp = prep_drive_paths(config, services, year_plan, month_plan, prefix_dir='', make_data_dir=False)
    url_sheet = get_file_web_link(services.drive, dp.id_month, _assignment_sheet_filename(year_plan, month_plan))
    if not url_sheet:
        print('[注意] 調整結果シートがありません。先に作成してください。')
        return
    l_email_extra = load_drive_config(services.drive, dp.id_config).get('l_email_extra_fixed', [])
    if _draft_notification(services, dp, 'fixed', year_plan, month_plan, url_sheet, l_email_extra):
        mark_progress(services.drive, dp.id_month, 'fixed')
    print('完了しました。')


###############################################################################
# The shared calendar: one event per duty and doctor
###############################################################################
TIME_ZONE = 'Asia/Tokyo'
# Goes into every event, unseen by people: which slot and doctor it is for, and what the rules said
# about the duty then (_duty_text), to tell when they have changed. Events from before this existed
# are told by their title, a duty's name, and the "...先生ご担当" their description starts with.
KEY_SLOT, KEY_MEMBER, KEY_DUTY = 'dutyshift_slot', 'dutyshift_member', 'dutyshift_duty'

# An event of the month on the calendar. id_member: None if the doctor isn't on the roster
Event = collections.namedtuple('Event', 'id slot id_member duty_text')


def _duty_text(rules, duty):
    """What an event takes over from the rules: name, hours and place."""
    d = rules.duty[duty]
    return '|'.join([d['name'], d['start'], d['end'], rules.general['location']])


def calendar_id(services, dp):
    """config.json's id_calendar: the Google Calendar the roster is published to; None if the
    department doesn't use one."""
    return load_drive_config(services.drive, dp.id_config).get('id_calendar') or None


def list_duty(service_calendar, id_calendar, rules, year, month, d_member, num_retries=n_retry_calendar):
    """The month's duties on the calendar, as Events. Any other event there is left out."""
    dict_duty = {name: duty for duty, name in rules.label.items()}
    dict_id = {str(name).replace('　', ' '): int(i) for name, i in zip(d_member['name_jpn_full'], d_member['id_member'])}
    time_start = dt.datetime(year, month, 1)
    # A day more: a duty may start after midnight (翌0:00)
    time_end = time_start + dt.timedelta(days=calendar.monthrange(year, month)[1] + 1)
    l_item, page_token = [], None
    while True:
        resp = service_calendar.events().list(
            calendarId=id_calendar, timeMin=time_start.isoformat() + '+09:00', timeMax=time_end.isoformat() + '+09:00',
            timeZone=TIME_ZONE, maxResults=1000, singleEvents=True, orderBy='startTime', pageToken=page_token).execute(num_retries=num_retries)
        l_item += resp.get('items', [])
        page_token = resp.get('nextPageToken')
        if not page_token:
            break

    l_event = []
    for item in l_item:
        start = item['start'].get('dateTime')   # none: an all-day event, not ours
        title, private = item.get('summary', ''), item.get('extendedProperties', {}).get('private', {})
        if start is None:
            continue
        if KEY_SLOT in private:
            slot, id_member, duty_text = private[KEY_SLOT], int(private[KEY_MEMBER]), private.get(KEY_DUTY)
            duty, time_duty = split_date_duty(slot)[1], duty_text.split('|')[1] if duty_text else None
        else:
            name, is_ours, _ = (item.get('description') or '').partition('先生ご担当')
            if title not in dict_duty or not is_ours:
                continue
            slot, id_member, duty_text = None, dict_id.get(name.replace('　', ' ')), None
            duty, time_duty = dict_duty[title], None
        # The day it counts as, which for a duty starting after midnight is the day before
        if time_duty is None and duty in rules.duty:
            time_duty = rules.duty[duty]['start']
        day = dt.date.fromisoformat(start[:10]) - dt.timedelta(days=parse_time(time_duty or '0:00') // (24 * 60))
        if (day.year, day.month) != (year, month) or (slot and split_date_duty(slot)[0] != day.day):
            continue   # another month's, or a copy somebody made on another day
        l_event.append(Event(item['id'], slot or '{}_{}'.format(day.day, duty), id_member, duty_text))
    return l_event


def compare_event(rules, d_roster, l_event):
    """What would bring the calendar in step with the roster: [(slot, event to delete or None,
    id_member to add or None)]. Both: one doctor replaces another, in one line for the operator."""
    dict_event, dict_target = {}, {}
    for event in l_event:
        dict_event.setdefault(event.slot, []).append(event)
    for seat, id_member in zip(d_roster['date_duty'], d_roster['id_member']):
        if not pd.isna(id_member) and split_date_duty(seat)[1] in rules.duty:
            dict_target.setdefault(slot_of(seat), []).append(int(id_member))
    l_change = []
    for slot in list(dict_target) + [slot for slot in dict_event if slot not in dict_target]:
        l_add, l_delete = list(dict_target.get(slot, [])), []
        for event in dict_event.get(slot, []):
            if event.id_member in l_add and event.duty_text in (None, _duty_text(rules, split_date_duty(slot)[1])):
                l_add.remove(event.id_member)
            else:
                l_delete.append(event)
        n = max(len(l_add), len(l_delete))
        l_change += list(zip([slot] * n, l_delete + [None] * (n - len(l_delete)), l_add + [None] * (n - len(l_add))))
    return l_change


def event_body(rules, year_plan, month_plan, slot, id_member, l_holder, d_member, d_availability, str_replace):
    """One duty of one doctor as a calendar event. l_holder: everybody who has the slot."""
    date, duty = split_date_duty(slot)
    dict_name = {int(i): str(n).replace('　', ' ') for i, n in zip(d_member['id_member'], d_member['name_jpn_full'])}
    dict_email = dict(zip(d_member['id_member'], d_member['email']))
    start, end = [dt.datetime(year_plan, month_plan, date) + dt.timedelta(minutes=t) for t in rules.duty_time(duty)]
    # Where a qualification matters, doctors like this one first; the others follow in parentheses.
    l_id_proxy, l_id_proxy_sub = swap_candidates(rules, slot, l_holder, d_availability, d_member, id_member)
    str_member_proxy = ','.join(dict_name[i] for i in l_id_proxy)
    if l_id_proxy_sub:
        str_member_proxy += '(,' + ','.join(dict_name[i] for i in l_id_proxy_sub) + ')'
    body = {
        'summary': rules.label[duty],
        'start': {'dateTime': start.isoformat(), 'timeZone': TIME_ZONE},
        'end': {'dateTime': end.isoformat(), 'timeZone': TIME_ZONE},
        'description': dict_name[id_member] + '先生ご担当\n代理候補(敬称略): ' + (str_member_proxy or 'なし')
                       + '\n変更申請: ' + str_replace + '\nhttps://github.com/atiroms/dutyshift で自動生成',
        'extendedProperties': {'private': {KEY_SLOT: slot, KEY_MEMBER: str(id_member), KEY_DUTY: _duty_text(rules, duty)}},
    }
    if rules.general['location']:
        body['location'] = rules.general['location']
    if isinstance(dict_email.get(id_member), str) and dict_email[id_member].strip():
        body['attendees'] = [{'email': dict_email[id_member].strip()}]
    return body


def update_calendar(config, year_plan, month_plan, num_retries=n_retry_calendar):
    """Publish the month's roster to the calendar: only what differs from the events already there.
    With num_retries, a genuine rate-limit hit is retried in place within seconds (see
    script/parameter.py::n_retry_calendar)."""
    services = get_services(config, SCOPE_DRIVE_CALENDAR)
    dp = prep_drive_paths(config, services, year_plan, month_plan, prefix_dir='', make_data_dir=False)
    id_calendar = calendar_id(services, dp)
    if id_calendar is None:
        raise RuntimeError('公開先のカレンダーが設定されていません（「設定」タブの「準備・接続先」で設定します）。')
    rules = month_rules(dp)
    str_replace = _replace_guide(rules, publish_swap(services, dp, year_plan, month_plan, open_page=True))
    d_member = read_csv(services.drive, dp.id_month, 'member.csv')
    d_availability = read_member_matrix_csv(services.drive, dp.id_month, 'availability.csv')
    d_roster = read_roster(services.drive, dp.id_month)

    l_change = compare_event(rules, d_roster, list_duty(services.calendar, id_calendar, rules, year_plan, month_plan, d_member, num_retries))
    for _, event, _ in l_change:
        if event is not None:
            services.calendar.events().delete(calendarId=id_calendar, eventId=event.id).execute(num_retries=num_retries)
    for slot, _, id_member in l_change:
        if id_member is not None:
            l_holder = [int(i) for seat, i in zip(d_roster['date_duty'], d_roster['id_member']) if slot_of(seat) == slot and not pd.isna(i)]
            body = event_body(rules, year_plan, month_plan, slot, id_member, l_holder, d_member, d_availability, str_replace)
            services.calendar.events().insert(calendarId=id_calendar, body=body).execute(num_retries=num_retries)
    print('カレンダーを更新しました（追加 {} 件、差し替え {} 件、削除 {} 件）。'.format(
        sum(event is None for _, event, _ in l_change), sum(event is not None and i is not None for _, event, i in l_change),
        sum(i is None for _, _, i in l_change)))

    # Look again: what should have changed, but hasn't?
    l_left = compare_event(rules, d_roster, list_duty(services.calendar, id_calendar, rules, year_plan, month_plan, d_member, num_retries))
    if l_left:
        print('[注意] カレンダーに反映できていない枠: ' + '、'.join(dict.fromkeys(rules.slot_label(month_plan, slot) for slot, _, _ in l_left)))
    else:
        print('カレンダーが割当と一致していることを確認しました。')
    mark_progress(services.drive, dp.id_month, 'calendar')
    print('完了しました。')


def preview_calendar(config, year_plan, month_plan, num_retries=n_retry_calendar):
    """Read-only: what update_calendar would change right now. Returns {'n_event': events of
    this month already on the calendar (0 = never published), 'changes': [{'date', 'duty',
    'label' ("7/14 当直"), 'date_duty', 'before', 'after'}, ...] (names; '' = nobody)} in date order;
    None if the department has no shared calendar."""
    services = get_services(config, SCOPE_DRIVE_CALENDAR)
    dp = prep_drive_paths(config, services, year_plan, month_plan, prefix_dir='', make_data_dir=False)
    id_calendar = calendar_id(services, dp)
    if id_calendar is None:
        return None
    rules = month_rules(dp)
    d_member = read_csv(services.drive, dp.id_month, 'member.csv')
    l_event = list_duty(services.calendar, id_calendar, rules, year_plan, month_plan, d_member, num_retries)
    dict_name = {int(i): n for i, n in zip(d_member['id_member'], d_member['name_jpn'])}

    def name_of(id_member):
        return '（名簿にない先生）' if id_member is None else dict_name.get(id_member, str(id_member))

    def name_after(event, id_member):
        return name_of(id_member) + ('（名称・時刻・場所の更新）' if event is not None and event.id_member == id_member else '')
    l_change = [{'date': split_date_duty(slot)[0], 'duty': split_date_duty(slot)[1], 'date_duty': slot,
                 'label': rules.slot_label(month_plan, slot),
                 'before': '' if event is None else name_of(event.id_member), 'after': '' if id_member is None else name_after(event, id_member)}
                for slot, event, id_member in compare_event(rules, read_roster(services.drive, dp.id_month), l_event)]
    l_change.sort(key=lambda c: (c['date'], rules.l_duty.index(c['duty']) if c['duty'] in rules.duty else 99))
    return {'n_event': len(l_event), 'changes': l_change}
