"""Launcher for dutyshift's monthly duty-roster GUI.

Usage:
    python main.py
"""


import sys

from PyQt5.QtWidgets import QApplication, QMessageBox

from script.gui import AppState, build_app


def main(argv=None) -> int:
    app = QApplication(argv if argv is not None else sys.argv)
    try:
        state = AppState()
    except (OSError, KeyError, ValueError) as err:   # no or a broken config.local.json
        QMessageBox.critical(None, 'dutyshift', '起動できませんでした。\n\n' + str(err.args[0] if isinstance(err, KeyError) else err))
        return 1
    window = build_app(state)
    window.show()
    return app.exec_()


if __name__ == "__main__":
    raise SystemExit(main())
