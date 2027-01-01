"""Where each month stands in the monthly pipeline -- for the GUI's progress panel.

Most of it is read off files the pipeline already writes (the roster tab, webform.json /
the Google Form, availability.csv, assign_date_duty.csv, ...). What leaves no file of its own --
a drafted email, a calendar publish -- is recorded by the step itself in the month folder's
progress.json ({"events": {"<event>": "<UTC ISO time>"}}), via mark_progress():

    assigned  script/assign.py::optimize_count_and_assign (a roster was saved)
    replaced  script/replace.py::replace_assignment       (swaps were applied)
    sheet     script/notify.py::create_assignment_sheet
    dropin    script/notify.py::draft_dropin_notification (the provisional roster went out)
    calendar  script/notify.py::update_calendar
    fixed     script/notify.py::draft_fixed_notification

"assigned"/"replaced" against "sheet"/"calendar" is how a roster change that hasn't reached the
sheet or the calendar yet is spotted (stale_sheet / stale_calendar).
"""
import datetime, traceback

from script.drive_io import (
    get_services, read_json, write_json, list_folder_files, list_gsheet_tabs, month_folder_path,
    check_gdrive_path, SCOPE_ALL, n_retry_api,
)
from script.helper import member_sheet_name

FILENAME_PROGRESS = 'progress.json'


def now_iso():
    return datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.000Z')


def _parse_iso(value):
    if not value:
        return None
    return datetime.datetime.strptime(value[:19], '%Y-%m-%dT%H:%M:%S').replace(tzinfo=datetime.timezone.utc)


def format_local(value):
    """'2026-12-20T03:04:05.000Z' -> '12/20 12:04' (local time)."""
    dt = _parse_iso(value)
    if dt is None:
        return ''
    dt = dt.astimezone()
    return '{}/{} {:%H:%M}'.format(dt.month, dt.day, dt)


def read_progress(service_drive, id_month):
    return (read_json(service_drive, id_month, FILENAME_PROGRESS, default=None) or {}).get('events', {})


def mark_progress(service_drive, id_month, event):
    """Record that `event` happened just now for this month. Best-effort: a failure here only
    costs the progress panel some accuracy, never the step that called it."""
    try:
        record = read_json(service_drive, id_month, FILENAME_PROGRESS, default=None) or {}
        record.setdefault('events', {})[event] = now_iso()
        write_json(service_drive, id_month, FILENAME_PROGRESS, record)
    except Exception:
        print('[注意] 進み具合を記録できませんでした（' + event + '）:')
        print(traceback.format_exc())


# Stage key, label, the GUI tab that handles it, and what to do next when it's the open one.
STAGES = [
    ('roster',   '名簿',     'roster',  '「名簿」タブで、この月の名簿を用意してください。'),
    ('survey',   '調査公開', 'ask',     '「調査」タブで、希望調査を公開してください。'),
    ('answers',  '回答受付', 'collect', '回答を受付中です。締切後に「回答状況」タブで締め切って取り込みます。'),
    ('collect',  '取り込み', 'collect', '「回答状況」タブで、締め切って回答を取り込んでください。'),
    ('assign',   '割当',     'assign',  '「割当」タブで、最適化を実行してください。'),
    ('dropin',   '確認依頼', 'notify',  '「通知・公開」タブで、確認依頼メール（暫定版）を作成してください。'),
    ('calendar', 'カレンダー', 'notify', '「通知・公開」タブで、カレンダーに公開してください。'),
    ('fixed',    '確定通知', 'notify',  '「通知・公開」タブで、確定メールを作成してください。'),
]


def month_status(config, year_plan, month_plan):
    """{'ym', 'stages': [{key, label, tab, state, detail}], 'next', 'warnings', 'flags'} for one
    month. state: 'done' | 'active' (the one to do now) | 'todo'. Read-only."""
    from script.webform import FILENAME_WEBFORM, FILENAME_INDEX, NAME_RESPONSE_FOLDER
    from script.form import form_filename

    services = get_services(config, SCOPE_ALL)
    ym = '{:04d}{:02d}'.format(year_plan, month_plan)
    result_config = check_gdrive_path(services.drive, 'config', quiet=True)
    id_config = result_config['l_id_folder'][-1] if result_config['exist'] else None
    result_month = check_gdrive_path(services.drive, month_folder_path(year_plan, month_plan), quiet=True)
    id_month = result_month['l_id_folder'][-1] if result_month['exist'] else None

    dict_file = {f['name']: f for f in list_folder_files(services.drive, id_month)} if id_month else {}
    events = read_progress(services.drive, id_month) if id_month else {}

    def file_time(name):
        f = dict_file.get(name)
        return f['modifiedTime'] if f else None

    done, detail, flags, warnings = {}, {}, {}, []

    # Roster
    l_tab = None
    if id_config:
        try:
            l_tab = list_gsheet_tabs(services.sheets, services.drive, id_config, 'member')
        except FileNotFoundError:
            pass
    flags['setup'] = l_tab is not None   # there is a roster sheet at all
    l_tab = l_tab or []
    done['roster'] = member_sheet_name(year_plan, month_plan) in l_tab
    detail['roster'] = member_sheet_name(year_plan, month_plan) if done['roster'] else '未作成'

    # Survey
    mode = 'webapp' if FILENAME_WEBFORM in dict_file else ('form' if form_filename(year_plan, month_plan) in dict_file else None)
    flags['mode'] = mode
    done['survey'] = mode is not None
    detail['survey'] = {'webapp': 'Web アプリ', 'form': 'Google Form', None: '未公開'}[mode]

    # Answers: open / closed, and how many have answered (web app)
    is_open = None
    if mode == 'webapp':
        index = (read_json(services.drive, id_config, FILENAME_INDEX, default=None) or {}) if id_config else {}
        l_month = index.get('months', [])
        entry = next((m for m in l_month if m['ym'] == ym), None)
        if entry is not None:
            is_open = l_month[0]['ym'] == ym and not entry.get('closed_at')
            n_target = len(entry.get('members', []))
            result_resp = check_gdrive_path(services.drive, month_folder_path(year_plan, month_plan) + '/' + NAME_RESPONSE_FOLDER, quiet=True)
            n_answer = len([f for f in list_folder_files(services.drive, result_resp['l_id_folder'][-1])
                            if f['name'].endswith('.json')]) if result_resp['exist'] else 0
            detail['answers'] = '{}/{} 回答・{}'.format(n_answer, n_target, '受付中' if is_open else '締切済')
    elif mode == 'form':
        try:
            id_form = dict_file[form_filename(year_plan, month_plan)]['id']
            form = services.forms.forms().get(formId=id_form).execute(num_retries=n_retry_api)
            is_open = bool(form.get('publishSettings', {}).get('publishState', {}).get('isAcceptingResponses'))
            detail['answers'] = '受付中' if is_open else '締切済'
        except Exception:
            detail['answers'] = ''
    flags['open'] = is_open
    done['collect'] = 'availability.csv' in dict_file
    # Answers already collected count as done even if the survey was left open (warned below).
    done['answers'] = done['survey'] and (is_open is False or done['collect'])

    # Collected
    detail['collect'] = format_local(file_time('availability.csv')) if done['collect'] else ''
    if done['collect'] and is_open:
        warnings.append('取り込み後も回答の受付が続いています（「回答状況」タブで締め切れます）。')

    # Roster assigned, and whether the sheet / calendar have caught up with its latest change
    done['assign'] = 'assign_date_duty.csv' in dict_file
    t_changed = max([t for t in [events.get('assigned'), events.get('replaced'), file_time('assign_date_duty.csv')] if t],
                    key=_parse_iso, default=None)
    detail['assign'] = format_local(t_changed) if done['assign'] else ''
    t_sheet = events.get('sheet') or file_time('assignment_' + ym)
    t_calendar = events.get('calendar')
    flags['sheet_exists'] = ('assignment_' + ym) in dict_file
    flags['calendar_published'] = t_calendar is not None
    flags['dropin_sent'] = events.get('dropin') is not None
    flags['replaced'] = events.get('replaced') is not None
    flags['stale_sheet'] = bool(done['assign'] and t_changed and t_sheet and _parse_iso(t_sheet) < _parse_iso(t_changed))
    flags['stale_calendar'] = bool(done['assign'] and t_changed and t_calendar and _parse_iso(t_calendar) < _parse_iso(t_changed))
    if done['assign'] and not t_sheet:
        warnings.append('調整結果シートがまだありません。')
    if flags['stale_sheet']:
        warnings.append('割当の変更が、調整結果シートに未反映です。')
    if flags['stale_calendar']:
        warnings.append('割当の変更が、カレンダーに未反映です。')

    # A month processed before progress.json existed has no record of its emails or calendar
    # publish: show those as unknown rather than as still to do.
    legacy = done['assign'] and FILENAME_PROGRESS not in dict_file
    flags['legacy'] = legacy
    for key in ('dropin', 'calendar', 'fixed'):
        done[key] = events.get(key) is not None or legacy
        detail[key] = '記録なし' if legacy else format_local(events.get(key))
    flags['use_calendar'] = bool(id_config and (read_json(services.drive, id_config, 'config.json', default=None) or {}).get('id_calendar'))
    if not done['calendar'] and not flags['use_calendar']:
        done['calendar'], detail['calendar'] = True, '使いません'
    if legacy:
        flags['calendar_published'] = None
        flags['dropin_sent'] = True   # unknown: assume it went out, so re-optimizing asks first

    l_stage, next_action, found_active = [], None, False
    for key, label, tab, action in STAGES:
        if done.get(key):
            state = 'done'
        elif not found_active:
            state, next_action, found_active = 'active', action, True
        else:
            state = 'todo'
        l_stage.append({'key': key, 'label': label, 'tab': tab, 'state': state, 'detail': detail.get(key, '')})
    if not flags['setup']:
        next_action = '名簿がまだありません。「設定」タブの「準備・接続先」で、最初の準備をしてください。'
    if next_action is None:
        next_action = 'この月の作業はすべて済んでいます。交代申請は「交代」タブで処理します。'
    return {'ym': ym, 'year': year_plan, 'month': month_plan, 'stages': l_stage, 'next': next_action,
            'warnings': warnings, 'flags': flags}
