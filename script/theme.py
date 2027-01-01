###############################################################################
# Look of the desktop app (script/gui*.py): the doctors' survey page (gas/style.html), in Qt terms
# -- a white sheet held by two rings, on a ground whose colour and picture change with the month.
#
# The month's colours and picture are read from the page's own files, gas/style.html's
# [data-month] lines and gas/art.html, so a change there shows here too. If they can't be read,
# the app falls back to the icon's blue and no picture.
#
# The app always uses this light look, whatever macOS's appearance is set to: the colours carry
# meaning (the answer behind each slot of the 割当 grid) and are chosen for a white sheet.
#
# Widgets pick their style through a dynamic property, kind: make_button('...', 'primary') in gui_base.py.
###############################################################################

import functools, os, re, string

from PyQt5.QtCore import QByteArray, QPointF, QRectF, QSize, Qt
from PyQt5.QtGui import QColor, QFont, QFontMetricsF, QLinearGradient, QPainter, QPalette, QPen
from PyQt5.QtSvg import QSvgRenderer
from PyQt5.QtWidgets import QAbstractButton, QSizePolicy, QStyledItemDelegate, QWidget

DIR_SCRIPT = os.path.dirname(os.path.abspath(__file__))
DIR_GAS = os.path.join(os.path.dirname(DIR_SCRIPT), 'gas')
DIR_ASSETS = os.path.join(DIR_SCRIPT, 'assets')

BG, TEXT, MUTED, LINE, FIELD = '#eff0f3', '#1b2738', '#5a6778', '#e3e8ef', '#f4f5f8'
ORANGE, SAT, SUN = '#f2994a', '#2a72ba', '#c8372d'
WARN, ERROR = '#a85400', '#b42318'      # text on white
UNAVAILABLE = '#7c8492'                 # × 不可, as on the page
RELUCTANT = '#dfe3e9'                   # △ できれば避けたい, likewise


###############################################################################
# The month's colours and picture
###############################################################################
def _read_page_file(name):
    try:
        with open(os.path.join(DIR_GAS, name), encoding='utf-8') as f:
            return f.read()
    except OSError:
        return ''


@functools.lru_cache(maxsize=None)
def _month_themes():
    pattern = r'\[data-month="(\d+)"\]\s*\{\s*--theme-1:\s*(#\w{6});\s*--theme-2:\s*(#\w{6});\s*--tint:\s*(#\w{6});'
    return {int(m): (top, main, tint) for m, top, main, tint in re.findall(pattern, _read_page_file('style.html'))}


def month_theme(month):
    """(top of the header, main colour, pale tint) for a month, white text readable on the first
    two and the main colour readable on the tint."""
    return _month_themes().get(month, ('#2a72ba', '#1f5fa8', '#eaf3fc'))


@functools.lru_cache(maxsize=None)
def month_art(month):
    """QSvgRenderer of the month's picture (160 x 120), or None."""
    found = re.search(r'<symbol id="art-{}" viewBox="([^"]+)">(.*?)</symbol>'.format(month), _read_page_file('art.html'), re.S)
    if not found:
        return None
    svg = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="{}">{}</svg>'.format(*found.groups())
    renderer = QSvgRenderer(QByteArray(svg.encode('utf-8')))
    return renderer if renderer.isValid() else None


###############################################################################
# Style sheet and palette
###############################################################################
_STYLE = string.Template('''
* { font-size: 13px; }
QMainWindow, QStatusBar { background: $bg; }
QStatusBar { color: $muted; }
QStatusBar::item { border: 0; }
QDialog, QMessageBox { background: white; }
QMessageBox QLabel#qt_msgbox_label { font-size: 16px; font-weight: 700; }
QMessageBox QLabel#qt_msgbox_informativelabel { min-width: 420px; }
QToolTip { background: $text; color: white; border: 0; padding: 8px 10px; }

/* header, on the month's colour */
#header QLabel { color: white; }
#header QLabel[kind="eyebrow"] { font-size: 13px; }
#header QLabel[kind="year"] { font-size: 20px; padding-bottom: 6px; qproperty-indent: 0; }
#header QLabel[kind="next"] { font-size: 15px; font-weight: 600; }
#header QLabel[kind="warn"] { background: $orange; color: #3a1d00; border-radius: 10px; padding: 5px 12px; font-weight: 600; }
QPushButton[kind="month"] { background: transparent; color: white; border: 0; padding: 0; font-size: 46px; font-weight: 700; }
QPushButton[kind="nav"] { background: rgba(8, 36, 72, 60); color: white; border: 0; border-radius: 14px;
  min-width: 28px; max-width: 28px; min-height: 28px; max-height: 28px; padding: 0 0 2px 0; font-size: 17px; }
QPushButton[kind="nav"]:hover { background: rgba(8, 36, 72, 110); }
QPushButton[kind="monthtab"] { background: transparent; color: white; border: 0; border-bottom: 2px solid transparent;
  border-radius: 0; padding: 4px 0; font-weight: 400; }
QPushButton[kind="monthtab"][current="true"] { border-bottom-color: white; font-weight: 700; }

/* buttons */
QPushButton { background: $tint; color: $main; border: 1px solid transparent; border-radius: 10px; padding: 8px 16px; font-weight: 600; }
QPushButton:hover { border-color: $main; }
QPushButton:pressed { background: $line; }
QPushButton[kind="primary"] { background: $main; color: white; }
QPushButton[kind="primary"]:hover { background: $top; border-color: transparent; }
QPushButton[kind="ghost"] { background: transparent; color: $muted; }
QPushButton[kind="ghost"]:hover { background: $field; border-color: transparent; }
QPushButton[kind="fold"] { background: $field; color: $text; text-align: left; padding: 9px 14px; }
QPushButton:disabled { background: #e4e7ec; color: #8a93a1; border-color: transparent; }
QToolButton[kind="help"] { background: $field; color: $muted; border: 0; border-radius: 11px;
  min-width: 22px; max-width: 22px; min-height: 22px; max-height: 22px; font-weight: 700; }
QToolButton[kind="help"]:hover { background: $tint; color: $main; }
QPushButton[kind="day"] { background: $field; color: $text; border-radius: 8px; padding: 0; font-weight: 500; }
QPushButton[kind="day"][wday="sat"] { color: $sat; }
QPushButton[kind="day"][wday="sun"] { color: $sun; }
QPushButton[kind="day"]:checked { background: $main; color: white; font-weight: 700; }
QPushButton[kind="day"]:disabled { background: $tint; color: $sun; }
QPushButton[kind="day"][wday="sat"]:disabled { color: $sat; }

/* a field that opens a pop-up to choose from */
QPushButton[kind="pick"] { background: white; color: $text; border-color: $line; text-align: left; font-weight: 400; padding: 6px 30px 6px 10px; }
QPushButton[kind="menu"] { background: transparent; color: $muted; padding-right: 32px; }
QPushButton[kind="pick"], QPushButton[kind="menu"] { background-image: url("$assets/chevron-field.svg"); background-repeat: no-repeat;
  background-position: center right; background-origin: padding; }
QPushButton[kind="pick"]:hover { border-color: $main; }
QPushButton[kind="menu"]:hover { background-color: $field; border-color: transparent; }

/* two choices in one capsule */
QFrame[kind="seg"] { background: $field; border-radius: 12px; }
QFrame[kind="seg"] QRadioButton { color: $muted; border-radius: 9px; padding: 7px 16px; spacing: 0; }
QFrame[kind="seg"] QRadioButton::indicator { width: 0; height: 0; }
QFrame[kind="seg"] QRadioButton:checked { background: $main; color: white; font-weight: 600; }

/* sheet */
QTabWidget::pane { border: 0; }
QTabWidget::tab-bar { left: 18px; }
QTabBar { background: transparent; }
QTabBar::tab { background: transparent; color: $muted; border: 0; border-bottom: 3px solid transparent;
  padding: 10px 4px 7px 4px; margin: 0 12px; font-size: 14px; }
QTabBar::tab:hover { color: $main; }
QTabBar::tab:selected { color: $main; border-bottom-color: $main; font-weight: 700; }
QScrollArea { border: 0; background: transparent; }
QLabel[kind="title"] { font-size: 14px; font-weight: 700; }
QLabel[kind="number"] { background: $main; color: white; border-radius: 12px; font-weight: 700;
  min-width: 24px; max-width: 24px; min-height: 24px; max-height: 24px; }
QLabel[kind="muted"] { color: $muted; }
QLabel[kind="warn"] { color: $warn; }
QLabel[kind="ok"] { color: $main; }
QFrame[kind="card"] { background: $field; border-radius: 16px; }
QFrame[kind="card"] QPushButton { background-color: white; }
QFrame[kind="card"] QPushButton[kind="primary"] { background: $main; }
QFrame[kind="card"] QPushButton:disabled { background: #e4e7ec; }
QFrame[kind="card"] QToolButton[kind="help"] { background: white; }
/* "ready" has the pill's padding too: a QLabel only takes that up when first styled */
QLabel[kind="ready"], QLabel[kind="running"], QLabel[kind="done"], QLabel[kind="failed"] { border-radius: 11px; padding: 4px 12px; font-weight: 600; }
QLabel[kind="running"] { background: #fdeedd; color: #7a4100; }
QLabel[kind="done"] { background: $tint; color: $main; }
QLabel[kind="failed"] { background: #fdeaea; color: $error; }
QProgressBar { background: $line; border: 0; border-radius: 3px; max-height: 6px; }
QProgressBar::chunk { background: $main; border-radius: 3px; }

/* fields */
QLineEdit, QComboBox, QDateEdit, QSpinBox, QDoubleSpinBox { background: $field; color: $text; border: 1px solid $line;
  border-radius: 9px; padding: 6px 10px; selection-background-color: $main; selection-color: white; }
QLineEdit:focus, QComboBox:focus, QDateEdit:focus, QSpinBox:focus, QDoubleSpinBox:focus { border-color: $main; background: white; }
QFrame[kind="card"] QDateEdit, QFrame[kind="card"] QLineEdit { background: white; }
QComboBox::drop-down, QDateEdit::drop-down { border: 0; width: 26px; }
QComboBox::down-arrow, QDateEdit::down-arrow { image: url("$assets/chevron-down.svg"); width: 12px; height: 12px; }
QComboBox QAbstractItemView { background: white; color: $text; border: 1px solid $line; selection-background-color: $tint; selection-color: $main; outline: 0; }
QSpinBox::up-button, QDoubleSpinBox::up-button { subcontrol-position: top right; border: 0; width: 20px; height: 13px; }
QSpinBox::down-button, QDoubleSpinBox::down-button { subcontrol-position: bottom right; border: 0; width: 20px; height: 13px; }
QSpinBox::up-arrow, QDoubleSpinBox::up-arrow { image: url("$assets/chevron-up.svg"); width: 10px; height: 10px; }
QSpinBox::down-arrow, QDoubleSpinBox::down-arrow { image: url("$assets/chevron-down.svg"); width: 10px; height: 10px; }
QTextEdit { background: $field; color: $text; border: 0; border-radius: 12px; padding: 8px 10px; font-family: Menlo, Consolas, monospace; font-size: 12px; }

QCheckBox { spacing: 8px; }
QCheckBox::indicator, QTableView::indicator { width: 18px; height: 18px; border-radius: 5px; border: 1px solid #b9c1cc; background: white; }
QCheckBox::indicator:checked, QTableView::indicator:checked { background: $main; border-color: $main; image: url("$assets/check.svg"); }

/* tables and lists */
QTableView { background: white; border: 0; gridline-color: transparent; outline: 0; }
QTableView::item { border-bottom: 1px solid $line; padding: 5px 8px; }
QTableView::item:selected { background: $tint; color: $main; }
QTableView[kind="roster"]::item { border: 0; padding: 0; }
QTableView[kind="edit"]::item { padding: 0 6px; }
QTableView[kind="edit"]::item:selected { background: $tint; color: $text; }
QTableView QLineEdit { background: white; border-color: $main; border-radius: 0; padding: 0 5px; }
QHeaderView, QTableCornerButton::section { background: white; border: 0; }
QHeaderView::section { background: white; border: 0; padding: 5px 10px; font-size: 12px; font-weight: 600; }
QHeaderView::section:horizontal { color: $muted; border-bottom: 1px solid $line; }
QTableView[kind="roster"] QHeaderView::section:horizontal { border: 0; padding: 5px 0; }
QListWidget { background: $field; border: 0; border-radius: 12px; padding: 6px; outline: 0; }
QListWidget::item { color: $text; padding: 4px 6px; }
QListWidget::item:selected { background: $tint; color: $main; border-radius: 6px; }
QListWidget[kind="nav"] { background: transparent; padding: 0; }
QListWidget[kind="nav"]::item { color: $muted; padding: 9px 12px; border-radius: 9px; }
QListWidget[kind="nav"]::item:hover { background: $field; }
QListWidget[kind="nav"]::item:selected { background: $tint; color: $main; }
QSplitter::handle { background: transparent; }
QMenu { background: white; color: $text; border: 1px solid $line; padding: 6px 0; }
QMenu::item { padding: 5px 24px 5px 16px; }
QMenu::item:selected { background: $tint; color: $main; }
QMenu::item:disabled { color: $muted; font-weight: 700; }
QMenu::separator { height: 1px; background: $line; margin: 5px 0; }
QScrollBar:vertical { background: transparent; width: 10px; margin: 0; }
QScrollBar:horizontal { background: transparent; height: 10px; margin: 0; }
QScrollBar::handle { background: #cdd3dc; border-radius: 4px; margin: 1px; }
QScrollBar::handle:vertical { min-height: 28px; }
QScrollBar::handle:horizontal { min-width: 28px; }
QScrollBar::handle:hover { background: #aab3bf; }
QScrollBar::add-line, QScrollBar::sub-line { width: 0; height: 0; }
QScrollBar::add-page, QScrollBar::sub-page { background: transparent; }

/* the date fields' pop-up calendar */
QCalendarWidget QWidget#qt_calendar_navigationbar { background: $main; }
QCalendarWidget QToolButton { background: transparent; color: white; border: 0; padding: 5px 8px; font-weight: 600; }
QCalendarWidget QSpinBox { background: white; }
QCalendarWidget QAbstractItemView { background: white; selection-background-color: $main; selection-color: white; outline: 0; }
''')


def stylesheet(month):
    top, main, tint = month_theme(month)
    return _STYLE.substitute(top=top, main=main, tint=tint, bg=BG, text=TEXT, muted=MUTED, line=LINE, field=FIELD, orange=ORANGE,
                             sat=SAT, sun=SUN, warn=WARN, error=ERROR, assets=DIR_ASSETS.replace(os.sep, '/'))


def apply_base_style(app):
    """Same widgets and light colours whatever the system appearance."""
    app.setStyle('Fusion')
    # Naming the Japanese font (the Mac's, else Windows') keeps regular text regular: Qt's own
    # fallback picks a bold cut.
    font = app.font()
    font.setFamilies([font.family(), 'Hiragino Sans', 'Yu Gothic UI', 'Meiryo'])
    app.setFont(font)
    palette = QPalette()
    for role, color in [(QPalette.Window, '#ffffff'), (QPalette.Base, '#ffffff'), (QPalette.AlternateBase, FIELD),
                        (QPalette.Button, '#ffffff'), (QPalette.WindowText, TEXT), (QPalette.Text, TEXT),
                        (QPalette.ButtonText, TEXT), (QPalette.ToolTipBase, TEXT), (QPalette.ToolTipText, '#ffffff'),
                        (QPalette.Highlight, SAT), (QPalette.HighlightedText, '#ffffff')]:
        palette.setColor(role, QColor(color))
    for role in (QPalette.WindowText, QPalette.Text, QPalette.ButtonText):
        palette.setColor(QPalette.Disabled, role, QColor('#8a93a1'))
    app.setPalette(palette)


def set_kind(widget, **properties):
    """Set the dynamic properties the style sheet selects on, and restyle the widget."""
    for name, value in properties.items():
        widget.setProperty(name, value)
    widget.style().unpolish(widget)
    widget.style().polish(widget)
    widget.updateGeometry()


###############################################################################
# Painted widgets
###############################################################################
def _font(size, weight=QFont.Normal):
    font = QFont()
    font.setPixelSize(size)
    font.setWeight(weight)
    return font


class Ground(QWidget):
    """The window's background: the month's colour behind the header, and the white sheet with its
    two rings behind self.sheet (a child widget)."""
    RING, RUN_ON = 14, 70   # px the rings stand out above the sheet; px the colour goes on below its top

    def __init__(self):
        super().__init__()
        self.sheet = None
        self._month = None

    def set_month(self, month):
        self._month = month
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(Qt.NoPen)
        painter.fillRect(self.rect(), QColor(BG))
        if self.sheet is None:
            return
        sheet = QRectF(self.sheet.geometry())
        height = sheet.top() + self.RUN_ON
        top, main, _ = month_theme(self._month)
        gradient = QLinearGradient(0, 0, 0, height)
        gradient.setColorAt(0, QColor(top))
        gradient.setColorAt(1, QColor(main))
        painter.fillRect(QRectF(0, 0, self.width(), height), gradient)
        painter.setBrush(QColor(20, 50, 90, 4))
        for spread in range(2, 16, 2):
            painter.drawRoundedRect(sheet.adjusted(-spread, 6 - spread, spread, 4 + spread), 20 + spread, 20 + spread)
        painter.setBrush(QColor('white'))
        for share in (.24, .76):
            painter.drawRoundedRect(QRectF(sheet.left() + sheet.width() * share - 5, sheet.top() - self.RING, 10, 2 * self.RING), 5, 5)
        painter.drawRoundedRect(sheet, 20, 20)


class MonthArt(QWidget):
    def __init__(self):
        super().__init__()
        self._renderer = None
        self.setFixedSize(164, 123)

    def set_month(self, month):
        self._renderer = month_art(month)
        self.update()

    def paintEvent(self, event):
        if self._renderer is not None:
            painter = QPainter(self)
            painter.setRenderHint(QPainter.Antialiasing)
            self._renderer.render(painter, QRectF(self.rect()))


class StageButton(QAbstractButton):
    """One stage of the month in the header: done (a tick), the one to do now (white), or later."""

    def __init__(self, number, label, detail, stage_state, month):
        super().__init__()
        self._number, self._detail, self._state, self._month = number, detail, stage_state, month
        self.setText(label)
        self.setToolTip(' '.join(t for t in (label, detail) if t))
        self.setCursor(Qt.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.setAttribute(Qt.WA_Hover)

    def sizeHint(self):
        width = max(QFontMetricsF(_font(13, QFont.Bold)).horizontalAdvance(self.text()),
                    QFontMetricsF(_font(11)).horizontalAdvance(self._detail))
        return QSize(int(width) + 48, 50)

    def minimumSizeHint(self):
        return QSize(84, 50)

    def paintEvent(self, event):
        _, main, _ = month_theme(self._month)
        active, done = self._state == 'active', self._state == 'done'
        ground = QColor('white') if active else QColor(8, 36, 72, 60)
        text = QColor(main) if active else QColor(255, 255, 255, 255 if done else 190)
        if self.underMouse() and not active:
            ground.setAlpha(110)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(QPen(QColor(ORANGE), 2) if self.hasFocus() else Qt.NoPen)
        painter.setBrush(ground)
        painter.drawRoundedRect(QRectF(self.rect()).adjusted(1, 1, -1, -1), 12, 12)

        # badge: a tick once done, else the stage's number
        center = QPointF(20, self.height() / 2)
        painter.setPen(Qt.NoPen if done or active else QPen(text, 1.2))
        painter.setBrush(QColor(255, 255, 255) if done else (QColor(main) if active else Qt.NoBrush))
        painter.drawEllipse(center, 9, 9)
        if done:
            painter.setPen(QPen(QColor(main), 2, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
            painter.drawPolyline(center + QPointF(-4, .3), center + QPointF(-1, 3.2), center + QPointF(4.2, -3))
        else:
            painter.setPen(QColor('white') if active else text)
            painter.setFont(_font(11, QFont.Bold))
            painter.drawText(QRectF(center.x() - 9, center.y() - 9, 18, 18), Qt.AlignCenter, str(self._number))

        left, width = 36, self.width() - 42
        painter.setPen(text)
        font_label, font_detail = _font(13, QFont.Bold if active else QFont.DemiBold), _font(11)
        painter.setFont(font_label)
        rect = QRectF(left, 7, width, 19) if self._detail else QRectF(left, 0, width, self.height())
        painter.drawText(rect, Qt.AlignVCenter | Qt.AlignLeft, QFontMetricsF(font_label).elidedText(self.text(), Qt.ElideRight, width))
        if self._detail:
            painter.setFont(font_detail)
            painter.drawText(QRectF(left, 26, width, 16), Qt.AlignVCenter | Qt.AlignLeft,
                             QFontMetricsF(font_detail).elidedText(self._detail, Qt.ElideRight, width))


class SlotDelegate(QStyledItemDelegate):
    """Draws the 割当 grid's slots like the page's calendar: for each doctor a chip in the colour of
    their own answer for that slot, with its mark; an orange outline when pinned. The cell's ROLE data
    is a list of {'text', 'answer': 2/1/0.5/0/None, 'state': 'assigned' | 'empty' | 'skipped', 'pinned':
    bool}, or None where the day has no such slot."""
    ROLE = Qt.UserRole + 1
    HEIGHT = 30   # px per chip
    MARK = {2: '◎', 1: '○', 0.5: '△', 0: '×'}

    def __init__(self, parent=None):
        super().__init__(parent)
        self.month = None

    def paint(self, painter, option, index):
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)
        for i, chip in enumerate(index.data(self.ROLE) or []):
            rect = QRectF(option.rect.left(), option.rect.top() + i * self.HEIGHT, option.rect.width(), self.HEIGHT)
            self._paint_chip(painter, rect.adjusted(2, 2, -2, -2), chip)
        painter.restore()

    def _paint_chip(self, painter, rect, chip):
        _, main, tint = month_theme(self.month)
        ground, text = {2: (main, '#ffffff'), 1: (tint, main), 0.5: (RELUCTANT, TEXT), 0: (UNAVAILABLE, '#ffffff')}.get(chip['answer'], ('#eceef2', TEXT))
        if chip['state'] == 'skipped':
            ground, text = '#fdeaea', ERROR
        if chip['state'] == 'empty':
            painter.setPen(QPen(QColor('#c3cad4'), 1, Qt.DashLine))
            painter.setBrush(Qt.NoBrush)
            painter.drawRoundedRect(rect.adjusted(.5, .5, -.5, -.5), 7, 7)
            return
        painter.setBrush(QColor(ground))
        if chip['pinned']:
            painter.setPen(QPen(QColor(ORANGE), 2))
            painter.drawRoundedRect(rect.adjusted(1, 1, -1, -1), 7, 7)
        else:
            painter.setPen(Qt.NoPen)
            painter.drawRoundedRect(rect, 7, 7)
        painter.setPen(QColor(text))
        mark = self.MARK.get(chip['answer'], '')
        font = _font(12, QFont.DemiBold if chip['pinned'] or chip['answer'] in (0, 2) else QFont.Normal)
        painter.setFont(font)
        inner = rect.adjusted(8, 0, -7, 0)
        width = inner.width() - (15 if mark else 0)
        painter.drawText(QRectF(inner.left(), inner.top(), width, inner.height()), Qt.AlignVCenter | Qt.AlignLeft,
                         QFontMetricsF(font).elidedText(chip['text'], Qt.ElideRight, width))
        if mark:
            painter.drawText(inner, Qt.AlignVCenter | Qt.AlignRight, mark)


class BarDelegate(QStyledItemDelegate):
    """Draws a table's numbers over a bar as long as the cell's ROLE data says (0-1), to compare them at a glance."""
    ROLE = Qt.UserRole + 2

    def paint(self, painter, option, index):
        share = index.data(self.ROLE)
        if share:
            rect = QRectF(option.rect).adjusted(3, 4, -3, -4)
            painter.save()
            painter.setRenderHint(QPainter.Antialiasing)
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor('#e6ebf3'))
            painter.drawRoundedRect(QRectF(rect.left(), rect.top(), max(rect.width() * share, 4), rect.height()), 4, 4)
            painter.restore()
        super().paint(painter, option, index)
