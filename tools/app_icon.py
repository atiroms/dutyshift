"""dutyshift's icon: a calendar page with a few shifts filled in. Used for the Mac app
(tools/build_mac_app.py) and the survey page's bookmark icons (web/*.png, linked from the page by
gas/build_page.py).

    python tools/app_icon.py     # rewrite web/*.png after changing the drawing, then commit them
"""


from pathlib import Path

DIR_WEB = Path(__file__).resolve().parent.parent / 'web'

# file: (size, shape)
WEB_ICONS = {
    'favicon-32.png': (32, 'tile'),
    'icon-192.png': (192, 'tile'),
    'apple-touch-icon.png': (180, 'square'),
}


def draw_icon(size, shape='mac'):
    """shape: 'mac' = rounded square with macOS's margin around it; 'tile' = the same without the
    margin, for browsers; 'square' = filled to the corners, for iOS, which rounds them itself."""
    from PyQt5.QtCore import QRectF, Qt
    from PyQt5.QtGui import QColor, QImage, QLinearGradient, QPainter

    image = QImage(size, size, QImage.Format_ARGB32)
    image.fill(Qt.transparent)
    p = QPainter(image)
    p.setRenderHint(QPainter.Antialiasing)
    p.scale(size / 1024, size / 1024)
    if shape != 'mac':
        p.scale(1024 / 824, 1024 / 824)
        p.translate(-100, -100)
    p.setPen(Qt.NoPen)

    gradient = QLinearGradient(0, 100, 0, 924)
    gradient.setColorAt(0, QColor('#3b8fd9'))
    gradient.setColorAt(1, QColor('#1f5fa8'))
    p.setBrush(gradient)
    if shape == 'square':
        p.drawRect(QRectF(90, 90, 844, 844))
    else:
        p.drawRoundedRect(QRectF(100, 100, 824, 824), 185, 185)

    p.setBrush(QColor('#ffffff'))
    p.drawRoundedRect(QRectF(252, 272, 520, 500), 48, 48)
    for x in (372, 612):
        p.drawRoundedRect(QRectF(x, 216, 40, 110), 20, 20)
    p.setBrush(QColor('#1f5fa8'))
    p.drawRect(QRectF(252, 372, 520, 16))

    filled = {(0, 1): '#f2994a', (1, 3): '#3b8fd9', (2, 0): '#3b8fd9', (2, 2): '#f2994a'}
    for row in range(3):
        for col in range(4):
            p.setBrush(QColor(filled.get((row, col), '#dde5ee')))
            p.drawRoundedRect(QRectF(300 + col * 112, 432 + row * 104, 88, 80), 16, 16)
    p.end()
    return image


def main():
    for name, (size, shape) in WEB_ICONS.items():
        if not draw_icon(size, shape).save(str(DIR_WEB / name)):
            raise RuntimeError('Could not write ' + str(DIR_WEB / name))
        print('Wrote', DIR_WEB / name)


if __name__ == '__main__':
    main()
