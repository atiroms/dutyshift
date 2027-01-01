"""Shift-swap requests (変更申請) from the doctors' own survey page: the Python side.

Same page, same personal URL as the availability survey (script/webform.py, gas/). Once a month's
provisional roster is out, that month's page also lists the doctor's own duties and lets them ask
for another doctor to take one. The two sides only share Drive files:

- dutyshift/result/<year>/<month>/swap.json -- written here (publish_swap): every seat of the
  roster with who holds it, who may take it over (every active doctor, the calendar's 代理候補
  marked as such), and which rule each choice would break. gas/Code.gs hands a doctor only the
  seats they hold themselves. Keys are the roster rows' date_duty ("14_night", and "14_night_2"
  for a slot's second doctor).
- dutyshift/config/webform_index.json -- the month's entry gets "swap": true, which is what makes
  the page show the section (until the end of that month).
- dutyshift/result/<year>/<month>/swap_request/<id_member>.json -- written by the web app: that
  doctor's requests, one per seat (a new one for the same seat replaces it, a withdrawn one is
  deleted); swap_request/history/ keeps every version. Read here by read_swap_requests.

Nothing is applied automatically: the 交代 tab (script/replace.py) shows the requests and the
operator applies them.

Nothing links to the old standing swap-request Google Form any more; script/replace.py still reads
it while config.json has a url_replace_form. Months surveyed by Google Form have no personal pages:
their emails and calendar send doctors to the operator instead.
"""
import datetime
import pandas as pd

from script.drive_io import (
    get_services, prep_drive_paths, read_csv, read_member_matrix_csv, read_json, write_json,
    check_gdrive_folder, list_folder_files, read_json_by_id, SCOPE_DRIVE_FORMS,
)
from script.helper import read_roster, active_members
from script.rules import month_rules, split_date_duty, slot_of
from script.webform import (
    FILENAME_INDEX, FILENAME_WEBFORM, norm_id_member,
)

FILENAME_SWAP = 'swap.json'
NAME_REQUEST_FOLDER = 'swap_request'
VERSION_SWAP = 1


def _as_id(value):
    return None if value is None or pd.isna(value) else int(value)


def _holders(dict_seat):
    """{seat: id_member or None} as {slot: [id_member, ...]}."""
    dict_slot = {}
    for seat, id_member in dict_seat.items():
        l_id = dict_slot.setdefault(slot_of(seat), [])
        if id_member is not None:
            l_id.append(id_member)
    return dict_slot


###############################################################################
# What a swap does to the qualifications a day needs
###############################################################################
def backup_problem(rules, qualified, dict_slot, date, backup):
    """What is wrong with a back-up duty (duties[].backup_for) on one day, as script/assign.py
    would have it: taken by a qualified doctor if nobody in its main duties is qualified, else by
    nobody. dict_slot: {slot: [id_member, ...]}. Returns None, 'oc_needed' or 'oc_unneeded'."""
    key, set_qualified = '{}_{}'.format(date, backup), qualified[rules.duty[backup]['backup_without']]
    l_main = [m for main in rules.duty[backup]['backup_for'] for m in dict_slot.get('{}_{}'.format(date, main), [])]
    if key not in dict_slot or not l_main:
        return None
    if set_qualified & set(l_main):
        return 'oc_unneeded' if dict_slot[key] else None
    return None if set_qualified & set(dict_slot[key]) else 'oc_needed'


def _slot_problems(rules, qualified, dict_slot, key):
    """The problems of one slot that depend on who has which qualification: {(code, subject)}.
    Codes of the back-up duties it is part of, and 'need' per missing duties[].need."""
    date, duty = split_date_duty(key)
    l_backup = [duty] if duty in rules.backups else rules.backup_of(duty)
    set_problem = {(backup_problem(rules, qualified, dict_slot, date, backup), backup) for backup in l_backup}
    for q, n in rules.duty[duty]['need'].items() if duty in rules.duty else ():
        if dict_slot.get(key) and sum(m in qualified[q] for m in dict_slot[key]) < n:
            set_problem.add(('need', q))
    return {(code, subject) for code, subject in set_problem if code}


def _problem_text(rules, code, subject, key):
    if code == 'need':
        return '{}が {} 名必要ですが、足りなくなります'.format(
            rules.qualification[subject]['name'], rules.duty[split_date_duty(key)[1]]['need'][subject])
    name, label = rules.qualification[rules.duty[subject]['backup_without']]['name'], rules.label[subject]
    if code == 'oc_needed':
        return '{}が不在になるため、{}（{}）が必要です'.format(name, label, name)
    duty = split_date_duty(key)[1]
    main = duty if duty != subject else rules.duty[subject]['backup_for'][0]
    return '{}が{}になるため、{}は不要になります'.format(rules.label[main], name, label)


def pairing_warnings(rules, d_change, d_member, d_roster):
    """What applying all of d_change (columns date_duty -- the seat --, id_member; NaN = leave
    empty) together does to the qualifications each day needs: {seat: warning text}. Judged on the
    roster after every change, so a swap that comes with its own on-call change is fine; problems
    that were there before are left out."""
    before = {seat: _as_id(i) for seat, i in zip(d_roster['date_duty'], d_roster['id_member'])}
    change = {seat: _as_id(i) for seat, i in zip(d_change['date_duty'], d_change['id_member'])}
    dict_before, dict_after = _holders(before), _holders({**before, **change})
    qualified = {q: {i for i, flag in rules.flags(d_member, q).items() if flag} for q in rules.qualification}
    dict_warning = {}
    for seat in change:
        key = slot_of(seat)
        l_new = _slot_problems(rules, qualified, dict_after, key) - _slot_problems(rules, qualified, dict_before, key)
        if l_new:
            dict_warning[seat] = '。'.join(_problem_text(rules, code, subject, key) for code, subject in sorted(l_new))
    return dict_warning


###############################################################################
# The other rules a swap can break
###############################################################################
def overlap_warnings(rules, d_change, d_member, d_roster, dict_neighbor=None, dict_leader=None):
    """Rules script/assign.py keeps that applying all of d_change together would break, other than
    the above: {seat: warning text}. Covers duties one doctor can't have together, or has to, who
    may take a duty, and the day's leader.
    dict_neighbor: {slot: [id_member, ...]} of the adjoining months, numbered on from this month
    (0 = the day before the 1st). dict_leader: script/ect_leader.py::read_leaders."""
    dict_seat = {seat: _as_id(i) for seat, i in zip(d_roster['date_duty'], d_roster['id_member'])}
    change = {seat: _as_id(i) for seat, i in zip(d_change['date_duty'], d_change['id_member'])}
    after = {**(dict_neighbor or {}), **_holders({**dict_seat, **change})}
    qualified = {q: {i for i, flag in rules.flags(d_member, q).items() if flag} for q in rules.qualification}
    dict_row = {int(m['id_member']): m for _, m in d_member.iterrows()}
    l_forbidden = rules.forbidden_groups() + [[(a, 0), (b, offset)] for a, b, offset in rules.time_overlaps()]

    def other_duties(date, duty, l_group):
        """The duties of the groups this one is part of, seen from it: [(date, duty, days later)]."""
        return list(dict.fromkeys((date + offset_other - offset, duty_other, offset_other - offset) for group in l_group
                                  for duty_this, offset in group if duty_this == duty
                                  for duty_other, offset_other in group if (duty_other, offset_other) != (duty, offset)))

    dict_warning = {}
    for seat, id_member in change.items():
        date, duty = split_date_duty(seat)
        l_text = []
        set_here, l_broken = set(after[slot_of(seat)]), []
        for date_other, d, _ in other_duties(date, duty, [group for _, group in rules.overlap_groups('same')]):
            set_other = set(after.get('{}_{}'.format(date_other, d), ()))
            if set_other and not (set_here <= set_other or set_other <= set_here):
                l_broken.append(rules.label[d])
        if id_member is not None:
            l_overlap = ['{}の{}'.format({-1: '前日', 0: '同日', 1: '翌日'}[diff], rules.label[d])
                         for date_other, d, diff in other_duties(date, duty, l_forbidden)
                         if id_member in after.get('{}_{}'.format(date_other, d), ())]
            if l_overlap:
                l_text.append('同じ先生が' + '、'.join(dict.fromkeys(l_overlap)) + 'も担当しています')
            l_text += [rules.qualification[q]['name'] + 'ではない先生です' for q in rules.duty.get(duty, {}).get('require', [])
                       if id_member not in qualified[q]]
            # Who takes a back-up duty is a matter of the qualification, not of the title
            title = rules.title.get(dict_row[id_member]['title_short']) if id_member in dict_row else None
            if title and duty in rules.duty and duty not in rules.backups and duty not in title['duties']:
                l_text.append(title['section'] + 'の先生は担当しない枠です')
            leader = (dict_leader or {}).get(date, {}) if rules.leader and duty == rules.leader['duty'] else {}
            if leader.get('team') and id_member in dict_row and str(dict_row[id_member].get(rules.leader['team'])).strip() == leader['team']:
                l_text.append('{}のリーダー（{}先生）と同じチームです'.format(rules.short[duty], leader['name']))
        if l_broken:
            l_text.append('、'.join(dict.fromkeys(l_broken)) + 'と同じ先生にする決まりです')
        if l_text:
            dict_warning[seat] = '。'.join(l_text)
    return dict_warning


###############################################################################
# Who can take a slot over
###############################################################################
def swap_candidates(rules, key, l_holder, d_availability, d_member, id_member=None):
    """The calendar's 代理候補 for one slot, as (l_id, l_id_sub): doctors who answered 可/希望 for it
    and don't have it (l_holder). Where a qualification of the slot's doctors matters, l_id has
    those like id_member in that respect and l_id_sub the others; else l_id_sub is empty."""
    key, duty = slot_of(key), split_date_duty(key)[1]
    if key not in d_availability.index or duty not in rules.duty:
        return [], []
    s_availability = d_availability.loc[key]
    set_free = {int(i) for i in s_availability.index[s_availability > 0]} - set(l_holder)
    l_free = [int(i) for i in d_member['id_member'] if int(i) in set_free]  # the roster's order
    l_matter = _matters(rules, duty)
    if not l_matter or id_member is None:
        return l_free, []
    l_flag = [rules.flags(d_member, q) for q in l_matter]

    def like(i):
        return all(flag.get(i, False) == flag.get(id_member, False) for flag in l_flag)
    return [i for i in l_free if like(i)], [i for i in l_free if not like(i)]


def _matters(rules, duty):
    """The qualifications that make a difference among a duty's doctors."""
    return list(dict.fromkeys([rules.duty[b]['backup_without'] for b in rules.backup_of(duty)] + list(rules.duty[duty]['need'])))


def build_swap_spec(rules, year_plan, month_plan, d_roster, d_member, d_availability, d_cal, previous=None, changed_at=None):
    """swap.json's content. previous: the swap.json being replaced; a seat whose doctor is still
    the same keeps its "since". A seat whose doctor changed gets changed_at (a UTC ISO time when
    the change is an applied swap -- requests made before it are done with -- else None)."""
    d_active = active_members(d_member)
    l_active = [int(i) for i in d_active['id_member']]
    dict_seat = {seat: _as_id(i) for seat, i in zip(d_roster['date_duty'], d_roster['id_member'])}
    dict_slot = _holders(dict_seat)
    dict_label = {int(d): label for d, label in zip(d_cal['date'], d_cal['title_date'])}
    qualified = {q: {i for i, flag in rules.flags(d_member, q).items() if flag} for q in rules.qualification}
    dict_previous = (previous or {}).get('slots', {})
    dict_order = {duty: i for i, duty in enumerate(rules.l_duty)}

    slots = {}
    for seat in sorted(dict_seat, key=lambda s: (split_date_duty(s)[0], dict_order.get(split_date_duty(s)[1], 99), len(s), s)):
        id_member = dict_seat[seat]
        prev = dict_previous.get(seat)
        since = prev.get('since') if prev and prev.get('id_member') == id_member else (changed_at if prev else None)
        slot = {'id_member': id_member, 'since': since}
        slots[seat] = slot
        date, duty = split_date_duty(seat)
        if id_member is None or duty not in rules.duty:
            continue  # nobody's: only listed so "since" and the on-call state are known
        key = slot_of(seat)
        l_id, l_id_sub = swap_candidates(rules, key, dict_slot[key], d_availability, d_active, id_member)
        dict_group = {**{i: 'sub' for i in l_id_sub}, **{i: 'candidate' for i in l_id}}
        before = _slot_problems(rules, qualified, dict_slot, key)
        l_text = []   # what the choices would bring about, in words: each text once

        def warn_for(id_new):
            """What giving the seat to id_new (None: to nobody) brings about: {'warn': its code,
            'text': the place of its text in l_text}; {'warn': None}: nothing."""
            after = {**dict_slot, key: [i for i in dict_slot[key] if i != id_member] + ([] if id_new is None else [id_new])}
            # An on-call doctor becoming necessary comes first: the page then asks who it will be
            l_new = sorted(_slot_problems(rules, qualified, after, key) - before, key=lambda problem: (problem[0] == 'need', problem))
            if not l_new:
                return {'warn': None}
            text = '。'.join(_problem_text(rules, code, subject, key) for code, subject in l_new) + '。'
            if text not in l_text:
                l_text.append(text)
            return {'warn': l_new[0][0], 'text': l_text.index(text)}

        slot['label'] = f'{dict_label.get(date, date)} {rules.label[duty]}'
        slot['warn_text'] = l_text
        slot['options'] = [{'id': i, 'group': dict_group.get(i, 'other'), **warn_for(i)}
                           for i in l_active if i not in dict_slot[key]]
        l_matter = [rules.qualification[q] for q in _matters(rules, duty)]
        if l_id_sub:
            slot['sub_label'] = '交代候補（{}が異なる）'.format('、'.join(
                '・'.join(text for text in (q['name'], q['name_not']) if text) for q in l_matter))

        # The back-up duty that goes with it that day, or the other way round
        backup = duty if duty in rules.backups else next(
            (b for b in rules.backup_of(duty) if '{}_{}'.format(date, b) in dict_slot), None)
        if backup is None:
            continue
        key_backup, q = '{}_{}'.format(date, backup), rules.duty[backup]['backup_without']
        l_main = [main for main in rules.duty[backup]['backup_for'] if '{}_{}'.format(date, main) in dict_slot]
        slot.update(oc_label=rules.label[backup], main_label=rules.label[l_main[0] if l_main else rules.duty[backup]['backup_for'][0]],
                    qual_label=rules.qualification[q]['name'])
        if duty == backup:
            # An on-call slot can also be left empty -- which is fine once a main duty's doctor is
            # qualified.
            slot['can_clear'] = True
            slot.update({name + '_clear': value for name, value in warn_for(None).items()})
        elif not dict_slot[key_backup] and any(o['warn'] == 'oc_needed' for o in slot['options']):
            # Nobody holds the on-call slot, so nobody could request it: the doctor whose swap
            # makes it necessary names who takes it (possibly themselves).
            set_free = set(swap_candidates(rules, key_backup, [], d_availability, d_active)[0])
            slot['oc_slot'] = key_backup
            slot['oc_options'] = [{'id': i, 'group': 'candidate' if i in set_free else 'other'} for i in l_active if i in qualified[q]]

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
        month_rules(dp), year_plan, month_plan,
        read_roster(services.drive, dp.id_month),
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


###############################################################################
# Reading requests
###############################################################################
def read_swap_requests(config, year_plan, month_plan):
    """This month's requests from the personal pages, one dict per changed seat (a request that
    also names an on-call doctor gives two): date_duty (the seat), ymd/year/month/date/duty/
    duty_label, id_member (the new doctor; None = leave empty), id_member_from (who held it when
    requested; None = nobody), name_jpn_full, timestamp, requester, comment. Requests made before
    the seat's latest applied swap are left out: they're done with."""
    services = get_services(config, SCOPE_DRIVE_FORMS)
    dp = prep_drive_paths(config, services, year_plan, month_plan, prefix_dir='', make_data_dir=False)
    result = check_gdrive_folder(services.drive, dp.id_month, NAME_REQUEST_FOLDER)
    if not result['exist']:
        return []
    rules = month_rules(dp)
    spec = read_json(services.drive, dp.id_month, FILENAME_SWAP, default=None) or {}
    dict_slot = spec.get('slots', {})
    dict_name = {m['id_member']: m['name'] for m in spec.get('members', [])}

    l_request = []

    def add(seat, id_new, id_from, record, req):
        since = dict_slot.get(seat, {}).get('since')
        if since and pd.Timestamp(req['requested_at']) < pd.Timestamp(since):
            return
        date, duty = split_date_duty(seat)
        l_request.append({
            'date_duty': seat, 'ymd': f'{year_plan}-{month_plan:02d}-{date:02d}', 'year': year_plan, 'month': month_plan,
            'date': date, 'duty': duty, 'duty_label': rules.duty_label(duty),
            'id_member': id_new, 'id_member_from': id_from,
            'name_jpn_full': '' if id_new is None else dict_name.get(id_new, str(id_new)),
            'timestamp': req['requested_at'], 'requester': record.get('name', ''), 'comment': req.get('comment') or '',
        })

    for file in list_folder_files(services.drive, result['id_folder_child']):
        if not file['name'].endswith('.json'):
            continue
        record = read_json_by_id(services.drive, file['id'])
        id_requester = norm_id_member(record.get('id_member'))
        for seat, req in (record.get('requests') or {}).items():
            add(seat, req.get('to'), id_requester, record, req)
            if req.get('oc_to') is not None:
                date, duty = split_date_duty(seat)
                seat_backup = dict_slot.get(seat, {}).get('oc_slot') or next(
                    ('{}_{}'.format(date, b) for b in rules.backup_of(duty) if '{}_{}'.format(date, b) in dict_slot), None)
                if seat_backup:
                    add(seat_backup, req['oc_to'], None, record, req)
    return l_request
