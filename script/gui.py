###############################################################################
# PyQt5 GUI, launched via main.py
#
# build_app(state) is the one entry point main.py needs: one window with the target month and a
# progress panel pinned on top (build_common_params_panel), and one tab per pipeline stage below,
# plus the department's rules:
#   [名簿 | 調査 | 回答状況 | 割当 | 通知・公開 | 交代 | 集計 | 設定]
# What panels are made of -- background threads, dialogs, small widget builders -- is in
# script/gui_base.py, the 設定 tab in script/gui_rules.py.
#
# Nothing here knows which duties a department has: the 調査 tab's calendars, the 割当 tab's grid and
# settings and every label follow the month's rules (script/rules.py).
#
# The progress panel (script/progress.py::month_status) shows where the target month stands --
# each stage done / to do now / not yet, what to do next, and warnings such as a roster change
# that hasn't reached the sheet or the calendar yet. It refreshes on start-up, on a month change,
# and after every action (run_async's _on_finished). Clicking a stage opens its tab.
#
# The 交代 (swap) tab ignores the month selector: from the provisional roster ("確認依頼") until
# the end of the month, swap requests can arrive for both the current and the next month, so it
# always checks both (whichever already has a roster). Any change to a roster -- re-running the
# optimizer, applying swaps -- is followed in the same run by updating that month's sheet, and,
# if the month is already on the calendar, by a confirmation dialog listing the calendar changes
# before they are published (_publish_calendar). Every other action that reaches outside this
# app (publishing the survey, closing it, publishing to the calendar, applying swaps, re-running
# the optimizer after the provisional roster went out) asks for confirmation first.
#
# Each build_*_panel() function returns a QWidget for one stage and only wires widgets to the
# script/*.py functions; the pipeline logic lives there.
#
# How it all looks -- colours, style sheet, painted widgets -- is in script/theme.py. Panels carry no
# how-to paragraphs: what a stage does beyond its button labels is behind its "?" (make_help).
#
# build_app() also signs in to Google once, right after building the window (_start_google_signin),
# requesting every scope any stage needs (script/drive_io.py::SCOPE_ALL), so no tab's own call
# ever has to open a browser for consent.
###############################################################################

import calendar, collections, datetime, re, sys

from PyQt5.QtCore import QDate, QEvent, QObject, Qt, QUrl, pyqtSignal
from PyQt5.QtGui import QBrush, QColor, QDesktopServices
from PyQt5.QtWidgets import (
    QAbstractItemView, QApplication, QButtonGroup, QComboBox, QDateEdit, QFrame, QGridLayout, QHBoxLayout, QHeaderView,
    QLabel, QLineEdit, QListWidget, QMainWindow, QMenu, QProgressBar, QPushButton, QRadioButton, QSplitter, QTableWidget,
    QTableWidgetItem, QTabWidget, QVBoxLayout, QWidget,
)

from script import theme
from script.assign import L_PARAM_DAY, PARAMS_DEFAULT, month_params, optimize_count_and_assign, rule_params, seed_params
from script.assign_view import load_assign_view, roster_counts, rule_warnings, unfilled_warnings
from script.collect import collect_availability, draft_reminder, set_survey_open, survey_status
from script.conflicts import DICT_KIND
from script.drive_io import (
    load_config, get_services, prep_drive_paths, resolve_folder_id, get_file_web_link, read_json, write_json,
    SCOPE_DRIVE_FORMS, SCOPE_ALL, n_retry_api,
)
from script.export import month_image, month_text, read_month_table, save_month_pdf
from script.form import prepare_form
from script.gui_base import (
    CollapsibleBox, Worker, action_row, append_text, ask_path, confirm, date_label, debounced, fill_table, float_spin, guard_wheel, inform,
    int_spin, jp_holiday_days, labeled, last_line, make_button, make_dialog, make_help, make_label, make_output, make_panel, make_status_label,
    make_table, pick, run_async, run_bg, scrollable, ym_label,
)
from script.gui_rules import build_rules_panel
from script.helper import write_manual_assign
from script.notify import (
    update_calendar, preview_calendar, create_assignment_sheet, draft_dropin_notification, draft_fixed_notification,
)
from script.parameter import dict_jpnday
from script.progress import STAGES, month_status, read_progress
from script.replace import read_replacement_requests, check_replacement, check_swap_rules, replace_assignment
from script.roster import add_missing_columns, prepare_roster
from script.rules import load_rules, parse_staff, survey_rules, time_label
from script.stats import attendance_table, count_month, list_roster_months, period_table, save_table
from script.swap import publish_swap
from script.versions import change_seats, list_versions, restore_version, use_candidate, with_pins
from script.webform import reset_pin


###############################################################################
# Shared state and helpers
###############################################################################
class AppState:
    """Shared widgets and cross-panel state. Construct once per app session, pass to every
    build_*_panel(). Loads config.local.json once (self.config), failing fast here rather than
    deep inside some button's click handler."""

    def __init__(self):
        self.config = load_config()
        self.window = None
        self.w_year = None
        self.w_month = None
        self.tabs = None            # the stage QTabWidget
        self.dict_tab = {}          # stage key ('roster', 'ask', ...) -> tab index
        self.dict_tab_shown = {}    # tab index -> callable run when the tab is opened
        self.dict_status = {}       # 'yyyymm' -> script/progress.py::month_status result
        self.refresh_progress = lambda: None
        self.n_rules_saved = 0      # counts saves in the 設定 tab: tabs showing something by the rules reload
        self.l_unsaved = []  # callables telling whether a panel has unsaved changes, asked before closing
        self.l_button = []   # every action button -- run_async() disables them all while one runs
        self.l_worker = []   # keeps running Worker threads referenced so PyQt doesn't collect them

    @property
    def year_plan(self):
        return self.w_year.currentData()

    @property
    def month_plan(self):
        return self.w_month.currentData()

    @property
    def ym(self):
        return '{:04d}{:02d}'.format(self.year_plan, self.month_plan)

    @property
    def status(self):
        """The target month's last known progress status, or None if not loaded yet."""
        return self.dict_status.get(self.ym)

    def goto_tab(self, key):
        if self.tabs is not None and key in self.dict_tab:
            self.tabs.setCurrentIndex(self.dict_tab[key])


class _CalendarSelector(QWidget):
    """A week-per-row calendar of day-toggle buttons for one month (Sunday-first): the 調査 tab's
    pickers of holidays and of the days a duty is held on."""
    edited = pyqtSignal()   # a day was switched by hand

    def __init__(self):
        super().__init__()
        self._dict_button = {}   # selectable days
        self._l_button = []      # every day button, locked ones included (all removed on rebuild)
        self._grid = QGridLayout(self)
        self._grid.setContentsMargins(0, 2, 0, 0)
        self._grid.setSpacing(4)
        for col, label in enumerate(['日', '月', '火', '水', '木', '金', '土']):
            lbl = QLabel(label)
            lbl.setAlignment(Qt.AlignCenter)
            lbl.setStyleSheet('font-size: 12px; font-weight: 600; color: ' + {0: theme.SUN, 6: theme.SAT}.get(col, theme.MUTED))
            self._grid.addWidget(lbl, 0, col)

    def rebuild(self, year, month, l_selected=(), l_locked=()):
        """Show (year, month) with these days chosen. l_locked: days that are chosen anyway and can't be
        changed; selected_days() leaves them out."""
        for button in self._l_button:
            self._grid.removeWidget(button)
            button.deleteLater()
        self._dict_button, self._l_button = {}, []

        _, n_days = calendar.monthrange(year, month)
        col_first = (datetime.date(year, month, 1).weekday() + 1) % 7  # Sun=0 .. Sat=6
        for day in range(1, n_days + 1):
            position = col_first + day - 1
            row, col = 1 + position // 7, position % 7
            btn = QPushButton(str(day))
            btn.setCheckable(True)
            btn.setFixedSize(38, 32)
            btn.setProperty('kind', 'day')
            btn.setProperty('wday', {0: 'sun', 6: 'sat'}.get(col, ''))
            btn.setChecked(day in l_selected or day in l_locked)
            if day in l_locked:
                btn.setEnabled(False)
            else:
                btn.clicked.connect(lambda _: self.edited.emit())
                self._dict_button[day] = btn
            self._l_button.append(btn)
            self._grid.addWidget(btn, row, col)

    def selected_days(self):
        return sorted(day for day, button in self._dict_button.items() if button.isChecked())


def _this_month():
    today = datetime.date.today()
    return today.year, today.month


def _next_month(year=None, month=None):
    if year is None:
        year, month = _this_month()
    return (year + 1, 1) if month == 12 else (year, month + 1)


###############################################################################
# Calendar publishing, shared by 割当 / 通知・公開 / 交代: preview what would change, confirm,
# then publish. Only months already on the calendar are touched unless initial=True.
###############################################################################
def _calendar_message(l_preview):
    """l_preview: [(year, month, preview_calendar result)] -> dialog text."""
    lines = []
    for year, month, preview in l_preview:
        changes = preview['changes']
        lines.append('■ {}（{} 件）'.format(ym_label(year, month), len(changes)))
        for c in changes[:30]:
            lines.append('  {}: {} → {}'.format(c['label'], c['before'] or '（なし）', c['after'] or '（なし）'))
        if len(changes) > 30:
            lines.append('  ほか {} 件'.format(len(changes) - 30))
    return '\n'.join(lines)


def _publish_calendar(state, output, l_preview, status=None, initial=False):
    """Ask to publish the previewed changes, then publish them. l_preview: [(year, month,
    preview)] from preview_calendar. Months not on the calendar yet are left alone unless
    initial=True (the explicit first publish from the 通知・公開 tab)."""
    if initial and all(p is None for _, _, p in l_preview):
        inform(state, 'カレンダー', '公開先のカレンダーが設定されていません。「設定」タブの「準備・接続先」で、共有カレンダーの ID を入れてください。')
        return
    l_todo = [(y, m, p) for y, m, p in l_preview if p is not None and p['changes'] and (initial or p['n_event'] > 0)]
    if not l_todo:
        if initial:
            inform(state, 'カレンダー', 'カレンダーはすでに最新です。変更はありません。')
        return
    text = 'カレンダーを次のとおり更新します。先生方のカレンダーにすぐ反映されます。\n\n' + _calendar_message(l_todo)
    if not confirm(state, 'カレンダーに公開', text, 'カレンダーに公開'):
        append_text(output, '\nカレンダーへの公開を取りやめました。\n')
        return

    def run():
        for year, month, _ in l_todo:
            print('--- ' + ym_label(year, month) + ' カレンダー')
            update_calendar(state.config, year, month)
    run_async(state, output, run, status=status, clear=False)


###############################################################################
# Top: target month + progress panel
###############################################################################
def build_common_params_panel(state):
    today = datetime.date.today()
    # The selected month lives in these two combo boxes, read by every panel; they are not shown
    # themselves, the header's own controls below set them.
    state.w_year = QComboBox()
    for year in range(today.year - 1, today.year + 3):
        state.w_year.addItem(str(year), year)
    state.w_month = QComboBox()
    for month in range(1, 13):
        state.w_month.addItem(str(month), month)

    def _set_year_month(year, month):
        if state.w_year.findData(year) >= 0:
            state.w_year.setCurrentIndex(state.w_year.findData(year))
            state.w_month.setCurrentIndex(state.w_month.findData(month))
    # The month being prepared is next month's: that's the default target.
    _set_year_month(*_next_month())

    # ---------------------------------------------------------------- month
    label_year = make_label('', 'year')
    btn_month = make_button('', 'month')
    btn_month.setCursor(Qt.PointingHandCursor)
    btn_month.setToolTip('対象月を選ぶ')
    btn_previous, btn_following = make_button('‹', 'nav'), make_button('›', 'nav')
    btn_this_month = make_button('今月（{}月）'.format(_this_month()[1]), 'monthtab')
    btn_next_month = make_button('翌月（{}月）'.format(_next_month()[1]), 'monthtab')
    btn_refresh = make_button('↻', 'nav')
    btn_refresh.setToolTip('この月の状況を読み込み直す')
    art = theme.MonthArt()

    def _step_month(step):
        index = state.year_plan * 12 + state.month_plan - 1 + step
        _set_year_month(index // 12, index % 12 + 1)

    def _pick_month():
        menu = QMenu(btn_month)
        for i in range(state.w_year.count()):
            year = state.w_year.itemData(i)
            submenu = menu.addMenu('{}年'.format(year))
            for month in range(1, 13):
                submenu.addAction('{}月'.format(month)).triggered.connect(lambda _, y=year, m=month: _set_year_month(y, m))
        menu.exec_(btn_month.mapToGlobal(btn_month.rect().bottomLeft()))
    btn_month.clicked.connect(_pick_month)
    btn_previous.clicked.connect(lambda: _step_month(-1))
    btn_following.clicked.connect(lambda: _step_month(1))
    btn_this_month.clicked.connect(lambda: _set_year_month(*_this_month()))
    btn_next_month.clicked.connect(lambda: _set_year_month(*_next_month()))

    row_title = QHBoxLayout()
    row_title.setSpacing(8)
    row_title.addWidget(label_year, 0, Qt.AlignBottom)
    row_title.addWidget(btn_month)
    row_title.addSpacing(6)
    row_title.addWidget(btn_previous)
    row_title.addWidget(btn_following)
    row_title.addStretch()
    row_tab = QHBoxLayout()
    row_tab.setSpacing(20)
    row_tab.addWidget(btn_this_month)
    row_tab.addWidget(btn_next_month)
    row_tab.addStretch()
    column_month = QVBoxLayout()
    column_month.setSpacing(4)
    column_month.addStretch()
    column_month.addLayout(row_title)
    column_month.addLayout(row_tab)

    # ---------------------------------------------------------------- what to do next
    label_next = make_label('', 'next')
    label_next.setWordWrap(True)
    label_warn = make_label('', 'warn')
    label_warn.setVisible(False)
    column_next = QVBoxLayout()
    column_next.setSpacing(6)
    column_next.addStretch()
    column_next.addWidget(make_label('次にすること', 'eyebrow'))
    column_next.addWidget(label_next)
    column_next.addWidget(label_warn, 0, Qt.AlignLeft)
    column_next.addStretch()

    column_art = QVBoxLayout()
    column_art.addWidget(art, 0, Qt.AlignRight)

    row_top = QHBoxLayout()
    row_top.setSpacing(28)
    row_top.addLayout(column_month, 3)
    row_top.addLayout(column_next, 4)
    row_top.addLayout(column_art)
    row_stage = QHBoxLayout()
    row_stage.setSpacing(6)

    def _render(st):
        while row_stage.count():
            row_stage.takeAt(0).widget().deleteLater()
        for i, stage in enumerate(st['stages']):
            chip = theme.StageButton(i + 1, stage['label'], stage['detail'], stage['state'], st['month'])
            chip.clicked.connect(lambda _, key=stage['tab']: state.goto_tab(key))
            row_stage.addWidget(chip)
        label_next.setText(st['next'])
        label_warn.setText('\n'.join(st['warnings']))
        label_warn.setVisible(bool(st['warnings']))

    def refresh():
        year, month = state.year_plan, state.month_plan
        label_next.setText('状況を確認しています…')

        def ok(st):
            state.dict_status[st['ym']] = st
            if st['ym'] == state.ym:
                _render(st)

        def ng(tb):
            sys.stderr.write(tb)
            if (year, month) == (state.year_plan, state.month_plan):
                label_next.setText('状況を取得できませんでした（右の ↻ で再試行）。')
        run_bg(state, lambda: month_status(state.config, year, month), ok, ng)

    def _show_month():
        """The parts of the header that are known without asking Drive."""
        year, month = state.year_plan, state.month_plan
        label_year.setText(str(year))
        btn_month.setText('{}月'.format(month))
        art.set_month(month)
        theme.set_kind(btn_this_month, current=(year, month) == _this_month())
        theme.set_kind(btn_next_month, current=(year, month) == _next_month())
        _render(state.status or {'month': month, 'next': '状況を確認しています…', 'warnings': [], 'stages': [
            {'label': label, 'tab': tab, 'state': 'todo', 'detail': ''} for _, label, tab, _ in STAGES]})
    _show_month()

    _schedule_refresh = debounced(refresh)
    for combo in (state.w_year, state.w_month):
        combo.currentIndexChanged.connect(_show_month)
        combo.currentIndexChanged.connect(_schedule_refresh)
    btn_refresh.clicked.connect(refresh)
    state.refresh_progress = refresh

    container = QWidget()
    container.setObjectName('header')
    layout = QVBoxLayout(container)
    layout.setContentsMargins(16, 12, 16, 24)
    layout.setSpacing(12)
    layout.addLayout(row_top)
    row_bottom = QHBoxLayout()
    row_bottom.setSpacing(10)
    row_bottom.addLayout(row_stage, 1)
    row_bottom.addWidget(btn_refresh)
    layout.addLayout(row_bottom)
    return container


###############################################################################
# 名簿: prepare and check the month's roster tab before the survey uses it
###############################################################################
def build_roster_panel(state):
    help_roster = make_help(
        '対象月の名簿（名簿シートの member_yyyymm タブ）を確認します。タブがなければ前月の名簿から作成します（すでにある'
        'タブは上書きしません）。先生の出入り、職名、メールアドレスは名簿シートで直してから、もう一度チェックしてください。')
    button = make_button('名簿を用意してチェック', 'primary')
    btn_open = QPushButton('名簿シートを開く')
    btn_open.setEnabled(False)
    btn_column = QPushButton('足りない列を追加')
    btn_column.setVisible(False)
    status = make_status_label()
    state.l_button += [button, btn_column]
    label_issues = QLabel('')
    label_issues.setWordWrap(True)
    table = make_table(['氏名', '職名', '調査の区分', '担当する枠', '週間スケジュール', 'メール'])
    output = make_output()
    checked = {'month': None, 'url': None, 'missing': []}   # the month last checked, and what was found

    def check():
        year_plan, month_plan = state.year_plan, state.month_plan

        def apply(result):
            checked.update(month=(year_plan, month_plan), url=result['url'], missing=result['missing'])
            btn_open.setEnabled(bool(result['url']))
            btn_column.setVisible(bool(result['missing']))
            rows = [[r['name'], r['title'], r['section'], r['duties'], r['weekly'], r['email'] or '（なし）'] for r in result['rows']]
            colors = [QColor(theme.MUTED) if not r['duties'] else (QColor(theme.WARN) if r['weekly'] == '未登録' or not r['email'] else None)
                      for r in result['rows']]
            fill_table(table, rows, colors)
            head = '{}：在籍 {} 名、うち調査対象 {} 名。'.format(result['tab'], len(result['rows']), result['n_target'])
            if result['issues']:
                theme.set_kind(label_issues, kind='warn')
                label_issues.setText(head + '\n' + '\n'.join('⚠ ' + i for i in result['issues']))
            else:
                theme.set_kind(label_issues, kind='ok')
                label_issues.setText(head + '問題は見つかりませんでした。「調査」タブで公開できます。')
        run_async(state, output, lambda: prepare_roster(state.config, year_plan, month_plan), apply, status)

    def on_column():
        year_plan, month_plan = checked['month']
        text = ('{} の名簿の右端に、次の列を追加します。先生ごとの値は、名簿シートで書いてください（空欄なら、資格は「なし」、回数は「上限なし」です）。'
                '\n\n{}').format(ym_label(year_plan, month_plan), '\n'.join('・{}（{}）'.format(name, key) for key, name in checked['missing']))
        if confirm(state, '名簿の列の追加', text, '追加する'):
            run_async(state, output, lambda: add_missing_columns(state.config, year_plan, month_plan),
                      lambda _: check() if (year_plan, month_plan) == (state.year_plan, state.month_plan) else None, status)
    button.clicked.connect(check)
    btn_column.clicked.connect(on_column)
    btn_open.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(checked['url'])) if checked['url'] else None)

    return make_panel(action_row(button, btn_open, btn_column, help_roster, status), label_issues, table, output)


###############################################################################
# 調査: publish the availability survey
###############################################################################
def _format_deadline(qdate):
    d = qdate.toPyDate()
    return str(d.month) + '/' + str(d.day) + '(' + dict_jpnday[d.weekday()] + ')'


def _days_text(l_day):
    return '、'.join(str(day) for day in sorted(l_day))


def build_form_panel(state):
    w_deadline = QDateEdit(QDate.currentDate().addDays(7))
    w_deadline.setCalendarPopup(True)
    w_deadline.setDisplayFormat('yyyy/MM/dd')

    # "回答状況" needs no matching switch -- it detects which survey the month folder holds.
    w_mode_webapp = QRadioButton('Web アプリ（先生ごとの個人 URL）')
    w_mode_form = QRadioButton('Google Form')
    w_mode_webapp.setChecked(True)
    group_mode = QButtonGroup(w_mode_webapp)
    group_mode.addButton(w_mode_webapp)
    group_mode.addButton(w_mode_form)

    button = make_button('希望調査を公開して、案内メールを下書き', 'primary')
    status = make_status_label()
    output = make_output()
    state.l_button.append(button)

    # ---------------------------------------------------------------- holidays, and the days of duties confirmed by hand
    N_COLUMN = 3   # calendars side by side
    w_holiday = _CalendarSelector()
    label_loading = make_label('', 'muted')
    grid_calendar = QGridLayout()
    grid_calendar.setHorizontalSpacing(48)
    grid_calendar.setVerticalSpacing(18)
    grid_calendar.setColumnStretch(N_COLUMN, 1)
    box_holiday = labeled('祝日', w_holiday, '国民の祝日と、「設定」タブの「毎年の休み」が選ばれています。この月だけの休みは、押して加えます。')
    grid_calendar.addWidget(box_holiday, 0, 0, Qt.AlignTop)
    box_holiday.setVisible(False)
    loaded = {'ym': None, 'n_rules_saved': None, 'rules': None}   # what the calendars were built for
    dict_picker, dict_box = {}, {}   # duty -> its calendar, and the widget around it
    set_changed = set()              # duties whose days were changed by hand: they no longer follow the 祝日

    def usual_days(duty):
        return loaded['rules'].usual_dates(duty, state.year_plan, state.month_plan, w_holiday.selected_days())

    def show_usual_days():
        for duty, picker in dict_picker.items():
            if duty not in set_changed:
                picker.rebuild(state.year_plan, state.month_plan, usual_days(duty))
    w_holiday.edited.connect(show_usual_days)

    def show(rules):
        year, month = state.year_plan, state.month_plan
        same = loaded['ym'] == state.ym and loaded['rules'].data == rules.data
        loaded.update(ym=state.ym, n_rules_saved=state.n_rules_saved, rules=rules)
        label_loading.setText('{}月だけの設定を使います。'.format(month) if rules.month_only else '')
        label_loading.setVisible(bool(label_loading.text()))
        box_holiday.setVisible(True)
        if same:
            return   # leave the days chosen so far
        for box in dict_box.values():
            box.deleteLater()
        for d in (dict_picker, dict_box, set_changed):
            d.clear()
        w_holiday.rebuild(year, month, set(jp_holiday_days(year, month)) | set(rules.yearly_holidays(month)),
                          [day for day in range(1, calendar.monthrange(year, month)[1] + 1)
                           if rules.is_weekly_holiday(datetime.date(year, month, day).weekday())])
        for i, duty in enumerate((d for d in rules.l_duty if rules.can_pick_days(d)), start=1):
            dict_picker[duty] = _CalendarSelector()
            dict_picker[duty].edited.connect(lambda duty=duty: set_changed.add(duty))
            dict_box[duty] = labeled(rules.label[duty] + 'の実施日', dict_picker[duty],
                                     '色の付いた日に行います。中止する日は押して外し、いつもと違う日に行うときは押して加えます。')
            grid_calendar.addWidget(dict_box[duty], i // N_COLUMN, i % N_COLUMN, Qt.AlignTop)
        show_usual_days()

    def load():
        year, month, ym = state.year_plan, state.month_plan, state.ym
        if loaded['ym'] != ym:
            label_loading.setText('この月の設定を読み込んでいます…')
            label_loading.setVisible(True)
            for box in (box_holiday, *dict_box.values()):
                box.setVisible(False)

        def ok(rules):
            if ym == state.ym:
                show(rules)

        def ng(tb):
            if ym == state.ym:
                loaded['ym'] = None
                label_loading.setText('設定を読み込めませんでした：' + last_line(tb))
        run_bg(state, lambda: survey_rules(state.config, year, month), ok, ng)

    def on_shown():
        if (loaded['ym'], loaded['n_rules_saved']) != (state.ym, state.n_rules_saved):
            load()

    # ---------------------------------------------------------------- publish
    def on_click():
        if (loaded['ym'], loaded['n_rules_saved']) != (state.ym, state.n_rules_saved):
            inform(state, '希望調査の公開', 'この月の設定を読み込んでいます。日付が表示されてから、もう一度押してください。')
            load()
            return
        year_plan, month_plan, rules = state.year_plan, state.month_plan, loaded['rules']
        l_holiday = w_holiday.selected_days()
        dict_date = {duty: picker.selected_days() for duty, picker in dict_picker.items()}
        str_deadline = _format_deadline(w_deadline.date())
        mode = 'webapp' if w_mode_webapp.isChecked() else 'form'
        l_line = ['方式：' + ('Web アプリ' if mode == 'webapp' else 'Google Form'), '回答締切：' + str_deadline,
                  '祝日：' + (_days_text(l_holiday) or 'なし（{}のみ）'.format(''.join(rules.general['wday_holiday']) or '平日'))]
        for duty, l_date in dict_date.items():
            set_date, set_usual = set(l_date), set(usual_days(duty))
            l_change = ['{} {} 日'.format(what, _days_text(l)) for what, l in (('中止', set_usual - set_date), ('追加', set_date - set_usual)) if l]
            l_line.append('{}：{} 日間（{}）'.format(rules.label[duty], len(l_date), '、'.join(l_change) or 'いつもの曜日どおり'))
        if rules.month_only:
            l_line.append('設定：{}月だけの設定'.format(month_plan))
        text = ('{} の{}を公開します。\n\n{}\n\n'
                '公開すると、対象の先生はすぐに回答できるようになります。案内メールは下書きだけ作成します（送信はしません）。').format(
            ym_label(year_plan, month_plan), rules.general['survey_name'], '\n'.join('・' + line for line in l_line))
        if (state.status or {}).get('flags', {}).get('mode'):
            text += ('\n\n【この月はすでに公開済みです】\n調査の内容を、いまの設定で作り直します。締め切っていた場合は受付が再開されます。'
                     'すでに届いた回答は残ります。')
        if confirm(state, '希望調査の公開', text, '公開する'):
            run_async(state, output, lambda: prepare_form(state.config, year_plan, month_plan, l_holiday, dict_date, str_deadline, mode=mode),
                      status=status)
    button.clicked.connect(on_click)

    seg_mode = QFrame()
    seg_mode.setProperty('kind', 'seg')
    layout_mode = QHBoxLayout(seg_mode)
    layout_mode.setContentsMargins(3, 3, 3, 3)
    layout_mode.setSpacing(2)
    layout_mode.addWidget(w_mode_webapp)
    layout_mode.addWidget(w_mode_form)

    grid_field = QGridLayout()
    grid_field.setHorizontalSpacing(20)
    grid_field.setVerticalSpacing(12)
    for i, (text, widget) in enumerate([('方式', seg_mode), ('回答締切', w_deadline)]):
        grid_field.addWidget(make_label(text, 'title'), i, 0)
        grid_field.addWidget(widget, i, 1, Qt.AlignLeft)
    grid_field.setColumnStretch(2, 1)

    panel = make_panel(grid_field, label_loading, grid_calendar, action_row(button, status), output)
    label_loading.setVisible(False)
    panel.on_shown = on_shown
    return panel


###############################################################################
# 回答状況: who has answered, reminders, close & collect, reopen
###############################################################################
def build_collect_panel(state):
    label_summary = make_label('', 'title')
    label_summary.setWordWrap(True)
    bar = QProgressBar()
    bar.setTextVisible(False)
    bar.setVisible(False)
    btn_refresh = QPushButton('回答状況を更新')
    btn_remind = QPushButton('未回答の先生にリマインダーを下書き')
    btn_collect = make_button('締め切って取り込む', 'primary')
    btn_reopen = QPushButton('受付を再開')
    status = make_status_label()
    state.l_button += [btn_refresh, btn_remind, btn_collect, btn_reopen]
    table = make_table([])
    table.setWordWrap(True)
    table.setCursor(Qt.PointingHandCursor)
    output = make_output()
    loaded = {'ym': None, 'status': None, 'rows': []}   # rows: survey_status's, as the table has them

    def _render(result):
        loaded['status'] = result
        mode = 'Web アプリ' if result['mode'] == 'webapp' else 'Google Form'
        state_text = {True: '受付中', False: '締切済み', None: '受付状態不明'}[result['is_open']]
        label_summary.setText('回答 {} / {}　　{}・締切 {}・{}'.format(
            result['n_answer'], result['n_target'], state_text, result['deadline'] or '未設定', mode))
        bar.setRange(0, max(result['n_target'], 1))
        bar.setValue(result['n_answer'])
        bar.setVisible(True)
        loaded['rows'] = sorted(result['rows'], key=lambda r: r['answered'])
        l_count = [('◎ 希望', 'n_want')] + ([('△ 避けたい', 'n_reluctant')] if result['ask_reluctant'] else []) + [('× 不可', 'n_ng')]
        l_head = ['氏名', '回答', '提出日時'] + [text for text, _ in l_count] + ['ご意見']
        table.setColumnCount(len(l_head))
        table.setHorizontalHeaderLabels(l_head)
        fill_table(table, [[r['name'], '回答済み' if r['answered'] else '未回答', r['submitted_at']] + [r[key] for _, key in l_count] + [r['request']]
                           for r in loaded['rows']], [None if r['answered'] else QColor(theme.ERROR) for r in loaded['rows']])

    def load(year_plan=None, month_plan=None):
        year_plan, month_plan = year_plan or state.year_plan, month_plan or state.month_plan
        ym = '{:04d}{:02d}'.format(year_plan, month_plan)
        label_summary.setText(ym_label(year_plan, month_plan) + ' の回答状況を読み込んでいます…')

        def ok(result):
            loaded['ym'] = ym
            if ym == state.ym:
                _render(result)

        def ng(tb):
            loaded['ym'] = None
            if ym == state.ym:
                table.setRowCount(0)
                bar.setVisible(False)
                label_summary.setText('回答状況を読み込めませんでした：' + last_line(tb))
        run_bg(state, lambda: survey_status(state.config, year_plan, month_plan), ok, ng)

    def on_shown():
        if loaded['ym'] != state.ym:
            load()

    def on_doctor(row, col):
        """What can be done for one doctor: their own page, and passing its link on other than by email."""
        result = loaded['status']
        if result is None or loaded['ym'] != state.ym or not loaded['rows'][row]['url']:
            return
        r, menu = loaded['rows'][row], QMenu(table)
        menu.addAction(r['name'] + ' 先生').setEnabled(False)
        menu.addAction('この先生の回答ページを開く（代わりに入力するときなど）').triggered.connect(lambda: QDesktopServices.openUrl(QUrl(r['url'])))
        menu.addAction('回答ページの URL をコピー').triggered.connect(lambda: QApplication.clipboard().setText(r['url']))
        menu.addAction('お願いの文面をコピー（LINE などに貼り付け用）').triggered.connect(lambda: QApplication.clipboard().setText(
            '{} 先生\n\n{}の回答をお願いします。{}\n{}\n\n※ 先生専用の URL です。ほかの方には渡さないでください。'.format(
                r['name'], result['title'], '\n締切：' + result['deadline'] if result['deadline'] else '', r['url'])))
        if r['has_pin']:
            menu.addSeparator()
            menu.addAction('暗証番号を消す（忘れたとき）').triggered.connect(lambda: on_reset_pin(r))
        menu.exec_(table.viewport().mapToGlobal(table.visualItemRect(table.item(row, col)).bottomLeft()))
    table.cellClicked.connect(on_doctor)

    def on_reset_pin(r):
        year_plan, month_plan = state.year_plan, state.month_plan
        if confirm(state, '暗証番号を消す', '{} 先生の暗証番号を消します。URL だけで回答ページを開けるようになります。ご本人からの依頼か確かめてください。'.format(r['name']), '消す'):
            run_async(state, output, lambda: reset_pin(state.config, r['id_member']), lambda _: load(year_plan, month_plan), status)

    def on_remind():
        year_plan, month_plan = state.year_plan, state.month_plan
        run_async(state, output, lambda: draft_reminder(state.config, year_plan, month_plan),
                   lambda _: load(year_plan, month_plan), status)

    def on_collect():
        year_plan, month_plan = state.year_plan, state.month_plan
        result = loaded['status'] if loaded['ym'] == state.ym else None
        n_missing = '' if result is None else '\n未回答：{} 名'.format(result['n_target'] - result['n_answer'])
        text = ('{} の回答の受付を締め切り、回答を取り込みます。{}\n\n'
                '締め切ると、先生方は回答を変更できなくなります（「受付を再開」で戻せます）。').format(ym_label(year_plan, month_plan), n_missing)
        if not confirm(state, '締め切って取り込む', text, '締め切って取り込む'):
            return
        run_async(state, output, lambda: collect_availability(state.config, year_plan, month_plan),
                   lambda _: load(year_plan, month_plan), status)

    def on_reopen():
        year_plan, month_plan = state.year_plan, state.month_plan
        text = ('{} の回答の受付を再開します。先生方はふたたび回答・変更できるようになります。\n'
                '取り込み済みの内容は変わりません。再開後に届いた回答を使うには、もう一度「締め切って取り込む」を実行してください。').format(
            ym_label(year_plan, month_plan))
        if not confirm(state, '受付を再開', text, '受付を再開'):
            return
        run_async(state, output, lambda: set_survey_open(state.config, year_plan, month_plan, True),
                   lambda _: load(year_plan, month_plan), status)

    btn_refresh.clicked.connect(lambda: load())
    btn_remind.clicked.connect(on_remind)
    btn_collect.clicked.connect(on_collect)
    btn_reopen.clicked.connect(on_reopen)
    panel = make_panel(action_row(btn_refresh, btn_remind, btn_collect, btn_reopen,
                               make_help('「締め切って取り込む」は、受付を止めてから回答を取り込みます。取り込んだあとに回答が'
                                     '変わることはありません。リマインダーは下書きだけ作成します（送信はしません）。'
                                     '先生の行をクリックすると、その先生の回答ページを開いたり、お願いの文面をコピーしたりできます。'), status),
                   label_summary, bar, table, output)
    panel.on_shown = on_shown
    return panel


###############################################################################
# 割当: the roster grid (click a cell to fix a doctor there), counts, warnings, and the
# optimizer with its settings
###############################################################################
FILENAME_PRESETS = 'solver_presets.json'   # in config/: {name: settings}

_DICT_AV_MARK = {2: '◎ 希望', 1: '○ 可', 0.5: '△ できれば避けたい', 0: '× 不可'}


class _OptimizerSettings(QWidget):
    """The 詳細設定 of one month: what script/assign.py can be told (PARAMS_DEFAULT), and the weight of every
    score and the days of every distance rule the month's rules have (rule_params)."""

    def __init__(self, rules, params, source):
        super().__init__()
        self.rules = rules
        self.dict_number = {
            'c_assign_suboptimal': float_spin(0, step=0.00001), 'c_cnt_deviation': float_spin(0, step=0.01), 'c_cnt_limit': float_spin(0, step=0.1),
            'c_closeduty': float_spin(0, step=0.00001), 'c_fill': float_spin(0, step=0.1), 'time_limit': int_spin(10, 10, 3600),
            'n_candidate': int_spin(1, 1, 5)}
        if rules.general['ask_reluctant']:
            self.dict_number['c_reluctant'] = float_spin(0, step=0.001)
        if rules.pairs or rules.data['mix'] or rules.weekend or rules.general['weight_halves']:
            self.dict_number['c_rule'] = float_spin(0, step=0.001)
        self.dict_number['n_candidate'].setSuffix(' 案')
        self.dict_number['time_limit'].setSuffix(' 秒')
        self.w_type_limit = QComboBox()
        for value, text in (('soft', 'なるべく守る（守れないときは超えてもよい）'), ('hard', '必ず守る'), ('ignore', '考慮しない')):
            self.w_type_limit.addItem(text, value)
        example = rules.label[rules.l_duty[0]]
        self.dict_text = {'l_date_duty_fulltime': ('常勤の先生を必ず入れる枠', '例：8日{0}、21日{0}'.format(example)),
                          'l_date_duty_skip_manual': ('割り当てない枠', '例：23日{}、24日（24 日の全部の枠）'.format(example)),
                          'dict_staff': ('人数を変える枠', '例：30日{}=2、31日=0'.format(example))}
        if not any(t['fulltime'] for t in rules.title.values()):
            del self.dict_text['l_date_duty_fulltime']
        for key, (title, text) in list(self.dict_text.items()):
            self.dict_text[key] = (title, QLineEdit())
            self.dict_text[key][1].setPlaceholderText(text)
        self.dict_weight = {name: {axis: float_spin(0) for axis in rules.axes} for name in ('dict_c_diff_score_current', 'dict_c_diff_score_total')}
        self.dict_close = {key: {'thr_hard': int_spin(0), 'thr_soft': int_spin(0)} for key in rules.close}

        def table(l_head, l_row):
            grid = QGridLayout()
            grid.setHorizontalSpacing(12)
            for j, text in enumerate(l_head):
                grid.addWidget(make_label(text, 'muted'), 0, j + 1)
            for i, (text, *l_widget) in enumerate(l_row):
                grid.addWidget(QLabel(text), i + 1, 0)
                for j, widget in enumerate(l_widget):
                    grid.addWidget(widget, i + 1, j + 1)
            return grid

        def block(title, help_text, content):
            layout = QVBoxLayout()
            layout.setSpacing(6)
            layout.addLayout(action_row(make_label(title, 'title'), *([make_help(help_text)] if help_text else [])))
            layout.addLayout(content)
            layout.addStretch()
            return layout
        row = QHBoxLayout()
        row.setSpacing(40)
        if rules.axes:
            row.addLayout(block('公平さの点数の差をどれだけ嫌うか', '大きいほど、その点数を均等にすることを優先します。', table(
                ('今月', '累計'), [(a['name'], *(d[key] for d in self.dict_weight.values())) for key, a in rules.axes.items()])))
        if rules.close:
            row.addLayout(block('同じ先生の担当の間隔', '続くこの日数のあいだに 1 回まで（回数は「設定」タブの「兼務・間隔」）。0 なら決まりなし。', table(
                ('必ず守る日数', 'なるべく守る日数'), [(c['name'] + ('（{} 回まで）'.format(c['max']) if c['max'] != 1 else ''), *self.dict_close[key].values())
                                       for key, c in rules.close.items()])))
        row.addStretch()
        grid_weight = QGridLayout()
        grid_weight.setHorizontalSpacing(12)
        l_weight = [('c_assign_suboptimal', '「可」の枠への割当'), ('c_reluctant', '「できれば避けたい」枠への割当'), ('c_cnt_deviation', '目標回数からのずれ'),
                    ('c_cnt_limit', '回数の上限・下限の超過'), ('c_closeduty', '間隔の近い担当'), ('c_fill', '空けてよい席を空けること'),
                    ('c_rule', '組み合わせなどの「なるべく」の外れ')]
        for j, (key, text) in enumerate(item for item in l_weight if item[0] in self.dict_number):
            grid_weight.addWidget(QLabel(text), 0, j)
            grid_weight.addWidget(self.dict_number[key], 1, j)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(14)
        layout.addWidget(make_label(source + 'から始めています。', 'muted'))
        layout.addLayout(row)
        layout.addLayout(block('それぞれをどれだけ避けるか', '大きいほど避けます。「可」の枠への割当は「希望」の枠より、空けてよい席は「1-2」名のような枠の 2 人目のことです。', grid_weight))
        row_limit = QHBoxLayout()
        row_limit.setSpacing(40)
        row_limit.addWidget(labeled('先生ごとの回数の上限・下限（名簿で指定）', self.w_type_limit))
        row_limit.addWidget(labeled('計算時間の上限（1 段階あたり）', self.dict_number['time_limit']))
        row_limit.addWidget(labeled('作る案の数', self.dict_number['n_candidate'],
                                    '2 以上にすると、担当の並びが違う案をいくつか作り、数字を見比べて選べます。その分、時間がかかります。'))
        row_limit.addStretch()
        layout.addLayout(row_limit)
        for title, edit in self.dict_text.values():
            layout.addWidget(labeled(title, edit))
        self.fill({**PARAMS_DEFAULT, **rule_params(rules)})
        self.fill(params)
        guard_wheel(self)

    def fill(self, params):
        """Show these settings; what params leaves out stays as it is."""
        for key, widget in self.dict_number.items():
            if key in params:
                widget.setValue(params[key])
        self.w_type_limit.setCurrentIndex(max(self.w_type_limit.findData(params.get('type_limit', self.w_type_limit.currentData())), 0))
        for name, dict_widget in self.dict_weight.items():
            for axis, widget in dict_widget.items():
                widget.setValue(params.get(name, {}).get(axis, widget.value()))
        for key, dict_widget in self.dict_close.items():
            for name, widget in dict_widget.items():
                widget.setValue(params.get('dict_closeduty_thresholds', {}).get(key, {}).get(name, widget.value()))
        for key, (_, edit) in self.dict_text.items():
            if key in params:
                value = params[key]
                edit.setText('、'.join('{}={}'.format(*item) for item in value.items()) if isinstance(value, dict) else '、'.join(value))

    def values(self):
        """The settings as script/assign.py takes them. ValueError, with what to tell the user, if a field
        makes no sense."""
        params = {key: widget.value() for key, widget in self.dict_number.items()}
        params['type_limit'] = self.w_type_limit.currentData()
        params.update({name: {axis: widget.value() for axis, widget in d.items()} for name, d in self.dict_weight.items()})
        params['dict_closeduty_thresholds'] = {key: {name: widget.value() for name, widget in d.items()} for key, d in self.dict_close.items()}
        for key in L_PARAM_DAY:
            text = self.dict_text[key][1].text() if key in self.dict_text else ''
            params[key] = [part.strip() for part in re.split('[、,，]', text) if part.strip()]
        dict_staff = {}
        for part in params['dict_staff']:
            slot, equal, staff = part.replace('＝', '=').partition('=')
            if not equal or not slot.strip():
                raise ValueError('「人数を変える枠」は「30日{}=2」のように書いてください。'.format(self.rules.label[self.rules.l_duty[0]]))
            parse_staff(staff)
            dict_staff[slot.strip()] = staff.strip()
        params['dict_staff'] = dict_staff
        return params


def _seats(slot, l_row, l_pin):
    """What the grid shows in one slot: [(id_member or None, 'assigned' | 'skipped' | 'empty', fixed or not)].
    l_row: its rows of the roster, [(id_member or None, status)]. l_pin: the doctors fixed there, who
    take the places of others."""
    l_id = [i for i, _ in l_row if i is not None]
    l_new = [i for i in l_pin if i not in l_id]
    n_seat = max(slot['cnt_max'], len(l_id), len(l_pin))
    l_seat = [(i, 'assigned', i in l_pin) for i in (l_pin + [i for i in l_id if i not in l_pin])[:n_seat]]
    l_seat += [(None, 'skipped', False)] * (sum(1 for i, status in l_row if i is None and status == 'skipped') - len(l_new))
    if not l_row:
        l_seat += [(None, 'empty', False)] * (slot['cnt_min'] - len(l_seat))
    return l_seat or [(None, 'empty', False)]


def build_assign_panel(state):
    # What the grid shows. candidate: the number of the roster shown of those to choose from, None for the month's
    view = {'ym': None, 'n_rules_saved': None, 'data': None, 'candidate': None}
    pins = {}            # date_duty -> [id_member, ...], staged; written to assign_manual.csv on run
    dict_settings = {}   # 'yyyymm' -> that month's _OptimizerSettings, kept as long as the window is open

    # ---------------------------------------------------------------- settings
    w_preset_name = QLineEdit()
    w_preset_name.setPlaceholderText('プリセット名')
    btn_save_preset = QPushButton('プリセットとして保存')
    w_preset_select = QComboBox()
    btn_load_preset = QPushButton('プリセットを読み込む')
    btn_default = make_button('「設定」タブの値に戻す', 'ghost')
    state.l_button += [btn_save_preset, btn_load_preset]
    label_preset = QLabel('')
    column_settings = QVBoxLayout()

    def settings():
        """The settings of the month shown, or None."""
        return dict_settings.get(view['ym'])

    def show_settings():
        """Make the month's settings when it is first shown, and anew once the rules they follow have
        changed -- keeping what was set by hand, as far as the rules still say the same."""
        ym, rules, widget = view['ym'], view['data']['rules'], settings()
        if widget is None or widget.rules.data != rules.data:
            params, source = view['data']['params']
            if widget is not None:
                try:
                    params = seed_params(rules, {**widget.values(), 'base': rule_params(widget.rules)}, same_month=True)
                except ValueError:
                    pass
                widget.deleteLater()
            dict_settings[ym] = _OptimizerSettings(rules, params, source)
            column_settings.addWidget(dict_settings[ym])
        for ym_widget, widget in dict_settings.items():
            widget.setVisible(ym_widget == ym)

    def with_presets(on_success, change=None):
        """Read the presets (change(presets), if given, and write them back), then on_success(presets)."""
        def run():
            services = get_services(state.config, SCOPE_DRIVE_FORMS)
            id_config = resolve_folder_id(services.drive, 'config', create=change is not None)
            dict_preset = read_json(services.drive, id_config, FILENAME_PRESETS, default={})
            if change is not None:
                change(dict_preset)
                write_json(services.drive, id_config, FILENAME_PRESETS, dict_preset)
            return dict_preset
        run_bg(state, run, on_success, lambda tb: label_preset.setText('できませんでした：' + last_line(tb)) if label_preset.isVisible() else None)

    def show_presets(dict_preset, current=None):
        current = current or w_preset_select.currentText()
        w_preset_select.clear()
        w_preset_select.addItems(sorted(dict_preset))
        w_preset_select.setCurrentIndex(max(w_preset_select.findText(current), 0))

    def on_save_preset():
        name = w_preset_name.text().strip()
        if not name or settings() is None:
            label_preset.setText('プリセット名を入力してください。' if not name else '先に割当を読み込んでください。')
            return
        try:
            params = {key: value for key, value in settings().values().items() if key not in L_PARAM_DAY}
        except ValueError as err:
            label_preset.setText(str(err))
            return
        with_presets(lambda dict_preset: (show_presets(dict_preset, name), label_preset.setText('「' + name + '」を保存しました。')),
                     lambda dict_preset: dict_preset.update({name: params}))

    def on_load_preset():
        name = w_preset_select.currentText()
        if not name or settings() is None:
            return

        def ok(dict_preset):
            if name in dict_preset and settings() is not None:
                settings().fill({key: value for key, value in dict_preset[name].items() if key not in L_PARAM_DAY})
                label_preset.setText('「' + name + '」を読み込みました。')
        with_presets(ok)

    def on_default():
        if settings() is not None:
            settings().fill({key: value for key, value in seed_params(settings().rules).items() if key not in L_PARAM_DAY})
            label_preset.setText('「設定」タブの値に戻しました。')
    btn_save_preset.clicked.connect(on_save_preset)
    btn_load_preset.clicked.connect(on_load_preset)
    btn_default.clicked.connect(on_default)

    advanced_content = QVBoxLayout()
    advanced_content.setContentsMargins(4, 14, 4, 4)
    advanced_content.setSpacing(8)
    advanced_content.addLayout(action_row(w_preset_select, btn_load_preset, w_preset_name, btn_save_preset, btn_default, label_preset))
    advanced_content.addLayout(column_settings)
    advanced = CollapsibleBox('詳細設定（最適化の重み・プリセット）')
    advanced.setContentLayout(advanced_content)
    advanced.setVisible(False)

    # ---------------------------------------------------------------- roster grid
    grid = QTableWidget(0, 0)
    grid.setEditTriggers(QAbstractItemView.NoEditTriggers)
    grid.setSelectionMode(QAbstractItemView.NoSelection)
    grid.setShowGrid(False)
    grid.setProperty('kind', 'roster')
    grid.setCursor(Qt.PointingHandCursor)
    grid.horizontalHeader().setMinimumSectionSize(76)
    grid.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
    grid.verticalHeader().setMinimumSectionSize(theme.SlotDelegate.HEIGHT)
    grid.verticalHeader().setSectionResizeMode(QHeaderView.Fixed)
    slot_delegate = theme.SlotDelegate(grid)
    grid.setItemDelegate(slot_delegate)
    table_count = make_table(['氏名', '回数', '担当'])
    table_candidate = make_table([])
    table_candidate.setSelectionMode(QAbstractItemView.SingleSelection)
    table_candidate.setSelectionBehavior(QAbstractItemView.SelectRows)
    table_candidate.setCursor(Qt.PointingHandCursor)
    btn_use = make_button('この案を使う', 'primary')
    box_candidate = labeled('ほかの案', table_candidate, '行を選ぶと、その案を下の表に表示します。「この案を使う」を押すまで、いまの割当は変わりません。')
    box_candidate.layout().addLayout(action_row(btn_use))
    box_candidate.setVisible(False)
    list_warn = QListWidget()
    list_warn.setWordWrap(True)
    list_warn.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
    label_view = make_label('', 'muted')
    label_view.setWordWrap(True)
    label_pin = QLabel('')
    btn_clear_pins = make_button('固定をすべて外す', 'ghost')

    def _cell_layout(data):
        return data['rules'].sort_duties({s['duty'] for s in data['slots']}), sorted({s['date'] for s in data['slots']})

    def _month_shown():
        return int(view['ym'][:4]), int(view['ym'][4:])

    def _roster():
        """The roster shown, as load_assign_view's 'assign'."""
        return view['data']['assign'] if view['candidate'] is None else view['data']['candidates'][view['candidate']]['assign']

    def _pins():
        return pins if view['candidate'] is None else {}

    def _pin_changes():
        """What the doctors fixed by hand change in the month's roster: [(slot, doctors before, after)]."""
        data, l_change = view['data'], []
        for slot in data['slots'] if data['assign'] else []:
            key = slot['date_duty']
            l_now = [m for m, _ in data['assign'].get(key, []) if m is not None]
            l_new = with_pins(slot, l_now, pins[key]) if pins.get(key) else l_now
            if sorted(l_now) != sorted(l_new):
                l_change.append((key, l_now, l_new))
        return l_change

    def _names(l_id):
        return '・'.join(view['data']['members'].get(m, {}).get('name', str(m)) for m in l_id) or '（なし）'

    def _pin_text():
        l_change = [(view['data']['rules'].slot_label(_month_shown()[1], key), _names(before), _names(after)) for key, before, after in _pin_changes()]
        return '\n'.join('  {}: {} → {}'.format(*change) for change in l_change[:20]) + ('\n  ほか {} 枠'.format(len(l_change) - 20) if len(l_change) > 20 else '')

    def _cell(slot):
        """A slot's cell: one chip per doctor, and what the tooltip says about them."""
        data, key = view['data'], slot['date_duty']
        item, l_chip, l_tip = QTableWidgetItem(), [], []
        for id_member, state_seat, pinned in _seats(slot, _roster().get(key, []), _pins().get(key, [])):
            answer = data['availability'].get(key, {}).get(id_member)
            text = data['members'].get(id_member, {}).get('name', str(id_member)) if id_member is not None else '未定' if state_seat == 'skipped' else ''
            l_chip.append({'text': text, 'answer': answer, 'state': state_seat, 'pinned': pinned})
            l_note = ['この先生の回答：' + _DICT_AV_MARK[answer]] if answer in _DICT_AV_MARK else []
            l_note += ['固定中'] if pinned else []
            if text:
                l_tip.append('\n'.join([text] + l_note))
        item.setData(theme.SlotDelegate.ROLE, l_chip)
        item.setToolTip('\n\n'.join(l_tip))
        return item, len(l_chip)

    def render():
        data = view['data']
        if data is None:
            return
        rules, (year, month) = data['rules'], _month_shown()
        l_duty, l_date = _cell_layout(data)
        dict_slot = {s['date_duty']: s for s in data['slots']}
        set_holiday = {s['date'] for s in data['slots'] if s['holiday']}
        slot_delegate.month = month
        grid.clear()
        grid.setColumnCount(len(l_duty))
        grid.setRowCount(len(l_date))
        for j, duty in enumerate(l_duty):
            header = QTableWidgetItem(rules.label[duty])
            header.setToolTip('{}　{}〜{}'.format(rules.label[duty], *(time_label(rules.duty[duty][k]) for k in ('start', 'end'))))
            grid.setHorizontalHeaderItem(j, header)
        for i, date in enumerate(l_date):
            header = QTableWidgetItem(date_label(year, month, date))
            if datetime.date(year, month, date).weekday() == 5:
                header.setForeground(QBrush(QColor(theme.SAT)))
            elif date in set_holiday:
                header.setForeground(QBrush(QColor(theme.SUN)))
            grid.setVerticalHeaderItem(i, header)
            n_chip = 1
            for j, duty in enumerate(l_duty):
                slot = dict_slot.get('{}_{}'.format(date, duty))
                item, n = (QTableWidgetItem(), 0) if slot is None else _cell(slot)
                grid.setItem(i, j, item)
                n_chip = max(n_chip, n)
            grid.setRowHeight(i, theme.SlotDelegate.HEIGHT * n_chip)
        n_pin = sum(len(l_id) for l_id in _pins().values())
        label_pin.setText('固定 {} 件（最適化の実行時に保存）'.format(n_pin) if n_pin else '')
        btn_clear_pins.setVisible(bool(n_pin))

    def show_lists():
        """The counts and warnings of the roster shown, and the rosters to choose from."""
        data, n = view['data'], view['candidate']
        has_hours = bool(data['rules'].hours)
        table_count.setColumnCount(4 if has_hours else 3)
        table_count.setHorizontalHeaderLabels(['氏名', '回数'] + (['時間外（h）'] if has_hours else []) + ['担当'])
        fill_table(table_count, [[c['name'], c['cnt']] + ([c['hours']] if has_hours else []) + [c['duties']]
                                 for c in roster_counts(data, _roster())] if _roster() else [])
        l_warning = data['warnings']
        if n is not None and data['check']:
            l_warning = unfilled_warnings(data['check'], _roster()) + rule_warnings(data['check'], data['check'].problems(
                {key: [m for m, _ in l if m is not None] for key, l in _roster().items()}))
        list_warn.clear()
        list_warn.addItems(l_warning or ['（警告はありません）'])
        l_candidate = data['candidates']
        box_candidate.setVisible(bool(l_candidate))
        btn_use.setVisible(n is not None)
        if l_candidate:
            l_head = ['案'] + [name for name, _ in l_candidate[0]['figures']]
            table_candidate.setColumnCount(len(l_head))
            table_candidate.setHorizontalHeaderLabels(l_head)
            fill_table(table_candidate, [['案 {}{}'.format(i + 1, '（いまの割当）' if c['current'] else '')] + ['{:g}'.format(v) for _, v in c['figures']]
                                         for i, c in enumerate(l_candidate)])
            table_candidate.setFixedHeight(table_candidate.horizontalHeader().height() + sum(
                table_candidate.rowHeight(i) for i in range(len(l_candidate))) + 20)   # with room for a scroll bar
            n_row = n if n is not None else next((i for i, c in enumerate(l_candidate) if c['current']), None)
            table_candidate.clearSelection() if n_row is None else table_candidate.selectRow(n_row)

    def show_candidate(n):
        view['candidate'] = None if view['data']['candidates'][n]['current'] else n
        render()
        show_lists()
        show_note('' if view['candidate'] is None else '案 {} を表示しています。まだ採用していません。'.format(n + 1))
    table_candidate.cellClicked.connect(lambda row, _: show_candidate(row))

    def show_note(text):
        label_view.setText(text)
        label_view.setVisible(bool(text))
    show_note('')

    def clear():
        view.update(ym=None, data=None, candidate=None)
        box_candidate.setVisible(False)
        grid.clear()
        grid.setRowCount(0)
        grid.setColumnCount(0)
        table_count.setRowCount(0)
        list_warn.clear()
        label_pin.setText('')
        btn_clear_pins.setVisible(False)
        advanced.setVisible(False)

    def load(year_plan=None, month_plan=None):
        year_plan, month_plan = year_plan or state.year_plan, month_plan or state.month_plan
        ym = '{:04d}{:02d}'.format(year_plan, month_plan)
        n_rules_saved = state.n_rules_saved
        show_note('割当を読み込んでいます…')
        if view['ym'] != ym:
            clear()

        def run():
            def thresholds(rules):
                dict_found['params'] = month_params(state.config, year_plan, month_plan, rules)
                return dict_found['params'][0]['dict_closeduty_thresholds']
            dict_found = {}
            return {**load_assign_view(state.config, year_plan, month_plan, thresholds), **dict_found}

        def ok(data):
            if ym != state.ym:
                return
            view.update(ym=ym, n_rules_saved=n_rules_saved, data=data, candidate=None)
            pins.clear()
            pins.update(data['manual'])
            render()
            show_settings()
            advanced.setVisible(True)
            show_lists()
            if data['assign']:
                show_note('')
            elif data['availability']:
                show_note('まだ割り当てていません。入れたい先生を枠で固定してから、「最適化を実行」を押してください。')
            else:
                show_note('まだ回答を取り込んでいません（「回答状況」タブ）。')

        def ng(tb):
            if ym == state.ym:
                clear()
                show_note('まだ表示できません（希望調査を公開すると枠ができます）。' if 'FileNotFoundError' in tb else '読み込めませんでした：' + last_line(tb))
        run_bg(state, run, ok, ng)

    def on_cell(row, col):
        data = view['data']
        if data is None or view['ym'] != state.ym or view['candidate'] is not None:
            return
        l_duty, l_date = _cell_layout(data)
        date, duty = l_date[row], l_duty[col]
        key = '{}_{}'.format(date, duty)
        slot = next((s for s in data['slots'] if s['date_duty'] == key), None)
        if slot is None:
            return
        l_pin = pins.get(key, [])

        def set_pins(l_id):
            if l_id:
                pins[key] = l_id
            else:
                pins.pop(key, None)
            render()

        # What each doctor would break there, and how many other duties they have
        dict_now = {s['date_duty']: [m for m, _, _ in _seats(s, data['assign'].get(s['date_duty'], []), pins.get(s['date_duty'], [])) if m is not None]
                    for s in data['slots']}
        l_doctor = data['check'].who_could(dict_now, key, l_pin, max(slot['cnt_max'], 1)) if data['check'] else \
            [(i, []) for i in sorted(data['members'], key=lambda i: data['members'][i]['name']) if i not in l_pin]
        n_duty = collections.Counter(m for k, l_id in dict_now.items() if k != key for m in l_id)

        def add(menu, id_member, l_problem):
            """Fix this doctor to the slot; once it is full, in place of the one fixed last."""
            l_note = ['いまの担当'] if id_member in dict_now[key] else []
            l_note += ['！' + DICT_KIND[p.kind] for p in l_problem if p.kind != 'answer' and p.level == 'hard']
            l_note += [DICT_KIND[p.kind] for p in l_problem if p.level == 'soft' and p.kind != 'answer' and '！' + DICT_KIND[p.kind] not in l_note]
            action = menu.addAction('{}{}\t{}'.format('' if menu is submenu_ng else '　', data['members'][id_member]['full'], '　'.join(
                dict.fromkeys(l_note + ['{} 回'.format(n_duty[id_member])]))))
            action.setToolTip('\n'.join(data['check'].describe(p) for p in l_problem))
            action.triggered.connect(lambda: set_pins(l_pin[:max(slot['cnt_max'], 1) - 1] + [id_member]))
        menu, submenu_ng = QMenu(grid), None
        menu.setToolTipsVisible(True)
        year, month = _month_shown()
        menu.addAction('{} {}'.format(date_label(year, month, date), data['rules'].label[duty])).setEnabled(False)
        for id_member in l_pin:
            menu.addAction('固定を外す' + ('：' + data['members'].get(id_member, {}).get('name', str(id_member)) if slot['cnt_max'] > 1 else '')).triggered.connect(
                lambda _, i=id_member: set_pins([other for other in l_pin if other != i]))
        menu.addSeparator()
        dict_av = data['availability'].get(key, {})
        for value in (2, 1, 0.5):
            l_pick = [(i, l) for i, l in l_doctor if dict_av.get(i) == value]
            if l_pick:
                menu.addAction(_DICT_AV_MARK[value]).setEnabled(False)
                for id_member, l_problem in l_pick:
                    add(menu, id_member, l_problem)
        l_rest = [(i, l) for i, l in l_doctor if not dict_av.get(i)]
        if l_rest:
            submenu_ng = menu.addMenu('× 不可・回答なし（{} 名）'.format(len(l_rest)))
            submenu_ng.setToolTipsVisible(True)
            for id_member, l_problem in l_rest:
                add(submenu_ng, id_member, l_problem)
        menu.exec_(grid.viewport().mapToGlobal(grid.visualItemRect(grid.item(row, col)).center()))
    grid.cellClicked.connect(on_cell)
    btn_clear_pins.clicked.connect(lambda: (pins.clear(), render()))

    # ---------------------------------------------------------------- run
    button_load = QPushButton('割当を読み込む')
    button = make_button('最適化を実行', 'primary')
    status = make_status_label()
    output = make_output()
    state.l_button += [button_load, button]
    button_load.clicked.connect(lambda: load())

    def has_gone_out():
        return bool((state.status or {}).get('flags', {}).get('dropin_sent'))

    def has_changes():
        """Whether swaps or changes by hand went into the roster."""
        return bool((state.status or {}).get('flags', {}).get('replaced'))

    def change_roster(change, save_pins=True):
        """Run change() -- whatever makes another roster the month's one, False if it didn't -- and take its sheet and
        calendar along."""
        year_plan, month_plan = _month_shown()
        dict_pin = {key: list(l_id) for key, l_id in pins.items()}

        def run():
            if save_pins:
                write_manual_assign(state.config, year_plan, month_plan, dict_pin)
                print('固定 {} 件を保存しました。'.format(sum(len(l_id) for l_id in dict_pin.values())))
            if change(year_plan, month_plan) is False:
                return None
            # Keep the sheet in step with the roster, then see whether the calendar needs it too.
            print('\n--- 調整結果シートを更新')
            create_assignment_sheet(state.config, year_plan, month_plan)
            return preview_calendar(state.config, year_plan, month_plan)

        def ok(preview):
            load(year_plan, month_plan)
            _publish_calendar(state, output, [(year_plan, month_plan, preview)], status)
        run_async(state, output, run, ok, status)

    def read_settings():
        if view['ym'] != state.ym or settings() is None:
            inform(state, '最適化', '先に「割当を読み込む」で、この月の枠と固定を読み込んでください。')
            return None
        try:
            return settings().values()
        except ValueError as err:
            inform(state, '詳細設定', str(err))
            return None

    def on_click():
        params = read_settings()
        if params is None:
            return
        if has_gone_out() or has_changes():
            text = ('{} は、すでに{}。\n\n'
                    '最適化をやり直すと、割当がすべて作り直されます。反映した交代や修正も上書きされます。'
                    '残したい割当は、枠をクリックして固定してから実行してください。').format(
                ym_label(*_month_shown()), '交代や手での修正を反映しています' if not has_gone_out() else
                '暫定版の確認依頼を送っています' + ('（交代や修正も反映済み）' if has_changes() else ''))
            if not confirm(state, '最適化のやり直し', text, '最適化をやり直す'):
                return
        change_roster(lambda year, month: optimize_count_and_assign(state.config, year, month, params))

    def ask_change(title, text, ok_label):
        """Whether to change part of the roster, having seen what the fixed doctors change."""
        text_pin = _pin_text()
        return confirm(state, title, text + ('\n\n固定により変わる枠:\n' + text_pin if text_pin else '')
                       + ('\n\nこの月は、すでに暫定版の確認依頼を送っています。変更した枠の先生への連絡を忘れないでください。' if has_gone_out() else ''), ok_label)

    def on_pins_only():
        if ask_change('固定した先生だけを反映', '固定した枠だけを書き換えます。ほかの枠はそのままです。', '反映する'):
            change_roster(lambda year, month: change_seats(state.config, year, month, {key: list(l_id) for key, l_id in pins.items()}))

    def rebuild(scope, title, text):
        params = read_settings()
        if params is not None and ask_change(title, text, '作り直す'):
            change_roster(lambda year, month: optimize_count_and_assign(state.config, year, month, {**params, 'n_candidate': 1}, scope))

    def on_empty():
        rebuild({}, '空いている枠だけを埋める', '担当の決まっていない枠だけを、あらためて割り当てます。ほかの枠はそのままです。')

    def on_days():
        year, month = _month_shown()
        l_date = _cell_layout(view['data'])[1]
        l_index = pick(state, '選んだ日だけ作り直す', '作り直す日を選んでください。ほかの日の担当はそのままです。', [date_label(year, month, d) for d in l_date], '次へ')
        if l_index:
            l_day = [l_date[i] for i in l_index]
            rebuild({'days': l_day}, '選んだ日だけ作り直す', '{} の担当を作り直します。'.format('、'.join(date_label(year, month, d) for d in l_day)))

    def on_members():
        l_doctor = sorted(view['data']['members'].items(), key=lambda item: item[1]['full'])
        l_index = pick(state, '選んだ先生の担当だけ作り直す', '担当を割り当て直す先生を選んでください。ほかの先生の担当は、そのまま残ります。',
                       [m['full'] for _, m in l_doctor], '次へ')
        if l_index:
            rebuild({'members': [l_doctor[i][0] for i in l_index]}, '選んだ先生の担当だけ作り直す', '{} の担当を外し、空いた枠を割り当て直します。'.format(
                '、'.join(l_doctor[i][1]['name'] for i in l_index)))

    menu_part = QMenu()
    dict_part = {name: menu_part.addAction(text) for name, text in (
        ('pins', '固定した先生だけを反映（ほかはそのまま）'), ('empty', '空いている枠だけを埋める'), ('days', '選んだ日だけ作り直す…'), ('members', '選んだ先生の担当だけ作り直す…'))}
    for name, run in (('pins', on_pins_only), ('empty', on_empty), ('days', on_days), ('members', on_members)):
        dict_part[name].triggered.connect(lambda _, run=run: run())
    btn_part, btn_history = QPushButton('一部だけ直す ▾'), QPushButton('変更履歴')
    state.l_button += [btn_part, btn_history, btn_use]

    def on_part():
        if view['data'] is None or view['ym'] != state.ym or not view['data']['assign'] or view['candidate'] is not None:
            inform(state, '一部だけ直す', 'いまの割当を表示しているときに使えます。' if view['candidate'] is not None else '先に割当を作ってください。')
            return
        dict_part['pins'].setEnabled(bool(_pin_changes()))
        dict_part['empty'].setEnabled(any(status == 'skipped' for l in view['data']['assign'].values() for _, status in l))
        menu_part.exec_(btn_part.mapToGlobal(btn_part.rect().bottomLeft()))
    btn_part.clicked.connect(on_part)

    def on_use():
        n = view['candidate']
        if n is not None and ask_plain('案 {} を使う'.format(n + 1), '案 {} を、この月の割当にします。'.format(n + 1), 'この案を使う'):
            change_roster(lambda year, month: use_candidate(state.config, year, month, n), save_pins=False)
    btn_use.clicked.connect(on_use)

    def ask_plain(title, text, ok_label):
        return confirm(state, title, text + ('\n\nこの月は、すでに暫定版の確認依頼を送っています。' if has_gone_out() else '')
                       + ('\n反映した交代や手での修正も、置き換わります。' if has_changes() else '') + '\nいまの割当は「変更履歴」に残ります。', ok_label)

    def on_history():
        if view['data'] is None or view['ym'] != state.ym or not view['data']['assign']:
            inform(state, '変更履歴', 'まだ割当がありません。')
            return
        year, month = _month_shown()
        list_version, list_change = QListWidget(), QListWidget()
        for widget in (list_version, list_change):
            widget.setWordWrap(True)
        btn_restore, btn_close = make_button('この版に戻す', 'primary'), QPushButton('閉じる')
        btn_restore.setEnabled(False)
        row = QHBoxLayout()
        row.addStretch()
        row.addWidget(btn_close)
        row.addWidget(btn_restore)
        columns = QSplitter(Qt.Horizontal)
        columns.addWidget(labeled('割当の版', list_version))
        columns.addWidget(labeled('一つ前の版からの変更', list_change))
        label_state = make_label('履歴を読み込んでいます…', 'muted')
        dialog = make_dialog(state, '{} の変更履歴'.format(ym_label(year, month)), label_state, columns, row, width=760, height=520)
        l_version = []

        def ok(result):
            if not dialog.isVisible():
                return
            l_version.extend(result)
            label_state.setText('' if result else '記録がありません。')
            label_state.setVisible(not result)
            list_version.addItems(['{:%m/%d %H:%M}　{}{}'.format(v['time'], v['what'], '（いまの割当）' if v['current'] else '') for v in result])
            if result:
                list_version.setCurrentRow(0)

        def on_row(i):
            list_change.clear()
            if 0 <= i < len(l_version):
                changes = l_version[i]['changes']
                list_change.addItems(['（これより前の版はありません）'] if changes is None else ['{}: {} → {}'.format(*c) for c in changes] or ['（変更はありません）'])
                btn_restore.setEnabled(not l_version[i]['current'])
        list_version.currentRowChanged.connect(on_row)
        btn_close.clicked.connect(dialog.reject)
        btn_restore.clicked.connect(dialog.accept)
        dialog.list_version = list_version
        run_bg(state, lambda: list_versions(state.config, year, month), ok,
               lambda tb: label_state.setText('読み込めませんでした：' + last_line(tb)) if dialog.isVisible() else None)
        if dialog.exec_() and l_version:
            version = l_version[list_version.currentRow()]
            if ask_plain('前の版に戻す', '{:%m/%d %H:%M} の割当（{}）に戻します。'.format(version['time'], version['what']), 'この版に戻す'):
                change_roster(lambda *_: restore_version(state.config, year, month, version['name']), save_pins=False)
    btn_history.clicked.connect(on_history)
    button.clicked.connect(on_click)

    right = QSplitter(Qt.Vertical)
    right.addWidget(labeled('先生ごとの回数', table_count))
    right.addWidget(labeled('警告', list_warn))
    splitter = QSplitter(Qt.Horizontal)
    splitter.addWidget(grid)
    splitter.addWidget(right)
    splitter.setStretchFactor(0, 3)
    splitter.setStretchFactor(1, 2)
    splitter.setHandleWidth(20)
    right.setHandleWidth(14)
    splitter.setMinimumHeight(380)

    panel = make_panel(action_row(button_load, button, btn_part, btn_history,
                                  make_help('枠をクリックすると、その枠に入れる先生を固定できます。先生は、決まりに触れない順に並びます（！は必ず守る決まり）。'
                                            '色と記号はその先生の回答です（◎ 希望・○ 可・× 不可）。オレンジの囲みは固定した枠です。'),
                                  status, label_pin, btn_clear_pins),
                       label_view, box_candidate, splitter, advanced, output)
    btn_clear_pins.setVisible(False)
    shown = {'presets': False}

    def on_shown():
        if (view['ym'], view['n_rules_saved']) != (state.ym, state.n_rules_saved):
            load()
        if not shown['presets']:
            shown['presets'] = True
            with_presets(show_presets)
    panel.on_shown = on_shown
    return panel


###############################################################################
# 通知・公開: sheet, provisional-roster email, calendar, final email
###############################################################################
def build_notify_panel(state):
    btn_sheet = QPushButton('調整結果シートを更新')
    btn_open_sheet = QPushButton('シートを開く')
    btn_dropin = QPushButton('メールを下書き')
    w_deadline_dropin = QDateEdit(QDate.currentDate().addDays(3))
    w_deadline_dropin.setCalendarPopup(True)
    w_deadline_dropin.setDisplayFormat('yyyy/MM/dd')
    btn_calendar = QPushButton('変更内容を確認して公開')
    btn_fixed = QPushButton('メールを下書き')
    status = make_status_label()
    output = make_output()
    state.l_button += [btn_sheet, btn_open_sheet, btn_dropin, btn_calendar, btn_fixed]

    def on_sheet():
        year_plan, month_plan = state.year_plan, state.month_plan
        run_async(state, output, lambda: create_assignment_sheet(state.config, year_plan, month_plan), status=status)

    def on_open_sheet():
        year_plan, month_plan = state.year_plan, state.month_plan

        def run():
            services = get_services(state.config, SCOPE_DRIVE_FORMS)
            dp = prep_drive_paths(state.config, services, year_plan, month_plan, prefix_dir='', make_data_dir=False)
            return get_file_web_link(services.drive, dp.id_month, 'assignment_{:04d}{:02d}'.format(year_plan, month_plan))

        def ok(url):
            if url:
                QDesktopServices.openUrl(QUrl(url))
            else:
                inform(state, '調整結果シート', 'この月の調整結果シートはまだありません。')
        run_bg(state, run, ok)

    def on_dropin():
        year_plan, month_plan = state.year_plan, state.month_plan
        str_deadline = _format_deadline(w_deadline_dropin.date())
        flags = (state.status or {}).get('flags', {})
        if flags.get('stale_sheet') and not confirm(
                state, '確認依頼メール', '割当の変更が調整結果シートに反映されていません。このまま下書きを作りますか？', '下書きを作る'):
            return
        run_async(state, output, lambda: draft_dropin_notification(state.config, year_plan, month_plan, str_deadline), status=status)

    def on_calendar():
        year_plan, month_plan = state.year_plan, state.month_plan
        run_async(state, output, lambda: preview_calendar(state.config, year_plan, month_plan),
                   lambda preview: _publish_calendar(state, output, [(year_plan, month_plan, preview)], status, initial=True),
                   status)

    def on_fixed():
        year_plan, month_plan = state.year_plan, state.month_plan
        run_async(state, output, lambda: draft_fixed_notification(state.config, year_plan, month_plan), status=status)

    # To print or pass on: a file, or the clipboard
    label_share = make_label('', 'muted')

    def with_table(use):
        """Read the month's roster, then use(table, year, month)."""
        year_plan, month_plan = state.year_plan, state.month_plan
        label_share.setText('割当を読み込んでいます…')

        def ok(table):
            label_share.setText('')
            use(table, year_plan, month_plan)

        def ng(tb):
            label_share.setText('この月の割当はまだありません。' if 'FileNotFoundError' in tb else 'できませんでした：' + last_line(tb))
        run_bg(state, lambda: read_month_table(state.config, year_plan, month_plan), ok, ng)

    def copied(what):
        label_share.setText(what + 'をコピーしました。貼り付けて使えます。')

    def on_pdf(table, year, month):
        path = ask_path(state, 'PDF に保存', '{}_{:04d}{:02d}.pdf'.format(table.title.split('　', 1)[-1], year, month), 'PDF (*.pdf)')
        if path:
            save_month_pdf(table, path)
            label_share.setText('保存しました：' + path)
            QDesktopServices.openUrl(QUrl.fromLocalFile(path))

    def on_csv(table, year, month):
        path = ask_path(state, 'CSV に保存', '{}_{:04d}{:02d}.csv'.format(table.title.split('　', 1)[-1], year, month), 'CSV (*.csv)')
        if path:
            save_table(path, table.header, table.rows)
            label_share.setText('保存しました：' + path)
    l_share = []
    for text, use in (('印刷用の PDF に保存', on_pdf), ('CSV に保存', on_csv),
                      ('画像をコピー', lambda table, *_: (QApplication.clipboard().setImage(month_image(table)), copied('画像'))),
                      ('文面をコピー', lambda table, _, month: (QApplication.clipboard().setText(month_text(table, month)), copied('文面')))):
        l_share.append(QPushButton(text))
        l_share[-1].clicked.connect(lambda _, use=use: with_table(use))
    state.l_button += l_share

    btn_sheet.clicked.connect(on_sheet)
    btn_open_sheet.clicked.connect(on_open_sheet)
    btn_dropin.clicked.connect(on_dropin)
    btn_calendar.clicked.connect(on_calendar)
    btn_fixed.clicked.connect(on_fixed)

    def step(number, title, description, *widgets):
        card = QFrame()
        card.setProperty('kind', 'card')
        layout = QVBoxLayout(card)
        layout.setContentsMargins(18, 16, 18, 18)
        layout.setSpacing(14)
        label_number = make_label(str(number), 'number')
        label_number.setAlignment(Qt.AlignCenter)
        layout.addLayout(action_row(*([label_number] if number else []), make_label(title, 'title'), make_help(description)))
        layout.addLayout(action_row(*widgets))
        return card

    grid_step = QGridLayout()
    grid_step.setSpacing(14)
    for i, card in enumerate([
            step(1, '調整結果シート', '割当を Google Sheet にまとめます。最適化や交代の適用のあとは自動で更新されます。', btn_sheet, btn_open_sheet),
            step(2, '確認依頼（暫定版）', 'シートへのリンクを付けた確認依頼メールを下書きします（送信はしません）。送ったあとは、'
                 '先生方は個人ページから翌月分の変更申請もできるようになります（「交代」タブで確認）。',
                 QLabel('修正の締切'), w_deadline_dropin, btn_dropin),
            step(3, 'カレンダー', '共有カレンダーとの差分を表示し、確認してから公開します。公開済みの月は、交代や最適化の'
                 'やり直しのあとに変更内容の確認が自動で出ます。', btn_calendar),
            step(4, '確定通知', '確定した勤務表のお知らせメールを下書きします（送信はしません）。', btn_fixed)]):
        grid_step.addWidget(card, i // 2, i % 2)
        grid_step.setColumnStretch(i % 2, 1)
    grid_step.addWidget(step(None, '印刷・共有', '掲示用の PDF（A4 1 枚）や、LINE などに貼り付ける画像・文面を作ります。どこにも送信しません。',
                             *l_share, label_share), 2, 0, 1, 2)
    return make_panel(grid_step, action_row(status), output)


###############################################################################
# 集計: counts, hours and allowances over several months
###############################################################################
def build_stats_panel(state):
    w_from, w_to = QComboBox(), QComboBox()
    for combo in (w_from, w_to):
        combo.setSizeAdjustPolicy(QComboBox.AdjustToContents)
    btn_save, btn_attendance = QPushButton('集計を CSV に保存'), QPushButton('勤怠表を CSV に保存')
    label_note = make_label('', 'muted')
    label_note.setWordWrap(True)
    table = make_table([], stretch_last=False)
    table.setSortingEnabled(True)
    table.setItemDelegate(theme.BarDelegate(table))
    cache = {}   # (year, month) -> stats.py::MonthCount or None, until the roster may have changed
    shown = {'header': [], 'rows': [], 'n_rules_saved': None, 'period': None, 'loading': False}

    def period():
        return w_from.currentData(), w_to.currentData()

    def render(l_month, l_count):
        l_found = [c for c in l_count if c is not None]
        shown['header'], shown['rows'] = period_table(l_found) if l_found else ([], [])
        table.setSortingEnabled(False)
        table.clearContents()
        table.setColumnCount(len(shown['header']))
        table.setHorizontalHeaderLabels(shown['header'])
        table.setRowCount(len(shown['rows']))
        for j in range(len(shown['header'])):
            high = max([row[j] for row in shown['rows']] or [0]) if j else 0
            for i, row in enumerate(shown['rows']):
                item = QTableWidgetItem()
                item.setData(Qt.DisplayRole, row[j])   # a number stays one, for sorting
                if j:
                    item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                    item.setData(theme.BarDelegate.ROLE, row[j] / high if high else 0)
                table.setItem(i, j, item)
        table.setSortingEnabled(True)
        table.sortItems(1, Qt.DescendingOrder) if shown['rows'] else None
        l_none = [ym_label(*ym) for ym, c in zip(l_month, l_count) if c is None]
        label_note.setText('　'.join(text for text in (
            '{} か月分'.format(len(l_found)) if l_found else '割当のある月がありません。', '割当がない月：' + '、'.join(l_none) if l_none else '') if text))

    def load():
        first, last = period()
        if first is None or last is None:
            return
        if first > last:
            label_note.setText('期間の始まりが終わりより後になっています。')
            return
        l_month, ym = [], first
        while ym <= last:
            l_month.append(ym)
            ym = _next_month(*ym)
        l_month = l_month[-24:]
        label_note.setText('集計しています…')
        shown['period'] = (first, last)

        def run():
            for year, month in l_month:
                if (year, month) not in cache:
                    cache[year, month] = count_month(state.config, year, month)
            return [cache[ym] for ym in l_month]
        run_bg(state, run, lambda l_count: render(l_month, l_count) if period() == (first, last) else None,
               lambda tb: label_note.setText('集計できませんでした：' + last_line(tb)))
    w_from.activated.connect(lambda _: load())
    w_to.activated.connect(lambda _: load())

    def on_shown():
        """Offer the months there are; at first, from where the scores are added up from to the target month."""
        for ym in [ym for ym in cache if ym >= _this_month() or ym == (state.year_plan, state.month_plan)]:
            del cache[ym]
        if shown['n_rules_saved'] != state.n_rules_saved:
            cache.clear()
            shown['n_rules_saved'] = state.n_rules_saved
        target = (state.year_plan, state.month_plan)
        label_note.setText('割当のある月を調べています…')

        def run():
            services = get_services(state.config, SCOPE_DRIVE_FORMS)
            return list_roster_months(state.config), load_rules(services.drive, resolve_folder_id(services.drive, 'config')).score_start(*target)

        def ok(result):
            l_month, start = result
            l_month = sorted({*l_month, target})
            first, last = period()
            for combo, value in ((w_from, first if first in l_month else next(ym for ym in l_month if ym >= min(start, target))), (w_to, target)):
                combo.clear()
                for ym in l_month:
                    combo.addItem(ym_label(*ym), ym)
                combo.setCurrentIndex(l_month.index(value))
            load()
        run_bg(state, run, ok, lambda tb: label_note.setText('読み込めませんでした：' + last_line(tb)))

    def on_save():
        if not shown['rows']:
            inform(state, '集計', '保存する集計がありません。')
            return
        path = ask_path(state, '集計を CSV に保存', '集計_{:04d}{:02d}-{:04d}{:02d}.csv'.format(*shown['period'][0], *shown['period'][1]), 'CSV (*.csv)')
        if path:
            save_table(path, shown['header'], shown['rows'])
            label_note.setText('保存しました：' + path)

    def on_attendance():
        year, month = state.year_plan, state.month_plan

        def ok(result):
            if result is None:
                inform(state, '勤怠表', '{} の割当はまだありません。'.format(ym_label(year, month)))
                return
            path = ask_path(state, '勤怠表を CSV に保存', '勤怠表_{:04d}{:02d}.csv'.format(year, month), 'CSV (*.csv)')
            if path:
                save_table(path, *result)
                label_note.setText('保存しました：' + path)
        run_bg(state, lambda: attendance_table(state.config, year, month), ok, lambda tb: label_note.setText('できませんでした：' + last_line(tb)))
    btn_save.clicked.connect(on_save)
    btn_attendance.clicked.connect(on_attendance)
    state.l_button += [btn_save, btn_attendance]
    panel = make_panel(action_row(QLabel('期間'), w_from, QLabel('〜'), w_to, btn_save, btn_attendance,
                                  make_help('先生ごとの担当回数を、期間を通して数えます。列の見出しを押すと並べ替えます。時間外の見込みと手当は、「設定」タブの「枠」で決めた'
                                            '部署だけに出ます。勤怠表は、上で選んでいる対象月の 1 か月分で、先生ごと・日ごとに、枠のコードを並べたものです。')),
                       label_note, table)
    panel.on_shown = on_shown
    return panel


###############################################################################
# 交代: swap requests for this month and next month, regardless of the month selector
###############################################################################
def _swap_months():
    """The months a swap request can be for: this month, and next month (from the provisional
    roster on)."""
    return [_this_month(), _next_month()]


def build_replace_panel(state):
    l_month = _swap_months()
    help_scope = make_help(
        '{}（今月）と {}（翌月）のうち、割当済みの月の申請をまとめて確認します。上の対象月とは関係ありません。'
        '適用すると、その月の調整結果シートを更新し、カレンダーに公開済みの月は変更内容を確認してから公開します。'.format(
            ym_label(*l_month[0]), ym_label(*l_month[1])))
    btn_check = QPushButton('交代申請を確認')
    btn_apply = make_button('選択した交代を適用して反映', 'primary')
    status = make_status_label()
    state.l_button += [btn_check, btn_apply]
    label_result = make_label('{}月と {}月の申請をまとめて扱います。'.format(l_month[0][1], l_month[1][1]), 'title')
    table = make_table(['適用', '対象月', '日付', '業務', '交代前', '交代後', '申請者', 'コメント', '備考'])
    table.setSelectionMode(QAbstractItemView.NoSelection)
    output = make_output()
    checked = {'rows': []}   # [(year, month, index into that month's DataFrame)] per table row
    dict_df = {}             # (year, month) -> check_replacement result

    def _render():
        rows, l_key = [], []
        for (year, month), df in dict_df.items():
            for idx, r in df.iterrows():
                l_key.append((year, month, idx, bool(r['ok']), r['pair']))
                rows.append([year, month, r])
        checked['rows'] = []
        table.setRowCount(len(rows))
        for i, (year, month, r) in enumerate(rows):
            item_check = QTableWidgetItem('')
            if r['ok']:
                item_check.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled)
                # Without the other doctor's consent, applying it is a decision of its own
                item_check.setCheckState(Qt.Unchecked if r['consent'] in ('waiting', 'no') else Qt.Checked)
            else:
                item_check.setFlags(Qt.ItemIsEnabled)
                item_check.setText('—')
            table.setItem(i, 0, item_check)
            before = r['name_jpn_src'] if isinstance(r['name_jpn_src'], str) else '（なし）'
            after = r['name_jpn'] if isinstance(r['name_jpn'], str) else ('（なし）' if not r['name_jpn_full'] else r['name_jpn_full'])
            values = [ym_label(year, month), date_label(year, month, int(r['date'])), r['duty_label'], before, after,
                      r['requester'] or 'Google Form', r['comment'], r['note']]
            for j, value in enumerate(values):
                item = QTableWidgetItem(str(value))
                if not r['ok']:
                    item.setForeground(QBrush(QColor(theme.ERROR)))
                elif r['note']:
                    item.setForeground(QBrush(QColor(theme.WARN)))
                table.setItem(i, j + 1, item)
        checked['rows'] = l_key
        table.resizeRowsToContents()
        n_ok = sum(1 for k in l_key if k[3])
        label_result.setText('未反映の交代 {} 件（適用できるもの {} 件）'.format(len(l_key), n_ok) if l_key else '未反映の交代はありません。')

    def on_tick(item):
        """The two halves of an exchange go together."""
        if item.column() == 0 and item.row() < len(checked['rows']) and checked['rows'][item.row()][4]:
            for i, key in enumerate(checked['rows']):
                if key[3] and key[:2] == checked['rows'][item.row()][:2] and key[4] == checked['rows'][item.row()][4] \
                        and table.item(i, 0).checkState() != item.checkState():
                    table.item(i, 0).setCheckState(item.checkState())
    table.itemChanged.connect(on_tick)

    def on_check():
        def run():
            services = get_services(state.config, SCOPE_DRIVE_FORMS)
            for year, month in l_month:
                # Months whose roster already went out: make sure doctors can request swaps on
                # their page, and that it shows the current roster.
                dp = prep_drive_paths(state.config, services, year, month, prefix_dir='', make_data_dir=False)
                events = read_progress(services.drive, dp.id_month)
                publish_swap(services, dp, year, month, open_page='dropin' in events or 'calendar' in events)
            d_request = read_replacement_requests(state.config, l_month)
            result = {}
            for year, month in l_month:
                try:
                    result[(year, month)] = check_replacement(state.config, year, month, d_request)
                except FileNotFoundError:
                    print(ym_label(year, month) + '：まだ割り当てていないため対象外です。')
            ym_next = '{:04d}{:02d}'.format(*l_month[1])
            n_later = int(((d_request['year'] * 100 + d_request['month']).astype(int) > int(ym_next)).sum())
            if n_later:
                print('[注意] 翌々月以降の日付の申請が {} 件あります（対象外）。'.format(n_later))
            return result

        def ok(result):
            dict_df.clear()
            dict_df.update(result)
            _render()
        run_async(state, output, run, ok, status)

    def on_apply():
        dict_pick = {}
        for i, (year, month, idx, ok_row, _) in enumerate(checked['rows']):
            item = table.item(i, 0)
            if ok_row and item is not None and item.checkState() == Qt.Checked:
                dict_pick.setdefault((year, month), []).append(idx)
        if not dict_pick:
            inform(state, '交代', '適用する交代がありません。先に「交代申請を確認」を押し、適用するものにチェックを入れてください。')
            return
        dict_subset = {(y, m): dict_df[(y, m)].loc[l] for (y, m), l in dict_pick.items()}

        # The table's on-call notes assume every row is applied: judge again for the ones picked.
        def warn():
            return [w for (y, m), d_subset in dict_subset.items() for w in check_swap_rules(state.config, y, m, d_subset)]
        run_async(state, output, warn, lambda l_warning: confirm_apply(dict_subset, l_warning), status)

    def confirm_apply(dict_subset, l_warning):
        text = '次の交代を適用します。\n\n' + '\n'.join(
            '・{}：{} 件'.format(ym_label(y, m), len(d)) for (y, m), d in dict_subset.items()) + \
            ('\n\n【確認が必要です】\n' + '\n'.join('・' + w for w in l_warning) if l_warning else '') + \
            '\n\n適用後、調整結果シートを更新します。カレンダーに公開済みの月は、変更内容を確認してから公開します。'
        if not confirm(state, '交代の適用', text, '適用する'):
            return

        def run():
            l_preview = []
            for (year, month), d_subset in dict_subset.items():
                print('--- ' + ym_label(year, month) + '：交代を適用')
                replace_assignment(state.config, year, month, d_subset)
                print('--- ' + ym_label(year, month) + '：調整結果シートを更新')
                create_assignment_sheet(state.config, year, month)
                l_preview.append((year, month, preview_calendar(state.config, year, month)))
            return l_preview

        def ok(l_preview):
            dict_df.clear()
            _render()
            label_result.setText('適用しました。残りの申請は「交代申請を確認」でもう一度確認できます。')
            for y, m, p in l_preview:
                if p is not None and p['n_event'] == 0:
                    append_text(output, '\n{} はまだカレンダーに公開していないため、カレンダーは変更しません。\n'.format(ym_label(y, m)))
            _publish_calendar(state, output, l_preview, status)
        run_async(state, output, run, ok, status)

    btn_check.clicked.connect(on_check)
    btn_apply.clicked.connect(on_apply)
    return make_panel(action_row(btn_check, btn_apply, help_scope, status), label_result, table, output)


###############################################################################
# Combined app: one window, all stages -- the function main.py calls
###############################################################################
class _CloseGuard(QObject):
    """Ask before the window closes on unsaved changes."""

    def __init__(self, state):
        super().__init__(state.window)
        self._state = state

    def eventFilter(self, window, event):
        if event.type() != QEvent.Close or not any(is_unsaved() for is_unsaved in self._state.l_unsaved):
            return False
        if confirm(self._state, '保存していない変更', '「設定」タブの変更は、まだ保存していません。捨てて終了しますか？', '保存せずに終了'):
            return False
        event.ignore()
        return True


def _start_google_signin(state, window):
    """Sign in to Google once, right when the window opens, requesting every scope any stage
    needs (SCOPE_ALL). Every action button stays disabled until it finishes; then the progress
    panel loads."""
    status_bar = window.statusBar()
    status_bar.showMessage('Google アカウントにサインイン中…')
    for button in state.l_button:
        button.setEnabled(False)

    def _sign_in():
        services = get_services(state.config, SCOPE_ALL)
        try:
            return services.drive.about().get(fields='user(emailAddress)').execute(num_retries=n_retry_api)['user']['emailAddress']
        except Exception:
            return None

    def _on_succeeded(email):
        status_bar.showMessage('Google アカウント: ' + email if email else 'Google サインイン完了')
        for button in state.l_button:
            button.setEnabled(True)
        state.refresh_progress()
        index = state.tabs.currentIndex()
        if index in state.dict_tab_shown:
            state.dict_tab_shown[index]()

    def _on_failed(tb):
        print(tb)
        status_bar.showMessage('Google サインインに失敗しました（各タブの実行時に再試行されます）')
        for button in state.l_button:
            button.setEnabled(True)

    worker = Worker(_sign_in)
    worker.succeeded.connect(_on_succeeded, Qt.QueuedConnection)
    worker.failed.connect(_on_failed, Qt.QueuedConnection)
    worker.finished.connect(lambda: state.l_worker.remove(worker), Qt.QueuedConnection)
    state.l_worker.append(worker)
    worker.start()


def build_app(state):
    """Single window for the whole pipeline: target month + progress on top, one tab per stage
    below. `state` must be a fresh AppState()."""
    app = QApplication.instance()
    theme.apply_base_style(app)
    window = QMainWindow()
    window.setWindowTitle('dutyshift')
    state.window = window

    ground = theme.Ground()
    layout = QVBoxLayout(ground)
    layout.setContentsMargins(16, 0, 16, 10)
    layout.setSpacing(0)
    layout.addWidget(build_common_params_panel(state))

    def _apply_month_theme():
        window.setStyleSheet(theme.stylesheet(state.month_plan))
        ground.set_month(state.month_plan)
    _apply_month_theme()
    state.w_month.currentIndexChanged.connect(_apply_month_theme)

    l_tab = [
        ('roster',  '名簿',       build_roster_panel(state)),
        ('ask',     '調査',       build_form_panel(state)),
        ('collect', '回答状況',   build_collect_panel(state)),
        ('assign',  '割当',       build_assign_panel(state)),
        ('notify',  '通知・公開', build_notify_panel(state)),
        ('replace', '交代',       build_replace_panel(state)),
        ('stats',   '集計',       build_stats_panel(state)),
        ('rules',   '設定',       build_rules_panel(state)),
    ]
    tabs = QTabWidget()
    tabs.setCursor(Qt.ArrowCursor)
    for key, title, panel in l_tab:
        index = tabs.addTab(scrollable(panel), title)
        state.dict_tab[key] = index
        if hasattr(panel, 'on_shown'):
            state.dict_tab_shown[index] = panel.on_shown
    state.tabs = tabs

    def _on_tab_changed(index):
        if index in state.dict_tab_shown and state.l_button and state.l_button[0].isEnabled():
            state.dict_tab_shown[index]()
    tabs.currentChanged.connect(_on_tab_changed)
    # A month change re-loads whichever tab is open (others load when opened).
    _reload_current = debounced(lambda: _on_tab_changed(tabs.currentIndex()))
    state.w_month.currentIndexChanged.connect(_reload_current)
    state.w_year.currentIndexChanged.connect(_reload_current)
    ground.sheet = QWidget()
    layout_sheet = QVBoxLayout(ground.sheet)
    layout_sheet.setContentsMargins(8, 8, 8, 10)
    layout_sheet.addWidget(tabs)
    layout.addWidget(ground.sheet, 1)

    window.setCentralWidget(ground)
    window.statusBar().setSizeGripEnabled(False)
    window.setMinimumSize(1120, 640)
    screen = app.primaryScreen().availableGeometry()
    window.resize(min(1220, screen.width()), min(900, screen.height() - 40))

    def _wait_workers():
        # Give running workers a moment to finish so Qt doesn't abort on a live QThread.
        for worker in list(state.l_worker):
            worker.wait(5000)
    app.aboutToQuit.connect(_wait_workers)
    window.installEventFilter(_CloseGuard(state))
    _start_google_signin(state, window)
    return window
