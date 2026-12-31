"""Build dutyshift.app, so the GUI opens with a double-click like any Mac app.

Usage (with the Python environment the app should use):
    python tools/build_mac_app.py [--dest ~/Applications] [--no-desktop]

The app is a thin launcher, not a standalone copy: it runs this repo's main.py with the Python
environment that built it. Code changes therefore take effect without rebuilding; rebuild only
after moving this folder or changing the Python environment. Needs Apple's command line tools
(`xcode-select --install`). Output of the latest run is in ~/Library/Logs/dutyshift.log.
"""


import argparse
import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

NAME = 'dutyshift'
BUNDLE_ID = 'local.dutyshift'
DIR_TOOLS = Path(__file__).resolve().parent
DIR_REPO = DIR_TOOLS.parent


def draw_icon(size):
    """Calendar page with a few shifts filled in, on macOS's rounded-square icon grid."""
    from PyQt5.QtCore import QRectF, Qt
    from PyQt5.QtGui import QColor, QImage, QLinearGradient, QPainter

    image = QImage(size, size, QImage.Format_ARGB32)
    image.fill(Qt.transparent)
    p = QPainter(image)
    p.setRenderHint(QPainter.Antialiasing)
    p.scale(size / 1024, size / 1024)
    p.setPen(Qt.NoPen)

    gradient = QLinearGradient(0, 100, 0, 924)
    gradient.setColorAt(0, QColor('#3b8fd9'))
    gradient.setColorAt(1, QColor('#1f5fa8'))
    p.setBrush(gradient)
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


def build_icon(path_icns):
    with tempfile.TemporaryDirectory() as tmp:
        dir_iconset = Path(tmp) / 'icon.iconset'
        dir_iconset.mkdir()
        for size in (16, 32, 128, 256, 512):
            for scale in (1, 2):
                suffix = '@2x' if scale == 2 else ''
                path_png = dir_iconset / 'icon_{0}x{0}{1}.png'.format(size, suffix)
                if not draw_icon(size * scale).save(str(path_png)):
                    raise RuntimeError('Could not write ' + str(path_png))
        subprocess.run(['iconutil', '-c', 'icns', '-o', str(path_icns), str(dir_iconset)],
                       check=True)


def c_string(path):
    return '"' + str(path).replace('\\', '\\\\').replace('"', '\\"') + '"'


def build_app_bundle(path_app):
    prefix = Path(sys.prefix)
    path_lib = prefix / 'lib' / 'libpython{}.{}.dylib'.format(*sys.version_info[:2])
    if not path_lib.exists():
        raise SystemExit('Not found: {} (this needs a conda Python environment).'.format(path_lib))

    dir_macos = path_app / 'Contents' / 'MacOS'
    dir_resources = path_app / 'Contents' / 'Resources'
    dir_macos.mkdir(parents=True)
    dir_resources.mkdir()

    with open(path_app / 'Contents' / 'Info.plist', 'wb') as f:
        plistlib.dump({
            'CFBundleName': NAME,
            'CFBundleDisplayName': NAME,
            'CFBundleIdentifier': BUNDLE_ID,
            'CFBundleExecutable': NAME,
            'CFBundleIconFile': 'icon',
            'CFBundlePackageType': 'APPL',
            'CFBundleShortVersionString': '1.0',
            'CFBundleVersion': '1',
            'CFBundleDevelopmentRegion': 'ja',
            'LSMinimumSystemVersion': '11.0',
            'NSHighResolutionCapable': True,
        }, f)
    build_icon(dir_resources / 'icon.icns')

    # Declared as built against the macOS 11 SDK, like conda's own python: newer SDK versions
    # switch on window styling that Qt 5 predates.
    subprocess.run([
        'clang', '-O2', '-Wall', '-o', str(dir_macos / NAME), str(DIR_TOOLS / 'mac_launcher.c'),
        '-DREPO=' + c_string(DIR_REPO),
        '-DPYTHON=' + c_string(sys.executable),
        '-DLIBPYTHON=' + c_string(path_lib),
        '-mmacosx-version-min=11.0', '-Wl,-platform_version,macos,11.0,11.0',
    ], check=True)
    subprocess.run(['codesign', '--force', '--sign', '-', str(path_app)], check=True)


def link_on_desktop(path_app):
    path_link = Path.home() / 'Desktop' / path_app.name
    try:
        if path_link.is_symlink():
            path_link.unlink()
        elif path_link.exists():
            print('Left alone, already on the Desktop:', path_link)
            return
        path_link.symlink_to(path_app)
        print('On the Desktop:', path_link)
    except OSError as e:
        print('Could not put it on the Desktop ({}). Drag it there from {} with '
              'Option+Command held to make an alias.'.format(e.strerror, path_app.parent))


def main():
    if sys.platform != 'darwin':
        raise SystemExit('This builds a macOS app; run it on a Mac.')
    parser = argparse.ArgumentParser(description='Build ' + NAME + '.app')
    parser.add_argument('--dest', default='~/Applications', help='folder to put the app in')
    parser.add_argument('--no-desktop', action='store_true', help="don't link it on the Desktop")
    args = parser.parse_args()

    dir_dest = Path(os.path.expanduser(args.dest)).resolve()
    dir_dest.mkdir(parents=True, exist_ok=True)
    path_app = dir_dest / (NAME + '.app')

    # Build aside first, so a failed build leaves the existing app in place.
    with tempfile.TemporaryDirectory() as tmp:
        path_new = Path(tmp) / path_app.name
        build_app_bundle(path_new)
        if path_app.exists():
            shutil.rmtree(path_app)
        shutil.move(str(path_new), str(path_app))
    print('Built:', path_app)
    if not args.no_desktop:
        link_on_desktop(path_app)


if __name__ == '__main__':
    main()
