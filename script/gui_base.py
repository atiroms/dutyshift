###############################################################################
# What the GUI's panels (script/gui.py, script/gui_rules.py) are made of: running work on a
# background thread, dialogs, and small widget builders. No pipeline logic, no panel.
#
# Every pipeline call (Google API round-trips, the MILP solve) can take a while, so each button
# click runs its work on a background QThread (Worker/run_async below) instead of the GUI
# thread -- Qt widgets may only be read or mutated from the GUI thread, so anything a worker
# needs from a widget is captured into a plain value *before* dispatch, and anything a worker's
# result needs to write back to a widget happens in an on_success callback that run_async
# marshals back onto the GUI thread, never inside the worker function itself. All of the app's
# action buttons (state.l_button) are disabled while any one worker is running, so only one
# pipeline stage ever runs at a time. run_bg runs quiet, read-only lookups (the progress panel,
# the answer and roster views) the same way, but without disabling buttons or capturing stdout
# -- so a function passed to it must not print.
###############################################################################

import calendar, contextlib, datetime, os, sys, threading, traceback

import jpholiday

from PyQt5.QtCore import Qt, QEvent, QObject, QStandardPaths, QThread, QTimer, pyqtSignal
from PyQt5.QtGui import QBrush, QTextCursor
from PyQt5.QtWidgets import (
    QAbstractItemView, QAbstractSpinBox, QApplication, QComboBox, QDialog, QDoubleSpinBox, QFileDialog, QGridLayout, QHBoxLayout, QHeaderView, QLabel,
    QListWidget, QListWidgetItem, QMessageBox, QPushButton, QScrollArea, QSpinBox, QSplitter, QTableWidget, QTableWidgetItem, QTextEdit, QToolButton, QToolTip,
    QVBoxLayout, QWidget,
)

from script import theme
from script.parameter import dict_jpnday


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


class Worker(QThread):
    """Runs fn() on a background thread, under _API_LOCK. capture=True redirects its stdout
    into the `output` signal (only one capturing worker runs at a time -- see run_async). Its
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


def append_text(output, text):
    cursor = output.textCursor()
    cursor.movePosition(QTextCursor.End)
    output.setTextCursor(cursor)
    output.insertPlainText(text)


_DICT_STATUS_TEXT = {
    'ready': '', 'running': '実行中…', 'done': '✓ 完了', 'failed': '失敗',
}


def make_status_label():
    return make_label('', 'ready')


def _set_status(label, kind):
    if label is None:
        return
    label.setText(_DICT_STATUS_TEXT[kind])
    theme.set_kind(label, kind=kind)


def run_async(state, output, fn, on_success=None, status=None, clear=True):
    """Run fn() on a background QThread, streaming its stdout into `output` live. Disables every
    action button for the duration. on_success(result) runs back on the GUI thread once fn()
    returns -- use it for anything that writes to a widget. `status` (a make_status_label())
    shows Running/Done/Failed. clear=False appends to `output` (a follow-up step of the same
    action). Refreshes the progress panel when done."""
    if clear:
        output.clear()
    _set_status(status, 'running')
    for button in state.l_button:
        button.setEnabled(False)

    worker = Worker(fn)
    worker.output.connect(lambda text: append_text(output, text), Qt.QueuedConnection)

    def _on_failed(tb):
        append_text(output, tb)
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


def run_bg(state, fn, on_success, on_failed=None):
    """Run a quiet, read-only fn() in the background: no buttons disabled, stdout not captured
    (fn must not print). on_success / on_failed(traceback) run on the GUI thread."""
    worker = Worker(fn, capture=False)
    worker.succeeded.connect(on_success, Qt.QueuedConnection)
    worker.failed.connect(on_failed or (lambda tb: sys.stderr.write(tb)), Qt.QueuedConnection)
    worker.finished.connect(lambda: state.l_worker.remove(worker), Qt.QueuedConnection)
    state.l_worker.append(worker)
    worker.start()


def _message_box(state, title, text):
    box = QMessageBox(state.window)
    box.setWindowTitle(title)
    box.setText(title)
    box.setInformativeText(text)
    return box


def choose(state, title, text, l_label):
    """A dialog with a button for each label, the first one suggested, and キャンセル: the index of the
    one pressed, or None."""
    box = _message_box(state, title, text)
    l_button = [box.addButton(label, QMessageBox.AcceptRole) for label in l_label]
    theme.set_kind(l_button[0], kind='primary')
    box.setDefaultButton(l_button[0])
    box.addButton('キャンセル', QMessageBox.RejectRole)
    box.exec_()
    return next((i for i, button in enumerate(l_button) if box.clickedButton() is button), None)


def confirm(state, title, text, ok_label='実行する'):
    """Whether the user agrees to what the dialog says."""
    return choose(state, title, text, [ok_label]) is not None


def inform(state, title, text):
    box = _message_box(state, title, text)
    theme.set_kind(box.addButton('OK', QMessageBox.AcceptRole), kind='primary')
    box.exec_()


def make_dialog(state, title, *items, width=420, height=520):
    """A dialog with `items` (widgets or layouts) above each other; the last one is its row of buttons."""
    dialog = QDialog(state.window)
    dialog.setWindowTitle(title)
    dialog.resize(width, height)
    layout = QVBoxLayout(dialog)
    layout.setContentsMargins(18, 16, 18, 16)
    layout.setSpacing(12)
    for item in items:
        layout.addWidget(item) if isinstance(item, QWidget) else layout.addLayout(item)
    return dialog


def pick(state, title, text, l_label, ok_label):
    """A dialog to tick any of l_label: the indices of those ticked, or None."""
    list_item = QListWidget()
    list_item.setSelectionMode(QAbstractItemView.NoSelection)
    for label in l_label:
        item = QListWidgetItem(label, list_item)
        item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsUserCheckable)
        item.setCheckState(Qt.Unchecked)
    button_ok, button_cancel, label_text = make_button(ok_label, 'primary'), QPushButton('キャンセル'), make_label(text)
    label_text.setWordWrap(True)
    row = QHBoxLayout()
    row.addStretch()
    row.addWidget(button_cancel)
    row.addWidget(button_ok)
    dialog = make_dialog(state, title, label_text, list_item, row)

    def ticked():
        return [i for i in range(list_item.count()) if list_item.item(i).checkState() == Qt.Checked]
    button_ok.setEnabled(False)
    list_item.itemChanged.connect(lambda _: button_ok.setEnabled(bool(ticked())))
    button_ok.clicked.connect(dialog.accept)
    button_cancel.clicked.connect(dialog.reject)
    return ticked() if dialog.exec_() == QDialog.Accepted else None


def ask_path(state, title, name, name_filter):
    """Where to save a file called `name`: its path, or '' if the user changes their mind."""
    folder = QStandardPaths.writableLocation(QStandardPaths.DownloadLocation)
    return QFileDialog.getSaveFileName(state.window, title, os.path.join(folder, name.replace('/', '・')), name_filter)[0]


def make_label(text, kind=None):
    label = QLabel(text)
    if kind:
        label.setProperty('kind', kind)   # script/theme.py's style sheet selects on it
    return label


def make_button(text, kind=None):
    button = QPushButton(text)
    if kind:
        button.setProperty('kind', kind)
    return button


def make_help(text):
    """A small "?" that shows `text` on hover or click."""
    button = QToolButton()
    button.setText('?')
    button.setProperty('kind', 'help')
    button.setCursor(Qt.PointingHandCursor)
    text = '<p>' + text + '</p>'   # rich text, so that a long tooltip wraps
    button.setToolTip(text)
    button.clicked.connect(lambda: QToolTip.showText(button.mapToGlobal(button.rect().bottomLeft()), text, button))
    return button


def make_output(min_height=140):
    """The log of a panel's actions; takes no room until there is something in it."""
    output = QTextEdit()
    output.setReadOnly(True)
    output.setMinimumHeight(min_height)
    output.setVisible(False)
    output.textChanged.connect(lambda: output.setVisible(not output.document().isEmpty()))
    return output


def action_row(*widgets):
    """Buttons (and status indicators), left-aligned in one row."""
    row = QHBoxLayout()
    row.setSpacing(10)
    for widget in widgets:
        row.addWidget(widget)
    row.addStretch()
    return row


def make_panel(*items):
    """A plain, unbordered container stacking `items` (widgets or layouts) vertically. Tables and
    logs share the room left over; without any, everything stays at the top."""
    widget = QWidget()
    layout = QVBoxLayout(widget)
    layout.setContentsMargins(18, 14, 18, 14)
    layout.setSpacing(12)
    for item in items:
        if isinstance(item, (QHBoxLayout, QVBoxLayout, QGridLayout)):
            layout.addLayout(item)
        else:
            layout.addWidget(item, {QTableWidget: 3, QSplitter: 3, QTextEdit: 1}.get(type(item), 0))
    if not any(isinstance(item, (QTableWidget, QSplitter)) for item in items):
        layout.addStretch()
    return widget


def labeled(text, widget, help_text=''):
    """A QLabel (and, with help_text, a "?") stacked above `widget`, as one QWidget."""
    container = QWidget()
    layout = QVBoxLayout(container)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(6)
    layout.addLayout(action_row(make_label(text, 'title'), *([make_help(help_text)] if help_text else [])))
    layout.addWidget(widget)
    return container


def make_table(headers, stretch_last=True):
    table = QTableWidget(0, len(headers))
    table.setHorizontalHeaderLabels(headers)
    table.setEditTriggers(QAbstractItemView.NoEditTriggers)
    table.setSelectionMode(QAbstractItemView.NoSelection)
    table.setShowGrid(False)
    table.verticalHeader().setVisible(False)
    table.horizontalHeader().setDefaultAlignment(Qt.AlignLeft | Qt.AlignVCenter)
    table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
    table.horizontalHeader().setStretchLastSection(stretch_last)
    return table


def fill_table(table, rows, colors=None):
    """rows: list of lists of cell text. colors: optional list (per row) of QColor or None."""
    table.setRowCount(len(rows))
    for i, row in enumerate(rows):
        for j, value in enumerate(row):
            item = QTableWidgetItem('' if value is None else str(value))
            if colors and colors[i] is not None:
                item.setForeground(QBrush(colors[i]))
            table.setItem(i, j, item)
    table.resizeRowsToContents()


class _FloatSpin(QDoubleSpinBox):
    def textFromValue(self, value):
        """Without the zeros at the end."""
        return '{:.{}f}'.format(value, self.decimals()).rstrip('0').rstrip('.')


def float_spin(value, decimals=6, step=0.001, minimum=0.0, maximum=1000.0):
    w = _FloatSpin()
    w.setDecimals(decimals)
    w.setRange(minimum, maximum)
    w.setSingleStep(step)
    w.setValue(value)
    return w


def int_spin(value, minimum=0, maximum=30):
    w = QSpinBox()
    w.setRange(minimum, maximum)
    w.setValue(value)
    return w


class CollapsibleBox(QWidget):
    """Minimal collapsible container (a checkable QPushButton toggling a content widget)."""

    def __init__(self, title, parent=None):
        super().__init__(parent)
        self._toggle = make_button('▸  ' + title, 'fold')
        self._toggle.setCheckable(True)
        self._toggle.setChecked(False)
        self._toggle.toggled.connect(lambda opened: self._toggle.setText(('▾  ' if opened else '▸  ') + title))
        self._content = QWidget()
        self._content.setVisible(False)
        self._toggle.toggled.connect(self._content.setVisible)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self._toggle)
        layout.addWidget(self._content)

    def setContentLayout(self, layout):
        self._content.setLayout(layout)


def jp_holiday_days(year, month):
    """Days of the month that are official Japanese national holidays (jpholiday)."""
    _, n_days = calendar.monthrange(year, month)
    return [day for day in range(1, n_days + 1)
            if jpholiday.is_holiday(datetime.date(year, month, day))]


def debounced(fn, msec=300):
    """A callable that runs fn() once, msec after it was last called: both month combos change
    when a month button is pressed, and ‹ › may be clicked several times in a row."""
    timer = QTimer(QApplication.instance())
    timer.setSingleShot(True)
    timer.setInterval(msec)
    timer.timeout.connect(fn)
    return lambda *_: timer.start()


def last_line(tb):
    """What a traceback is about: the error's own message."""
    return tb.strip().splitlines()[-1].split(': ', 1)[-1]


def ym_label(year, month):
    return '{}年{}月'.format(year, month)


def date_label(year, month, date):
    return '{}/{}({})'.format(month, date, dict_jpnday[datetime.date(year, month, date).weekday()])


class _WheelGuard(QObject):
    """Scrolling a panel must not change the number, date or choice the pointer happens to pass."""

    def eventFilter(self, widget, event):
        if event.type() == QEvent.Wheel and not widget.hasFocus():
            event.ignore()   # goes on to the scroll area
            return True
        return False


def guard_wheel(widget):
    """Apply the guard to every field inside widget -- again after adding some later."""
    guard = _WheelGuard(widget)
    for field in widget.findChildren(QAbstractSpinBox) + widget.findChildren(QComboBox):
        field.setFocusPolicy(Qt.StrongFocus)
        field.installEventFilter(guard)


def scrollable(panel):
    """The panel in a scroll area, so that a small screen can still reach all of it."""
    area = QScrollArea()
    area.setWidgetResizable(True)
    area.setWidget(panel)
    guard_wheel(panel)
    return area
