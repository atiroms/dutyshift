###############################################################################
# The 設定 tab: edit a department's rules (script/rules.py) -- which duties there are and how many
# doctors each takes, who may take them, what may or must go together, how counts are kept even,
# what the survey asks, what the roster sheet looks like. Either the standard rules, or those of
# the target month alone. The page 準備・接続先 makes the files a new department needs
# (script/first_setup.py).
#
# The rules being edited are one dict in rules.py's format (_Editor.data), which the pages' widgets
# change in place. Every change is checked at once (rules.py::validate) and the result shown below
# the pages; nothing is saved before 保存.
###############################################################################

import collections, copy, functools, json, os, unicodedata

from PyQt5.QtCore import QObject, QSize, Qt, QUrl, pyqtSignal
from PyQt5.QtGui import QBrush, QColor, QDesktopServices, QIcon
from PyQt5.QtWidgets import (
    QAbstractItemView, QButtonGroup, QCheckBox, QFileDialog, QFrame, QGridLayout, QHBoxLayout, QHeaderView, QLabel, QLineEdit,
    QListWidget, QListWidgetItem, QMenu, QRadioButton, QStackedWidget, QStyledItemDelegate, QStyleOptionViewItem, QTableWidget,
    QTableWidgetItem, QToolTip, QVBoxLayout, QWidget, QWidgetAction,
)

from script import theme
from script.first_setup import CONFIG_FIELDS, create_setup_files, save_drive_config, setup_status
from script.gui_base import (
    action_row, choose, confirm, debounced, inform, jp_holiday_days, last_line, make_button, make_help, make_label, make_output, make_status_label,
    run_async, run_bg, scrollable, ym_label,
)
from script.rules import (
    HOLIDAY, KEEP_MODES, L_STAFF_DAY, L_WDAY, OVERLAP_MODES, PAIR_MODES, PAIR_SCOPES, PICKED, TARGET_MODES, Rules, builtin_rules, check_key, format_time, list_templates,
    normalize, parse_staff, parse_time, rename_key, rules_state, save_rules, split_list, template, time_label, use_standard_rules,
    validate,
)


class _Editor(QObject):
    """The rules being edited."""
    changed = pyqtSignal()

    def __init__(self, ask):
        """ask(title, text, button): a confirmation dialog, True if confirmed."""
        super().__init__()
        self.ask = ask
        self.load(builtin_rules().data)

    def load(self, data):
        self.data = normalize(data)
        self.saved = copy.deepcopy(self.data)

    def is_dirty(self):
        return self.data != self.saved

    def names(self, kind, besides=None):
        """[(key, name)] of a kind of items, to choose from."""
        return [(item['key'], item.get('name') or item.get('label') or item['key'])
                for item in self.data[kind] if item['key'] != besides]

    def short_names(self):
        """{duty: its short name}, for where there is little room."""
        return {item['key']: item['short'] or item['name'] or item['key'] for item in self.data['duties']}

    def free_key(self, kind, start):
        set_key, n = {item['key'] for item in self.data[kind]}, 1
        while start + str(n) in set_key:
            n += 1
        return start + str(n)

    def set_key(self, kind, item, key):
        """Change an item's key, here and wherever it is referred to."""
        key = _plain(key)
        if key == item['key']:
            return
        check_key(kind, key)
        if any(key == other['key'] for other in self.data[kind]):
            raise ValueError('「{}」はすでに使われています'.format(key))
        rename_key(self.data, kind, item['key'], key)
        item['key'] = key

    def remove(self, kind, item):
        """Take an item out, here and wherever it is referred to -- there only after asking. self.data stays
        the same dict: widgets of the page that aren't shown anew hold parts of it."""
        key, l_other = item.get('key'), [other for other in self.data[kind] if other is not item]
        if key and not any(other['key'] == key for other in l_other):
            data = copy.deepcopy(self.data)
            rename_key(data, kind, key, None)
            if data != self.data and not self.ask('削除', '「{0}」を削除します。ほかのページで「{0}」を選んでいるところからも外れます。'.format(
                    item.get('name') or item.get('label') or key), '削除する'):
                return
            rename_key(self.data, kind, key, None)
        self.data[kind][:] = l_other


def _plain(text):
    return unicodedata.normalize('NFKC', text).strip()


def _number_text(value):
    return '' if value is None else '{:.6f}'.format(value).rstrip('0').rstrip('.')


###############################################################################
# Fields: one value of an item, as a table column or as a line of a form
###############################################################################
# read(item): the text shown, or True/False for a check box. write(item, value): ValueError (its text is
# shown) if what was typed makes no sense. pick(item, parent, point, done): opens a pop-up to choose
# from instead of typing, and calls done() after every change.
Field = collections.namedtuple('Field', 'title width read write pick hint')


def text_field(title, key, width=130, hint=''):
    return Field(title, width, lambda item: item[key], lambda item, text: item.update({key: text.strip()}), None, hint)


def number_field(title, key, width=80, hint='', whole=False, blank=False, minimum=0):
    def write(item, text):
        text = _plain(text)
        try:
            value = None if blank and not text else int(text) if whole else float(text)
        except ValueError:
            raise ValueError('数で書いてください' if not whole else '整数で書いてください') from None
        if value is not None and value < minimum:
            raise ValueError('{} 以上にしてください'.format(minimum))
        item[key] = value
    return Field(title, width, lambda item: _number_text(item[key]), write, None, hint)


def flag_field(title, key, width=60, hint=''):
    return Field(title, width, lambda item: bool(item[key]), lambda item, value: item.update({key: bool(value)}), None, hint)


def key_field(editor, kind, title='記号', width=110, hint=''):
    return Field(title, width, lambda item: item['key'], lambda item, text: editor.set_key(kind, item, text), None, hint)


def choice_field(title, key, options, width=150, hint=''):
    """One of options() = [(value, name)]."""
    def pick(item, parent, point, done):
        menu = QMenu(parent)
        for value, name in options():
            menu.addAction(('✓ ' if value == item[key] else '　 ') + name).triggered.connect(lambda _, value=value: (item.update({key: value}), done()))
        menu.exec_(point)
    return Field(title, width, lambda item: dict(options()).get(item[key], item[key]), None, pick, hint)


def list_field(title, key, options, width=180, hint='', none='（なし）', short=None):
    """Any number of options() = [(value, name)]. short(): {value: what to show in the field itself}."""
    def read(item):
        dict_name = {**dict(options()), **(short() if short else {})}
        return '・'.join(str(dict_name.get(value, value)) for value in item[key]) or none

    def pick(item, parent, point, done):
        l_box = []

        def changed():
            item[key] = [value for value, box in l_box if box.isChecked()]
            done()
        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(14, 6, 18, 6)
        for value, name in options():
            box = QCheckBox(str(name))
            box.setChecked(value in item[key])
            box.toggled.connect(changed)
            l_box.append((value, box))
            layout.addWidget(box)
        if not l_box:
            layout.addWidget(make_label('選べるものがありません', 'muted'))
        _open_popup(parent, point, content)
    return Field(title, width, read, None, pick, hint)


def _open_popup(parent, point, content):
    """Show a widget like a menu; it stays open until a click outside."""
    menu = QMenu(parent)
    action = QWidgetAction(menu)
    action.setDefaultWidget(content)
    menu.addAction(action)
    menu.exec_(point)


def day_duties_field(editor, title, key, width=220, hint=''):
    """Duties, each on weekdays only, on holidays only or on both: 'night:wd', 'night:hd', 'night'."""
    def read(item):
        dict_name, l_text = dict(editor.names('duties')), []
        for value in item[key]:
            duty, _, when = value.partition(':')
            l_text.append(dict_name.get(duty, duty) + {'wd': '（平日）', 'hd': '（休日）'}.get(when, ''))
        return '・'.join(l_text) or '（なし）'

    def pick(item, parent, point, done):
        l_row = []

        def changed():
            item[key] = [duty if wd.isChecked() and hd.isChecked() else duty + (':wd' if wd.isChecked() else ':hd')
                         for duty, wd, hd in l_row if wd.isChecked() or hd.isChecked()]
            done()
        content = QWidget()
        grid = QGridLayout(content)
        grid.setContentsMargins(14, 6, 18, 6)
        grid.setHorizontalSpacing(18)
        for j, text in enumerate(('平日', '休日')):
            grid.addWidget(make_label(text, 'muted'), 0, j + 1)
        for i, (duty, name) in enumerate(editor.names('duties')):
            l_box = [QCheckBox(), QCheckBox()]
            for box, when in zip(l_box, ('wd', 'hd')):
                box.setChecked(duty in item[key] or duty + ':' + when in item[key])
                box.toggled.connect(changed)
                grid.addWidget(box, i + 1, l_box.index(box) + 1)
            grid.addWidget(QLabel(name), i + 1, 0)
            l_row.append((duty, *l_box))
        _open_popup(parent, point, content)
    return Field(title, width, read, None, pick, hint)


def staff_field(day):
    """How many doctors a duty takes on such a day."""
    def write(item, text):
        text = _plain(text).replace('~', '-').replace('〜', '-')
        parse_staff(text)
        item['staff'][day] = '' if text in ('0', '-') else text
    return Field(day, 62 if day == PICKED else 46, lambda item: item['staff'][day], write, None, {
        HOLIDAY: '毎週の休みでない祝日の人数', PICKED: '実施日を、調査の公開のときに手で選べるようにします。その日の人数'}.get(
            day, '1 枠の人数。「1-2」は 1 名は必ず、できれば 2 名。空欄の日は行いません'))


def time_field(title, key, hint):
    return Field(title, 76, lambda item: time_label(item[key]), lambda item, text: item.update({key: format_time(parse_time(text))}), None, hint)


def weight_field(duty, name, short):
    """The score of a duty on one axis: '1', or '1/1.5' for weekdays and holidays."""
    def read(item):
        both = item['weights'].get(duty, 0)
        wd, hd = [item['weights'].get(duty + ':' + when, both) or 0 for when in ('wd', 'hd')]
        return (_number_text(wd) if wd == hd else _number_text(wd) + '/' + _number_text(hd)) if wd or hd else ''

    def write(item, text):
        try:
            l_value = [float(part) for part in _plain(text or '0').split('/')]
        except ValueError:
            l_value = []
        if not 1 <= len(l_value) <= 2 or min(l_value) < 0:
            raise ValueError('「1」か、平日/休日で「1/1.5」のように書いてください')
        item['weights'] = {k: v for k, v in item['weights'].items() if k.partition(':')[0] != duty}
        if l_value[0] == l_value[-1]:
            item['weights'].update({duty: l_value[0]} if l_value[0] else {})
        else:
            item['weights'].update({duty + ':' + when: v for when, v in zip(('wd', 'hd'), l_value) if v})
    return Field(short, max(56, 22 + 13 * len(short)), read, write, None, '「{}」1 回の点数。「1/1.5」は平日が 1、休日が 1.5'.format(name))


def _complain(widget, point, err):
    QToolTip.showText(point, '<p>' + str(err) + '</p>', widget)


def field_widget(field, item, done):
    """The field as a widget of its own, for forms."""
    if field.pick:
        button = make_button('', 'pick')

        def show():
            button.setText(field.read(item))
        show()
        button.clicked.connect(lambda: field.pick(item, button, button.mapToGlobal(button.rect().bottomLeft()), lambda: (show(), done())))
        return button
    if isinstance(field.read(item), bool):
        box = QCheckBox(field.title)
        box.setChecked(field.read(item))
        box.toggled.connect(lambda value: (field.write(item, value), done()))
        return box
    edit = QLineEdit(field.read(item))
    edit.setFixedWidth(field.width)

    def finished():
        if edit.text() == field.read(item):
            return
        try:
            field.write(item, edit.text())
        except ValueError as err:
            _complain(edit, edit.mapToGlobal(edit.rect().bottomLeft()), err)
        edit.setText(field.read(item))
        done()
    edit.editingFinished.connect(finished)
    return edit


def form(l_line):
    """l_line: [(title, widget, help text or '')] as a grid."""
    grid = QGridLayout()
    grid.setHorizontalSpacing(16)
    grid.setVerticalSpacing(10)
    for i, (title, widget, text) in enumerate(l_line):
        if title:
            grid.addWidget(QLabel(title), i, 0)
            grid.addWidget(widget, i, 1, Qt.AlignLeft)
        else:
            grid.addWidget(widget, i, 0, 1, 2, Qt.AlignLeft)
        if text:
            grid.addWidget(make_help(text), i, 2)
    grid.setColumnStretch(3, 1)
    return grid


class _IconRightDelegate(QStyledItemDelegate):
    """Shows a cell's icon -- the arrow of one that opens a pop-up -- at the right."""

    def initStyleOption(self, option, index):
        super().initStyleOption(option, index)
        option.decorationPosition = QStyleOptionViewItem.Right


class ItemTable(QWidget):
    """One kind of the rules' items, a row each, with buttons to add, copy, move and delete them."""
    chosen = pyqtSignal()   # another row is the current one

    def __init__(self, editor, kind, noun, fields, key_start='', **dict_new):
        """fields: a function giving the list of Fields. key_start: new items' keys are this and a number.
        dict_new: what a new item starts with."""
        super().__init__()
        self.editor, self.kind, self.noun, self.fields, self.key_start, self.dict_new = editor, kind, noun, fields, key_start, dict_new
        self.l_field, self._filling = [], False
        self.table = QTableWidget()
        self.table.setProperty('kind', 'edit')
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditKeyPressed | QAbstractItemView.AnyKeyPressed)   # and a click: _on_clicked
        self.table.setWordWrap(False)
        self.table.setItemDelegate(_IconRightDelegate(self.table))
        self.table.setIconSize(QSize(10, 10))
        self.table.setShowGrid(False)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(34)
        self.table.verticalHeader().setSectionResizeMode(QHeaderView.Fixed)
        self.table.horizontalHeader().setDefaultAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        self.table.horizontalHeader().setHighlightSections(False)
        self.table.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.table.itemChanged.connect(self._on_edited)
        self.table.cellClicked.connect(self._on_clicked)
        self.table.currentCellChanged.connect(self._on_moved)

        self.l_row_button = []
        btn_add = make_button('＋ {}を追加'.format(noun))
        btn_add.clicked.connect(lambda: self._add())
        for text, tip, act in (('複製', '', self._copy), ('↑', '上へ', lambda: self._move(-1)), ('↓', '下へ', lambda: self._move(1)),
                               ('削除', '', self._delete)):
            button = make_button(text, 'ghost')
            button.setToolTip(tip)
            button.clicked.connect(lambda _, act=act: act())
            self.l_row_button.append(button)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        layout.addWidget(self.table)
        layout.addLayout(action_row(btn_add, *self.l_row_button))

    @property
    def items(self):
        return self.editor.data[self.kind]

    @property
    def current(self):
        row = self.table.currentRow()
        return self.items[row] if 0 <= row < len(self.items) else None

    def render(self, row=None):
        """Show the items as they are now. row: make this one the current one."""
        row, column = self.table.currentRow() if row is None else row, max(self.table.currentColumn(), 0)
        self._filling = True
        self.l_field = self.fields()
        self.table.setColumnCount(len(self.l_field))
        self.table.setRowCount(len(self.items))
        for j, field in enumerate(self.l_field):
            header = QTableWidgetItem(field.title)
            header.setToolTip('<p>' + field.hint + '</p>' if field.hint else '')
            self.table.setHorizontalHeaderItem(j, header)
            self.table.setColumnWidth(j, field.width)
        for i, item in enumerate(self.items):
            for j, field in enumerate(self.l_field):
                cell, value = self.table.item(i, j), field.read(item)
                if cell is None:
                    cell = QTableWidgetItem()
                    self.table.setItem(i, j, cell)
                is_flag = isinstance(value, bool)
                cell.setFlags(Qt.ItemIsEnabled | (Qt.ItemIsUserCheckable if is_flag else Qt.ItemIsSelectable if field.pick else
                                                  Qt.ItemIsSelectable | Qt.ItemIsEditable))
                cell.setData(Qt.CheckStateRole, (Qt.Checked if value else Qt.Unchecked) if is_flag else None)
                cell.setText('' if is_flag else value)
                cell.setToolTip('' if is_flag else value)
                cell.setIcon(QIcon(os.path.join(theme.DIR_ASSETS, 'chevron-down.svg')) if field.pick else QIcon())
                cell.setForeground(QBrush(QColor(theme.MUTED if field.pick and value.startswith('（') else theme.TEXT)))
        if self.items:
            self.table.setCurrentCell(min(max(row, 0), len(self.items) - 1), min(column, len(self.l_field) - 1))
        self._filling = False
        header = self.table.horizontalHeader()
        self.table.setFixedHeight(header.sizeHint().height() + 34 * len(self.items) + 14)
        self.table.setMaximumWidth(sum(f.width for f in self.l_field) + 4)
        for button in self.l_row_button:
            button.setEnabled(bool(self.items))

    def _done(self, row=None):
        self.render(row)
        self.editor.changed.emit()

    def _on_edited(self, cell):
        if self._filling:
            return
        field, item = self.l_field[cell.column()], self.items[cell.row()]
        try:
            field.write(item, cell.checkState() == Qt.Checked if isinstance(field.read(item), bool) else cell.text())
        except ValueError as err:
            _complain(self.table, self.table.viewport().mapToGlobal(self.table.visualItemRect(cell).bottomLeft()), err)
        self._done()

    def _on_clicked(self, row, column):
        field, cell = self.l_field[column], self.table.item(row, column)
        if field.pick:
            field.pick(self.items[row], self.table, self.table.viewport().mapToGlobal(self.table.visualItemRect(cell).bottomLeft()),
                       lambda: self._done(row))
        elif cell.flags() & Qt.ItemIsEditable:
            self.table.editItem(cell)

    def _on_moved(self, row, _, row_before, __):
        if row != row_before and not self._filling:
            self.chosen.emit()

    def _insert(self, row, item):
        if self.key_start:
            item['key'] = self.editor.free_key(self.kind, self.key_start)
        self.items.insert(row, item)
        self._done(row)
        self.chosen.emit()

    def _add(self):
        self._insert(len(self.items), normalize({self.kind: [self.dict_new]})[self.kind][0])

    def _copy(self):
        if self.current is not None:
            item = copy.deepcopy(self.current)
            for key in ('name', 'label'):
                if item.get(key):
                    item[key] += '（2）'
            self._insert(self.table.currentRow() + 1, item)

    def _move(self, step):
        row, target = self.table.currentRow(), self.table.currentRow() + step
        if self.current is not None and 0 <= target < len(self.items):
            self.items.insert(target, self.items.pop(row))
            self._done(target)

    def _delete(self):
        if self.current is not None:
            self.editor.remove(self.kind, self.current)
            self._done()
            self.chosen.emit()


###############################################################################
# The pages. Each is a function giving (widget, render): render() shows the rules as they are now.
###############################################################################
def _section(title, help_text, *l_content):
    layout = QVBoxLayout()
    layout.setSpacing(8)
    layout.addLayout(action_row(make_label(title, 'title'), *([make_help(help_text)] if help_text else [])))
    for content in l_content:
        layout.addLayout(content) if isinstance(content, (QHBoxLayout, QVBoxLayout, QGridLayout)) else layout.addWidget(content)
    return layout


def _page(*l_section):
    page = QWidget()
    layout = QVBoxLayout(page)
    layout.setContentsMargins(4, 2, 14, 10)
    layout.setSpacing(22)
    for section in l_section:
        layout.addLayout(section) if isinstance(section, QVBoxLayout) else layout.addWidget(section)
    layout.addStretch()
    return page


class _Form(QWidget):
    """Fields of the rules as a form, built anew by render() from lines() = [(Field, item, title)]."""

    def __init__(self, editor, lines):
        super().__init__()
        self.editor, self.lines, self.content = editor, lines, None
        self.box = QVBoxLayout(self)
        self.box.setContentsMargins(0, 0, 0, 0)

    def render(self):
        if self.content is not None:
            self.content.hide()
            self.box.removeWidget(self.content)
            self.content.deleteLater()
        self.content = QWidget()
        grid = form([(title, field_widget(field, item, self.editor.changed.emit), field.hint) for field, item, title in self.lines()])
        grid.setContentsMargins(0, 0, 0, 0)
        self.content.setLayout(grid)
        self.box.addWidget(self.content)


def _date_list_field(key, hint):
    return Field('', 320, lambda item: '、'.join(item[key]), lambda item, text: item.update({key: split_list(text)}), None, hint)


def _score_start_field():
    def read(item):
        start = item['score_start']
        return '{}年{}月'.format(start['year'], start['month']) if start.get('year') else '{}月'.format(start['month'])

    def write(item, text):
        l_part = [int(part) for part in _plain(text).replace('年', '/').replace('月', '').split('/') if part.strip().isdigit()]
        if not 1 <= len(l_part) <= 2 or not 1 <= l_part[-1] <= 12 or (len(l_part) == 2 and l_part[0] < 2000):
            raise ValueError('「4月」か「2027年1月」のように書いてください')
        item['score_start'] = {'month': l_part[0]} if len(l_part) == 1 else {'year': l_part[0], 'month': l_part[1]}
    return Field('', 130, read, write, None, '公平さの点数を累計し始める月です。「4月」なら毎年 4 月に 0 から、「2027年1月」ならその月からずっと累計します。')


def general_page(editor):
    def lines():
        general = editor.data['general']
        return [(text_field('', 'title', 320, '勤務表のいちばん上に出ます。'), general, '勤務表の表題'),
                (text_field('', 'location', 320, 'カレンダーの予定の「場所」に入ります。'), general, '場所'),
                (text_field('', 'survey_name', 320, '回答ページと案内メールに「2027年2月 当直希望調査」のように出ます。'), general, '調査の名前'),
                (text_field('', 'contact', 320, 'カレンダーの予定やメールで、問い合わせ先として出ます。'), general, '問い合わせ先'),
                (text_field('', 'form_note', 420, 'Google Form で調査するときに、フォームのいちばん上に出ます。'), general, 'Google Form の説明文'),
                (list_field('', 'wday_holiday', lambda: [(day, day) for day in L_WDAY]), general, '毎週の休み'),
                (_date_list_field('date_holiday', '国民の祝日のほかに毎年休みになる日を「12/29、12/30、12/31」のように書きます。'
                                  '国民の祝日は、調査を公開するときに自動で入ります。'), general, '毎年の休み'),
                (_score_start_field(), general, '点数を数え始める月'),
                (flag_field('名簿に入職日・最終勤務日の列を作り、その前後には割り当てない', 'use_period',
                            hint='月の途中で着任・退職する先生がいるときに使います。空欄の先生は、月の初めから終わりまで担当できます。'), general, '')]
    page = _Form(editor, lines)
    return _page(page), page.render


def duty_page(editor, month_summary):
    table = ItemTable(editor, 'duties', '枠', lambda: [
        text_field('名前', 'name', 120, '勤務表、回答ページ、カレンダーに出る名前'), text_field('略称', 'short', 76, '狭いところに出る名前。空欄なら名前と同じ'),
        time_field('開始', 'start', '翌日の 0 時以降は「翌0:00」のように書きます'), time_field('終了', 'end', '翌朝までなら「翌8:30」のように書きます'),
        ] + [staff_field(day) for day in L_STAFF_DAY], 'duty', name='新しい枠')
    label_title = make_label('', 'title')
    label_month = make_label('', 'muted')
    label_month.setWordWrap(True)

    def lines():
        duty = table.current
        if duty is None:
            return []
        others = lambda: editor.names('duties', besides=duty['key'])
        qualifications = lambda: editor.names('qualifications')
        l_line = [(_takers_field(editor), duty, '担当できる職名'),
                  (list_field('', 'require', qualifications, hint='この枠に入る先生全員に必要な資格です。ない先生には、この枠を聞かず、割り当てません。'),
                   duty, '担当に必要な資格')]
        for key, name in qualifications():
            l_line.append((_need_field(key, name), duty, 'このうち{}が必要な人数'.format(name)))
        l_line += [
            (_backup_field(editor), duty, '必要になる日'),
            (list_field('', 'weeks', lambda: [(n, '第{}'.format(n)) for n in range(1, 6)], none='毎週',
                        hint='「第1・第3」なら、その曜日の 1 回目と 3 回目だけ行います。'), duty, '行う週'),
            (list_field('', 'replaces', others, hint='この枠を行う日に、代わりに行わなくなる枠です（例：救急当直の日は、ふつうの当直を行わない）。'),
             duty, 'この枠の日に行わない枠'),
            (list_field('', 'weekly', lambda: [(slot, slot) for slot in editor.data['weekly_slots']],
                        hint='週間スケジュール（名簿シートの weekly タブ）で、ここに選んだ欄のどれかが「×」の先生は、この枠が「不可」から始まります。'),
             duty, '週間スケジュールの欄'),
            (number_field('', 'hours_wd', hint='時間外労働として数える時間です。空欄なら、開始から終了までの時間にします。呼ばれたときだけ働く枠は 0 か、'
                          'ふだん働くおよその時間にしてください。宿日直許可のある枠の数え方は、病院の決まりに合わせてください。', blank=True), duty, '時間外の見込み（平日、時間）'),
            (number_field('', 'hours_hd', blank=True), duty, '時間外の見込み（休日、時間）'),
            (number_field('', 'hours_off', hint='翌日が平日で、明けに休めるときに差し引く時間です（例：8）。'), duty, '明けの休みで差し引く時間'),
            (number_field('', 'pay_wd', hint='「集計」タブで、手当の合計を出すのに使います。', width=100), duty, '手当（平日、円）'),
            (number_field('', 'pay_hd', width=100), duty, '手当（休日、円）'),
            (text_field('', 'code', 90, '「集計」タブで書き出す出勤簿に入る記号です。空欄なら略称になります。'), duty, '出勤簿の記号'),
            (text_field('', 'mark', 130, '勤務表で、先生の名前のあとに付けます（例：(救急)）。'), duty, '勤務表で付ける印'),
            (choice_field('', 'form_same_as', lambda: [('', '（なし）')] + others(),
                          hint='Google Form での調査のときだけ使います。この枠は聞かず、選んだ枠への回答をそのまま使います。'), duty, 'Google Form で同じ回答とする枠'),
            (key_field(editor, 'duties', hint='データのなかで枠を区別する英数字です（勤務表や回答ページには出ません）。'
                                              '公開済みの月があるときは変えないでください。'), duty, '記号')]
        return l_line
    detail = _Form(editor, lines)
    card = QFrame()
    card.setProperty('kind', 'card')
    layout = QVBoxLayout(card)
    layout.setContentsMargins(18, 14, 18, 16)
    layout.setSpacing(12)
    layout.addWidget(label_title)
    layout.addWidget(detail)

    def show_detail():
        duty = table.current
        card.setVisible(duty is not None)
        label_title.setText('「{}」のくわしい設定'.format(duty['name']) if duty else '')
        detail.render()

    def show_changes():
        """What follows from an edit elsewhere on the page."""
        label_title.setText('「{}」のくわしい設定'.format(table.current['name']) if table.current else '')
        label_month.setText(month_summary())
    table.chosen.connect(show_detail)
    editor.changed.connect(show_changes)

    def render():
        table.render()
        show_detail()
        label_month.setText(month_summary())
    return _page(_section('枠と人数', '1 行が 1 つの枠です。曜日の欄に、その日に何名入るかを書きます。「1」は 1 名、「1-2」は 1 名は必ずで、できれば 2 名、'
                          '「0-1」は入れられれば 1 名。空欄の日は行いません。「祝」は平日の祝日です。「指定日」にも人数を書くと、調査を公開するときに'
                          '実施日を手で選べます。', table, label_month), card), render


def _takers_field(editor):
    """The titles that take a duty: 担当できる枠 of the 職名 table, seen from the duty."""
    def takes(duty, title):
        return duty['key'] in title['duties']

    def pick(duty, parent, point, done):
        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(14, 6, 18, 6)

        def switch(title, on):
            title['duties'] = [key for key, _ in editor.names('duties') if key in title['duties'] + [duty['key']] and (on or key != duty['key'])]
            done()
        for title in editor.data['titles']:
            box = QCheckBox('{}（{}）'.format(title['key'], title['section']))
            box.setChecked(takes(duty, title))
            box.toggled.connect(lambda on, title=title: switch(title, on))
            layout.addWidget(box)
        _open_popup(parent, point, content)
    return Field('', 300, lambda duty: '・'.join(title['key'] for title in editor.data['titles'] if takes(duty, title)) or '（なし）', None, pick,
                 '職名ごとにまとめて選ぶときは、「資格・職名・質問」のページが便利です。')


def _need_field(key, name):
    def write(duty, text):
        text = _plain(text or '0')
        if not text.isdigit():
            raise ValueError('整数で書いてください')
        duty['need'] = {k: n for k, n in {**duty['need'], key: int(text)}.items() if n}
    return Field('', 70, lambda duty: str(duty['need'].get(key, 0)), write, None,
                 '枠に入る先生のうち、少なくともこの人数は「{}」にします。足りない日は、その席を「未定」で残します。'.format(name))


def _backup_field(editor):
    """backup_for and backup_without together: when the duty is needed."""
    def read(duty):
        if not duty['backup_for'] and not duty['backup_without']:
            return 'いつも'
        dict_duty, dict_qual = dict(editor.names('duties')), dict(editor.names('qualifications'))
        return '{}に{}がいない日だけ'.format('・'.join(dict_duty.get(k, k) for k in duty['backup_for']) or '（枠を選ぶ）',
                                     dict_qual.get(duty['backup_without'], '（資格を選ぶ）'))

    def pick(duty, parent, point, done):
        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(14, 8, 18, 8)
        layout.addWidget(make_label('次の枠に', 'muted'))
        l_box, l_radio, group = [], [], QButtonGroup(content)

        def changed():
            duty['backup_for'] = [key for key, box in l_box if box.isChecked()]
            duty['backup_without'] = next((key for key, radio in l_radio if radio.isChecked()), '')
            done()
        for key, name in editor.names('duties', besides=duty['key']):
            l_box.append((key, QCheckBox(name)))
            l_box[-1][1].setChecked(key in duty['backup_for'])
            layout.addWidget(l_box[-1][1])
        layout.addWidget(make_label('次の資格の先生がいない日だけ行う', 'muted'))
        for key, name in [('', '（いつも行う）')] + editor.names('qualifications'):
            l_radio.append((key, QRadioButton(name)))
            l_radio[-1][1].setChecked(key == duty['backup_without'])
            group.addButton(l_radio[-1][1])
            layout.addWidget(l_radio[-1][1])
        for _, button in l_box + l_radio:
            button.clicked.connect(changed)
        _open_popup(parent, point, content)
    return Field('', 300, read, None, pick, '「当直に指定医がいない日だけ、指定医がオンコールに入る」のような枠です。ほかの枠の先生に資格がない日だけ必要になり、'
                                            '担当するのは資格のある先生です。')


def people_page(editor):
    table_qual = ItemTable(editor, 'qualifications', '資格', lambda: [
        text_field('資格', 'name', 170), text_field('ない先生の呼び方', 'name_not', 150, '例：非指定医、専攻医'),
        key_field(editor, 'qualifications', '名簿の列名', 160, 'TRUE / FALSE を書く列です。変えたら、名簿シートの列名も変えてください')],
        'qual', name='新しい資格')
    table_title = ItemTable(editor, 'titles', '職名', lambda: [
        key_field(editor, 'titles', '名簿での書き方', 150), text_field('調査での区分', 'section', 220, '同じ区分の職名は、同じ質問を受けます'),
        list_field('担当できる枠', 'duties', lambda: editor.names('duties'), 300, short=editor.short_names),
        flag_field('常勤', 'fulltime', 56, '割当タブの「常勤の先生を必ず入れる枠」で使います'),
        list_field('追加の質問', 'questions', lambda: editor.names('questions'), 200)], 'title', section='新しい区分')
    table_question = ItemTable(editor, 'questions', '質問', lambda: [
        text_field('質問', 'label', 220), text_field('はい', 'yes', 90), text_field('いいえ', 'no', 90),
        number_field('「はい」の上限', 'max_yes', 110, 'そう答えた先生の、この月の合計の回数の上限。空欄なら上限にしません', whole=True, blank=True),
        number_field('「いいえ」の上限', 'max_no', 120, 'そう答えた先生の、この月の合計の回数の上限。空欄なら上限にしません', whole=True, blank=True),
        key_field(editor, 'questions', '記号', 130)], 'question', label='新しい質問')

    def render():
        for table in (table_qual, table_title, table_question):
            table.render()
    return _page(
        _section('資格', '名簿に TRUE / FALSE の列として加わります。「枠」のページで、担当に必要な資格や、1 枠に必要な人数に使えます。', table_qual),
        _section('職名', '名簿の「職名」の列に書く言葉と、担当できる枠です。ここにない職名の先生は、調査の対象になりません。', table_title),
        _section('調査で聞く質問', '枠ごとの希望のほかに、はい・いいえで答える質問です。「職名」の表で、聞く相手を選びます。'
                            '答えによって、その月の回数の上限を変えられます。', table_question)), render


def together_page(editor):
    duties = lambda: editor.names('duties')
    general = _Form(editor, lambda: [(flag_field('時間が重なる枠を、同じ先生に割り当てない', 'avoid_time_overlap',
                                                 hint='下の表で「重なってもよい」か「同じ先生にする」とした組み合わせは別です。'), editor.data['general'], '')])
    table_overlap = ItemTable(editor, 'overlap', '決まり', lambda: [
        text_field('名前', 'name', 250), list_field('同じ日の', 'same_day', duties, 220, short=editor.short_names),
        list_field('翌日の', 'next_day', duties, 180, short=editor.short_names),
        choice_field('扱い', 'mode', lambda: list(OVERLAP_MODES.items()), 150),
        number_field('強さ', 'weight', 60, '「なるべく避ける」どうしを比べるときの重み')], name='新しい決まり')
    table_close = ItemTable(editor, 'close', '決まり', lambda: [
        text_field('名前', 'name', 170), list_field('対象の枠', 'duties', duties, 280, short=editor.short_names),
        number_field('必ず守る日数', 'forbid_days', 100, '続くこの日数のあいだに、右の回数まで。0 なら決まりなし', whole=True),
        number_field('なるべく守る日数', 'avoid_days', 120, '続くこの日数のあいだに、できれば右の回数まで。0 なら決まりなし', whole=True),
        number_field('回数', 'max', 56, 'その日数のあいだに入ってよい回数', whole=True, minimum=1),
        number_field('強さ', 'weight', 60, '「なるべく」どうしを比べるときの重み'),
        flag_field('先生ごと', 'by_member', 68, '名簿に「必ず守る日数」を先生ごとに変える列（gap_ と記号）を作ります。空欄の先生は、左の日数です'),
        key_field(editor, 'close', width=100)], 'distance', name='新しい決まり', forbid_days=2)
    table_pairs = ItemTable(editor, 'pairs', '決まり', lambda: [
        text_field('名前', 'name', 200), list_field('対象の枠', 'duties', duties, 240, short=editor.short_names),
        choice_field('単位', 'scope', lambda: list(PAIR_SCOPES.items()), 86, '「同じ枠」は、2 名以上が入る枠のなかでだけ見ます'),
        choice_field('扱い', 'mode', lambda: list(PAIR_MODES.items()), 190),
        number_field('強さ', 'weight', 60, '「なるべく」どうしを比べるときの重み'),
        key_field(editor, 'pairs', '名簿の列名', 130, '相手の先生の名前を書く列です（どちらか一方の行に書けば足ります）')], 'pair', name='新しい決まり')
    table_mix = ItemTable(editor, 'mix', '決まり', lambda: [
        text_field('名前', 'name', 170), _who_field(editor, '対象の先生', 'who', 190, 'どれか 1 つに当てはまる先生です'),
        list_field('対象の枠', 'duties', duties, 200, short=editor.short_names),
        number_field('1 日の上限', 'max', 84, 'その日の対象の枠に入ってよい、対象の先生の人数。空欄なら上限なし', whole=True, blank=True),
        _who_field(editor, '必要な先生', 'by', 190, '対象の先生が入る日に、だれか 1 人は必要な先生です。なしなら求めません'),
        list_field('その先生の枠', 'by_duties', duties, 160, none='（対象の枠）', short=editor.short_names),
        choice_field('扱い', 'mode', lambda: list(KEEP_MODES.items()), 120),
        number_field('強さ', 'weight', 60, '「なるべく」どうしを比べるときの重み')], name='新しい決まり')

    def render():
        general.render()
        for table in (table_overlap, table_close, table_pairs, table_mix):
            table.render()
    return _page(
        _section('時間の重なり', '', general),
        _section('枠の組み合わせ', '「禁止」は、選んだ枠のうち 2 つ以上に同じ先生を入れません（例：「同じ日の当直」と「翌日の午前日直」）。「なるべく避ける」は、ほかに'
                            '方法がなければ入れます。「同じ先生にする」は、選んだ枠を 1 人の先生が続けて担当します。「重なってもよい」は、時間が重なっていても入れます。',
                 table_overlap),
        _section('枠どうしの間隔', '「3 日・1 回」なら、続く 3 日のあいだに 1 回まで、つまり中 2 日以上あけます。前の月の担当も考えに入れます。月ごとの調整は「割当」タブの'
                            '「詳細設定」でもできます。', table_close),
        _section('先生どうしの組み合わせ', '名簿に列ができ、そこに相手の先生の名前を「、」で区切って書きます。「いっしょにしない」「いっしょにする」などを決まりごとに選べます。',
                 table_pairs),
        _section('その日の顔ぶれ', '「若手は 1 日に 1 名まで」「専攻医が入る日は、指導医もだれか入る」のような決まりです。固定した先生がいる日は、固定を優先します。', table_mix)), render


def _who_field(editor, title, key, width, hint):
    """Doctors by title or qualification (mix[].who, by)."""
    def options():
        return [('title:' + title['key'], title['key']) for title in editor.data['titles']] \
            + [(kind + ':' + q['key'], name) for q in editor.data['qualifications']
               for kind, name in (('qual', q['name']), ('not', q['name_not'] or q['name'] + 'でない'))]
    return list_field(title, key, options, width, hint)


def count_page(editor):
    table_class = ItemTable(editor, 'classes', '区分', lambda: [
        text_field('名前', 'name', 170), day_duties_field(editor, '数える枠', 'duties', 330),
        choice_field('決め方', 'target', lambda: list(TARGET_MODES.items()), 180), key_field(editor, 'classes', '名簿の列名', 140, '上限・下限を書く列です。変えたら、名簿シートの列名も変えてください')],
                            'count', name='新しい区分')
    table_axis = ItemTable(editor, 'axes', '指標', lambda: [text_field('名前', 'name', 150)]
                           + [weight_field(duty, name, editor.short_names()[duty]) for duty, name in editor.names('duties')]
                           + [number_field('強さ(今月)', 'weight_month', 84, 'この月の点数の差を、どれだけ嫌うか'),
                              number_field('強さ(累計)', 'weight_total', 84, '累計した点数の差を、どれだけ嫌うか'),
                              Field('名簿の列名', 130, lambda item: 'grp_' + item['key'],
                                    lambda item, text: editor.set_key('axes', item, _plain(text)[4:] if _plain(text).startswith('grp_') else text), None,
                                    '比べる相手の番号を書く列です。変えたら、名簿シートの列名も変えてください')],
                           'score', name='新しい指標')
    wish = _Form(editor, lambda: [(number_field('', 'weight_wish', hint='名簿の回数の欄に「2(1〜3)」と書くと、2 回が目標、1〜3 回が上限・下限です。この目標をどれだけ大事に'
                                                'するかです。0 なら考えに入れません。公平さの強さ（0.001〜0.1 くらい）と比べて決まります。'),
                                   editor.data['general'], '先生ごとの目標回数を重んじる強さ'),
                                  (number_field('', 'weight_halves', hint='先生ごとに、月の前半と後半の回数の差が 2 回以上にならないようにする強さです。1 くらいで使います。'
                                                '0 なら考えに入れません。'), editor.data['general'], '前半と後半に分ける強さ')])
    duties = lambda: editor.names('duties')
    hours = _Optional(editor, 'hours', '1 か月の時間外の見込みに、上限を決める', lambda item: [
        (number_field('', 'limit', hint='空欄なら、名簿に書いた先生だけに上限があります。', blank=True), item, '上限（時間）'),
        (choice_field('', 'mode', lambda: list(KEEP_MODES.items())), item, '扱い'),
        (text_field('', 'column', 150, 'ほかの上限にする先生だけ、この列に時間を書きます。'), item, '名簿の列名')])
    weekend = _Optional(editor, 'weekend', '担当のない週末を、全員に作る', lambda item: [
        (number_field('', 'min', whole=True), item, '1 か月に何回'),
        (choice_field('', 'mode', lambda: list(KEEP_MODES.items())), item, '扱い'),
        (list_field('', 'duties', duties, none='（すべての枠）', hint='ここに選んだ枠だけを担当と数えます。'), item, '数える枠'),
        (list_field('', 'friday', duties, hint='土曜の朝までかかる枠など、金曜にあっても週末を休めないとみなす枠です。'), item, '金曜も数える枠'),
        (text_field('', 'column', 150, 'ほかの回数にする先生だけ、この列に回数を書きます。'), item, '名簿の列名')])

    def render():
        for part in (table_class, table_axis, wish, hours, weekend):
            part.render()
    return _page(
        _section('回数の区分', '名簿に、先生ごとの回数の上限・下限を書く列として加わります（例：3、1〜2、2(1〜3)、空欄は上限なし）。「均等に割り振る」は、下の指標が'
                          '均等になるように、1 人あたりの回数を決めます。', table_class),
        _section('公平さの指標', '担当ごとの点数です。先生どうしの点数の差が小さくなるように割り当てます。だれとだれを比べるかは、名簿の grp_ の列の番号で決めます（同じ番号'
                           'どうしを比べる。- は比べない）。強さが大きいほど、ほかの指標より優先します。', table_axis),
        _section('先生ごとの回数', '', wish),
        _section('時間外の上限', '枠ごとの時間は「枠」のページで決めます。当直・日直だけの見込みで、日中の残業やほかの病院での勤務は入りません。', hours),
        _section('休みの週末', '土日のどちらにも担当がない週末を数えます。', weekend)), render


class _Optional(_Form):
    """A part of the rules that may be missing (None): a check box and, once ticked, its fields."""

    def __init__(self, editor, key, title, lines, **dict_new):
        def switch(data, value):
            data[key] = normalize({key: {**dict_new, 'mode': 'avoid'}})[key] if value else None
            debounced(self.render, 0)()   # once the check box is done with its click
        line_use = Field(title, 0, lambda data: data[key] is not None, switch, None, '')
        super().__init__(editor, lambda: [(line_use, editor.data, '')] + (lines(editor.data[key]) if editor.data[key] is not None else []))


def doctor_page(editor):
    """What the doctors' survey page offers."""
    item = lambda: editor.data['general']
    survey = _Form(editor, lambda: [
        (flag_field('「△ できれば避けたい」も選べるようにする', 'ask_reluctant', hint='割り当ててもよいが、ほかに方法があれば避けます。'), item(), ''),
        (number_field('', 'max_ng_days', hint='週間スケジュールで初めから「不可」の日は数えません。空欄なら上限なし。', whole=True, blank=True), item(), '「不可」にできる日数の上限'),
        (flag_field('「不可」の理由を書く欄を出す', 'ask_ng_reason', hint='書かなくても回答できます。「回答状況」タブに出ます。'), item(), ''),
        (flag_field('先生が自分のページに暗証番号を付けられるようにする', 'allow_pin',
                    hint='URL を知っていても、暗証番号がないと開けなくなります。忘れた先生の暗証番号は、「回答状況」タブで消せます。'), item(), ''),
        (flag_field('自分の担当をカレンダーに取り込むファイルを出す', 'page_ics', hint='勤務表ができたあと、自分の担当だけをスマートフォンのカレンダーなどに入れられます。'), item(), '')])
    swap = _Form(editor, lambda: [
        (flag_field('交代する相手の承諾も、ページで受け付ける', 'swap_consent', hint='申請すると、相手の先生のページに承諾するかを聞く欄が出ます。先生に自動で連絡はしないので、'
                    '申請した先生から一声かけてもらってください。「交代」タブに、承諾したかどうかが出ます。'), item(), ''),
        (flag_field('枠どうしの交換も申請できるようにする', 'swap_exchange',
                    hint='「相手の○日と自分の○日を入れ替える」という申請です。交換する枠を選べるように、相手の先生が入っている枠がページに出ます。'), item(), ''),
        (flag_field('無理の少ない先生から順に並べる', 'swap_sort', hint='交代する相手を選ぶ欄で、決まりに合わない点が少ない先生を上にします。'), item(), ''),
        (number_field('', 'swap_days_before', hint='「3」なら担当日の 3 日前まで、「0」なら当日まで申請できます。空欄なら締め切りなし（過ぎた日の分も申請できます）。', whole=True, blank=True), item(), '申請の締め切り（担当日の何日前）')])

    def render():
        survey.render()
        swap.render()
    return _page(_section('希望調査と自分のページ', '回答ページ（ウェブアプリ）の機能です。Google Form での調査では使えません。変えたあとは、次に公開する月から'
                          '効きます。使い始める前に、gas/ の Code.gs を新しいものにしてください（gas/README.md）。', survey),
                 _section('交代の申請', '', swap)), render


def sheet_page(editor):
    table_sheet = ItemTable(editor, 'sheet', '列', lambda: [
        text_field('見出し', 'name', 150, '空欄なら、左の列の見出しとつながります'),
        list_field('出す枠', 'duties', lambda: editor.names('duties'), 300, none='（手で書く欄）'),
        number_field('幅', 'width', 60, 'ピクセル', whole=True, minimum=20)], name='新しい列')

    def write_slots(data, text):
        l_slot, l_before = split_list(text), data['weekly_slots']
        if not l_slot:
            raise ValueError('1 つ以上必要です')
        l_new = [slot for slot in l_slot if slot not in l_before]
        l_gone = [slot for slot in l_before if slot not in l_slot]
        dict_name = {l_gone[0]: l_new[0]} if len(l_new) == len(l_gone) == 1 else {}   # one renamed
        for duty in data['duties']:
            duty['weekly'] = [dict_name.get(slot, slot) for slot in duty['weekly'] if slot in l_slot or slot in dict_name]
        data['weekly_slots'] = l_slot
    slots = _Form(editor, lambda: [(Field('', 320, lambda data: '、'.join(data['weekly_slots']), write_slots, None,
                                          '週間スケジュール（名簿シートの weekly タブ）は、曜日とこの名前をつなげた列（例：月AM）に「×」を書きます。'
                                          'どの枠に関係するかは、「枠」のページで選びます。'), editor.data, '1 日の欄')])

    def leader_lines():
        leader = editor.data['leader']
        line_use = (Field('その日のリーダーと同じチームの先生を、担当から外す', 0, lambda data: data['leader'] is not None, set_leader, None, ''), editor.data, '')
        return [line_use] + ([] if leader is None else [
            (choice_field('', 'duty', lambda: editor.names('duties')), leader, '対象の枠'),
            (text_field('', 'team', 150, 'チーム名を書く、名簿の列'), leader, 'チームの列名'),
            (text_field('', 'column', 150, 'リーダーをする曜日（月、火、…）を書く、名簿の列'), leader, 'リーダーの曜日の列名'),
            (list_field('', 'sheet_days', lambda: [(day, day) for day in L_WDAY], hint='これらの曜日のリーダーは、名簿ではなく別の Google Sheet（「準備・接続先」の'
                        '「リーダーの表」）から読みます。'), leader, '別の表から読む曜日')])

    def set_leader(data, value):
        data['leader'] = {**normalize({'leader': {'duty': data['duties'][0]['key'] if data['duties'] else ''}})['leader'],
                          'column': 'leader'} if value else None
        debounced(leader.render, 0)()   # once the check box is done with its click
    leader = _Form(editor, leader_lines)

    def render():
        table_sheet.render()
        slots.render()
        leader.render()
    return _page(
        _section('勤務表の列', '調整結果シートの列です。1 つの列に 2 つの枠を入れると、その日に行うほうが出ます。同じ枠を並んだ 2 つの列に入れると、つながった 1 つの欄になります。',
                 table_sheet),
        _section('週間スケジュール', '', slots), _section('リーダー', '', leader)), render


def start_page(state, panel_output, status):
    """準備・接続先: what is set up on Drive and what isn't (first_setup.py)."""
    label_state = make_label('', 'muted')
    grid = QGridLayout()
    grid.setHorizontalSpacing(16)
    grid.setVerticalSpacing(6)
    btn_create = make_button('足りないファイルを作成', 'primary')
    btn_open = make_button('名簿シートを開く')
    btn_save = make_button('接続先を保存')
    state.l_button += [btn_create, btn_save]
    dict_edit, l_line = {}, []
    for key, title, hint in CONFIG_FIELDS:
        dict_edit[key] = QLineEdit()
        dict_edit[key].setFixedWidth(430)
        l_line.append((title, dict_edit[key], hint))
    link = {'url': None, 'config': {}}

    def text_of(key):
        value = link['config'].get(key) or ''
        return '、'.join(value) if isinstance(value, list) else value

    def show(result):
        while grid.count():
            grid.takeAt(0).widget().deleteLater()
        for i, (what, kind, detail) in enumerate(result['items']):
            label = make_label({'ok': '✓', 'missing': '未作成', 'todo': '未設定'}[kind], 'ok' if kind == 'ok' else 'warn')
            for j, widget in enumerate((label, QLabel(what), make_label(detail, 'muted'))):
                grid.addWidget(widget, i, j)
        grid.setColumnStretch(2, 1)
        link['url'], link['config'] = result['url_member'], result['config']
        for key, edit in dict_edit.items():
            if not edit.isModified():
                edit.setText(text_of(key))
        btn_open.setEnabled(bool(link['url']))
        btn_create.setVisible(any(kind == 'missing' for _, kind, _ in result['items']))
        label_state.setVisible(False)

    def render():
        year, month = state.year_plan, state.month_plan
        label_state.setText('Drive を確認しています…')
        label_state.setVisible(True)
        run_bg(state, lambda: setup_status(state.config, year, month), show,
               lambda tb: label_state.setText('確認できませんでした：' + last_line(tb)))

    def on_create():
        year, month = state.year_plan, state.month_plan
        if confirm(state, '足りないファイルを作成', 'いまの標準の設定に合わせて、名簿シート（{}のタブ）、週間スケジュール、メールの文面、接続先の設定ファイルのうち、'
                   'まだないものを Drive に作ります。すでにあるものは変えません。'.format(ym_label(year, month)), '作成する'):
            run_async(state, panel_output, lambda: create_setup_files(state.config, year, month), lambda _: render(), status)

    def on_save():
        dict_text = {key: edit.text() for key, edit in dict_edit.items() if edit.text() != text_of(key)}
        if not dict_text:
            inform(state, '接続先', '変更はありません。')
            return

        def ok(_):
            for edit in dict_edit.values():
                edit.setModified(False)
            render()
        run_async(state, panel_output, lambda: save_drive_config(state.config, dict_text), ok, status)
    btn_create.clicked.connect(on_create)
    btn_save.clicked.connect(on_save)
    btn_open.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(link['url'])))
    btn_open.setEnabled(False)
    return _page(
        _section('準備の状況', '新しい科で使い始めるときは、①「枠」などのページで設定を決めて標準として保存、②「足りないファイルを作成」、③名簿シートに先生を書く、'
                          '④接続先を入れる、の順に進めます。くわしくは docs/SETUP_GUIDE_JA.md にあります。',
                 label_state, grid, action_row(btn_create, btn_open)),
        _section('接続先', 'Drive の config/config.json に保存します。', form(l_line), action_row(btn_save))), render


###############################################################################
# The tab
###############################################################################
def build_rules_panel(state):
    editor = _Editor(functools.partial(confirm, state))
    shown = {'scope': 'standard', 'ym': None, 'state': None}   # whose rules are in the editor; rules_state's result
    status, output = make_status_label(), make_output(90)

    # ---------------------------------------------------------------- whose rules
    radio_standard, radio_month = QRadioButton('標準'), QRadioButton('')
    radio_standard.setChecked(True)
    group_scope = QButtonGroup(radio_standard)
    seg_scope = QFrame()
    seg_scope.setProperty('kind', 'seg')
    layout_scope = QHBoxLayout(seg_scope)
    layout_scope.setContentsMargins(3, 3, 3, 3)
    layout_scope.setSpacing(2)
    for radio in (radio_standard, radio_month):
        group_scope.addButton(radio)
        layout_scope.addWidget(radio)
    btn_save, btn_revert, btn_more = make_button('保存', 'primary'), make_button('元に戻す'), make_button('その他', 'menu')
    state.l_button += [btn_save, btn_more]
    label_notice = make_label('', 'muted')
    label_notice.setWordWrap(True)
    help_scope = make_help('「標準」は、これから調査を公開する月に使う設定です。公開した月は、公開したときの設定を使い続けます。右の月を選ぶと、その月だけの設定を見たり'
                           '変えたりできます。')

    # ---------------------------------------------------------------- pages
    def month_summary():
        """How many seats the rules give the target month, by the calendar's holidays."""
        if any(level == 'error' for level, _ in validate(editor.data)):
            return ''
        rules, (year, month) = Rules(editor.data), (state.year_plan, state.month_plan)
        d_slot = rules.slot_table(rules.calendar_table(year, month, jp_holiday_days(year, month)))
        l_text = []
        for duty, d in d_slot.groupby('duty', sort=False):
            n_low, n_high = int(d['cnt_min'].sum()), int(d['cnt_max'].sum())
            n_seat = str(n_high) if n_low == n_high else '{}〜{}'.format(n_low, n_high)
            l_text.append('{} {} 日'.format(rules.label[duty], len(d)) + ('' if n_low == n_high == len(d) else '（{} 名）'.format(n_seat)))
        l_none = [rules.label[duty] for duty in rules.l_duty if duty not in set(d_slot['duty'])]
        return '{}の場合：'.format(ym_label(year, month)) + ('、'.join(l_text) or '枠はありません') + ('。行わない枠：' + '・'.join(l_none) if l_none else '')

    l_page = [('基本', general_page(editor)), ('枠', duty_page(editor, month_summary)), ('資格・職名・質問', people_page(editor)),
              ('兼務・間隔', together_page(editor)), ('回数・公平さ', count_page(editor)), ('先生のページ', doctor_page(editor)),
              ('勤務表・週間予定', sheet_page(editor)),
              ('準備・接続先', start_page(state, output, status))]
    nav, stack = QListWidget(), QStackedWidget()
    nav.setProperty('kind', 'nav')
    nav.setFixedWidth(158)
    for title, (page, _) in l_page:
        nav.addItem(title)
        stack.addWidget(scrollable(page))
    list_problem = QListWidget()
    list_problem.setWordWrap(True)
    list_problem.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)

    def show_page(index):
        stack.setCurrentIndex(index)
        l_page[index][1][1]()
    nav.currentRowChanged.connect(show_page)

    # ---------------------------------------------------------------- what follows from an edit
    def check():
        l_problem = validate(editor.data)
        list_problem.clear()
        dict_look = {'error': ('✕ ', theme.ERROR), 'warning': ('⚠ ', theme.WARN)}
        for level in dict_look:
            for text in [text for level_text, text in l_problem if level_text == level]:
                item = QListWidgetItem(dict_look[level][0] + text)
                item.setForeground(QBrush(QColor(dict_look[level][1])))
                list_problem.addItem(item)
        list_problem.setVisible(bool(l_problem))
        list_problem.setFixedHeight(min(16 + sum(list_problem.sizeHintForRow(i) for i in range(list_problem.count())), 104))
        btn_revert.setEnabled(editor.is_dirty())
        btn_save.setText('保存' if not editor.is_dirty() else '保存（未保存の変更あり）')
    editor.changed.connect(debounced(check, 150))

    def label_month():
        return '{}月だけ'.format(shown['ym'][1]) if shown['ym'] else 'この月だけ'

    def notice():
        st, month = shown['state'], shown['ym'][1]
        if shown['scope'] == 'month':
            if st['published']:
                return ('{0}月は調査を公開済みです。人数・間隔・回数などの変更は次の割当から、資格や職名の変更は次の確認・割当から使います。枠の追加や実施日は、調査を'
                        '公開し直すまで変わりません。').format(month)
            return '{}月だけの設定です。'.format(month) if st['month'] else '{0}月は、いまは標準と同じです。変えて保存すると、{0}月だけの設定になります。'.format(month)
        text = 'まだ保存した設定がないため、組み込みの設定を表示しています（このままでも使えます）。' if st['standard'].source == 'builtin' else ''
        if st['month'] is not None:
            text += '{0}月は{1}ため、ここを変えても {0}月の設定は変わりません。'.format(
                month, '調査を公開したときの設定を使っている' if st['published'] else 'この月だけの設定がある')
        return text

    def render():
        radio_month.setText(label_month())
        label_notice.setText(notice() if shown['state'] else '')
        label_notice.setVisible(bool(label_notice.text()))
        show_page(max(nav.currentRow(), 0))
        check()

    def rules_shown():
        st = shown['state']
        return (st['month'] or st['standard']) if shown['scope'] == 'month' else st['standard']

    def may_discard():
        return not editor.is_dirty() or confirm(state, '保存していない変更', 'この画面の変更は、まだ保存していません。捨てて続けますか？', '変更を捨てる')

    def load():
        """Show the rules as they are on Drive, but for changes not saved yet: those stay, if they are
        for the same rules."""
        ym = state.year_plan, state.month_plan
        if shown['state'] is None:
            label_notice.setText('設定を読み込んでいます…')
            label_notice.setVisible(True)

        def ok(result):
            if ym != (state.year_plan, state.month_plan):
                return
            is_same = shown['scope'] == 'standard' or shown['ym'] == ym
            shown.update(ym=ym, state=result)
            if not (editor.is_dirty() and is_same):
                editor.load(rules_shown().data)
            stack.setEnabled(True)
            render()

        def ng(tb):
            label_notice.setText('設定を読み込めませんでした：' + last_line(tb))
            label_notice.setVisible(True)
        run_bg(state, lambda: rules_state(state.config, *ym), ok, ng)

    def on_scope(_):
        scope = 'month' if radio_month.isChecked() else 'standard'
        if scope == shown['scope'] or shown['state'] is None:
            return
        if not may_discard():
            (radio_month if shown['scope'] == 'month' else radio_standard).setChecked(True)
            return
        shown['scope'] = scope
        editor.load(rules_shown().data)
        render()
    radio_standard.clicked.connect(on_scope)
    radio_month.clicked.connect(on_scope)

    # ---------------------------------------------------------------- saving
    def on_save():
        l_error = [text for level, text in validate(editor.data) if level == 'error']
        if l_error:
            inform(state, '保存できません', '次のところを直してください。\n\n' + '\n'.join('・' + text for text in l_error[:12]))
            return
        st, scope, (year, month), data = shown['state'], shown['scope'], shown['ym'], copy.deepcopy(editor.data)
        if st is None:
            return
        # A month under way may be the reason for the change, or the one not to touch: ask
        use_now = False
        if scope == 'standard' and st['published'] and not st['month'].month_only and st['month'].data != normalize(data):
            choice = choose(state, '公開済みの月', '{0}は調査を公開済みで、公開したときの設定を使っています。新しい設定を {0}にも使いますか？\n\n'
                            '「標準だけ保存」なら、次に公開する月から使います。'.format(ym_label(year, month)), ['標準だけ保存', '{}月にも使う'.format(month)])
            if choice is None:
                return
            use_now = choice == 1
        if (scope == 'month' and st['published']) or use_now:
            set_key = {duty['key'] for duty in data['duties']}
            l_gone = [st['month'].label[key] for key in st['month'].l_duty if key not in set_key and st['month'].is_held(key)]
            if l_gone and not confirm(state, '{}月の枠'.format(month), '次の枠は、{}の調査にありますが、設定からなくなるため、割当の対象から外れます。\n\n・{}'.format(
                    ym_label(year, month), '\n・'.join(l_gone)), '保存する'):
                return

        def run():
            save_rules(state.config, data, *((year, month) if scope == 'month' else ()))
            if use_now:
                use_standard_rules(state.config, year, month)

        def ok(_):
            editor.saved = data
            state.n_rules_saved += 1
            load()
        run_async(state, output, run, ok, status)

    def on_revert():
        if may_discard():
            editor.load(editor.saved)
            render()

    def replace(data):
        """Put other rules into the editor, as an unsaved change."""
        editor.data = normalize(data)
        render()

    def on_more():
        menu = QMenu(btn_more)
        submenu = menu.addMenu('ひな形から作り直す')
        for name, label, note in list_templates():
            action = submenu.addAction(label)
            action.setToolTip(note)
            action.triggered.connect(lambda _, name=name, label=label: confirm(
                state, 'ひな形から作り直す', '画面の設定を「{}」に置き換えます。保存するまでは、もとの設定に戻せます。'.format(label), '置き換える') and replace(template(name)))
        submenu.setToolTipsVisible(True)
        action = menu.addAction('{}月を標準の設定に戻す'.format(shown['ym'][1] if shown['ym'] else ''))
        action.setEnabled(shown['scope'] == 'month' and shown['state'] is not None and shown['state']['month'] is not None)
        action.triggered.connect(on_use_standard)
        menu.addSeparator()
        menu.addAction('ファイルに書き出す…').triggered.connect(on_export)
        menu.addAction('ファイルから読み込む…').triggered.connect(on_import)
        menu.exec_(btn_more.mapToGlobal(btn_more.rect().bottomLeft()))

    def on_use_standard():
        year, month = shown['ym']

        def ok(_):
            editor.load(editor.saved)
            state.n_rules_saved += 1
            load()
        if confirm(state, '標準の設定に戻す', '{}の設定を、いまの標準の設定に置き換えます。'.format(ym_label(year, month)), '標準に戻す'):
            run_async(state, output, lambda: use_standard_rules(state.config, year, month), ok, status)

    def on_export():
        path, _ = QFileDialog.getSaveFileName(state.window, '設定をファイルに書き出す', 'dutyshift_rules.json', 'JSON (*.json)')
        if path:
            with open(path, 'w', encoding='utf-8') as f:
                json.dump(editor.data, f, ensure_ascii=False, indent=2)

    def on_import():
        path, _ = QFileDialog.getOpenFileName(state.window, '設定をファイルから読み込む', '', 'JSON (*.json)')
        if not path:
            return
        try:
            with open(path, encoding='utf-8') as f:
                replace(json.load(f))
        except Exception as err:
            inform(state, '読み込めません', 'このファイルは、設定のファイルとして読めませんでした。' + ('\n\n' + str(err) if isinstance(err, ValueError) else ''))
    btn_save.clicked.connect(on_save)
    btn_revert.clicked.connect(on_revert)
    btn_more.clicked.connect(on_more)

    # ---------------------------------------------------------------- layout
    panel = QWidget()
    layout = QVBoxLayout(panel)
    layout.setContentsMargins(18, 14, 18, 14)
    layout.setSpacing(10)
    layout.addLayout(action_row(seg_scope, btn_save, btn_revert, btn_more, help_scope, status))
    layout.addWidget(label_notice)
    row = QHBoxLayout()
    row.setSpacing(18)
    row.addWidget(nav)
    row.addWidget(stack, 1)
    layout.addLayout(row, 1)
    layout.addWidget(list_problem)
    layout.addWidget(output)
    nav.setCurrentRow(0)
    stack.setEnabled(False)   # until the rules are loaded
    label_notice.setVisible(False)
    panel.setMinimumHeight(420)

    def on_shown():
        if shown['scope'] == 'month' and shown['ym'] != (state.year_plan, state.month_plan) and editor.is_dirty():
            if not may_discard():
                return
            editor.load(editor.saved)
        if shown['state'] is None and (state.status or {}).get('flags', {}).get('setup') is False:
            nav.setCurrentRow(nav.count() - 1)   # a department that is just starting
        load()
    panel.on_shown = on_shown
    state.l_unsaved.append(editor.is_dirty)
    return panel
