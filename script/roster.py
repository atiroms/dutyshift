"""The "名簿" step, before "Ask": make sure this month's config/member tab exists (copied
forward from the nearest prior month, never overwriting one that's there), then check it against
the department's rules -- who the survey will ask, in which section and about which duties,
whether each has a weekly-schedule row and an email, whether the limits can be read -- so the
roster can be fixed on Drive before the survey is published from it."""
from script.drive_io import (
    get_services, prep_drive_paths, find_file_id, list_gsheet_tabs, get_file_web_link, append_gsheet_columns, SCOPE_DRIVE_FORMS,
)
from script.helper import (
    ensure_member_sheet, member_sheet_name, read_member_tab, complete_member, active_members, parse_limit, score_groups,
    ROW_MEMBER_KEY,
)
from script.rules import month_rules
from script.webform import read_weekly_schedule, norm_id_member, WEEKLY_TAB


def unlimited_duties(rules, member, dict_group):
    """The duties nothing keeps one doctor's count of in check: in no class with an upper limit, and
    in no score on which they are compared with somebody. dict_group: helper.py::score_groups."""
    def has_limit(key):
        try:
            return parse_limit(member[key])[1] is not None
        except ValueError:
            return True   # reported on its own
    set_class = {key for key in rules.classes if has_limit(key)}
    set_axis = {axis for axis, d in dict_group.items() if any(member['id_member'] in l and len(l) > 1 for l in d.values())}
    return [duty for duty in rules.member_duties(member) if rules.is_held(duty) and any(
        not any(rules.in_class(key, duty, holiday) for key in set_class)
        and not any(rules.score(axis, duty, holiday) for axis in set_axis) for holiday in (False, True))]


def prepare_roster(config, year_plan, month_plan):
    """Returns {'tab', 'created', 'url', 'rows': [{'id_member', 'name', 'title', 'section', 'duties',
    'weekly', 'email'}], 'issues': [str], 'n_target', 'missing': [(key, name)]} -- rows are this
    month's active doctors, missing the columns the rules use that the tab doesn't have."""
    services = get_services(config, SCOPE_DRIVE_FORMS)
    dp = prep_drive_paths(config, services, year_plan, month_plan, prefix_dir='', make_data_dir=False)
    id_config = dp.id_config
    rules = month_rules(dp)
    name_tab = member_sheet_name(year_plan, month_plan)

    if find_file_id(services.drive, id_config, 'member') is None:
        raise FileNotFoundError('名簿シート（config/member）がまだありません。「設定」タブの「準備・接続先」で作成してください。')
    existed = name_tab in list_gsheet_tabs(services.sheets, services.drive, id_config, 'member')
    if not existed:
        ensure_member_sheet(services.drive, services.sheets, id_config, year_plan, month_plan)
        if name_tab not in list_gsheet_tabs(services.sheets, services.drive, id_config, 'member'):
            raise RuntimeError(name_tab + ' タブを作成できませんでした（前月までのタブが見つかりません）。名簿シートに手で作成してください。')
        print(name_tab + ' タブを前月の名簿から作成しました。必要なら名簿シートで修正し、もう一度チェックしてください。')
    else:
        print(name_tab + ' タブはすでにあります。')

    d_member, l_missing = complete_member(read_member_tab(services.drive, services.sheets, id_config, year_plan, month_plan), rules)
    d_active = active_members(d_member)
    dict_section = {title: name for name, l_title in rules.sections for title in l_title}
    dict_label = {key: name for key, name, _ in rules.member_columns()}

    issues = []
    if l_missing:
        issues.append('名簿にない列: ' + '、'.join('{}（{}）'.format(key, dict_label[key]) for key in l_missing)
                      + '。資格は「だれにもない」、回数は「上限なし」、公平さは「全員を比べる」として扱います。')
    try:
        dict_weekly, l_no_column = read_weekly_schedule(services.sheets, services.drive, id_config, rules)
        if dict_weekly is None:
            issues.append('週間スケジュール（名簿シートの ' + WEEKLY_TAB + ' タブ）がありません。全員、全枠「可」から始まります。')
        if l_no_column:
            issues.append('週間スケジュールにない列（全員「可」から始まります）: ' + '、'.join(l_no_column))
    except ValueError as err:
        dict_weekly = None
        issues.append('週間スケジュールに読めないセルがあります: ' + str(err))

    for key, c in rules.classes.items():
        for name, value in zip(d_active['name_jpn_full'], d_active[key]):
            try:
                parse_limit(value)
            except ValueError as err:
                issues.append('{} の「{}」（{} 列）が読めません: {}'.format(name, c['name'], key, err))
    for key, what in (('name_jpn_full', '氏名'), ('name_jpn', '略称')):
        l_twice = sorted(set(d_active.loc[d_active[key].duplicated(), key]))
        if l_twice:
            issues.append('同じ' + what + 'の先生がいます（区別できるように変えてください）: ' + '、'.join(l_twice))

    rows, l_unmapped, l_no_duty, l_no_weekly, l_no_email, l_unlimited = [], [], [], [], [], []
    dict_group = score_groups(d_active, rules)
    for _, member in d_active.iterrows():
        id_member, name = norm_id_member(member['id_member']), member['name_jpn_full']
        section, l_duty = dict_section.get(member['title_short']), [k for k in rules.member_duties(member) if rules.is_held(k)]
        if section is None:
            l_unmapped.append(name + '（' + (member['title_short'] or '空欄') + '）')
        elif not l_duty:
            l_no_duty.append(name)
        else:
            l_free = unlimited_duties(rules, member, dict_group)
            if l_free:
                l_unlimited.append('{}（{}）'.format(name, '・'.join(rules.short[duty] for duty in l_free)))
        if dict_weekly is None:
            weekly = '—'
        elif id_member in dict_weekly:
            weekly = '×{}枠'.format(len(dict_weekly[id_member])) if dict_weekly[id_member] else '×なし'
        else:
            weekly = '未登録'
            if l_duty:
                l_no_weekly.append(name)
        if not member['email']:
            l_no_email.append(name)
        rows.append({'id_member': id_member, 'name': name, 'title': member['title_short'],
                     'section': section if l_duty else '（対象外）', 'duties': '・'.join(rules.short[duty] for duty in l_duty),
                     'weekly': weekly, 'email': member['email']})

    if l_unmapped:
        issues.append('設定にない職名のため、調査の対象になりません: ' + '、'.join(l_unmapped))
    if l_no_duty:
        issues.append('担当できる枠がないため、調査の対象になりません: ' + '、'.join(l_no_duty))
    if l_unlimited:
        issues.append('回数の上限も、公平さを比べる相手もないため、何回でも割り当てることがあります: ' + '、'.join(l_unlimited))
    if l_no_weekly:
        issues.append('週間スケジュール未登録（全枠「可」から始まります）: ' + '、'.join(l_no_weekly))
    if l_no_email:
        issues.append('メールアドレスがありません（案内メールが届きません）: ' + '、'.join(l_no_email))
    if dict_weekly:
        set_active = {r['id_member'] for r in rows}
        l_extra = sorted(str(i) for i in dict_weekly if i not in set_active)
        if l_extra:
            issues.append('週間スケジュールにあるが、この月の名簿（在籍）にいない id_member: ' + '、'.join(l_extra))

    n_target = sum(1 for r in rows if r['duties'])
    print('在籍 {} 名、うち調査対象 {} 名。'.format(len(rows), n_target))
    for issue in issues:
        print('[確認] ' + issue)
    if not issues:
        print('問題は見つかりませんでした。')
    return {'tab': name_tab, 'created': not existed, 'url': get_file_web_link(services.drive, id_config, 'member'),
            'rows': rows, 'issues': issues, 'n_target': n_target, 'missing': [(key, dict_label[key]) for key in l_missing]}


def add_missing_columns(config, year_plan, month_plan):
    """Add the columns the rules use that the month's roster tab doesn't have: blank ones at its
    right end, with the key in the key row and the name above it."""
    services = get_services(config, SCOPE_DRIVE_FORMS)
    dp = prep_drive_paths(config, services, year_plan, month_plan, prefix_dir='', make_data_dir=False)
    rules = month_rules(dp)
    _, l_missing = complete_member(read_member_tab(services.drive, services.sheets, dp.id_config, year_plan, month_plan), rules)
    if l_missing:
        dict_label = {key: name for key, name, _ in rules.member_columns()}
        append_gsheet_columns(services.sheets, services.drive, dp.id_config, 'member', member_sheet_name(year_plan, month_plan),
                              [[''] * (ROW_MEMBER_KEY - 1) + [dict_label[key], key] for key in l_missing])
    print('名簿の右端に列を追加しました: ' + '、'.join(l_missing) if l_missing else '足りない列はありません。')
