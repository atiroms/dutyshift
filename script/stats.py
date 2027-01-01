"""Counting over several months, for the 集計 tab: who had how many of which duties, on weekdays and holidays,
the hours of overtime they count as and the allowances for them; and one month's duties by day, as
attendance systems ask for them. Read only, and quiet (it runs in the background).

Every month is counted by its own rules (names, hours and allowances of its duties)."""
import collections
import pandas as pd

from script.drive_io import (
    get_services, prep_drive_paths, resolve_folder_id, find_file_id, list_month_folders, month_folder_path, read_csv, SCOPE_DRIVE_FORMS,
)
from script.helper import read_roster, read_slots, roster_by_slot
from script.rules import as_flag, month_rules, split_date_duty

# One month, read once: l_duty: [(duty label)] in order. rows: [(id_member, duty label, holiday, hours, pay)], one per
# doctor and slot. names: {id_member: name}. active: {id_member}. has_hours, has_pay: whether the rules say any
MonthCount = collections.namedtuple('MonthCount', 'l_duty rows names active has_hours has_pay')


def list_roster_months(config):
    """[(year, month)] of every month with a folder, the earliest first."""
    services = get_services(config, SCOPE_DRIVE_FORMS)
    return [(int(ym[:4]), int(ym[4:])) for ym in list_month_folders(services.drive, resolve_folder_id(services.drive, ''))]


def count_month(config, year, month):
    """MonthCount, or None if the month has no roster."""
    services = get_services(config, SCOPE_DRIVE_FORMS)
    id_month = resolve_folder_id(services.drive, month_folder_path(year, month))
    if find_file_id(services.drive, id_month, 'assign_date_duty.csv') is None:
        return None
    dp = prep_drive_paths(config, services, year, month, prefix_dir='', make_data_dir=False)
    rules = month_rules(dp)
    d_cal, d_slot = read_slots(dp, rules)
    d_member = read_csv(services.drive, dp.id_month, 'member.csv')
    dict_hours, l_row = rules.slot_hours(d_slot, d_cal), []
    dict_holiday = dict(zip(d_slot['date_duty'], d_slot['holiday'].astype(bool)))
    for key, l_id in roster_by_slot(read_roster(services.drive, dp.id_month)).items():
        duty = split_date_duty(key)[1]
        if key in dict_holiday:
            l_row += [(m, rules.label[duty], dict_holiday[key], dict_hours[key], rules.duty_pay(duty, dict_holiday[key])) for m in l_id]
    l_duty = rules.duty.values()
    return MonthCount([rules.label[duty] for duty in rules.l_duty if rules.is_held(duty) or any(row[1] == rules.label[duty] for row in l_row)], l_row,
                      {int(i): name for i, name in zip(d_member['id_member'], d_member['name_jpn_full'])},
                      {int(i) for i, flag in zip(d_member['id_member'], d_member['active']) if as_flag(flag)},
                      bool(rules.hours) or any(d['hours_wd'] is not None or d['hours_hd'] is not None for d in l_duty),
                      any(d['pay_wd'] or d['pay_hd'] for d in l_duty))


def period_table(l_month):
    """The doctors' sums over several MonthCounts: (header, rows), the busiest first. Every cell but the name is a number.
    勤務月: the months a doctor was on the roster, which the average per month goes by."""
    l_duty = list(dict.fromkeys(label for c in l_month for label in c.l_duty))
    has_hours, has_pay = any(c.has_hours for c in l_month), any(c.has_pay for c in l_month)
    dict_name = {m: name for c in l_month for m, name in c.names.items()}
    rows = []
    for m, name in dict_name.items():
        l_row = [row for c in l_month for row in c.rows if row[0] == m]
        n_month = sum(m in c.active or any(row[0] == m for row in c.rows) for c in l_month)
        if not n_month:
            continue
        count = collections.Counter(row[1] for row in l_row)
        row = [name, len(l_row), n_month, round(len(l_row) / n_month, 1), sum(not r[2] for r in l_row), sum(r[2] for r in l_row)]
        row += [count[label] for label in l_duty]
        row += [round(sum(r[3] for r in l_row), 1)] if has_hours else []
        row += [int(round(sum(r[4] for r in l_row)))] if has_pay else []
        rows.append(row)
    header = ['氏名', '合計', '勤務月', '月平均', '平日', '休日'] + l_duty + (['時間外（h）'] if has_hours else []) + (['手当（円）'] if has_pay else [])
    return header, sorted(rows, key=lambda row: -row[1])


def attendance_table(config, year, month):
    """Who had what on which day of a month: (header, rows), one row per doctor and one column per day, with the codes of
    the duties (duties[].code, else their short names). None without a roster."""
    services = get_services(config, SCOPE_DRIVE_FORMS)
    dp = prep_drive_paths(config, services, year, month, prefix_dir='', make_data_dir=False)
    if find_file_id(services.drive, dp.id_month, 'assign_date_duty.csv') is None:
        return None
    rules = month_rules(dp)
    d_member = read_csv(services.drive, dp.id_month, 'member.csv')
    l_date = sorted(int(date) for date in read_csv(services.drive, dp.id_month, 'calendar.csv')['date'])
    dict_cell = collections.defaultdict(list)
    for key, l_id in roster_by_slot(read_roster(services.drive, dp.id_month)).items():
        date, duty = split_date_duty(key)
        for m in l_id:
            dict_cell[m, date].append(duty)

    def code(duty):
        return (rules.duty[duty]['code'] or rules.short[duty]) if duty in rules.duty else duty
    rows = [[int(m), name] + ['・'.join(code(duty) for duty in rules.sort_duties(dict_cell[m, date])) for date in l_date]
            for m, name, flag in zip(d_member['id_member'], d_member['name_jpn_full'], d_member['active'])
            if as_flag(flag) or any((m, date) in dict_cell for date in l_date)]
    return ['ID', '氏名'] + ['{}/{}'.format(month, date) for date in l_date], rows


def save_table(path, header, rows):
    """A CSV file that Excel opens with the right characters."""
    pd.DataFrame(rows, columns=header).to_csv(path, index=False, encoding='utf-8-sig')
