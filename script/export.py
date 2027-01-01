"""The month's roster to print or pass on: as a PDF on one A4 page, a picture, or plain text. Nothing here is sent
anywhere; the 通知・公開 tab saves it to a file or puts it on the clipboard."""
import collections, html

from PyQt5.QtCore import QMarginsF, QSizeF, Qt
from PyQt5.QtGui import QImage, QPageLayout, QPageSize, QPainter, QTextDocument
from PyQt5.QtPrintSupport import QPrinter

from script import theme
from script.drive_io import get_services, prep_drive_paths, read_csv, SCOPE_DRIVE_FORMS
from script.helper import assignment_table, read_roster, roster_by_slot
from script.parameter import dict_jpnday
from script.rules import month_rules

# header, rows: helper.py::assignment_table. days: [(date, weekday 0-6, holiday)] of the rows. duties: [[(duty label, names), ...]] of them
MonthTable = collections.namedtuple('MonthTable', 'title header rows days duties')

L_FONT_PT = (11, 10.5, 10, 9.5, 9, 8.5, 8, 7.5, 7, 6.5, 6, 5.5, 5)   # the largest that fits one page is taken


def read_month_table(config, year, month):
    """Read-only and quiet. FileNotFoundError without a roster."""
    services = get_services(config, SCOPE_DRIVE_FORMS)
    dp = prep_drive_paths(config, services, year, month, prefix_dir='', make_data_dir=False)
    rules = month_rules(dp)
    d_cal = read_csv(services.drive, dp.id_month, 'calendar.csv')
    d_member = read_csv(services.drive, dp.id_month, 'member.csv')
    d_roster, dict_name = read_roster(services.drive, dp.id_month), dict(zip(d_member['id_member'], d_member['name_jpn']))
    header, rows, _ = assignment_table(rules, d_cal, d_roster, dict_name)
    days = [(int(date), int(wday), bool(holiday)) for date, wday, holiday in zip(d_cal['date'], d_cal['wday'], d_cal['holiday'])]
    dict_slot = roster_by_slot(d_roster)
    duties = [[(rules.label[duty], '・'.join(dict_name.get(m, str(m)) for m in dict_slot['{}_{}'.format(date, duty)]))
               for duty in rules.l_duty if dict_slot.get('{}_{}'.format(date, duty))] for date, _, _ in days]
    return MonthTable('{}年{}月　{}'.format(year, month, rules.general['title']), header, rows, days, duties)


def month_text(table, month):
    """As a message: a line per day, saying who has what."""
    return '\n'.join([table.title] + ['{}/{}({}{}) {}'.format(
        month, date, dict_jpnday[wday], '・祝' if holiday and wday < 5 else '', '／'.join('{} {}'.format(*duty) for duty in l_duty) or '（なし）')
        for (date, wday, holiday), l_duty in zip(table.days, table.duties)])


def _month_html(table, size_pt):
    """size_pt: of the text. QTextDocument knows only a part of HTML: borders and widths as attributes."""
    def cell(tag, text, color='', align='left'):
        return '<{0} align="{1}"{2}>{3}</{0}>'.format(tag, align, ' style="color:{}"'.format(color) if color else '', html.escape(str(text)))
    l_row = ['<tr bgcolor="#eceff4">' + ''.join(cell('th', text, align='center' if i == 0 else 'left') for i, text in enumerate(table.header)) + '</tr>']
    for row, (_, wday, holiday) in zip(table.rows, table.days):
        color = theme.SAT if wday == 5 else theme.SUN if holiday or wday == 6 else ''
        l_row.append('<tr{}>'.format(' bgcolor="#f7f8fa"' if holiday or wday >= 5 else '') + cell('td', row[0], color, 'center')
                     + ''.join(cell('td', text) for text in row[1:]) + '</tr>')
    return ('<div style="font-size:{0}pt; color:#1b2738"><p style="font-size:{1}pt; font-weight:600">{2}</p>'
            '<table width="100%" border="1" cellspacing="0" cellpadding="{3}" style="border-collapse:collapse; border-color:#b8c0cc">{4}</table></div>').format(
        size_pt, size_pt * 1.5, html.escape(table.title), max(round(size_pt / 3), 1), ''.join(l_row))


def _document(table, size_pt, device=None, size=None):
    document = QTextDocument()
    document.setDocumentMargin(0)
    if device is not None:
        document.documentLayout().setPaintDevice(device)
    if size is not None:
        document.setPageSize(size)
    document.setHtml(_month_html(table, size_pt))
    return document


def save_month_pdf(table, path):
    """One A4 page, upright, or on its side if the roster has many columns."""
    printer = QPrinter(QPrinter.HighResolution)
    printer.setOutputFormat(QPrinter.PdfFormat)
    printer.setOutputFileName(path)
    printer.setPageLayout(QPageLayout(QPageSize(QPageSize.A4), QPageLayout.Landscape if len(table.header) > 8 else QPageLayout.Portrait,
                                      QMarginsF(12, 12, 12, 12), QPageLayout.Millimeter))
    size = QSizeF(printer.pageRect(QPrinter.DevicePixel).size())
    for size_pt in L_FONT_PT:
        document = _document(table, size_pt, printer, size)
        if document.pageCount() <= 1:
            break
    document.print_(printer)


def month_image(table, width=900, scale=2):
    """A picture of the same, e.g. to paste into a chat."""
    document = _document(table, 10)
    document.setTextWidth(width)
    margin = 24
    image = QImage(int((width + 2 * margin) * scale), int((document.size().height() + 2 * margin) * scale), QImage.Format_RGB32)
    image.fill(Qt.white)
    painter = QPainter(image)
    painter.scale(scale, scale)
    painter.translate(margin, margin)
    document.drawContents(painter)
    painter.end()
    return image
