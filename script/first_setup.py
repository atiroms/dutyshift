"""What a department needs on Google Drive before its first month (the 設定 tab's 準備・接続先): the roster
sheet config/member, the notification emails' wording template/*.json, and config/config.json with
the addresses of the calendar and the survey page. setup_status says what is there,
create_setup_files makes what isn't, from the department's rules (script/rules.py). Nothing that
exists is ever overwritten; save_drive_config changes config.json as asked."""
import re

from script.drive_io import (
    get_services, resolve_folder_id, find_file_id, get_file_web_link, read_json, write_json, list_gsheet_tabs, ensure_gsheet_tab,
    SCOPE_DRIVE_FORMS,
)
from script.helper import member_sheet_name
from script.rules import FILENAME_RULES, load_rules
from script.webform import WEEKLY_TAB, weekly_columns

FILENAME_CONFIG = 'config.json'
# config.json's fields: [(key, name, what it is)]
CONFIG_FIELDS = [
    ('url_webapp', '調査ページの Web アプリ', 'Google Apps Script をデプロイしたときの URL（https://script.google.com/…/exec）。作り方は gas/README.md にあります。'),
    ('url_page', '調査ページの公開先', '調査ページを GitHub Pages などに置いた場合の URL。空欄なら、上の Web アプリの URL を先生方に案内します。'),
    ('id_calendar', '共有カレンダーの ID', '勤務表を公開する Google カレンダーの「設定と共有」にある「カレンダー ID」（…@group.calendar.google.com）。空欄ならカレンダーは使いません。'),
    ('l_email_extra_fixed', '確定メールの追加の宛先', '先生方のほかに、確定メールを送る相手のメールアドレス（複数なら「、」で区切る）。'),
    ('id_template_form', 'Google Form のひな形', '調査に Google Form を使うときだけ必要です。質問のない空のフォームを作り、その URL を貼ってください。'),
    ('id_ect_leader', 'リーダーの表', 'その日のリーダーを別の Google Sheet で決めているときだけ必要です。その表の URL を貼ってください。'),
]

# The emails' first wording. {survey} and {contact} are filled in here, from the rules; what stays in
# braces, every time an email is drafted.
_TEMPLATE = {
    'announce': {
        'subject': '{year}年{month}月の{survey}のお願い（{deadline}締切）',
        'body': '<p>先生方</p><p>{year}年{month}月の{survey}です。下のボタンから、<b>{deadline}</b>までにご回答ください。'
                '締切までは何度でも直せます。</p><p>{button}</p><p>{contact}</p>',
        'button_label': '回答する'},
    'reminder': {
        'subject': '【再送】{year}年{month}月の{survey}のお願い（{deadline}締切）',
        'body': '<p>先生方</p><p>{year}年{month}月の{survey}に、まだご回答をいただいていません。'
                'お手数ですが、<b>{deadline}</b>までにご回答ください。</p><p>{button}</p><p>{contact}</p>',
        'button_label': '回答する'},
    'dropin': {
        'subject': '{year}年{month}月の勤務表（暫定版）のご確認',
        'body': '<p>先生方</p><p>{year}年{month}月の勤務表（暫定版）ができました。<b>{deadline}</b>までにご確認ください。</p>'
                '<p>{button}</p><p>{button_replace}</p><p>{contact}</p>',
        'button_label': '勤務表（暫定版）を見る'},
    'fixed': {
        'subject': '{year}年{month}月の勤務表が確定しました',
        'body': '<p>先生方</p><p>{year}年{month}月の勤務表が確定しました。</p><p>{button}</p><p>{button_replace}</p><p>{contact}</p>',
        'button_label': '勤務表を見る'},
}
_TEMPLATE_NAME = {'announce': '調査の案内', 'reminder': '未回答のリマインダー', 'dropin': '暫定版の確認依頼', 'fixed': '確定通知'}


def _folders(config):
    """(services, id of config/, id of template/), creating the folders."""
    services = get_services(config, SCOPE_DRIVE_FORMS)
    return services, resolve_folder_id(services.drive, 'config', create=True), resolve_folder_id(services.drive, 'template', create=True)


def setup_status(config, year_plan, month_plan):
    """{'items': [(what, state, detail)], 'config': config.json's content, 'url_member'}. state: 'ok' |
    'missing' (create_setup_files makes it) | 'todo' (for somebody to fill in)."""
    services, id_config, id_template = _folders(config)
    rules = load_rules(services.drive, id_config)
    l_tab = list_gsheet_tabs(services.sheets, services.drive, id_config, 'member') if find_file_id(services.drive, id_config, 'member') else []
    l_month = sorted(tab for tab in l_tab if re.fullmatch(r'member_\d{6}', tab))
    dict_config = read_json(services.drive, id_config, FILENAME_CONFIG, default=None)
    items = []

    saved_at = (read_json(services.drive, id_config, FILENAME_RULES, default=None) or {}).get('saved_at', '')
    if rules.source == 'builtin':
        items.append(('枠や資格などの設定', 'todo', 'まだ保存していません（組み込みの設定「{}」を使います）'.format(rules.general['title'])))
    else:
        items.append(('枠や資格などの設定', 'ok', '保存済み' + ('（{}）'.format(saved_at[:10].replace('-', '/')) if saved_at else '')))
    if l_month:
        items.append(('名簿シート', 'ok', '、'.join(l_month[-3:])))
    else:
        items.append(('名簿シート', 'missing', member_sheet_name(year_plan, month_plan) + ' タブを作成します'))
    if WEEKLY_TAB in l_tab:
        items.append(('週間スケジュール', 'ok', '名簿シートの {} タブ'.format(WEEKLY_TAB)))
    elif weekly_columns(rules):
        items.append(('週間スケジュール', 'missing', '名簿シートに {} タブを作成します'.format(WEEKLY_TAB)))
    for name, label in _TEMPLATE_NAME.items():
        exists = find_file_id(services.drive, id_template, name + '.json') is not None
        items.append(('メールの文面：' + label, 'ok' if exists else 'missing', 'template/{}.json'.format(name)))
    if dict_config is None:
        items.append(('接続先の設定', 'missing', 'config/' + FILENAME_CONFIG))
    dict_config = dict_config or {}
    for key, label, without in (('url_webapp', '調査ページ', '「接続先」に URL を入れてください（Google Form だけを使うなら不要）'),
                                ('id_calendar', '共有カレンダー', '「接続先」に ID を入れてください（使わないなら不要）')):
        items.append((label, 'ok' if dict_config.get(key) else 'todo', '設定済み' if dict_config.get(key) else without))
    return {'items': items, 'config': dict_config, 'url_member': get_file_web_link(services.drive, id_config, 'member') if l_tab else None}


def member_tab(rules):
    """A new roster tab's (values, build_requests): headings, the row of column keys and, for every
    title, a sample row that isn't in use (active is FALSE)."""
    l_col = rules.member_columns()
    l_title = list(rules.title)
    dict_hint = {'title_short': '／'.join(l_title), 'active': 'TRUE＝在籍', 'id_member': '重ならない番号', 'name_jpn': '勤務表に出る名前'}
    dict_kind = {'flag': 'あれば TRUE', 'limit': '例：3、1〜2、2(1〜3)。空欄は上限なし', 'group': '同じ番号どうしを比べる。-は比べない',
                 'leader': '月〜金。いなければ -', 'team': 'チーム名。なければ -'}
    sample = {'base': '', 'flag': False, 'limit': '', 'group': 1, 'leader': '-', 'team': '-'}
    values = [['先生を 1 行ずつ書いてください。4 行目の記号は、プログラムが使うので変えないでください。'],
              [dict_hint.get(key, dict_kind.get(kind, '')) for key, _, kind in l_col],
              [name for _, name, _ in l_col], [key for key, _, _ in l_col]]
    for i, title in enumerate(l_title):
        row = {'id_member': i + 1, 'name_jpn': '見本{}'.format(i + 1), 'name_jpn_full': '見本 {}'.format(i + 1), 'title_short': title, 'active': False}
        values.append([row.get(key, sample[kind]) for key, _, kind in l_col])

    def build_requests(id_sheet):
        def area(r0, r1, c0, c1):
            return {'sheetId': id_sheet, 'startRowIndex': r0, 'endRowIndex': r1, 'startColumnIndex': c0, 'endColumnIndex': c1}

        def look(r0, r1, fmt):
            return {'repeatCell': {'range': area(r0, r1, 0, len(l_col)), 'cell': {'userEnteredFormat': fmt},
                                   'fields': 'userEnteredFormat(' + ','.join(fmt) + ')'}}
        gray = {'red': .45, 'green': .45, 'blue': .45}
        l_request = [
            look(1, 2, {'textFormat': {'fontSize': 8, 'foregroundColor': gray}, 'wrapStrategy': 'WRAP', 'verticalAlignment': 'BOTTOM'}),
            look(2, 3, {'textFormat': {'bold': True}, 'backgroundColor': {'red': .9, 'green': .93, 'blue': .97}}),
            look(3, 4, {'textFormat': {'fontSize': 9, 'foregroundColor': gray}}),
            {'updateSheetProperties': {'properties': {'sheetId': id_sheet, 'gridProperties': {'frozenRowCount': 4, 'frozenColumnCount': 2}},
                                       'fields': 'gridProperties.frozenRowCount,gridProperties.frozenColumnCount'}},
            {'updateDimensionProperties': {'range': {'sheetId': id_sheet, 'dimension': 'COLUMNS', 'startIndex': 0, 'endIndex': len(l_col)},
                                           'properties': {'pixelSize': 110}, 'fields': 'pixelSize'}}]
        # Limits stay text: Google Sheets would turn a typed 1-3 into a date
        for i, (key, _, kind) in enumerate(l_col):
            if kind == 'limit':
                l_request.append({'repeatCell': {'range': area(4, 200, i, i + 1), 'cell': {'userEnteredFormat': {'numberFormat': {'type': 'TEXT'}}},
                                                 'fields': 'userEnteredFormat.numberFormat'}})
            condition = {'type': 'BOOLEAN'} if kind == 'flag' or key == 'active' else \
                {'type': 'ONE_OF_LIST', 'values': [{'userEnteredValue': title} for title in l_title]} if key == 'title_short' else None
            if condition:
                l_request.append({'setDataValidation': {'range': area(4, 200, i, i + 1), 'rule': {'condition': condition, 'showCustomUi': True}}})
        return l_request
    return values, build_requests


def weekly_tab(rules):
    """A new weekly-schedule tab's values: the heading row, and the sample rows of member_tab."""
    l_col = weekly_columns(rules)
    return [['id_member', '氏名', '職名'] + l_col] \
        + [[i + 1, '見本 {}'.format(i + 1), title] + [''] * len(l_col) for i, title in enumerate(rules.title)]


def email_templates(rules):
    """{name: {'subject', 'body', 'button_label'}}"""
    def fill(text):
        return text.replace('{survey}', rules.general['survey_name']).replace('{contact}', rules.general['contact'])
    return {name: {key: fill(text) for key, text in d.items()} for name, d in _TEMPLATE.items()}


def create_setup_files(config, year_plan, month_plan):
    """Make whatever setup_status calls missing; the roster tab is the one of the given month."""
    services, id_config, id_template = _folders(config)
    rules = load_rules(services.drive, id_config)
    l_tab = list_gsheet_tabs(services.sheets, services.drive, id_config, 'member') if find_file_id(services.drive, id_config, 'member') else []
    n_new = 0
    if not any(re.fullmatch(r'member_\d{6}', tab) for tab in l_tab):
        name_tab = member_sheet_name(year_plan, month_plan)
        values, build_requests = member_tab(rules)
        ensure_gsheet_tab(services.sheets, services.drive, id_config, 'member', name_tab, values, build_requests)
        print('名簿シートに {} タブを作成しました。見本の行を消して、先生を書いてください。'.format(name_tab))
        n_new += 1
    if WEEKLY_TAB not in l_tab and weekly_columns(rules):
        ensure_gsheet_tab(services.sheets, services.drive, id_config, 'member', WEEKLY_TAB, weekly_tab(rules))
        print('名簿シートに {} タブを作成しました。毎週決まって入れない曜日に「×」を書きます（第何週だけなら「×第1,3」）。'.format(WEEKLY_TAB))
        n_new += 1
    for name, dict_email in email_templates(rules).items():
        if find_file_id(services.drive, id_template, name + '.json') is None:
            write_json(services.drive, id_template, name + '.json', dict_email)
            print('メールの文面を作成しました：{}（template/{}.json）'.format(_TEMPLATE_NAME[name], name))
            n_new += 1
    if find_file_id(services.drive, id_config, FILENAME_CONFIG) is None:
        write_json(services.drive, id_config, FILENAME_CONFIG, {key: [] if key.startswith('l_') else '' for key, _, _ in CONFIG_FIELDS})
        print('接続先の設定ファイルを作成しました（config/{}）。'.format(FILENAME_CONFIG))
        n_new += 1
    print('完了しました。' if n_new else '足りないファイルはありませんでした。')


def clean_config_value(key, text):
    """What somebody typed or pasted for a config.json field, as it is stored. A Google file's
    address becomes its ID."""
    text = text.strip()
    if key.startswith('l_'):
        return [part for part in re.split(r'[\s,、;]+', text) if part]
    found = re.search(r'/d/(?:e/)?([\w-]{20,})', text) if key.startswith('id_') else None
    return found.group(1) if found else text


def save_drive_config(config, dict_text):
    """Change fields of config.json ({key: text as typed}); the rest of it stays as it is."""
    services, id_config, _ = _folders(config)
    dict_config = read_json(services.drive, id_config, FILENAME_CONFIG, default=None) or {}
    dict_config.update({key: clean_config_value(key, text) for key, text in dict_text.items()})
    write_json(services.drive, id_config, FILENAME_CONFIG, dict_config)
    print('接続先を保存しました。')
    return dict_config
