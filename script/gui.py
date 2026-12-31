###############################################################################
# PyQt5 GUI layer, launched via main.py
#
# build_app(state) is the one entry point main.py needs: one window with the target month and a
# progress panel pinned on top (build_common_params_panel), and one tab per pipeline stage below:
#   [名簿 | 調査 | 回答状況 | 割当 | 通知・公開 | 交代]
#
# The progress panel (script/progress.py::month_status) shows where the target month stands --
# each stage done / to do now / not yet, what to do next, and warnings such as a roster change
# that hasn't reached the sheet or the calendar yet. It refreshes on start-up, on a month change,
# and after every action (_run_async's _on_finished). Clicking a stage opens its tab.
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
# Every pipeline call (Google API round-trips, the MILP solve) can take a while, so each button
# click runs its work on a background QThread (_Worker/_run_async below) instead of the GUI
# thread -- Qt widgets may only be read or mutated from the GUI thread, so anything a worker
# needs from a widget is captured into a plain value *before* dispatch, and anything a worker's
# result needs to write back to a widget happens in an on_success callback that _run_async
# marshals back onto the GUI thread, never inside the worker function itself. All of the app's
# action buttons (state.l_button) are disabled while any one worker is running, so only one
# pipeline stage ever runs at a time. _run_bg runs quiet, read-only lookups (the progress panel,
# the answer and roster views) the same way, but without disabling buttons or capturing stdout
# -- so a function passed to it must not print.
#
# build_app() also signs in to Google once, right after building the window (_start_google_signin),
# requesting every scope any stage needs (script/drive_io.py::SCOPE_ALL), so no tab's own call
# ever has to open a browser for consent.
###############################################################################

import calendar, contextlib, datetime, sys, threading, traceback

import jpholiday

from PyQt5.QtCore import Qt, QDate, QThread, QTimer, QUrl, pyqtSignal
from PyQt5.QtGui import QBrush, QColor, QDesktopServices, QFont, QFontDatabase, QTextCursor
from PyQt5.QtWidgets import (
    QAbstractItemView, QButtonGroup, QComboBox, QDateEdit, QDoubleSpinBox, QFrame, QGridLayout,
    QGroupBox, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QListWidget, QMainWindow, QMenu,
    QMessageBox, QPushButton, QRadioButton, QSpinBox, QSplitter, QTableWidget, QTableWidgetItem,
    QTabWidget, QTextEdit, QVBoxLayout, QWidget,
)

from script.parameter import (
    dict_jpnday, dict_duty_info, dict_title_duty, dict_class_duty, dict_score_duty,
    l_day_ect, day_em, l_week_em, ll_avoid_adjacent, l_title_fulltime,
    n_retry_calendar, year_start, month_start,
)
from script.drive_io import (
    load_config, get_services, prep_drive_paths, resolve_folder_id, get_file_web_link,
    read_json, write_json, month_folder_path, list_month_folders, SCOPE_DRIVE_FORMS, SCOPE_ALL,
    n_retry_api,
)
from script.progress import month_status, read_progress
from script.roster import prepare_roster
from script.form import prepare_form
from script.collect import collect_availability, survey_status, draft_reminder, set_survey_open
from script.helper import load_assign_view, write_manual_assign, duty_order, duty_jpn_labels
from script.assign import optimize_count_and_assign
from script.notify import (
    update_calendar, preview_calendar, create_assignment_sheet, draft_dropin_notification, draft_fixed_notification,
)
from script.replace import read_replacement_requests, check_replacement, check_swap_rules, replace_assignment
from script.swap import publish_swap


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
        self.w_holiday = None       # _CalendarSelector, built by build_form_panel
        self.w_ect_cancel = None    # _CalendarSelector, built by build_form_panel
        self.tabs = None            # the stage QTabWidget
        self.dict_tab = {}          # stage key ('roster', 'ask', ...) -> tab index
        self.dict_tab_shown = {}    # tab index -> callable run when the tab is opened
        self.dict_status = {}       # 'yyyymm' -> script/progress.py::month_status result
        self.refresh_progress = lambda: None
        self.l_button = []   # every action button -- _run_async() disables them all while one runs
        self.l_worker = []   # keeps running _Worker threads referenced so PyQt doesn't collect them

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

    @property
    def l_holiday(self):
        return self.w_holiday.selected_days()

    @property
    def l_date_ect_cancel(self):
        return self.w_ect_cancel.selected_days()

    def goto_tab(self, key):
        if self.tabs is not None and key in self.dict_tab:
            self.tabs.setCurrentIndex(self.dict_tab[key])


class _StreamToSignal:
    """File-like stand-in for stdout inside a worker thread: each write() just emits a Qt
    signal instead of touching a widget directly."""

    def __init__(self, signal):
        self._signal = signal

    def write(self, text):
        if text:
            self._signal.emit(text)

    def flush(self):
        pass


# The Google API client objects (script/drive_io.py::get_services, memoized) are shared by every
# thread, and httplib2 underneath them is not thread-safe: two workers calling at once can stall
# each other for good. Every worker therefore runs its fn() under this one lock -- background
# lookups simply queue behind whatever else is running.
_API_LOCK = threading.Lock()


class _Worker(QThread):
    """Runs fn() on a background thread, under _API_LOCK. capture=True redirects its stdout
    into the `output` signal (only one capturing worker runs at a time -- see _run_async). Its
    return value comes back via `succeeded`, or a formatted traceback via `failed`."""
    output = pyqtSignal(str)
    succeeded = pyqtSignal(object)
    failed = pyqtSignal(str)

    def __init__(self, fn, capture=True, parent=None):
        super().__init__(parent)
        self._fn = fn
        self._capture = capture

    def run(self):
        try:
            with _API_LOCK:
                if self._capture:
                    with contextlib.redirect_stdout(_StreamToSignal(self.output)):
                        result = self._fn()
                else:
                    result = self._fn()
        except Exception:
            self.failed.emit(traceback.format_exc())
        else:
            self.succeeded.emit(result)


def _append_text(output, text):
    cursor = output.textCursor()
    cursor.movePosition(QTextCursor.End)
    output.setTextCursor(cursor)
    output.insertPlainText(text)


_DICT_STATUS_STYLE = {
    'ready':   'color: #888;',
    'running': 'color: #b8860b; font-weight: bold;',
    'done':    'color: #2e7d32; font-weight: bold;',
    'failed':  'color: #c0392b; font-weight: bold;',
}
_DICT_STATUS_TEXT = {
    'ready': '', 'running': '● 実行中…', 'done': '● 完了', 'failed': '● 失敗',
}


def _make_status_label():
    label = QLabel('')
    label.setStyleSheet(_DICT_STATUS_STYLE['ready'])
    return label


def _set_status(label, kind):
    if label is None:
        return
    label.setStyleSheet(_DICT_STATUS_STYLE[kind])
    label.setText(_DICT_STATUS_TEXT[kind])


def _run_async(state, output, fn, on_success=None, status=None, clear=True):
    """Run fn() on a background QThread, streaming its stdout into `output` live. Disables every
    action button for the duration. on_success(result) runs back on the GUI thread once fn()
    returns -- use it for anything that writes to a widget. `status` (a _make_status_label())
    shows Running/Done/Failed. clear=False appends to `output` (a follow-up step of the same
    action). Refreshes the progress panel when done."""
    if clear:
        output.clear()
    _set_status(status, 'running')
    for button in state.l_button:
        button.setEnabled(False)

    worker = _Worker(fn)
    worker.output.connect(lambda text: _append_text(output, text), Qt.QueuedConnection)

    def _on_failed(tb):
        _append_text(output, tb)
        _set_status(status, 'failed')
    worker.failed.connect(_on_failed, Qt.QueuedConnection)

    def _on_succeeded(result):
        _set_status(status, 'done')
        if on_success is not None:
            on_success(result)
    worker.succeeded.connect(_on_succeeded, Qt.QueuedConnection)

    def _on_finished():
        for button in state.l_button:
            button.setEnabled(True)
        state.l_worker.remove(worker)
        state.refresh_progress()
    worker.finished.connect(_on_finished, Qt.QueuedConnection)

    state.l_worker.append(worker)
    worker.start()


def _run_bg(state, fn, on_success, on_failed=None):
    """Run a quiet, read-only fn() in the background: no buttons disabled, stdout not captured
    (fn must not print). on_success / on_failed(traceback) run on the GUI thread."""
    worker = _Worker(fn, capture=False)
    worker.succeeded.connect(on_success, Qt.QueuedConnection)
    worker.failed.connect(on_failed or (lambda tb: sys.stderr.write(tb)), Qt.QueuedConnection)
    worker.finished.connect(lambda: state.l_worker.remove(worker), Qt.QueuedConnection)
    state.l_worker.append(worker)
    worker.start()


def _confirm(state, title, text, ok_label='実行する'):
    """A Yes/Cancel dialog in Japanese; True if confirmed."""
    box = QMessageBox(state.window)
    box.setWindowTitle(title)
    box.setIcon(QMessageBox.Question)
    box.setText(text)
    button_ok = box.addButton(ok_label, QMessageBox.AcceptRole)
    box.addButton('キャンセル', QMessageBox.RejectRole)
    box.exec_()
    return box.clickedButton() is button_ok


def _inform(state, title, text):
    QMessageBox.information(state.window, title, text)


def _make_output(min_height=160):
    output = QTextEdit()
    output.setReadOnly(True)
    output.setFont(QFontDatabase.systemFont(QFontDatabase.FixedFont))
    output.setMinimumHeight(min_height)
    return output


def _action_row(*widgets):
    """Buttons (and status indicators), left-aligned in one row."""
    row = QHBoxLayout()
    for widget in widgets:
        row.addWidget(widget)
    row.addStretch()
    return row


def _panel(*items):
    """A plain, unbordered container stacking `items` (widgets or layouts) vertically."""
    widget = QWidget()
    layout = QVBoxLayout(widget)
    layout.setContentsMargins(8, 8, 8, 8)
    for item in items:
        if isinstance(item, (QHBoxLayout, QVBoxLayout, QGridLayout)):
            layout.addLayout(item)
        else:
            layout.addWidget(item)
    return widget


def _hint(text):
    label = QLabel(text)
    label.setWordWrap(True)
    label.setStyleSheet('color: #555;')
    return label


def _hline():
    line = QFrame()
    line.setFrameShape(QFrame.HLine)
    line.setStyleSheet('color: #ddd;')
    return line


def _labeled(text, widget):
    """A QLabel stacked above `widget`, as one QWidget."""
    container = QWidget()
    layout = QVBoxLayout(container)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.addWidget(QLabel(text))
    layout.addWidget(widget)
    return container


def _make_table(headers, stretch_last=True):
    table = QTableWidget(0, len(headers))
    table.setHorizontalHeaderLabels(headers)
    table.setEditTriggers(QAbstractItemView.NoEditTriggers)
    table.setSelectionMode(QAbstractItemView.NoSelection)
    table.verticalHeader().setVisible(False)
    table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
    table.horizontalHeader().setStretchLastSection(stretch_last)
    return table


def _fill_table(table, rows, colors=None):
    """rows: list of lists of cell text. colors: optional list (per row) of QColor or None."""
    table.setRowCount(len(rows))
    for i, row in enumerate(rows):
        for j, value in enumerate(row):
            item = QTableWidgetItem('' if value is None else str(value))
            if colors and colors[i] is not None:
                item.setForeground(QBrush(colors[i]))
            table.setItem(i, j, item)
    table.resizeRowsToContents()


def _float_spin(value, decimals=6, step=0.001, minimum=0.0, maximum=1000.0):
    w = QDoubleSpinBox()
    w.setDecimals(decimals)
    w.setRange(minimum, maximum)
    w.setSingleStep(step)
    w.setValue(value)
    return w


def _int_spin(value, minimum=0, maximum=30):
    w = QSpinBox()
    w.setRange(minimum, maximum)
    w.setValue(value)
    return w


class _CollapsibleBox(QWidget):
    """Minimal collapsible container (a checkable QPushButton toggling a content widget)."""

    def __init__(self, title, parent=None):
        super().__init__(parent)
        self._toggle = QPushButton(title)
        self._toggle.setCheckable(True)
        self._toggle.setChecked(False)
        self._toggle.setStyleSheet('text-align: left; padding: 4px 8px;')
        self._content = QWidget()
        self._content.setVisible(False)
        self._toggle.toggled.connect(self._content.setVisible)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self._toggle)
        layout.addWidget(self._content)

    def setContentLayout(self, layout):
        self._content.setLayout(layout)

    def setTitle(self, title):
        self._toggle.setText(title)


def _jp_holiday_days(year, month):
    """Days of the month that are official Japanese national holidays (jpholiday)."""
    _, n_days = calendar.monthrange(year, month)
    return [day for day in range(1, n_days + 1)
            if jpholiday.is_holiday(datetime.date(year, month, day))]


def _day_button_style(col):
    """Stylesheet for one day-toggle button in a _CalendarSelector, colored by weekday column
    (Sunday red, Saturday blue, weekdays neutral)."""
    color = '#c0392b' if col == 0 else ('#2c6fbb' if col == 6 else '#333')
    return (
        'QPushButton { border: 1px solid #ccc; border-radius: 4px; background: white;'
        ' color: ' + color + '; padding: 2px; }'
        'QPushButton:checked { background: #fbe27a; border-color: #d9a520; color: #333; font-weight: bold; }'
        'QPushButton:disabled { background: #f2f2f2; border-color: #eee; color: ' + color + '; }'
    )


class _CalendarSelector(QWidget):
    """A week-per-row calendar of day-toggle buttons for one month (Sunday-first) -- the
    Holidays and ECT-cancel pickers in the 調査 tab. lock_weekend=True (Holidays) renders
    Saturday/Sunday as permanently-checked, disabled cells: weekends are always holidays
    (script/helper.py::prep_calendar), so they're excluded from selected_days()."""

    def __init__(self, lock_weekend=False, parent=None):
        super().__init__(parent)
        self._lock_weekend = lock_weekend
        self._dict_button = {}   # selectable days
        self._l_button = []      # every day button, locked ones included (all removed on rebuild)
        self._grid = QGridLayout(self)
        self._grid.setContentsMargins(0, 2, 0, 0)
        self._grid.setSpacing(3)
        for col, label in enumerate(['日', '月', '火', '水', '木', '金', '土']):
            lbl = QLabel(label)
            lbl.setAlignment(Qt.AlignCenter)
            color = '#c0392b' if col == 0 else ('#2c6fbb' if col == 6 else '#666')
            lbl.setStyleSheet('font-weight: bold; color: ' + color + ';')
            self._grid.addWidget(lbl, 0, col)

    def rebuild(self, year, month, l_default_selected=()):
        """Rebuild for (year, month), pre-checking l_default_selected (day-of-month ints)."""
        for button in self._l_button:
            self._grid.removeWidget(button)
            button.deleteLater()
        self._dict_button, self._l_button = {}, []

        set_default = set(l_default_selected)
        _, n_days = calendar.monthrange(year, month)
        col_first = (datetime.date(year, month, 1).weekday() + 1) % 7  # Sun=0 .. Sat=6
        for day in range(1, n_days + 1):
            position = col_first + day - 1
            row, col = 1 + position // 7, position % 7
            btn = QPushButton(str(day))
            btn.setCheckable(True)
            btn.setFixedSize(34, 26)
            btn.setStyleSheet(_day_button_style(col))
            if col in (0, 6) and self._lock_weekend:
                btn.setChecked(True)
                btn.setEnabled(False)
            else:
                btn.setChecked(day in set_default)
                self._dict_button[day] = btn
            self._l_button.append(btn)
            self._grid.addWidget(btn, row, col)

    def selected_days(self):
        return sorted(day for day, button in self._dict_button.items() if button.isChecked())


def _coalesced(fn):
    """A zero-arg callable that runs fn() once on the next event-loop turn, however many times
    it is called before then -- both month combos change when a month button is pressed."""
    pending = {'scheduled': False}

    def schedule(*_):
        if not pending['scheduled']:
            pending['scheduled'] = True

            def fire():
                pending['scheduled'] = False
                fn()
            QTimer.singleShot(0, fire)
    return schedule


def _this_month():
    today = datetime.date.today()
    return today.year, today.month


def _next_month(year=None, month=None):
    if year is None:
        year, month = _this_month()
    return (year + 1, 1) if month == 12 else (year, month + 1)


def _ym_label(year, month):
    return '{}年{}月'.format(year, month)


def _date_label(year, month, date):
    return '{}/{}({})'.format(month, date, dict_jpnday[datetime.date(year, month, date).weekday()])


_DICT_DUTY_JPN = duty_jpn_labels(dict_duty_info, include_ect=True)
_DICT_DUTY_ORDER = duty_order(dict_duty_info)


###############################################################################
# Calendar publishing, shared by 割当 / 通知・公開 / 交代: preview what would change, confirm,
# then publish. Only months already on the calendar are touched unless initial=True.
###############################################################################
def _calendar_message(l_preview):
    """l_preview: [(year, month, preview_calendar result)] -> dialog text."""
    lines = []
    for year, month, preview in l_preview:
        changes = preview['changes']
        lines.append('■ {}（{} 件）'.format(_ym_label(year, month), len(changes)))
        for c in changes[:30]:
            lines.append('  {} {}: {} → {}'.format(_date_label(year, month, c['date']), _DICT_DUTY_JPN.get(c['duty'], c['duty']),
                                                   c['before'] or '（なし）', c['after'] or '（なし）'))
        if len(changes) > 30:
            lines.append('  ほか {} 件'.format(len(changes) - 30))
    return '\n'.join(lines)


def _publish_calendar(state, output, l_preview, status=None, initial=False):
    """Ask to publish the previewed changes, then publish them. l_preview: [(year, month,
    preview)] from preview_calendar. Months not on the calendar yet are left alone unless
    initial=True (the explicit first publish from the 通知・公開 tab)."""
    l_todo = [(y, m, p) for y, m, p in l_preview if p['changes'] and (initial or p['n_event'] > 0)]
    if not l_todo:
        if initial:
            _inform(state, 'カレンダー', 'カレンダーはすでに最新です。変更はありません。')
        return
    text = 'カレンダーを次のとおり更新します。先生方のカレンダーにすぐ反映されます。\n\n' + _calendar_message(l_todo)
    if not _confirm(state, 'カレンダーに公開', text, 'カレンダーに公開'):
        _append_text(output, '\nカレンダーへの公開を取りやめました。\n')
        return

    def run():
        for year, month, _ in l_todo:
            print('--- ' + _ym_label(year, month) + ' カレンダー')
            update_calendar(state.config, year, month, n_retry_calendar)
    _run_async(state, output, run, status=status, clear=False)


###############################################################################
# Top: target month + progress panel
###############################################################################
_STAGE_STYLE = {
    'done':   'QPushButton { background: #e8f5e9; color: #2e7d32; border: 1px solid #a5d6a7; border-radius: 11px; padding: 3px 10px; }',
    'active': 'QPushButton { background: #1a56db; color: white; border: 1px solid #1a56db; border-radius: 11px; padding: 3px 10px; font-weight: bold; }',
    'todo':   'QPushButton { background: white; color: #999; border: 1px solid #ddd; border-radius: 11px; padding: 3px 10px; }',
}
_MONTH_BUTTON_ACTIVE_STYLE = 'background: #2e7d32; color: white; font-weight: bold; border-radius: 4px; padding: 3px 8px;'


def build_common_params_panel(state):
    today = datetime.date.today()
    state.w_year = QComboBox()
    for year in range(today.year - 1, today.year + 3):
        state.w_year.addItem(str(year), year)
    state.w_month = QComboBox()
    for month in range(1, 13):
        state.w_month.addItem(str(month), month)

    def _set_year_month(year, month):
        state.w_year.setCurrentIndex(state.w_year.findData(year))
        state.w_month.setCurrentIndex(state.w_month.findData(month))
    # The month being prepared is next month's: that's the default target.
    _set_year_month(*_next_month())

    btn_this_month = QPushButton('今月（{}月）'.format(_this_month()[1]))
    btn_next_month = QPushButton('翌月（{}月）'.format(_next_month()[1]))
    btn_this_month.clicked.connect(lambda: _set_year_month(*_this_month()))
    btn_next_month.clicked.connect(lambda: _set_year_month(*_next_month()))
    btn_refresh = QPushButton('状況を更新')

    label_target = QLabel('対象月')
    label_target.setStyleSheet('font-weight: bold;')
    row_month = QHBoxLayout()
    row_month.addWidget(label_target)
    row_month.addWidget(state.w_year)
    row_month.addWidget(QLabel('年'))
    row_month.addWidget(state.w_month)
    row_month.addWidget(QLabel('月'))
    row_month.addWidget(btn_this_month)
    row_month.addWidget(btn_next_month)
    row_month.addStretch()
    row_month.addWidget(btn_refresh)

    row_stage = QHBoxLayout()
    row_stage.setSpacing(4)
    label_next = QLabel('')
    label_next.setWordWrap(True)
    label_warn = QLabel('')
    label_warn.setWordWrap(True)
    label_warn.setStyleSheet('color: #b45309; font-weight: bold;')
    label_warn.setVisible(False)

    def _clear_stages():
        while row_stage.count():
            item = row_stage.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

    def _render(st):
        _clear_stages()
        for i, stage in enumerate(st['stages']):
            if i:
                arrow = QLabel('›')
                arrow.setStyleSheet('color: #bbb;')
                row_stage.addWidget(arrow)
            text = ('✓ ' if stage['state'] == 'done' else '') + stage['label']
            if stage['detail']:
                text += '  ' + stage['detail']
            chip = QPushButton(text)
            chip.setStyleSheet(_STAGE_STYLE[stage['state']])
            chip.setCursor(Qt.PointingHandCursor)
            chip.clicked.connect(lambda _, key=stage['tab']: state.goto_tab(key))
            row_stage.addWidget(chip)
        row_stage.addStretch()
        label_next.setText('次にすること：' + st['next'])
        label_warn.setText('\n'.join('⚠ ' + w for w in st['warnings']))
        label_warn.setVisible(bool(st['warnings']))

    def refresh():
        year, month = state.year_plan, state.month_plan
        btn_this_month.setStyleSheet(_MONTH_BUTTON_ACTIVE_STYLE if (year, month) == _this_month() else '')
        btn_next_month.setStyleSheet(_MONTH_BUTTON_ACTIVE_STYLE if (year, month) == _next_month() else '')
        label_next.setText(_ym_label(year, month) + ' の状況を確認しています…')

        def ok(st):
            state.dict_status[st['ym']] = st
            if st['ym'] == state.ym:
                _render(st)

        def ng(tb):
            sys.stderr.write(tb)
            if (year, month) == (state.year_plan, state.month_plan):
                label_next.setText('状況を取得できませんでした（「状況を更新」で再試行）。')
        _run_bg(state, lambda: month_status(state.config, year, month), ok, ng)

    _schedule_refresh = _coalesced(refresh)
    state.w_year.currentIndexChanged.connect(_schedule_refresh)
    state.w_month.currentIndexChanged.connect(_schedule_refresh)
    btn_refresh.clicked.connect(refresh)
    state.refresh_progress = refresh

    container = QWidget()
    layout = QVBoxLayout(container)
    layout.setContentsMargins(8, 6, 8, 0)
    layout.addLayout(row_month)
    layout.addLayout(row_stage)
    layout.addWidget(label_next)
    layout.addWidget(label_warn)
    layout.addWidget(_hline())
    return container


###############################################################################
# 名簿: prepare and check the month's roster tab before the survey uses it
###############################################################################
def build_roster_panel(state):
    hint = _hint(
        '調査の前に、対象月の名簿（名簿シートの member_yyyymm タブ）を用意して確認します。タブがなければ前月の名簿から'
        '作成します（すでにあるタブは上書きしません）。新しく入った先生・辞めた先生、職名、メールアドレスは名簿シートで'
        '直してから、もう一度チェックしてください。')
    button = QPushButton('名簿を用意してチェック')
    btn_open = QPushButton('名簿シートを開く')
    btn_open.setEnabled(False)
    status = _make_status_label()
    state.l_button.append(button)
    label_issues = QLabel('')
    label_issues.setWordWrap(True)
    table = _make_table(['氏名', '職名', '調査の区分', '週間スケジュール', 'メール'])
    output = _make_output(80)
    link = {'url': None}

    def on_click():
        year_plan, month_plan = state.year_plan, state.month_plan

        def apply(result):
            link['url'] = result['url']
            btn_open.setEnabled(bool(result['url']))
            rows = [[r['name'], r['title'], r['section'], r['weekly'], r['email'] or '（なし）'] for r in result['rows']]
            colors = [QColor('#999') if r['section'] == '（対象外）' else (QColor('#b45309') if r['weekly'] == '未登録' or not r['email'] else None)
                      for r in result['rows']]
            _fill_table(table, rows, colors)
            head = '{}：在籍 {} 名、うち調査対象 {} 名。'.format(result['tab'], len(result['rows']), result['n_target'])
            if result['issues']:
                label_issues.setStyleSheet('color: #b45309;')
                label_issues.setText(head + '\n' + '\n'.join('⚠ ' + i for i in result['issues']))
            else:
                label_issues.setStyleSheet('color: #2e7d32;')
                label_issues.setText(head + '問題は見つかりませんでした。「調査」タブで公開できます。')
        _run_async(state, output, lambda: prepare_roster(state.config, year_plan, month_plan), apply, status)
    button.clicked.connect(on_click)
    btn_open.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(link['url'])) if link['url'] else None)

    return _panel(hint, _action_row(button, btn_open, status), label_issues, table, output)


###############################################################################
# 調査: publish the availability survey
###############################################################################
def _save_deadline(config, year_plan, month_plan, str_deadline):
    """Best-effort: record this month's response deadline on Drive (deadline.json) for the
    reminder email and the 回答状況 tab."""
    try:
        services = get_services(config, SCOPE_DRIVE_FORMS)
        id_month = resolve_folder_id(services.drive, month_folder_path(year_plan, month_plan), create=True)
        write_json(services.drive, id_month, 'deadline.json', {'str_deadline': str_deadline})
    except Exception:
        print('[WARNING] Could not save the response deadline for later reuse:')
        print(traceback.format_exc())


def _format_deadline(qdate):
    d = qdate.toPyDate()
    return str(d.month) + '/' + str(d.day) + '(' + dict_jpnday[d.weekday()] + ')'


def build_form_panel(state):
    w_deadline = QDateEdit(QDate.currentDate().addDays(7))
    w_deadline.setCalendarPopup(True)
    w_deadline.setDisplayFormat('yyyy/MM/dd')

    state.w_holiday = _CalendarSelector(lock_weekend=True)
    state.w_ect_cancel = _CalendarSelector(lock_weekend=False)

    def _refresh_calendars():
        year, month = state.year_plan, state.month_plan
        state.w_holiday.rebuild(year, month, _jp_holiday_days(year, month))
        state.w_ect_cancel.rebuild(year, month)
    _refresh_calendars()
    state.w_year.currentIndexChanged.connect(_refresh_calendars)
    state.w_month.currentIndexChanged.connect(_refresh_calendars)

    # "回答状況" needs no matching switch -- it detects which survey the month folder holds.
    w_mode_webapp = QRadioButton('Web アプリ（先生ごとの個人 URL）')
    w_mode_form = QRadioButton('Google Form')
    w_mode_webapp.setChecked(True)
    group_mode = QButtonGroup(w_mode_webapp)
    group_mode.addButton(w_mode_webapp)
    group_mode.addButton(w_mode_form)

    button = QPushButton('希望調査を公開して、案内メールを下書き')
    status = _make_status_label()
    output = _make_output()
    state.l_button.append(button)

    def on_click():
        year_plan, month_plan = state.year_plan, state.month_plan
        l_holiday, l_date_ect_cancel = state.l_holiday, state.l_date_ect_cancel
        str_deadline = _format_deadline(w_deadline.date())
        mode = 'webapp' if w_mode_webapp.isChecked() else 'form'
        text = ('{} の当直希望調査を公開します。\n\n'
                '・方式：{}\n・回答締切：{}\n・祝日：{}\n・ECT 中止：{}\n\n'
                '公開すると、対象の先生はすぐに回答できるようになります。案内メールは下書きだけ作成します（送信はしません）。').format(
            _ym_label(year_plan, month_plan), 'Web アプリ' if mode == 'webapp' else 'Google Form', str_deadline,
            '、'.join(str(d) for d in l_holiday) or 'なし（土日のみ）', '、'.join(str(d) for d in l_date_ect_cancel) or 'なし')
        if not _confirm(state, '希望調査の公開', text, '公開する'):
            return

        def run():
            prepare_form(state.config, year_plan, month_plan, l_holiday, l_date_ect_cancel,
                         l_day_ect, day_em, l_week_em, dict_score_duty,
                         dict_title_duty, dict_class_duty, str_deadline, mode=mode)
            _save_deadline(state.config, year_plan, month_plan, str_deadline)
        _run_async(state, output, run, status=status)
    button.clicked.connect(on_click)

    hint = _hint('「名簿」タブで名簿を確認してから公開してください。同じ月をもう一度公開すると、調査の内容が作り直され、'
                 '締め切っていた場合は受付が再開されます（すでに届いた回答は残ります）。')
    row_mode = QHBoxLayout()
    label_mode = QLabel('方式')
    label_mode.setStyleSheet('font-weight: bold;')
    row_mode.addWidget(label_mode)
    row_mode.addWidget(w_mode_webapp)
    row_mode.addWidget(w_mode_form)
    row_mode.addStretch()

    row_deadline = QHBoxLayout()
    label_deadline = QLabel('回答締切')
    label_deadline.setStyleSheet('font-weight: bold;')
    row_deadline.addWidget(label_deadline)
    row_deadline.addWidget(w_deadline)
    row_deadline.addStretch()

    row_calendar = QHBoxLayout()
    row_calendar.addWidget(_labeled('祝日（土日は自動）', state.w_holiday), 0, Qt.AlignTop)
    row_calendar.addWidget(_labeled('ECT 中止日', state.w_ect_cancel), 0, Qt.AlignTop)
    row_calendar.addStretch()

    return _panel(hint, row_mode, row_deadline, row_calendar, _action_row(button, status), output)


###############################################################################
# 回答状況: who has answered, reminders, close & collect, reopen
###############################################################################
def build_collect_panel(state):
    label_summary = QLabel('「回答状況を更新」を押すと、先生ごとの回答状況を表示します。')
    label_summary.setWordWrap(True)
    btn_refresh = QPushButton('回答状況を更新')
    btn_remind = QPushButton('未回答の先生にリマインダーを下書き')
    btn_collect = QPushButton('締め切って取り込む')
    btn_reopen = QPushButton('受付を再開')
    status = _make_status_label()
    state.l_button += [btn_refresh, btn_remind, btn_collect, btn_reopen]
    table = _make_table(['氏名', '回答', '提出日時', '◎ 希望', '× 不可', 'ご意見'])
    table.setWordWrap(True)
    output = _make_output(100)
    loaded = {'ym': None, 'status': None}

    def _render(result):
        loaded['status'] = result
        mode = 'Web アプリ' if result['mode'] == 'webapp' else 'Google Form'
        state_text = {True: '受付中', False: '締切済み', None: '受付状態不明'}[result['is_open']]
        label_summary.setText('{}・{}・締切 {}・回答 {}/{}'.format(
            mode, state_text, result['deadline'] or '未設定', result['n_answer'], result['n_target']))
        rows = [[r['name'], '回答済み' if r['answered'] else '未回答', r['submitted_at'],
                 '' if r['n_want'] is None else r['n_want'], '' if r['n_ng'] is None else r['n_ng'], r['request']]
                for r in sorted(result['rows'], key=lambda r: r['answered'])]
        colors = [None if r['answered'] else QColor('#c0392b') for r in sorted(result['rows'], key=lambda r: r['answered'])]
        _fill_table(table, rows, colors)

    def load(year_plan=None, month_plan=None):
        year_plan, month_plan = year_plan or state.year_plan, month_plan or state.month_plan
        ym = '{:04d}{:02d}'.format(year_plan, month_plan)
        label_summary.setText(_ym_label(year_plan, month_plan) + ' の回答状況を読み込んでいます…')

        def ok(result):
            loaded['ym'] = ym
            if ym == state.ym:
                _render(result)

        def ng(tb):
            loaded['ym'] = None
            if ym == state.ym:
                table.setRowCount(0)
                last = tb.strip().splitlines()[-1]
                label_summary.setText('回答状況を読み込めませんでした：' + last.split(': ', 1)[-1])
        _run_bg(state, lambda: survey_status(state.config, year_plan, month_plan, dict_jpnday), ok, ng)

    def on_shown():
        if loaded['ym'] != state.ym:
            load()

    def on_remind():
        year_plan, month_plan = state.year_plan, state.month_plan
        _run_async(state, output, lambda: draft_reminder(state.config, year_plan, month_plan, dict_jpnday),
                   lambda _: load(year_plan, month_plan), status)

    def on_collect():
        year_plan, month_plan = state.year_plan, state.month_plan
        result = loaded['status'] if loaded['ym'] == state.ym else None
        n_missing = '' if result is None else '\n未回答：{} 名'.format(result['n_target'] - result['n_answer'])
        text = ('{} の回答の受付を締め切り、回答を取り込みます。{}\n\n'
                '締め切ると、先生方は回答を変更できなくなります（「受付を再開」で戻せます）。').format(_ym_label(year_plan, month_plan), n_missing)
        if not _confirm(state, '締め切って取り込む', text, '締め切って取り込む'):
            return
        _run_async(state, output, lambda: collect_availability(state.config, year_plan, month_plan, dict_jpnday),
                   lambda _: load(year_plan, month_plan), status)

    def on_reopen():
        year_plan, month_plan = state.year_plan, state.month_plan
        text = ('{} の回答の受付を再開します。先生方はふたたび回答・変更できるようになります。\n'
                '取り込み済みの内容は変わりません。再開後に届いた回答を使うには、もう一度「締め切って取り込む」を実行してください。').format(
            _ym_label(year_plan, month_plan))
        if not _confirm(state, '受付を再開', text, '受付を再開'):
            return
        _run_async(state, output, lambda: set_survey_open(state.config, year_plan, month_plan, True),
                   lambda _: load(year_plan, month_plan), status)

    btn_refresh.clicked.connect(lambda: load())
    btn_remind.clicked.connect(on_remind)
    btn_collect.clicked.connect(on_collect)
    btn_reopen.clicked.connect(on_reopen)
    panel = _panel(_hint('締切前は「リマインダーを下書き」で未回答の先生に催促できます。締切後に「締め切って取り込む」を'
                         '押すと、受付を止めてから回答を取り込みます（取り込んだあとに回答が変わることはありません）。'),
                   _action_row(btn_refresh, btn_remind, btn_collect, btn_reopen, status),
                   label_summary, table, output)
    panel.on_shown = on_shown
    return panel


###############################################################################
# Solver-tuning preset persistence, shared by build_assign_panel below
#   dutyshift/config/solver_presets.json                -- {"<name>": {...params...}, ...}
#   dutyshift/result/<year>/<month>/solver_params.json  -- {...params...} (this month's own)
###############################################################################
def _pack_solver_params(dict_w_current, dict_w_total, dict_w_closeduty,
                        w_c_assign_suboptimal, w_c_cnt_deviation, w_c_cnt_limit, w_c_closeduty,
                        w_type_limit, w_fulltime, w_skip):
    """Read the Assign panel's current widget values into the JSON shape saved as a preset or
    per-month audit record."""
    return {
        'dict_c_diff_score_current': {axis: w.value() for axis, w in dict_w_current.items()},
        'dict_c_diff_score_total': {axis: w.value() for axis, w in dict_w_total.items()},
        'dict_closeduty_thresholds': {group: {'thr_hard': w['thr_hard'].value(), 'thr_soft': w['thr_soft'].value()}
                                      for group, w in dict_w_closeduty.items()},
        'c_assign_suboptimal': w_c_assign_suboptimal.value(),
        'c_cnt_deviation': w_c_cnt_deviation.value(),
        'c_cnt_limit': w_c_cnt_limit.value(),
        'c_closeduty': w_c_closeduty.value(),
        'type_limit': w_type_limit.currentData(),
        'l_date_duty_fulltime': [s.strip() for s in w_fulltime.text().split(',') if s.strip()],
        'l_date_duty_skip_manual': [s.strip() for s in w_skip.text().split(',') if s.strip()],
    }


def _apply_solver_params(dict_params, dict_w_current, dict_w_total, dict_w_closeduty,
                         w_c_assign_suboptimal, w_c_cnt_deviation, w_c_cnt_limit, w_c_closeduty,
                         w_type_limit, w_fulltime, w_skip):
    """Set the Assign panel's widget values from a loaded preset/audit-record dict. Missing keys
    are left at whatever the widgets already hold. GUI thread only."""
    for axis, w in dict_w_current.items():
        if axis in dict_params.get('dict_c_diff_score_current', {}):
            w.setValue(dict_params['dict_c_diff_score_current'][axis])
    for axis, w in dict_w_total.items():
        if axis in dict_params.get('dict_c_diff_score_total', {}):
            w.setValue(dict_params['dict_c_diff_score_total'][axis])
    for group, w in dict_w_closeduty.items():
        thr = dict_params.get('dict_closeduty_thresholds', {}).get(group)
        if thr:
            w['thr_hard'].setValue(thr['thr_hard'])
            w['thr_soft'].setValue(thr['thr_soft'])
    if 'c_assign_suboptimal' in dict_params:
        w_c_assign_suboptimal.setValue(dict_params['c_assign_suboptimal'])
    if 'c_cnt_deviation' in dict_params:
        w_c_cnt_deviation.setValue(dict_params['c_cnt_deviation'])
    if 'c_cnt_limit' in dict_params:
        w_c_cnt_limit.setValue(dict_params['c_cnt_limit'])
    if 'c_closeduty' in dict_params:
        w_c_closeduty.setValue(dict_params['c_closeduty'])
    if 'type_limit' in dict_params:
        index = w_type_limit.findData(dict_params['type_limit'])
        if index >= 0:
            w_type_limit.setCurrentIndex(index)
    if 'l_date_duty_fulltime' in dict_params:
        w_fulltime.setText(', '.join(dict_params['l_date_duty_fulltime']))
    if 'l_date_duty_skip_manual' in dict_params:
        w_skip.setText(', '.join(dict_params['l_date_duty_skip_manual']))


def _load_last_month_solver_params(state):
    """Best-effort load of the previous month's recorded solver_params.json. Returns None on any
    failure -- never raises (called while building the panel)."""
    try:
        services = get_services(state.config, SCOPE_DRIVE_FORMS)
        id_root = resolve_folder_id(services.drive, 'dutyshift', create=False)
        l_dir_before_current = sorted(d for d in list_month_folders(services.drive, id_root)
                                      if d < '{:04d}{:02d}'.format(state.year_plan, state.month_plan))
        if not l_dir_before_current:
            return None
        dir_previous = l_dir_before_current[-1]
        id_month_previous = resolve_folder_id(
            services.drive, month_folder_path(int(dir_previous[:4]), int(dir_previous[4:6])), create=False)
        return read_json(services.drive, id_month_previous, 'solver_params.json', default=None)
    except Exception:
        return None


###############################################################################
# 割当: the roster grid (click a cell to fix a doctor there), counts, warnings, and the
# optimizer with its settings
###############################################################################
_COLOR_PIN = QColor('#dbeafe')
_COLOR_SKIPPED = QColor('#fde2e2')
_COLOR_NOSLOT = QColor('#f2f2f2')
_COLOR_HOLIDAY = QColor('#c0392b')
_DICT_AV_MARK = {2: '◎', 1: '○', 0: '×'}


def build_assign_panel(state):
    # ---------------------------------------------------------------- solver settings
    l_score_axis = ['ampm', 'daynight', 'ampmdaynight', 'oc', 'ect']
    dict_axis_jpn = {'ampm': '平日日直', 'daynight': '日当直', 'ampmdaynight': '平日日直＋日当直', 'oc': 'オンコール', 'ect': 'ECT'}
    dict_default_current = {'ampm': 0.001, 'daynight': 0.001, 'ampmdaynight': 0.001, 'oc': 0.001, 'ect': 0.01}
    dict_default_total = {'ampm': 0.01, 'daynight': 0.01, 'ampmdaynight': 0.01, 'oc': 0.01, 'ect': 0.1}
    dict_w_current = {axis: _float_spin(dict_default_current[axis]) for axis in l_score_axis}
    dict_w_total = {axis: _float_spin(dict_default_total[axis]) for axis in l_score_axis}

    # Close-duty groups: l_duty membership is structural (fixed in code), only the thresholds
    # are exposed as widgets.
    dict_closeduty_default = {'daynight': {'l_duty': ['day', 'ocday', 'night', 'emnight', 'ocnight'], 'thr_hard': 3, 'thr_soft': 5},
                              'ect':      {'l_duty': ['ect'], 'thr_hard': 1, 'thr_soft': 4},
                              'ampm':     {'l_duty': ['am', 'pm'], 'thr_hard': 1, 'thr_soft': 2}}
    dict_closeduty_jpn = {'daynight': '日当直・オンコール', 'ect': 'ECT', 'ampm': '平日日直'}
    dict_w_closeduty = {group: {'thr_hard': _int_spin(d['thr_hard']), 'thr_soft': _int_spin(d['thr_soft'])}
                        for group, d in dict_closeduty_default.items()}

    w_c_assign_suboptimal = _float_spin(0.00001, step=0.00001)
    w_c_cnt_deviation = _float_spin(0.1, step=0.01)
    # Weight on breaching a member's hard min/max count range (type_limit='soft' only). Kept
    # above c_cnt_deviation: overshooting a stated limit is worse than missing the target.
    w_c_cnt_limit = _float_spin(1.0, step=0.1)
    w_c_closeduty = _float_spin(0.00001, step=0.00001)

    w_type_limit = QComboBox()
    w_type_limit.addItem('soft：なるべく守る（守れないときは超えてもよい）', 'soft')
    w_type_limit.addItem('hard：必ず守る', 'hard')
    w_type_limit.addItem('ignore：考慮しない', 'ignore')
    w_fulltime = QLineEdit()
    w_fulltime.setPlaceholderText('例：8_night, 21_night')
    w_skip = QLineEdit()
    w_skip.setPlaceholderText('例：23_am, 23_')

    _dict_solver_defaults = _load_last_month_solver_params(state)
    if _dict_solver_defaults:
        _apply_solver_params(_dict_solver_defaults, dict_w_current, dict_w_total, dict_w_closeduty,
                             w_c_assign_suboptimal, w_c_cnt_deviation, w_c_cnt_limit, w_c_closeduty,
                             w_type_limit, w_fulltime, w_skip)

    def _current_params():
        return _pack_solver_params(dict_w_current, dict_w_total, dict_w_closeduty,
                                   w_c_assign_suboptimal, w_c_cnt_deviation, w_c_cnt_limit, w_c_closeduty,
                                   w_type_limit, w_fulltime, w_skip)

    def _apply_params(dict_params):
        _apply_solver_params(dict_params, dict_w_current, dict_w_total, dict_w_closeduty,
                             w_c_assign_suboptimal, w_c_cnt_deviation, w_c_cnt_limit, w_c_closeduty,
                             w_type_limit, w_fulltime, w_skip)

    grid_score = QGridLayout()
    grid_score.addWidget(QLabel(''), 0, 0)
    for j, axis in enumerate(l_score_axis):
        grid_score.addWidget(QLabel(dict_axis_jpn[axis]), 0, j + 1)
    grid_score.addWidget(QLabel('今月'), 1, 0)
    grid_score.addWidget(QLabel('累積'), 2, 0)
    for j, axis in enumerate(l_score_axis):
        grid_score.addWidget(dict_w_current[axis], 1, j + 1)
        grid_score.addWidget(dict_w_total[axis], 2, j + 1)

    grid_close = QGridLayout()
    grid_close.addWidget(QLabel(''), 0, 0)
    grid_close.addWidget(QLabel('禁止（この日数以内）'), 0, 1)
    grid_close.addWidget(QLabel('なるべく避ける（この日数以内）'), 0, 2)
    for i, group in enumerate(dict_closeduty_default):
        grid_close.addWidget(QLabel(dict_closeduty_jpn[group]), i + 1, 0)
        grid_close.addWidget(dict_w_closeduty[group]['thr_hard'], i + 1, 1)
        grid_close.addWidget(dict_w_closeduty[group]['thr_soft'], i + 1, 2)

    grid_objective = QGridLayout()
    for j, (label, widget) in enumerate([('「可」の枠への割当（「希望」より避ける）', w_c_assign_suboptimal),
                                         ('目標回数からのずれ', w_c_cnt_deviation),
                                         ('回数の上限・下限の超過', w_c_cnt_limit),
                                         ('間隔の近い担当', w_c_closeduty)]):
        grid_objective.addWidget(QLabel(label), 0, j)
        grid_objective.addWidget(widget, 1, j)

    # Presets
    w_preset_name = QLineEdit()
    w_preset_name.setPlaceholderText('プリセット名')
    btn_save_preset = QPushButton('プリセットとして保存')
    w_preset_select = QComboBox()
    btn_load_preset = QPushButton('プリセットを読み込む')
    btn_load_last_month = QPushButton('前月の設定を読み込む')
    state.l_button += [btn_save_preset, btn_load_preset, btn_load_last_month]
    label_preset = QLabel('')

    def _refresh_preset_options():
        try:
            services = get_services(state.config, SCOPE_DRIVE_FORMS)
            id_config = resolve_folder_id(services.drive, 'dutyshift/config', create=False)
            dict_presets = read_json(services.drive, id_config, 'solver_presets.json', default={})
            w_preset_select.clear()
            w_preset_select.addItems(sorted(dict_presets.keys()))
        except Exception:
            pass
    _refresh_preset_options()

    def on_save_preset():
        name = w_preset_name.text().strip()
        if not name:
            label_preset.setText('プリセット名を入力してください。')
            return
        current_params = _current_params()

        def run():
            services = get_services(state.config, SCOPE_DRIVE_FORMS)
            id_config = resolve_folder_id(services.drive, 'dutyshift/config', create=True)
            dict_presets = read_json(services.drive, id_config, 'solver_presets.json', default={})
            dict_presets[name] = current_params
            write_json(services.drive, id_config, 'solver_presets.json', dict_presets)
            return sorted(dict_presets.keys())

        def ok(l_name):
            w_preset_select.clear()
            w_preset_select.addItems(l_name)
            w_preset_select.setCurrentText(name)
            label_preset.setText('「' + name + '」を保存しました。')
        _run_bg(state, run, ok, lambda tb: label_preset.setText('保存できませんでした。'))
    btn_save_preset.clicked.connect(on_save_preset)

    def on_load_preset():
        name = w_preset_select.currentText()
        if not name:
            return

        def run():
            services = get_services(state.config, SCOPE_DRIVE_FORMS)
            id_config = resolve_folder_id(services.drive, 'dutyshift/config', create=False)
            return read_json(services.drive, id_config, 'solver_presets.json', default={}).get(name)

        def ok(dict_params):
            if dict_params:
                _apply_params(dict_params)
                label_preset.setText('「' + name + '」を読み込みました。')
        _run_bg(state, run, ok)
    btn_load_preset.clicked.connect(on_load_preset)

    def on_load_last_month():
        def ok(dict_params):
            if dict_params:
                _apply_params(dict_params)
                label_preset.setText('前月の設定を読み込みました。')
            else:
                label_preset.setText('前月の設定の記録がありません。')
        _run_bg(state, lambda: _load_last_month_solver_params(state), ok)
    btn_load_last_month.clicked.connect(on_load_last_month)

    advanced_content = QVBoxLayout()
    advanced_content.addLayout(_action_row(w_preset_select, btn_load_preset, btn_load_last_month, w_preset_name, btn_save_preset))
    advanced_content.addWidget(label_preset)
    advanced_content.addWidget(QLabel('<b>担当の点数の偏りをどれだけ嫌うか</b>（大きいほど均等に）'))
    advanced_content.addLayout(grid_score)
    advanced_content.addWidget(QLabel('<b>同じ先生の担当の間隔</b>'))
    advanced_content.addLayout(grid_close)
    advanced_content.addWidget(QLabel('<b>それぞれをどれだけ避けるか（重み）</b>'))
    advanced_content.addLayout(grid_objective)
    advanced_content.addWidget(_labeled('先生ごとの回数の上限・下限（名簿で指定）の扱い', w_type_limit))
    advanced_content.addWidget(_labeled('常勤の先生を必ず入れる枠', w_fulltime))
    advanced_content.addWidget(_labeled('割り当てない枠', w_skip))
    advanced = _CollapsibleBox('▸ 詳細設定（最適化のパラメータ・プリセット）'
                               + ('' if _dict_solver_defaults else '　※前月の設定が見つからないため既定値'))
    advanced.setContentLayout(advanced_content)

    # ---------------------------------------------------------------- roster grid
    view = {'ym': None, 'data': None}
    pins = {}          # date_duty -> id_member, staged; written to assign_manual.csv on run
    grid = QTableWidget(0, 0)
    grid.setEditTriggers(QAbstractItemView.NoEditTriggers)
    grid.setSelectionMode(QAbstractItemView.NoSelection)
    grid.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
    grid.verticalHeader().setDefaultSectionSize(22)
    table_count = _make_table(['氏名', '回数', '担当'])
    list_warn = QListWidget()
    list_warn.setWordWrap(True)
    label_view = QLabel('「割当を読み込む」を押すと、この月の割当を表示します。')
    label_view.setWordWrap(True)
    label_pin = QLabel('')
    btn_clear_pins = QPushButton('固定をすべて外す')

    def _cell_layout(data):
        l_duty = sorted({s['duty'] for s in data['slots']}, key=lambda d: _DICT_DUTY_ORDER.get(d, 99))
        l_date = sorted({s['date'] for s in data['slots']})
        return l_duty, l_date

    def render():
        data = view['data']
        if data is None:
            return
        year, month = int(view['ym'][:4]), int(view['ym'][4:])
        l_duty, l_date = _cell_layout(data)
        dict_slot = {s['date_duty']: s for s in data['slots']}
        set_holiday = {s['date'] for s in data['slots'] if s['holiday']}
        grid.clear()
        grid.setColumnCount(len(l_duty))
        grid.setRowCount(len(l_date))
        grid.setHorizontalHeaderLabels([_DICT_DUTY_JPN.get(d, d) for d in l_duty])
        for i, date in enumerate(l_date):
            header = QTableWidgetItem(_date_label(year, month, date))
            if date in set_holiday:
                header.setForeground(QBrush(_COLOR_HOLIDAY))
            grid.setVerticalHeaderItem(i, header)
            for j, duty in enumerate(l_duty):
                date_duty = str(date) + '_' + duty
                item = QTableWidgetItem('')
                item.setTextAlignment(Qt.AlignCenter)
                if date_duty not in dict_slot:
                    item.setBackground(QBrush(_COLOR_NOSLOT))
                elif date_duty in pins:
                    item.setText('📌 ' + data['members'].get(pins[date_duty], {}).get('name', str(pins[date_duty])))
                    item.setBackground(QBrush(_COLOR_PIN))
                    font = QFont()
                    font.setBold(True)
                    item.setFont(font)
                else:
                    id_member, status_slot = data['assign'].get(date_duty, (None, None))
                    if status_slot == 'skipped':
                        item.setText('未定')
                        item.setBackground(QBrush(_COLOR_SKIPPED))
                    elif id_member is not None:
                        item.setText(data['members'].get(id_member, {}).get('name', str(id_member)))
                        mark = _DICT_AV_MARK.get(data['availability'].get(date_duty, {}).get(id_member))
                        if mark:
                            item.setToolTip('この先生の回答：' + mark)
                grid.setItem(i, j, item)
        label_pin.setText('固定 {} 件（最適化の実行時に保存されます）'.format(len(pins)) if pins else '')
        btn_clear_pins.setVisible(bool(pins))

    def load(year_plan=None, month_plan=None):
        year_plan, month_plan = year_plan or state.year_plan, month_plan or state.month_plan
        ym = '{:04d}{:02d}'.format(year_plan, month_plan)
        label_view.setText(_ym_label(year_plan, month_plan) + ' の割当を読み込んでいます…')
        if view['ym'] != ym:
            view['ym'], view['data'] = None, None
            grid.clear()
            grid.setRowCount(0)
            grid.setColumnCount(0)
            table_count.setRowCount(0)
            list_warn.clear()
            label_pin.setText('')
            btn_clear_pins.setVisible(False)

        def ok(data):
            if ym != state.ym:
                return
            view['ym'], view['data'] = ym, data
            pins.clear()
            pins.update(data['manual'])
            render()
            rows = [[c['name'], c['cnt'], c['duties']] for c in sorted(data['counts'], key=lambda c: -c['cnt'])]
            _fill_table(table_count, rows)
            list_warn.clear()
            list_warn.addItems(data['warnings'] or ['（警告はありません）'])
            if data['assign']:
                label_view.setText(_ym_label(year_plan, month_plan) + ' の割当。枠をクリックすると、その枠に入れる先生を固定できます。')
            elif data['availability']:
                label_view.setText(_ym_label(year_plan, month_plan) + ' はまだ割り当てていません。枠をクリックして先生を固定してから、「最適化を実行」を押してください。')
            else:
                label_view.setText(_ym_label(year_plan, month_plan) + ' はまだ回答を取り込んでいません（「回答状況」タブ）。')

        def ng(tb):
            view['ym'], view['data'] = None, None
            if ym == state.ym:
                grid.clear()
                grid.setRowCount(0)
                grid.setColumnCount(0)
                label_view.setText(_ym_label(year_plan, month_plan) + ' の割当はまだ表示できません（希望調査を公開すると枠ができます）。')
        _run_bg(state, lambda: load_assign_view(state.config, year_plan, month_plan), ok, ng)

    def on_cell(row, col):
        data = view['data']
        if data is None or view['ym'] != state.ym:
            return
        year, month = int(view['ym'][:4]), int(view['ym'][4:])
        l_duty, l_date = _cell_layout(data)
        date, duty = l_date[row], l_duty[col]
        date_duty = str(date) + '_' + duty
        if date_duty not in {s['date_duty'] for s in data['slots']}:
            return
        menu = QMenu(grid)
        title = menu.addAction('{} {}'.format(_date_label(year, month, date), _DICT_DUTY_JPN.get(duty, duty)))
        title.setEnabled(False)
        if date_duty in pins:
            menu.addAction('固定を外す').triggered.connect(lambda: (pins.pop(date_duty, None), render()))
        menu.addSeparator()
        dict_av = data['availability'].get(date_duty, {})
        l_member = sorted(data['members'].items(), key=lambda kv: kv[1]['name'])
        submenu_ng = None
        for value, label in [(2, '◎ 希望'), (1, '○ 可')]:
            l_pick = [(i, m) for i, m in l_member if dict_av.get(i) == value]
            if l_pick:
                header = menu.addAction(label)
                header.setEnabled(False)
                for id_member, member in l_pick:
                    menu.addAction('　' + member['full']).triggered.connect(
                        lambda _, i=id_member: (pins.__setitem__(date_duty, i), render()))
        l_rest = [(i, m) for i, m in l_member if dict_av.get(i) not in (1, 2)]
        if l_rest:
            submenu_ng = menu.addMenu('× 不可・回答なし（{} 名）'.format(len(l_rest)))
            for id_member, member in l_rest:
                submenu_ng.addAction(member['full']).triggered.connect(
                    lambda _, i=id_member: (pins.__setitem__(date_duty, i), render()))
        menu.exec_(grid.viewport().mapToGlobal(grid.visualItemRect(grid.item(row, col)).center()))
    grid.cellClicked.connect(on_cell)
    btn_clear_pins.clicked.connect(lambda: (pins.clear(), render()))

    # ---------------------------------------------------------------- run
    button_load = QPushButton('割当を読み込む')
    button = QPushButton('最適化を実行')
    status = _make_status_label()
    output = _make_output(120)
    state.l_button += [button_load, button]
    button_load.clicked.connect(lambda: load())

    def on_click():
        year_plan, month_plan = state.year_plan, state.month_plan
        if view['ym'] != state.ym:
            _inform(state, '最適化', '先に「割当を読み込む」で、この月の枠と固定を読み込んでください。')
            return
        st = state.status or {}
        flags = st.get('flags', {})
        if flags.get('dropin_sent') or flags.get('replaced'):
            text = ('{} は、すでに暫定版の確認依頼を送っています{}。\n\n'
                    '最適化をやり直すと、割当がすべて作り直されます。送付後に反映した交代や修正も上書きされます。'
                    '残したい割当は、枠をクリックして固定してから実行してください。').format(
                _ym_label(year_plan, month_plan), '（交代も反映済み）' if flags.get('replaced') else '')
            if not _confirm(state, '最適化のやり直し', text, '最適化をやり直す'):
                return
        l_pin = [{'date_duty': dd, 'id_member': i} for dd, i in pins.items()]
        dict_c_diff_score_current = {axis: w.value() for axis, w in dict_w_current.items()}
        dict_c_diff_score_total = {axis: w.value() for axis, w in dict_w_total.items()}
        dict_closeduty = {group: {'l_duty': dict_closeduty_default[group]['l_duty'],
                                  'thr_hard': dict_w_closeduty[group]['thr_hard'].value(),
                                  'thr_soft': dict_w_closeduty[group]['thr_soft'].value()}
                          for group in dict_closeduty_default}
        l_date_duty_fulltime = [s.strip() for s in w_fulltime.text().split(',') if s.strip()]
        l_date_duty_skip_manual = [s.strip() for s in w_skip.text().split(',') if s.strip()]
        type_limit = w_type_limit.currentData()
        c_assign_suboptimal = w_c_assign_suboptimal.value()
        c_cnt_deviation = w_c_cnt_deviation.value()
        c_cnt_limit = w_c_cnt_limit.value()
        c_closeduty = w_c_closeduty.value()
        current_params = _current_params()

        def run():
            write_manual_assign(state.config, year_plan, month_plan, l_pin)
            print('固定 {} 件を assign_manual.csv に保存しました。'.format(len(l_pin)))
            result = optimize_count_and_assign(state.config, year_plan, month_plan, year_start, month_start,
                                               dict_c_diff_score_current, dict_c_diff_score_total,
                                               l_date_duty_skip_manual, dict_closeduty, ll_avoid_adjacent,
                                               l_title_fulltime, l_date_duty_fulltime, type_limit,
                                               c_assign_suboptimal, c_cnt_deviation, c_cnt_limit, c_closeduty,
                                               dict_score_duty, dict_class_duty)
            if result is None or result[0] is None:
                return None
            try:
                services = get_services(state.config, SCOPE_DRIVE_FORMS)
                dp = prep_drive_paths(state.config, services, year_plan, month_plan, prefix_dir='asgn', make_data_dir=False)
                write_json(services.drive, dp.id_month, 'solver_params.json', current_params)
            except Exception:
                print('[WARNING] Optimization succeeded but failed to record solver_params.json:')
                print(traceback.format_exc())
            # Keep the sheet in step with the roster, then see whether the calendar needs it too.
            print('\n--- 調整結果シートを更新')
            create_assignment_sheet(state.config, year_plan, month_plan)
            return preview_calendar(state.config, year_plan, month_plan, n_retry_calendar)

        def ok(preview):
            load(year_plan, month_plan)
            if preview is not None:
                _publish_calendar(state, output, [(year_plan, month_plan, preview)], status)
        _run_async(state, output, run, ok, status)
    button.clicked.connect(on_click)

    right = QSplitter(Qt.Vertical)
    right.addWidget(_labeled('先生ごとの回数', table_count))
    right.addWidget(_labeled('警告', list_warn))
    splitter = QSplitter(Qt.Horizontal)
    splitter.addWidget(grid)
    splitter.addWidget(right)
    splitter.setStretchFactor(0, 3)
    splitter.setStretchFactor(1, 2)
    splitter.setMinimumHeight(360)

    panel = _panel(_action_row(button_load, button, status), label_view,
                   _action_row(label_pin, btn_clear_pins), splitter, advanced, output)
    btn_clear_pins.setVisible(False)

    def on_shown():
        if view['ym'] != state.ym:
            load()
    panel.on_shown = on_shown
    return panel


###############################################################################
# 通知・公開: sheet, provisional-roster email, calendar, final email
###############################################################################
def build_notify_panel(state):
    btn_sheet = QPushButton('調整結果シートを更新')
    btn_open_sheet = QPushButton('シートを開く')
    btn_dropin = QPushButton('確認依頼メール（暫定版）を下書き')
    w_deadline_dropin = QDateEdit(QDate.currentDate().addDays(3))
    w_deadline_dropin.setCalendarPopup(True)
    w_deadline_dropin.setDisplayFormat('yyyy/MM/dd')
    btn_calendar = QPushButton('変更内容を確認してカレンダーに公開')
    btn_fixed = QPushButton('確定メールを下書き')
    status = _make_status_label()
    output = _make_output()
    state.l_button += [btn_sheet, btn_open_sheet, btn_dropin, btn_calendar, btn_fixed]

    def on_sheet():
        year_plan, month_plan = state.year_plan, state.month_plan
        _run_async(state, output, lambda: create_assignment_sheet(state.config, year_plan, month_plan), status=status)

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
                _inform(state, '調整結果シート', 'この月の調整結果シートはまだありません。')
        _run_bg(state, run, ok)

    def on_dropin():
        year_plan, month_plan = state.year_plan, state.month_plan
        str_deadline = _format_deadline(w_deadline_dropin.date())
        flags = (state.status or {}).get('flags', {})
        if flags.get('stale_sheet') and not _confirm(
                state, '確認依頼メール', '割当の変更が調整結果シートに反映されていません。このまま下書きを作りますか？', '下書きを作る'):
            return
        _run_async(state, output, lambda: draft_dropin_notification(state.config, year_plan, month_plan, str_deadline), status=status)

    def on_calendar():
        year_plan, month_plan = state.year_plan, state.month_plan
        _run_async(state, output, lambda: preview_calendar(state.config, year_plan, month_plan, n_retry_calendar),
                   lambda preview: _publish_calendar(state, output, [(year_plan, month_plan, preview)], status, initial=True),
                   status)

    def on_fixed():
        year_plan, month_plan = state.year_plan, state.month_plan
        _run_async(state, output, lambda: draft_fixed_notification(state.config, year_plan, month_plan), status=status)

    btn_sheet.clicked.connect(on_sheet)
    btn_open_sheet.clicked.connect(on_open_sheet)
    btn_dropin.clicked.connect(on_dropin)
    btn_calendar.clicked.connect(on_calendar)
    btn_fixed.clicked.connect(on_fixed)

    def step(number, title, description, *widgets):
        box = QGroupBox('{}. {}'.format(number, title))
        layout = QVBoxLayout(box)
        layout.addWidget(_hint(description))
        layout.addLayout(_action_row(*widgets))
        return box

    return _panel(
        step(1, '調整結果シート', '割当を Google Sheet にまとめます。最適化や交代の適用のあとは自動で更新されます。', btn_sheet, btn_open_sheet),
        step(2, '確認依頼（暫定版）', 'シートへのリンクを付けた確認依頼メールを下書きします（送信はしません）。送ったあとは、'
             '先生方は個人ページから翌月分の変更申請もできるようになります（「交代」タブで確認）。', QLabel('修正の締切'), w_deadline_dropin, btn_dropin),
        step(3, 'カレンダー', '共有カレンダーとの差分を表示し、確認してから公開します。公開済みの月は、交代や最適化の'
             'やり直しのあとに変更内容の確認が自動で出ます。', btn_calendar),
        step(4, '確定通知', '確定した勤務表のお知らせメールを下書きします（送信はしません）。', btn_fixed),
        _action_row(status), output)


###############################################################################
# 交代: swap requests for this month and next month, regardless of the month selector
###############################################################################
def _swap_months():
    """The months a swap request can be for: this month, and next month (from the provisional
    roster on)."""
    return [_this_month(), _next_month()]


def build_replace_panel(state):
    l_month = _swap_months()
    label_scope = _hint(
        '対象：{}（今月）と {}（翌月）のうち、割当済みの月。上の「対象月」とは関係なく、両方の月の申請を確認します。'
        '適用すると、その月の調整結果シートを更新し、カレンダーに公開済みの月は変更内容を確認してから公開します。'.format(
            _ym_label(*l_month[0]), _ym_label(*l_month[1])))
    btn_check = QPushButton('交代申請を確認')
    btn_apply = QPushButton('選択した交代を適用して反映')
    status = _make_status_label()
    state.l_button += [btn_check, btn_apply]
    label_result = QLabel('')
    table = _make_table(['適用', '対象月', '日付', '業務', '交代前', '交代後', '申請者', 'コメント', '備考'])
    table.setSelectionMode(QAbstractItemView.NoSelection)
    output = _make_output(120)
    checked = {'rows': []}   # [(year, month, index into that month's DataFrame)] per table row
    dict_df = {}             # (year, month) -> check_replacement result

    def _render():
        rows, l_key = [], []
        for (year, month), df in dict_df.items():
            for idx, r in df.iterrows():
                l_key.append((year, month, idx, bool(r['ok'])))
                rows.append([year, month, r])
        table.setRowCount(len(rows))
        for i, (year, month, r) in enumerate(rows):
            item_check = QTableWidgetItem('')
            if r['ok']:
                item_check.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled)
                item_check.setCheckState(Qt.Checked)
            else:
                item_check.setFlags(Qt.ItemIsEnabled)
                item_check.setText('—')
            table.setItem(i, 0, item_check)
            before = r['name_jpn_src'] if isinstance(r['name_jpn_src'], str) else '（なし）'
            after = r['name_jpn'] if isinstance(r['name_jpn'], str) else ('（なし）' if not r['name_jpn_full'] else r['name_jpn_full'])
            values = [_ym_label(year, month), _date_label(year, month, int(r['date'])), r['duty_label'], before, after,
                      r['requester'] or 'Google Form', r['comment'], r['note']]
            for j, value in enumerate(values):
                item = QTableWidgetItem(str(value))
                if not r['ok']:
                    item.setForeground(QBrush(QColor('#c0392b')))
                elif r['note']:
                    item.setForeground(QBrush(QColor('#b45309')))
                table.setItem(i, j + 1, item)
        checked['rows'] = l_key
        table.resizeRowsToContents()
        n_ok = sum(1 for k in l_key if k[3])
        label_result.setText('未反映の交代 {} 件（適用できるもの {} 件）'.format(len(l_key), n_ok) if l_key else '未反映の交代はありません。')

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
                    print(_ym_label(year, month) + '：まだ割り当てていないため対象外です。')
            ym_next = '{:04d}{:02d}'.format(*l_month[1])
            n_later = int(((d_request['year'] * 100 + d_request['month']).astype(int) > int(ym_next)).sum())
            if n_later:
                print('[注意] 翌々月以降の日付の申請が {} 件あります（対象外）。'.format(n_later))
            return result

        def ok(result):
            dict_df.clear()
            dict_df.update(result)
            _render()
        _run_async(state, output, run, ok, status)

    def on_apply():
        dict_pick = {}
        for i, (year, month, idx, ok_row) in enumerate(checked['rows']):
            item = table.item(i, 0)
            if ok_row and item is not None and item.checkState() == Qt.Checked:
                dict_pick.setdefault((year, month), []).append(idx)
        if not dict_pick:
            _inform(state, '交代', '適用する交代がありません。先に「交代申請を確認」を押し、適用するものにチェックを入れてください。')
            return
        dict_subset = {(y, m): dict_df[(y, m)].loc[l] for (y, m), l in dict_pick.items()}

        # The table's on-call notes assume every row is applied: judge again for the ones picked.
        def warn():
            return [w for (y, m), d_subset in dict_subset.items() for w in check_swap_rules(state.config, y, m, d_subset)]
        _run_async(state, output, warn, lambda l_warning: confirm_apply(dict_subset, l_warning), status)

    def confirm_apply(dict_subset, l_warning):
        text = '次の交代を適用します。\n\n' + '\n'.join(
            '・{}：{} 件'.format(_ym_label(y, m), len(d)) for (y, m), d in dict_subset.items()) + \
            ('\n\n【確認が必要です】\n' + '\n'.join('・' + w for w in l_warning) if l_warning else '') + \
            '\n\n適用後、調整結果シートを更新します。カレンダーに公開済みの月は、変更内容を確認してから公開します。'
        if not _confirm(state, '交代の適用', text, '適用する'):
            return

        def run():
            l_preview = []
            for (year, month), d_subset in dict_subset.items():
                print('--- ' + _ym_label(year, month) + '：交代を適用')
                replace_assignment(state.config, year, month, dict_score_duty, d_subset)
                print('--- ' + _ym_label(year, month) + '：調整結果シートを更新')
                create_assignment_sheet(state.config, year, month)
                l_preview.append((year, month, preview_calendar(state.config, year, month, n_retry_calendar)))
            return l_preview

        def ok(l_preview):
            dict_df.clear()
            _render()
            label_result.setText('適用しました。残りの申請は「交代申請を確認」でもう一度確認できます。')
            l_unpublished = [(y, m) for y, m, p in l_preview if p['n_event'] == 0]
            for y, m in l_unpublished:
                _append_text(output, '\n{} はまだカレンダーに公開していないため、カレンダーは変更しません。\n'.format(_ym_label(y, m)))
            _publish_calendar(state, output, l_preview, status)
        _run_async(state, output, run, ok, status)

    btn_check.clicked.connect(on_check)
    btn_apply.clicked.connect(on_apply)
    return _panel(label_scope, _action_row(btn_check, btn_apply, status), label_result, table, output)


###############################################################################
# Combined app: one window, all stages -- the function main.py calls
###############################################################################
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

    worker = _Worker(_sign_in)
    worker.succeeded.connect(_on_succeeded, Qt.QueuedConnection)
    worker.failed.connect(_on_failed, Qt.QueuedConnection)
    worker.finished.connect(lambda: state.l_worker.remove(worker), Qt.QueuedConnection)
    state.l_worker.append(worker)
    worker.start()


def build_app(state):
    """Single window for the whole pipeline: target month + progress on top, one tab per stage
    below. `state` must be a fresh AppState()."""
    window = QMainWindow()
    window.setWindowTitle('dutyshift')
    state.window = window

    central = QWidget()
    layout = QVBoxLayout(central)
    layout.addWidget(build_common_params_panel(state))

    l_tab = [
        ('roster',  '名簿',       build_roster_panel(state)),
        ('ask',     '調査',       build_form_panel(state)),
        ('collect', '回答状況',   build_collect_panel(state)),
        ('assign',  '割当',       build_assign_panel(state)),
        ('notify',  '通知・公開', build_notify_panel(state)),
        ('replace', '交代',       build_replace_panel(state)),
    ]
    tabs = QTabWidget()
    for key, title, panel in l_tab:
        index = tabs.addTab(panel, title)
        state.dict_tab[key] = index
        if hasattr(panel, 'on_shown'):
            state.dict_tab_shown[index] = panel.on_shown
    state.tabs = tabs

    def _on_tab_changed(index):
        if index in state.dict_tab_shown and state.l_button and state.l_button[0].isEnabled():
            state.dict_tab_shown[index]()
    tabs.currentChanged.connect(_on_tab_changed)
    # A month change re-loads whichever tab is open (others load when opened).
    _reload_current = _coalesced(lambda: _on_tab_changed(tabs.currentIndex()))
    state.w_month.currentIndexChanged.connect(_reload_current)
    state.w_year.currentIndexChanged.connect(_reload_current)
    layout.addWidget(tabs)

    window.setCentralWidget(central)
    window.resize(1180, 860)

    def _wait_workers():
        # Give running workers a moment to finish so Qt doesn't abort on a live QThread.
        for worker in list(state.l_worker):
            worker.wait(5000)
    from PyQt5.QtWidgets import QApplication
    QApplication.instance().aboutToQuit.connect(_wait_workers)
    _start_google_signin(state, window)
    return window
