"""Entry point of the trainer app: pick the rider, then the ride window."""
from __future__ import annotations

import argparse
import os
import asyncio
import logging
import sys

from .. import profiles as PR

STYLE = """
QWidget { background: #1b1b1b; color: #e8e8e8; font-size: 13px; }
QMenuBar, QMenu { background: #202020; }
QMenu::item:selected, QMenuBar::item:selected { background: #333; }
QPushButton { background: #2a2a2a; border: 1px solid #444; border-radius: 6px; padding: 6px 12px; }
QPushButton:hover { background: #333; }
QPushButton:checked { background: #1f4f80; border-color: #338ced; }
QPushButton#primary { background: #e8e8e8; color: #111; border-color: #e8e8e8; }
QPushButton#primary:hover { background: #ffffff; }
QLineEdit, QSpinBox, QDoubleSpinBox, QComboBox, QListWidget { background: #242424; border: 1px solid #3a3a3a; border-radius: 4px; padding: 3px; }
QListWidget::item { padding: 8px; }
QListWidget::item:selected { background: #1f4f80; }
QFrame#tile { background: #222; border: 1px solid #333; border-radius: 10px; }
QFrame#tile[state="ok"] { border: 2px solid #0aac23; }
QFrame#tile[state="out"] { border: 2px solid #fbb315; }
QLabel#tileTitle { color: #9c9c9c; font-size: 12px; background: transparent; }
QLabel#tileValue { font-size: 54px; font-weight: 500; background: transparent; }
QLabel#bigValue { font-size: 92px; font-weight: 500; background: transparent; }
QLabel#powerSub { font-size: 16px; background: transparent; }
QProgressBar#stepBar { background: #242424; border: 1px solid #3a3a3a; border-radius: 6px; color: #e8e8e8; font-size: 13px; }
QProgressBar#stepBar::chunk { background: #1f4f80; border-radius: 5px; }
QLabel#tileSub { color: #b0b0b0; font-size: 14px; background: transparent; }
QLabel#headTitle { font-size: 18px; font-weight: 500; }
QLabel#headStep { font-size: 16px; }
QLabel#headTime { font-size: 18px; }
QLabel#infoLine { color: #c8c8c8; font-size: 14px; padding: 4px 2px; }
QLabel#dialogTitle { font-size: 18px; font-weight: 500; padding-bottom: 6px; }
QStatusBar QLabel { color: #9c9c9c; }
QCheckBox::indicator { width: 14px; height: 14px; border: 1px solid #777; border-radius: 3px; background: #242424; }
QCheckBox::indicator:checked { background: #338ced; border-color: #338ced; }
"""


def main(argv=None):
    ap = argparse.ArgumentParser(prog="simpletrainer-app")
    ap.add_argument("--demo", action="store_true", help="simulated devices (no bike needed)")
    ap.add_argument("--user", help="rider name (skips the start screen)")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args(argv)

    PR.DATA.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        filename=str(PR.DATA / "simpletrainer.log"), encoding="utf-8",
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if args.verbose:
        logging.getLogger("trainercal.raw").setLevel(logging.DEBUG)

    from PySide6.QtWidgets import QApplication, QMessageBox
    import qasync
    try:   # Qt owns the main thread's COM apartment; let bleak (WinRT) run in it
        from bleak.backends.winrt.util import allow_sta
        allow_sta()
    except Exception:
        pass

    app = QApplication.instance() or QApplication(sys.argv)
    app.setApplicationName("Simple Trainer")
    app.setStyle("Fusion")
    app.setStyleSheet(STYLE)
    loop = qasync.QEventLoop(app)
    asyncio.set_event_loop(loop)

    from .dialogs import RiderDialog
    from .hotkeys import Hotkeys
    from .mainwindow import MainWindow

    settings, users = PR.Settings(), PR.Users()
    user, demo = (users.get(args.user) if args.user else None), args.demo
    if user is None:
        dlg = RiderDialog(users, settings)
        dlg.demo.setChecked(demo)
        if not dlg.exec():
            return 0
        user, demo = dlg.selected(), dlg.demo.isChecked()
        if user is None:
            return 0
    settings["last_user"] = user.name
    settings.save()

    hotkeys = None
    try:
        hotkeys = Hotkeys(settings)
    except Exception as e:
        logging.getLogger("simpletrainer").warning("global hotkeys unavailable: %s", e)
    win = MainWindow(settings, users, user, demo=demo, hotkeys=hotkeys)
    done = loop.create_future()
    win.on_quit = lambda: done.done() or done.set_result(None)
    app.aboutToQuit.connect(win.on_quit)
    app.setQuitOnLastWindowClosed(False)      # the window closes itself after saving
    if hotkeys:
        hotkeys.on_action = win.action.emit
    win.show()

    def excepthook(t, v, tb):
        logging.getLogger("simpletrainer").error("unhandled", exc_info=(t, v, tb))
        from .mainwindow import notice
        notice(win, "Something went wrong", f"{t.__name__}: {v}\n\nDetails in "
               f"{PR.DATA / 'simpletrainer.log'}", QMessageBox.Warning)
    sys.excepthook = excepthook

    try:                                   # no loop.close(): it can wait on stuck driver threads
        loop.run_until_complete(done)
    except RuntimeError:                   # loop stopped by Qt before the future was seen
        pass
    if hotkeys:
        hotkeys.close()
    logging.shutdown()
    # Bluetooth / USB driver threads can keep the process alive after the window is gone.
    os._exit(0)


if __name__ == "__main__":
    sys.exit(main())
