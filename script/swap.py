"""Shift-swap requests (変更申請) from the doctors' own survey page: the Python side.

Same page, same personal URL as the availability survey (script/webform.py, gas/). Once a month's
provisional roster is out, that month's page also lists the doctor's own duties and lets them ask
for another doctor to take one. The two sides only share Drive files:

- dutyshift/result/<year>/<month>/swap.json -- written here (publish_swap): every assigned slot
  with who holds it, who may take it over (every active doctor, the calendar's 代理候補 marked as
  such), and what each choice does to the on-call pairing. gas/Code.gs hands a doctor only the
  slots they hold themselves.
- dutyshift/config/webform_index.json -- the month's entry gets "swap": true, which is what makes
  the page show the section (until the end of that month).
- dutyshift/result/<year>/<month>/swap_request/<id_member>.json -- written by the web app: that
  doctor's requests, one per slot (a new one for the same slot replaces it, a withdrawn one is
  deleted); swap_request/history/ keeps every version. Read here by read_swap_requests.

Nothing is applied automatically: the 交代 tab (script/replace.py) shows the requests and the
operator applies them.

Months surveyed by Google Form have no personal pages; they keep using the standing swap-request
Google Form (config.json's url_replace_form).
"""
import datetime
import pandas as pd

from script.drive_io import (
    get_services, prep_drive_paths, read_csv, read_member_matrix_csv, read_json, write_json,
    check_gdrive_folder, list_folder_files, read_json_by_id, SCOPE_DRIVE_FORMS,
)
from script.helper import duty_order, duty_jpn_labels
from script.parameter import dict_duty_info, ll_avoid_adjacent
from script.webform import (
    FILENAME_INDEX, FILENAME_WEBFORM, norm_id_member, read_webform_tokens, survey_base_url, member_url,
)

FILENAME_SWAP = 'swap.json'
NAME_REQUEST_FOLDER = 'swap_request'
VERSION_SWAP = 1

# Duties a designated physician (指定医) must cover, directly or through their on-call pair.
DICT_DUTY_OC = {'day': 'ocday', 'night': 'ocnight'}

DICT_DUTY_JPN = duty_jpn_labels(dict_duty_info, include_ect=True)


###############################################################################
# On-call pairing: the invariant script/assign.py::build_assign_model enforces -- a day/night
# doctor who isn't designated needs a designated on-call doctor; one who is doesn't need any.
###############################################################################
def pair_problem(designation_main, designation_oc):
    """designation_main: is the day/night doctor designated (None: nobody assigned).
    designation_oc: is the on-call doctor designated (None: nobody assigned).
    Returns None (fine), 'oc_needed' or 'oc_unneeded'."""
    if designation_main is None:
        return None
    if designation_main:
        return None if designation_oc is None else 'oc_unneeded'
    return None if designation_oc else 'oc_needed'


def pair_problem_change(before, after):
    """The problem a swap causes: `after`'s, unless it was already there before the swap.
    before/after: (designation_main, designation_oc)."""
    problem = pair_problem(*after)
    return problem if problem != pair_problem(*before) else None


def _pair_of(duty):
    """(main duty, on-call duty) for either half of a pair; None for any other duty."""
    for main, oc in DICT_DUTY_OC.items():
        if duty in (main, oc):
            return main, oc
    return None


def _as_id(value):
    return None if value is None or pd.isna(value) else int(value)


def pairing_warnings(d_change, d_member, d_assign_date_duty):
    """What applying all of d_change (columns date, duty, id_member; NaN = leave empty) together
    does to the on-call pairing: {date_duty: warning text}, keyed by the changed slots. Judged on
    the roster after every change, so a swap that comes with its own on-call change is fine."""
    before = {dd: _as_id(i) for dd, i in zip(d_assign_date_duty['date_duty'], d_assign_date_duty['id_member'])}
    after = dict(before)
    l_changed = []
    for date, duty, id_member in zip(d_change['date'], d_change['duty'], d_change['id_member']):
        after[f'{int(date)}_{duty}'] = _as_id(id_member)
        l_changed.append((int(date), duty))
    dict_designation = {int(i): bool(d) for i, d in zip(d_member['id_member'], d_member['designation'])}

    dict_warning = {}
    for date, duty in l_changed:
        pair = _pair_of(duty)
        if pair is None or f'{date}_{pair[1]}' not in before:
            continue  # no on-call slot exists that day -- nothing to pair with
        l_key = [f'{date}_{d}' for d in pair]
        problem = pair_problem_change(*[tuple(dict_designation.get(roster.get(k)) for k in l_key)
                                        for roster in (before, after)])
        if problem == 'oc_needed':
            dict_warning[f'{date}_{duty}'] = f'指定医が不在になるため、{DICT_DUTY_JPN[pair[1]]}（指定医）が必要です'
        elif problem == 'oc_unneeded':
            dict_warning[f'{date}_{duty}'] = f'{DICT_DUTY_JPN[pair[0]]}が指定医になるため、{DICT_DUTY_JPN[pair[1]]}は不要になります'
    return dict_warning


def overlap_warnings(d_change, d_member, d_assign_date_duty, roster_neighbor=None, dict_ect_leader=None):
    """Rules script/assign.py keeps that applying all of d_change together would break, other than
    the on-call pairing: {date_duty: warning text}, keyed by the changed slots. Covers duties too
    close for one doctor (parameter.py::ll_avoid_adjacent) and who may take ECT当番.
    roster_neighbor: {date_duty: id_member} of the adjoining months, numbered on from this month
    (0 = the day before the 1st). dict_ect_leader: script/ect_leader.py::read_ect_leaders."""
    after = dict(roster_neighbor or {})
    after.update({dd: _as_id(i) for dd, i in zip(d_assign_date_duty['date_duty'], d_assign_date_duty['id_member'])})
    l_changed = [(int(date), duty, _as_id(i)) for date, duty, i in zip(d_change['date'], d_change['duty'], d_change['id_member'])]
    after.update({f'{date}_{duty}': i for date, duty, i in l_changed})
    set_ect = {int(i) for i, sub in zip(d_member['id_member'], d_member['ect_subleader']) if sub == True}
    dict_team = {int(i): team for i, team in zip(d_member['id_member'], d_member['team'])}

    dict_warning = {}
    for date, duty, id_member in l_changed:
        if id_member is None:
            continue
        l_overlap = []
        for l_avoid in ll_avoid_adjacent:
            for offset in [o for d, o in l_avoid if d == duty]:
                for duty_other, offset_other in l_avoid:
                    diff = offset_other - offset
                    if (duty_other, diff) != (duty, 0) and after.get(f'{date + diff}_{duty_other}') == id_member:
                        l_overlap.append({-1: '前日', 0: '同日', 1: '翌日'}[diff] + 'の' + DICT_DUTY_JPN[duty_other])
        l_text = ['同じ先生が' + '、'.join(dict.fromkeys(l_overlap)) + 'も担当しています'] if l_overlap else []
        if duty == 'ect':
            leader = (dict_ect_leader or {}).get(date, {})
            if id_member not in set_ect:
                l_text.append('ECT当番の対象ではない先生です')
            if leader.get('team') and dict_team.get(id_member) == leader['team']:
                l_text.append('ECTのリーダー（' + leader['name'] + '先生）と同じチームです')
        if l_text:
            dict_warning[f'{date}_{duty}'] = '。'.join(l_text)
    return dict_warning


###############################################################################
# Who can take a slot over
###############################################################################
def swap_candidates(date_duty, id_member, d_availability, d_member):
    """The calendar's 代理候補 for one slot, as (l_id, l_id_sub): doctors other than id_member who
    answered 可/希望 for it. For day/night, l_id has the same designation as id_member and l_id_sub
    the other one; for every other duty l_id_sub is empty."""
    duty = date_duty.split('_', 1)[1]
    if date_duty not in d_availability.index:
        return [], []
    s_availability = d_availability.loc[date_duty]
    set_free = {int(i) for i in s_availability.index[s_availability > 0]} - {id_member}
    dict_designation = {int(i): bool(d) for i, d in zip(d_member['id_member'], d_member['designation'])}
    l_free = [i for i in dict_designation if i in set_free]  # the roster's order
    if duty not in DICT_DUTY_OC or id_member is None:
        return l_free, []
    same = dict_designation.get(id_member)
    return [i for i in l_free if dict_designation[i] == same], [i for i in l_free if dict_designation[i] != same]


def build_swap_spec(year_plan, month_plan, d_assign_date_duty, d_member, d_availability, d_cal,
                    previous=None, changed_at=None):
    """swap.json's content. previous: the swap.json being replaced; a slot whose doctor is still
    the same keeps its "since". A slot whose doctor changed gets changed_at (a UTC ISO time when
    the change is an applied swap -- requests made before it are done with -- else None)."""
    d_active = d_member.loc[d_member['active'] == True]
    dict_designation = {int(i): bool(d) for i, d in zip(d_active['id_member'], d_active['designation'])}
    dict_assign = {dd: _as_id(i) for dd, i in zip(d_assign_date_duty['date_duty'], d_assign_date_duty['id_member'])}
    dict_all_designation = {int(i): bool(d) for i, d in zip(d_member['id_member'], d_member['designation'])}
    dict_label = {int(d): label for d, label in zip(d_cal['date'], d_cal['title_date'])}
    dict_order = duty_order(dict_duty_info)
    dict_previous = (previous or {}).get('slots', {})

    def designation_of(date_duty):
        return dict_all_designation.get(dict_assign.get(date_duty))

    slots = {}
    for date_duty in sorted(dict_assign, key=lambda dd: (int(dd.split('_', 1)[0]), dict_order[dd.split('_', 1)[1]])):
        id_member = dict_assign[date_duty]
        prev = dict_previous.get(date_duty)
        since = prev.get('since') if prev and prev.get('id_member') == id_member else (changed_at if prev else None)
        slot = {'id_member': id_member, 'since': since}
        slots[date_duty] = slot
        if id_member is None:
            continue  # nobody's: only listed so "since" and the on-call state are known
        date, duty = date_duty.split('_', 1)
        l_id, l_id_sub = swap_candidates(date_duty, id_member, d_availability, d_member)
        dict_group = {**{i: 'other' for i in dict_designation}, **{i: 'sub' for i in l_id_sub}, **{i: 'candidate' for i in l_id}}
        pair = _pair_of(duty)
        date_duty_oc = f'{date}_{pair[1]}' if pair else None
        if date_duty_oc not in dict_assign:
            pair = None

        def warn_for(designation_new):
            if pair is None:
                return None
            state = [designation_of(f'{date}_{d}') for d in pair]
            after = list(state)
            after[pair.index(duty)] = designation_new
            return pair_problem_change(state, after)

        slot['label'] = f'{dict_label.get(int(date), date)} {DICT_DUTY_JPN[duty]}'
        slot['options'] = [{'id': i, 'group': dict_group[i], 'warn': warn_for(dict_designation[i])}
                           for i in dict_designation if i != id_member]
        if pair:
            slot['oc_label'] = DICT_DUTY_JPN[pair[1]]
            slot['main_label'] = DICT_DUTY_JPN[pair[0]]
        if pair and duty == pair[1]:
            # An on-call slot can also be left empty -- which is fine once the day/night doctor
            # is designated.
            slot['can_clear'] = True
            slot['warn_clear'] = warn_for(None)
        elif pair and dict_assign[date_duty_oc] is None and any(o['warn'] == 'oc_needed' for o in slot['options']):
            # Nobody holds the on-call slot, so nobody could request it: the doctor whose swap
            # makes it necessary names who takes it (possibly themselves).
            set_free = set(swap_candidates(date_duty_oc, None, d_availability, d_member)[0])
            slot['oc_options'] = [{'id': i, 'group': 'candidate' if i in set_free else 'other'}
                                  for i, designation in dict_designation.items() if designation]

    return {
        'version': VERSION_SWAP,
        'year': int(year_plan),
        'month': int(month_plan),
        'members': [{'id_member': int(i), 'name': str(n).replace('　', ' ')}
                    for i, n in zip(d_active['id_member'], d_active['name_jpn_full'])],
        'slots': slots,
    }


###############################################################################
# Publishing swap.json
###############################################################################
def _index_entry(index, year_plan, month_plan):
    ym = f'{year_plan}{month_plan:02d}'
    return next((m for m in index.get('months', []) if m['ym'] == ym), None)


def publish_swap(services, dp, year_plan, month_plan, open_page=False, changed_at=None):
    """Bring swap.json in step with the roster. open_page=True also turns the page's 変更申請
    section on for this month (once the provisional roster goes out); otherwise a month not opened
    yet is left alone. Returns True if doctors can request swaps for this month on their page --
    False for a month surveyed by Google Form, or not opened yet."""
    index = read_json(services.drive, dp.id_config, FILENAME_INDEX, default=None) or {}
    entry = _index_entry(index, year_plan, month_plan)
    if entry is None or not (open_page or entry.get('swap')):
        return False
    if read_json(services.drive, dp.id_month, FILENAME_WEBFORM, default=None) is None:
        return False
    spec = build_swap_spec(
        year_plan, month_plan,
        read_csv(services.drive, dp.id_month, 'assign_date_duty.csv'),
        read_csv(services.drive, dp.id_month, 'member.csv'),
        read_member_matrix_csv(services.drive, dp.id_month, 'availability.csv'),
        read_csv(services.drive, dp.id_month, 'calendar.csv'),
        previous=read_json(services.drive, dp.id_month, FILENAME_SWAP, default=None), changed_at=changed_at)
    write_json(services.drive, dp.id_month, FILENAME_SWAP, spec)
    if not entry.get('swap'):
        entry['swap'] = True
        write_json(services.drive, dp.id_config, FILENAME_INDEX, index)
        print('個人ページで、この月の変更申請の受付を始めました。')
    return True


def utc_now_iso():
    return datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.000Z')


def swap_urls(services, dp, dict_config, year_plan, month_plan):
    """{id_member: personal URL opening this month's 変更申請 section}."""
    url_base = survey_base_url(dict_config)
    return {i: f'{member_url(url_base, token)}&ym={year_plan}{month_plan:02d}#swap'
            for i, token in read_webform_tokens(services.drive, dp.id_config).items()}


###############################################################################
# Reading requests
###############################################################################
def read_swap_requests(config, year_plan, month_plan):
    """This month's requests from the personal pages, one dict per changed slot (a request that
    also names an on-call doctor gives two): ymd/year/month/date/duty/duty_label, id_member (the
    new doctor; None = leave empty), id_member_from (who held it when requested; None = nobody),
    name_jpn_full, timestamp, requester, comment. Requests made before the slot's latest applied
    swap are left out: they're done with."""
    services = get_services(config, SCOPE_DRIVE_FORMS)
    dp = prep_drive_paths(config, services, year_plan, month_plan, prefix_dir='', make_data_dir=False)
    result = check_gdrive_folder(services.drive, dp.id_month, NAME_REQUEST_FOLDER)
    if not result['exist']:
        return []
    spec = read_json(services.drive, dp.id_month, FILENAME_SWAP, default=None) or {}
    dict_slot = spec.get('slots', {})
    dict_name = {m['id_member']: m['name'] for m in spec.get('members', [])}

    l_request = []

    def add(date_duty, id_new, id_from, record, req):
        since = dict_slot.get(date_duty, {}).get('since')
        if since and pd.Timestamp(req['requested_at']) < pd.Timestamp(since):
            return
        date, duty = date_duty.split('_', 1)
        l_request.append({
            'ymd': f'{year_plan}-{month_plan:02d}-{int(date):02d}', 'year': year_plan, 'month': month_plan,
            'date': int(date), 'duty': duty, 'duty_label': DICT_DUTY_JPN.get(duty, duty),
            'id_member': id_new, 'id_member_from': id_from,
            'name_jpn_full': '' if id_new is None else dict_name.get(id_new, str(id_new)),
            'timestamp': req['requested_at'], 'requester': record.get('name', ''), 'comment': req.get('comment') or '',
        })

    for file in list_folder_files(services.drive, result['id_folder_child']):
        if not file['name'].endswith('.json'):
            continue
        record = read_json_by_id(services.drive, file['id'])
        id_requester = norm_id_member(record.get('id_member'))
        for date_duty, req in (record.get('requests') or {}).items():
            add(date_duty, req.get('to'), id_requester, record, req)
            if req.get('oc_to') is not None:
                date, duty = date_duty.split('_', 1)
                add(f'{date}_{DICT_DUTY_OC[duty]}', req['oc_to'], None, record, req)
    return l_request
