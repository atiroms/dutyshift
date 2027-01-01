"""The other rosters of a month: those the optimizer offers to choose from (candidates.json), and those
there were before (the snapshots under result/, one per run of 割当 or 交代). Showing them changes nothing;
use_candidate, restore_version and change_seats make another roster the month's one, as
script/replace.py::rewrite_roster would after a swap."""
import collections, datetime
import numpy as np, pandas as pd

from script.drive_io import (
    get_services, prep_drive_paths, read_csv, write_csv, read_json, write_json, find_file_id, check_gdrive_folder, list_child_folders,
    SCOPE_DRIVE_FORMS,
)
from script.helper import read_roster, roster_by_slot, read_slots
from script.rules import month_rules, seat_key, slot_of, split_date_duty

FILENAME_CANDIDATES = 'candidates.json'
FILENAME_NOTE = 'note.json'   # in a snapshot: what made it
N_VERSION = 15                # how many of the latest versions are listed
_DICT_PREFIX = {'asgn': '最適化', 'rplc': '交代を適用'}
# Worked out together with a roster by the optimizer, and what its counts are judged by afterwards
_L_FILE_PLAN = ['lim_exact', 'lim_hard', 'lim_soft', 'score_past', 'grp_score', 'score_current_plan', 'score_total_plan', 'closeduty']

# One roster the optimizer found. d_roster: helper.py::read_roster's format. figures: roster_figures
Found = collections.namedtuple('Found', 'd_roster d_closeduty figures')


def write_note(dp, what):
    """Say in a run's snapshot what it was."""
    if dp.id_data is not None:
        write_json(dp.service_drive, dp.id_data, FILENAME_NOTE, {'what': what})


###############################################################################
# Rosters to choose from
###############################################################################
def roster_figures(check, d_roster, d_slot, d_availability, d_target):
    """What to compare rosters by: [(name, number)], less being better but for the wishes met.
    check: script/conflicts.py::RosterCheck."""
    rules, dict_slot = check.rules, roster_by_slot(d_roster)
    l_problem = check.problems(dict_slot)
    l_pair = [(key, m) for key, l_id in dict_slot.items() for m in l_id]
    l_answer = [d_availability.at[key, m] for key, m in l_pair if key in d_availability.index and m in d_availability.columns]
    l_figure = [('未定の席', int((d_roster['status'] == 'skipped').sum())),
                ('守れない決まり', sum(p.level == 'hard' and p.kind != 'answer' for p in l_problem)),
                ('「なるべく」の外れ', sum(p.level == 'soft' and p.kind != 'answer' for p in l_problem)),
                ('希望の枠', int(sum(answer >= 2 for answer in l_answer)))]
    if rules.general['ask_reluctant']:
        l_figure.append(('△の枠', int(sum(0 < answer < 1 for answer in l_answer))))
    dict_class = {key: d_slot.loc[d_slot['class_' + key], 'date_duty'] for key in rules.classes}
    l_off = [abs(sum(m in dict_slot.get(slot, ()) for slot in dict_class[key]) - d_target.at[m, key])
             for key in dict_class if key in d_target.columns for m in d_target.index if not np.isnan(d_target.at[m, key])]
    l_figure.append(('目標回数とのずれ', int(round(sum(l_off)))))

    def spread(l_value):
        return round(float(max(l_value) - min(l_value)), 2) if l_value else 0
    set_holiday = set(d_slot.loc[d_slot['holiday'], 'date_duty'])
    l_count = [sum(m in dict_slot[key] for key in dict_slot if key in set_holiday) for m in check.l_member
               if any(check.dict_duty[m] & {split_date_duty(key)[1]} for key in set_holiday)]
    l_figure.append(('休日の回数の差', spread(l_count)))
    for axis, a in rules.axes.items():
        dict_score = dict(zip(d_slot['date_duty'], d_slot['score_' + axis]))
        l_member = [m for m in check.l_member if any(rules.axes[axis]['weights'].get(k) or rules.axes[axis]['weights'].get(k + ':hd')
                                                    or rules.axes[axis]['weights'].get(k + ':wd') for k in check.dict_duty[m])]
        l_figure.append(('{}の点数の差'.format(a['name']), spread([sum(dict_score.get(key, 0) for key, l_id in dict_slot.items() if m in l_id) for m in l_member])))
    return l_figure


def save_found(dp, l_found):
    """Keep the rosters found for choosing from. Just one: nothing to choose."""
    if len(l_found) < 2 and find_file_id(dp.service_drive, dp.id_month, FILENAME_CANDIDATES) is None:
        return
    l_candidate = [] if len(l_found) < 2 else [{
        'seats': [[seat, None if pd.isna(m) else int(m), status] for seat, m, status in zip(f.d_roster['date_duty'], f.d_roster['id_member'], f.d_roster['status'])],
        'closeduty': [[int(m), name, key] for m, name, key in f.d_closeduty.values], 'figures': f.figures} for f in l_found]
    for id_folder in dp.l_id_write:
        write_json(dp.service_drive, id_folder, FILENAME_CANDIDATES, {'candidates': l_candidate})


def seats_by_slot(l_seat):
    """Seats [(seat, id_member or None, status)] as the 割当 tab shows them: {slot: [(id_member or None, status)]}."""
    dict_seat = {}
    for seat, id_member, status in l_seat:
        dict_seat.setdefault(slot_of(seat), []).append((id_member, status))
    return dict_seat


def read_candidates(service_drive, id_month, d_roster):
    """[{'assign': seats_by_slot, 'figures', 'current': whether it is the month's present roster}]."""
    l_candidate = (read_json(service_drive, id_month, FILENAME_CANDIDATES, default=None) or {}).get('candidates', [])
    dict_now = {key: sorted(l_id) for key, l_id in roster_by_slot(d_roster).items()}
    l_result = []
    for c in l_candidate:
        dict_seat = seats_by_slot(c['seats'])
        l_result.append({'assign': dict_seat, 'figures': c['figures'],
                         'current': {key: sorted(m for m, _ in l if m is not None) for key, l in dict_seat.items()} == dict_now})
    return l_result


def _roster_rows(year, month, l_seat):
    return pd.DataFrame([(seat, year, month, *split_date_duty(seat), np.nan if m is None else m, status) for seat, m, status in l_seat],
                        columns=['date_duty', 'year', 'month', 'date', 'duty', 'id_member', 'status'])


def use_candidate(config, year_plan, month_plan, n):
    """Make the n-th (from 0) of the rosters to choose from the month's roster."""
    from script.replace import rewrite_roster   # which itself needs write_note
    services = get_services(config, SCOPE_DRIVE_FORMS)
    dp = prep_drive_paths(config, services, year_plan, month_plan, prefix_dir='asgn')
    c = read_json(services.drive, dp.id_month, FILENAME_CANDIDATES)['candidates'][n]
    d_close = pd.DataFrame(c['closeduty'], columns=['id_member', 'name_jpn', 'date_duty'])
    for id_folder in dp.l_id_write:
        write_csv(services.drive, id_folder, 'closeduty.csv', d_close, index=False)
    rewrite_roster(services, dp, month_rules(dp), year_plan, month_plan, _roster_rows(year_plan, month_plan, c['seats']),
                   '案 {} を採用'.format(n + 1), event='assigned')
    print('案 {} を、この月の割当にしました。'.format(n + 1))


###############################################################################
# Changing single slots by hand
###############################################################################
def with_pins(slot, l_id, l_pin):
    """Who has a slot once the doctors fixed there are in: they come first, the others stay as far as there
    is room. slot: {'cnt_max'}."""
    return l_pin + [m for m in l_id if m not in l_pin][:max(int(slot['cnt_max']) - len(l_pin), 0)]


def change_seats(config, year_plan, month_plan, dict_pin):
    """Put the doctors fixed by hand ({slot: [id_member, ...]}) into their slots and leave everything else
    as it is, without the optimizer."""
    from script.replace import rewrite_roster
    services = get_services(config, SCOPE_DRIVE_FORMS)
    dp = prep_drive_paths(config, services, year_plan, month_plan, prefix_dir='rplc')
    rules = month_rules(dp)
    d_roster = read_roster(services.drive, dp.id_month)
    _, d_slot = read_slots(dp, rules)
    dict_slot = {row['date_duty']: row for _, row in d_slot.iterrows()}
    dict_now, l_seat, set_done, n_change = roster_by_slot(d_roster), [], set(), 0
    for seat, m, status in zip(d_roster['date_duty'], d_roster['id_member'], d_roster['status']):
        key = slot_of(seat)
        if not dict_pin.get(key) or key not in dict_slot:
            l_seat.append((seat, None if pd.isna(m) else int(m), status))
        elif key not in set_done:
            set_done.add(key)
            l_id = with_pins(dict_slot[key], dict_now[key], dict_pin[key])
            n_change += sorted(l_id) != sorted(dict_now[key])
            l_new = [(m, 'assigned') for m in l_id] + [(None, 'skipped')] * (int(dict_slot[key]['cnt_min']) - len(l_id))
            l_seat += [(seat_key(key, n), m, status) for n, (m, status) in enumerate(l_new)]
    if not n_change:
        print('固定した枠は、いまの割当と同じです。')
        return False
    rewrite_roster(services, dp, rules, year_plan, month_plan, _roster_rows(year_plan, month_plan, l_seat), '手で修正')
    print('{} 枠を変更しました。ほかの枠はそのままです。'.format(n_change))
    return True


###############################################################################
# Earlier versions
###############################################################################
def _version_folders(services, dp):
    """The month's snapshots holding a roster, the latest first: [(time, prefix, folder)]."""
    result = check_gdrive_folder(services.drive, dp.id_month, 'result')
    if not result['exist']:
        return []
    l_folder = []
    for folder in list_child_folders(services.drive, result['id_folder_child']):
        prefix, _, stamp = folder['name'].partition('_')
        if prefix in _DICT_PREFIX:
            try:
                l_folder.append((datetime.datetime.strptime(stamp, '%Y%m%d_%H%M%S'), prefix, folder))
            except ValueError:
                continue
    return sorted(l_folder, key=lambda f: f[0], reverse=True)


def list_versions(config, year_plan, month_plan):
    """Read-only: [{'name': the snapshot's folder, 'time', 'what', 'changes': [(slot, before, after)] against the
    version before it (None for the oldest listed), 'assign': seats_by_slot, 'current'}], the latest
    first. before, after: names."""
    services = get_services(config, SCOPE_DRIVE_FORMS)
    dp = prep_drive_paths(config, services, year_plan, month_plan, prefix_dir='', make_data_dir=False)
    rules, dict_name = month_rules(dp), {}
    d_member = read_csv(services.drive, dp.id_month, 'member.csv')
    dict_name = {int(i): name for i, name in zip(d_member['id_member'], d_member['name_jpn'])}
    dict_now = {key: sorted(l_id) for key, l_id in roster_by_slot(read_roster(services.drive, dp.id_month)).items()}
    l_version = []
    for time, prefix, folder in _version_folders(services, dp):
        if find_file_id(services.drive, folder['id'], 'assign_date_duty.csv') is None:
            continue
        d_roster = read_roster(services.drive, folder['id'])
        note = read_json(services.drive, folder['id'], FILENAME_NOTE, default=None) or {}
        l_version.append({'name': folder['name'], 'time': time, 'what': note.get('what') or _DICT_PREFIX[prefix],
                          'roster': {key: sorted(l_id) for key, l_id in roster_by_slot(d_roster).items()},
                          'assign': seats_by_slot([(seat, None if pd.isna(m) else int(m), status) for seat, m, status
                                                   in zip(d_roster['date_duty'], d_roster['id_member'], d_roster['status'])])})
        if len(l_version) == N_VERSION:
            break

    def names(l_id):
        return '・'.join(dict_name.get(m, str(m)) for m in l_id) or '（なし）'
    for i, version in enumerate(l_version):
        before = l_version[i + 1]['roster'] if i + 1 < len(l_version) else None
        version['changes'] = None if before is None else [
            (rules.slot_label(month_plan, key), names(before.get(key, [])), names(version['roster'].get(key, [])))
            for key in sorted(set(before) | set(version['roster']), key=lambda key: (split_date_duty(key)[0], key))
            if before.get(key, []) != version['roster'].get(key, [])]
        version['current'] = version['roster'] == dict_now and not any(v['current'] for v in l_version[:i])
        del version['roster']
    return l_version


def restore_version(config, year_plan, month_plan, name):
    """Make an earlier version the month's roster again. What it was judged by (targets, limits) comes back
    with it."""
    from script.replace import rewrite_roster
    services = get_services(config, SCOPE_DRIVE_FORMS)
    dp = prep_drive_paths(config, services, year_plan, month_plan, prefix_dir='rplc')
    l_folder = [(time, prefix, folder) for time, prefix, folder in _version_folders(services, dp) if folder['id'] != dp.id_data]
    time, folder = next((time, folder) for time, _, folder in l_folder if folder['name'] == name)
    d_roster = read_roster(services.drive, folder['id'])
    id_plan = next((f['id'] for t, _, f in l_folder if t <= time and find_file_id(services.drive, f['id'], 'lim_exact.csv')), None)
    for file in _L_FILE_PLAN if id_plan else []:
        if find_file_id(services.drive, id_plan, file + '.csv') is not None:
            d = read_csv(services.drive, id_plan, file + '.csv')
            for id_folder in dp.l_id_write:
                write_csv(services.drive, id_folder, file + '.csv', d, index=False)
    rewrite_roster(services, dp, month_rules(dp), year_plan, month_plan, d_roster, '{:%m/%d %H:%M} の版に戻した'.format(time))
    print('{:%Y/%m/%d %H:%M} の割当に戻しました。'.format(time))
