"""The "名簿" step, before "Ask": make sure this month's config/member tab exists (copied
forward from the nearest prior month, never overwriting one that's there), then check it --
who the survey will ask, in which section, whether each has a weekly-schedule row and an email
-- so the roster can be fixed on Drive before the survey is published from it."""
from script.drive_io import get_services, prep_drive_paths, list_gsheet_tabs, get_file_web_link, SCOPE_DRIVE_FORMS
from script.helper import ensure_member_sheet, member_sheet_name, read_member
from script.parameter import l_form_section
from script.webform import read_weekly_schedule, norm_id_member


def prepare_roster(config, year_plan, month_plan):
    """Returns {'tab', 'created', 'url', 'rows': [{'id_member', 'name', 'title', 'section',
    'weekly', 'email'}], 'issues': [str], 'n_target'} -- rows are this month's active doctors."""
    services = get_services(config, SCOPE_DRIVE_FORMS)
    dp = prep_drive_paths(config, services, year_plan, month_plan, prefix_dir='', make_data_dir=False)
    id_config = dp.id_config
    name_tab = member_sheet_name(year_plan, month_plan)

    existed = name_tab in list_gsheet_tabs(services.sheets, services.drive, id_config, 'member')
    if not existed:
        ensure_member_sheet(services.drive, services.sheets, id_config, year_plan, month_plan)
        if name_tab not in list_gsheet_tabs(services.sheets, services.drive, id_config, 'member'):
            raise RuntimeError(name_tab + ' タブを作成できませんでした（前月までのタブが見つかりません）。名簿シートに手で作成してください。')
        print(name_tab + ' タブを前月の名簿から作成しました。必要なら名簿シートで修正し、もう一度チェックしてください。')
    else:
        print(name_tab + ' タブはすでにあります。')

    d_member = read_member(services.drive, services.sheets, id_config, year_plan, month_plan)
    d_active = d_member.loc[d_member['active'] == True, :]

    dict_section = {title: name for name, l_title in l_form_section for title in l_title}
    issues = []
    try:
        dict_weekly = read_weekly_schedule(services.sheets, services.drive, id_config)
        if dict_weekly is None:
            issues.append('週間スケジュール（名簿シートの weekly タブ）がありません。全員、全枠「可」から始まります。')
    except ValueError as err:
        dict_weekly = None
        issues.append('週間スケジュールに読めないセルがあります: ' + str(err))

    rows, l_unmapped, l_no_weekly, l_no_email = [], [], [], []
    for _, member in d_active.iterrows():
        id_member = norm_id_member(member['id_member'])
        section = dict_section.get(member['title_short'])
        if section is None:
            l_unmapped.append(member['name_jpn_full'] + '（' + str(member['title_short']) + '）')
        if dict_weekly is None:
            weekly = '—'
        elif id_member in dict_weekly:
            weekly = '×{}枠'.format(len(dict_weekly[id_member])) if dict_weekly[id_member] else '×なし'
        else:
            weekly = '未登録'
            if section is not None:
                l_no_weekly.append(member['name_jpn_full'])
        email = member['email'] if isinstance(member['email'], str) and member['email'].strip() else ''
        if not email:
            l_no_email.append(member['name_jpn_full'])
        rows.append({'id_member': id_member, 'name': member['name_jpn_full'], 'title': member['title_short'],
                     'section': section or '（対象外）', 'weekly': weekly, 'email': email})

    if l_unmapped:
        issues.append('調査の区分に当てはまらない職名のため、調査の対象になりません: ' + '、'.join(l_unmapped))
    if l_no_weekly:
        issues.append('週間スケジュール未登録（全枠「可」から始まります）: ' + '、'.join(l_no_weekly))
    if l_no_email:
        issues.append('メールアドレスがありません（案内メールが届きません）: ' + '、'.join(l_no_email))
    if dict_weekly:
        set_active = {r['id_member'] for r in rows}
        l_extra = sorted(str(i) for i in dict_weekly if i not in set_active)
        if l_extra:
            issues.append('週間スケジュールにあるが、この月の名簿（在籍）にいない id_member: ' + '、'.join(l_extra))

    n_target = sum(1 for r in rows if r['section'] != '（対象外）')
    print('在籍 {} 名、うち調査対象 {} 名。'.format(len(rows), n_target))
    for issue in issues:
        print('[確認] ' + issue)
    if not issues:
        print('問題は見つかりませんでした。')
    return {'tab': name_tab, 'created': not existed, 'url': get_file_web_link(services.drive, id_config, 'member'),
            'rows': rows, 'issues': issues, 'n_target': n_target}
