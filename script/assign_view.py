"""What the 割当 tab shows of a month: its slots, doctors, answers, roster, and what is wrong with it. Read
only, and quiet (it runs in the background, script/gui_base.py::run_bg)."""
import pandas as pd

from script.conflicts import RosterCheck
from script.drive_io import (
    get_services, prep_drive_paths, list_folder_files, read_csv, read_member_matrix_csv, SCOPE_DRIVE_FORMS,
)
from script.ect_leader import read_leaders
from script.helper import (
    active_members, answer_caps, load_drive_config, prep_assign_previous, read_manual_assign, read_member, read_roster, read_slots,
    roster_by_slot, split_lim,
)
from script.rules import month_rules, slot_of, split_date_duty
from script.versions import read_candidates


def load_assign_view(config, year_plan, month_plan, dict_thr=None):
    """Read-only: everything the 割当 tab's roster grid shows, in one call. Returns
    {'month', 'rules': the month's Rules,
     'slots': [{'date_duty', 'date', 'duty', 'holiday', 'cnt_min', 'cnt_max'}],
     'members': {id_member: {'name': short, 'full': full name}} (active doctors),
     'manual': {date_duty: [id_member, ...]} (assign_manual.csv),
     'availability': {date_duty: {id_member: 0/0.5/1/2}} or {} before "Collect",
     'assign': {date_duty: [(id_member or None, status), ...]} or {} before "Assign",
     'warnings': [str] (target deviations, unfilled slots and why, and what the roster breaks of the rules),
     'check': script/conflicts.py::RosterCheck, or None if the roster of doctors has a cell that can't be read,
     'candidates': script/versions.py::read_candidates}.
    dict_thr(rules): the distances to go by ({close rule: {'thr_hard', 'thr_soft'}}), if not the rules' own.
    Raises if date_duty.csv is missing (the survey for this month hasn't been made yet)."""
    services = get_services(config, SCOPE_DRIVE_FORMS)
    dp = prep_drive_paths(config, services, year_plan, month_plan, prefix_dir='asgn', make_data_dir=False)
    rules = month_rules(dp)
    l_name = {f['name'] for f in list_folder_files(services.drive, dp.id_month)}

    d_cal, d_slot = read_slots(dp, rules)
    slots = [{'date_duty': r['date_duty'], 'date': int(r['date']), 'duty': r['duty'], 'holiday': bool(r['holiday']),
              'cnt_min': int(r['cnt_min']), 'cnt_max': int(r['cnt_max'])} for _, r in d_slot.iterrows()]
    d_member_all = read_member(dp.service_drive, dp.service_sheets, dp.id_config, year_plan, month_plan, rules)
    d_member = active_members(d_member_all)
    members = {int(r['id_member']): {'name': r['name_jpn'], 'full': r['name_jpn_full']} for _, r in d_member.iterrows()}
    manual = read_manual_assign(services.drive, dp.id_month) if 'assign_manual.csv' in l_name else {}

    availability, dict_cap = {}, {}
    if 'availability.csv' in l_name:
        d_av = read_member_matrix_csv(services.drive, dp.id_month, 'availability.csv')
        availability = {dd: {int(i): int(v) if v == int(v) else float(v) for i, v in row.items() if not pd.isna(v)} for dd, row in d_av.iterrows()}
        if 'info.csv' in l_name:
            dict_cap = answer_caps(rules, read_csv(services.drive, dp.id_month, 'info.csv'), list(members))

    check, l_problem, warnings = None, [], []
    try:
        dict_leader = {}
        if rules.leader:
            l_date = [s['date'] for s in slots if s['duty'] == rules.leader['duty']]
            dict_leader = read_leaders(services.sheets, load_drive_config(services.drive, dp.id_config), rules, year_plan, month_plan, l_date, d_member)
        check = RosterCheck(rules, year_plan, month_plan, d_cal, d_slot, d_member_all, prep_assign_previous(dp, year_plan, month_plan, quiet=True),
                            split_lim(d_member, rules)[0], dict_cap, dict_thr(rules) if dict_thr else None, availability, dict_leader)
    except ValueError as err:   # says which cell
        warnings.append(str(err))

    def label(date_duty):
        return rules.slot_label(month_plan, date_duty)
    assign, candidates = {}, []
    if 'assign_date_duty.csv' in l_name:
        d_roster = read_roster(services.drive, dp.id_month)
        for _, r in d_roster.iterrows():
            assign.setdefault(slot_of(r['date_duty']), []).append((None if pd.isna(r['id_member']) else int(r['id_member']), r['status']))
        candidates = read_candidates(services.drive, dp.id_month, d_roster)
        l_problem = check.problems(roster_by_slot(d_roster)) if check else []
        warnings += unfilled_warnings(check, assign) if check else []
        if 'deviation_summary.csv' in l_name:
            d_dev = read_csv(services.drive, dp.id_month, 'deviation_summary.csv')
            for _, r in d_dev.iterrows():
                name = '{} {}'.format(r['name_jpn'], rules.classes.get(r['class_duty'], {}).get('name') or r['class_duty'])
                hard, exact = int(r['deviation_hard']), int(r['deviation_exact'])
                if hard > 0:
                    warnings.append('{}: 上限を {} 回超えています'.format(name, hard))
                elif hard < 0:
                    warnings.append('{}: 下限に {} 回足りません'.format(name, -hard))
                elif exact:
                    warnings.append('{}: 目標回数より {} 回{}'.format(name, abs(exact), '多い' if exact > 0 else '少ない'))
    return {'month': month_plan, 'rules': rules, 'slots': slots, 'members': members, 'manual': manual, 'availability': availability,
            'assign': assign, 'warnings': warnings + rule_warnings(check, l_problem), 'check': check, 'candidates': candidates}


def unfilled_warnings(check, assign):
    """The slots of a roster (load_assign_view's 'assign') with a seat nobody was found for, and why."""
    dict_slot = {key: [m for m, _ in l if m is not None] for key, l in assign.items()}
    return ['{} の担当者を決められませんでした。{}'.format(check.label(key), check.why_nobody(dict_slot, key))
            for key, l in assign.items() if any(status == 'skipped' for _, status in l)]


def rule_warnings(check, l_problem):
    """What a roster breaks of the rules (RosterCheck.problems), as the 割当 tab lists it. Counts are left
    out: they are judged by the targets of the run."""
    l_text, dict_close = [], {}
    for p in l_problem:
        if p.kind == 'distance':
            dict_close.setdefault(p.id_member, set()).update(p.keys)
        elif p.kind not in ('count', 'short') and (p.level == 'hard' or p.kind in ('company', 'hours', 'weekend')):
            l_text.append(check.describe(p))
    return l_text + ['{}: 間隔の近い担当 {}'.format(check.dict_name[m], check.labels(sorted(set_key, key=split_date_duty)))
                     for m, set_key in dict_close.items()]


def roster_counts(view, assign):
    """How many duties each doctor has in a roster, the most first: [{'name', 'cnt', 'duties', 'hours'}]. view:
    load_assign_view. hours: expected overtime and its limit, '' where there is none."""
    rules, check, dict_key = view['rules'], view['check'], {m: [] for m in view['members']}
    for key, l_seat in assign.items():
        for m, _ in l_seat:
            if m in dict_key:
                dict_key[m].append(key)
    l_count = []
    for m, l_key in dict_key.items():
        hours = ''
        if check and rules.hours:
            hours = '{:g}'.format(round(sum(check.dict_hours.get(key, 0) for key in l_key), 1))
            hours += ' / {:g}'.format(check.facts.hours[m]) if m in check.facts.hours else ''
        l_count.append({'name': view['members'][m]['name'], 'cnt': len(l_key), 'hours': hours,
                        'duties': '、'.join(rules.slot_label(view['month'], key) for key in sorted(l_key, key=split_date_duty))})
    return sorted(l_count, key=lambda c: -c['cnt'])
