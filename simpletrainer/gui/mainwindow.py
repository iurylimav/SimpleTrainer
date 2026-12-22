"""The ride window: big numbers, whole-workout graph, controls, device status."""
from __future__ import annotations

import asyncio
import html
import logging
import math
import time
from collections import deque
from pathlib import Path

import pyqtgraph as pg
from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QAction, QKeySequence
from PySide6.QtWidgets import (QProgressBar, QButtonGroup, QCheckBox, QFileDialog, QFrame, QGridLayout,
                               QHBoxLayout, QLabel, QMainWindow, QMessageBox, QPushButton,
                               QSpinBox, QVBoxLayout, QWidget)
from qasync import asyncSlot

from .. import profiles as PR
from .. import resume
from ..engine import ERG, FREERIDE, SLOPE, RideEngine
from ..stats import ZONE_COLORS, ZONE_NAMES, zone_of
from ..workout import Player, parse_fit
from . import devices as DV
from .dialogs import SettingsDialog
from .devwindow import DevicesWindow
from .pip import PipWindow

log = logging.getLogger("simpletrainer")

C_PEDALS, C_TRAINER, C_HR, C_CAD = "#338ced", "#e76624", "#e24d8b", "#00a888"
C_TARGET, C_BAND = "#d0d0d0", (200, 200, 200, 38)


def fmt(v, nd=0, dash="--"):
    return dash if v is None or (isinstance(v, float) and math.isnan(v)) else f"{v:.{nd}f}"


def mmss(s):
    if s is None:
        return "--:--"
    s = int(round(s))
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


class TimeAxis(pg.AxisItem):
    """Seconds on the axis, labelled m:ss / h:mm, with sensible spacing."""

    def tickSpacing(self, minVal, maxVal, size):
        span = max(1.0, maxVal - minVal)
        for major in (60, 120, 300, 600, 900, 1800, 3600):
            if span / major <= 10:
                return [(major, 0), (major / 2 if major <= 300 else major / 3, 0)]
        return [(7200, 0), (1800, 0)]

    def tickStrings(self, values, scale, spacing):
        out = []
        for v in values:
            v = int(round(v))
            out.append(f"{v // 3600}:{v % 3600 // 60:02d}h" if v >= 3600 else f"{v // 60}:{v % 60:02d}")
        return out


def _broken(xs, ys, gap=3.0):
    """Insert a NaN where x jumps (skipped step, restart) so the line doesn't bridge it."""
    ox, oy = [], []
    for i, (x, y) in enumerate(zip(xs, ys)):
        if i and (x - xs[i - 1] > gap or x < xs[i - 1]):
            ox.append(x); oy.append(float("nan"))
        ox.append(x); oy.append(y)
    return ox, oy


def notice(parent, title, text, icon=QMessageBox.Information):
    """A message box that doesn't block: safe to show from async code (a modal exec()
    inside a running task re-enters the event loop and jams qasync)."""
    box = QMessageBox(icon, title, text, QMessageBox.Ok, parent)
    box.setAttribute(Qt.WA_DeleteOnClose)
    box.open()
    return box


def _avg_line(xs, ys, n=5):
    """Rolling n-sample average (1 sample = 1 s); restarts after a gap or a jump in x."""
    out, win = [], []
    for i, (x, y) in enumerate(zip(xs, ys)):
        if i and (x - xs[i - 1] > 3 or x < xs[i - 1]):
            win = []
        if y != y:                       # NaN: dropout
            win = []
            out.append(float("nan"))
            continue
        win = (win + [y])[-n:]
        out.append(sum(win) / len(win))
    return out


GREEN_NAME, GREY, AMBER = "#b5f2b5", "#9c9c9c", "#fbb315"


class PowerPanel(QFrame):
    """The big pedal-power number, with target and trainer power under it."""

    def __init__(self):
        super().__init__()
        self.setObjectName("tile")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(14, 6, 14, 8)
        lay.setSpacing(0)
        self.title = QLabel("PEDAL POWER  ·  5 s average")
        self.title.setObjectName("tileTitle")
        self.value = QLabel("--")
        self.value.setObjectName("bigValue")
        self.sub = QLabel("")
        self.sub.setObjectName("powerSub")
        self.sub.setTextFormat(Qt.RichText)
        self.np = QLabel("")
        self.np.setObjectName("powerSub")
        self.np.setTextFormat(Qt.RichText)
        for w in (self.title, self.value, self.sub, self.np):
            w.setAlignment(Qt.AlignCenter)
            lay.addWidget(w)

    def set_np(self, lap, ride, show_lap=True):
        parts = []
        if show_lap:
            parts.append(f"<span style='color:{GREY}'>NP interval</span> {fmt(lap)} W")
        parts.append(f"<span style='color:{GREY}'>NP ride</span> {fmt(ride)} W")
        self.np.setText("&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;".join(parts))

    def set(self, value, sub_html="", state=None):
        self.value.setText(value)
        self.sub.setText(sub_html)
        if self.property("state") != (state or ""):
            self.setProperty("state", state or "")
            self.style().unpolish(self)
            self.style().polish(self)


class Tile(QFrame):
    def __init__(self, title):
        super().__init__()
        self.setObjectName("tile")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(14, 8, 14, 8)
        self.title = QLabel(title)
        self.title.setObjectName("tileTitle")
        self.value = QLabel("--")
        self.value.setObjectName("tileValue")
        self.sub = QLabel("")
        self.sub.setObjectName("tileSub")
        for w in (self.title, self.value, self.sub):
            w.setAlignment(Qt.AlignCenter)
            lay.addWidget(w)

    def set(self, value, sub="", state=None):
        self.value.setText(value)
        self.sub.setText(sub)
        if self.property("state") != (state or ""):
            self.setProperty("state", state or "")
            self.style().unpolish(self)
            self.style().polish(self)


class MainWindow(QMainWindow):
    action = Signal(str)          # from global hotkeys (other threads) -> GUI thread

    def __init__(self, settings: PR.Settings, users: PR.Users, user, demo=False, hotkeys=None):
        super().__init__()
        self.settings, self.users, self.user, self.demo = settings, users, user, demo
        self.hotkeys = hotkeys
        self.devs = DV.DeviceSet(settings, user, demo)
        self.workout = None
        self.engine: RideEngine | None = None
        self.mode = ERG
        self._profile_key = None
        self._connecting = False
        self._closing = False
        self._devwin = None
        self.pip: PipWindow | None = None
        self._resume = None       # (snapshot, where) chosen at start: "Resume ride" uses it
        self.on_quit = None       # set by app.py: ends the asyncio loop (app.quit() alone doesn't)
        self.setWindowTitle(f"Simple Trainer - {user.name}" + ("  (demo)" if demo else ""))
        self.resize(1280, 820)
        self._build()
        self.action.connect(self.do)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._tick)
        self.timer.start(250)
        QTimer.singleShot(100, self._connect_all)
        QTimer.singleShot(400, self._check_resume)

    # ================================================================== layout
    def _build(self):
        mb = self.menuBar()
        m = mb.addMenu("&Ride")
        for text, fn, key in (("Load FIT workout...", self._load_workout, "Ctrl+O"),
                              ("Clear workout (manual ERG)", self._clear_workout, None),
                              ("Open recordings folder", self._open_recordings, None),
                              ("Settings...", self._settings, None),
                              ("Quit", self.close, "Ctrl+Q")):
            a = QAction(text, self)
            if key:
                a.setShortcut(QKeySequence(key))
            a.triggered.connect(fn)
            m.addAction(a)
        d = mb.addMenu("&Devices")
        a = QAction("Devices...", self)
        a.setShortcut(QKeySequence("Ctrl+D"))
        a.triggered.connect(self._devices_window)
        d.addAction(a)
        self.m_trainers = d.addMenu("Known trainers")
        self.m_trainers.aboutToShow.connect(self._fill_trainers)
        a = QAction("Connect saved devices", self)
        a.triggered.connect(self._connect_all)
        d.addAction(a)

        root = QWidget()
        self.setCentralWidget(root)
        v = QVBoxLayout(root)
        v.setContentsMargins(12, 8, 12, 8)

        head = QHBoxLayout()
        self.l_workout = QLabel("No workout: manual ERG")
        self.l_workout.setObjectName("headTitle")
        self.l_step = QLabel("")
        self.l_step.setObjectName("headStep")
        self.l_time = QLabel("0:00")
        self.l_time.setObjectName("headTime")
        head.addWidget(self.l_workout)
        head.addStretch(1)
        head.addWidget(self.l_step)
        head.addStretch(1)
        head.addWidget(self.l_time)
        v.addLayout(head)

        tiles = QGridLayout()
        self.t_cad = Tile("CADENCE")
        self.t_hr = Tile("HEART RATE")
        self.t_power = PowerPanel()
        self.pb_step = QProgressBar()
        self.pb_step.setObjectName("stepBar")
        self.pb_step.setRange(0, 1000)
        self.pb_step.setTextVisible(True)
        self.pb_step.setAlignment(Qt.AlignCenter)
        self.pb_step.setFixedHeight(24)
        center = QVBoxLayout()
        center.setSpacing(6)
        center.addWidget(self.t_power)
        center.addWidget(self.pb_step)
        tiles.addWidget(self.t_cad, 0, 0)
        tiles.addLayout(center, 0, 1)
        tiles.addWidget(self.t_hr, 0, 2)
        tiles.setColumnStretch(0, 1)
        tiles.setColumnStretch(1, 2)
        tiles.setColumnStretch(2, 1)
        v.addLayout(tiles)
        self._pw = deque()           # (time, pedal W) for the 5 s average on screen
        self._avg_now = None

        self.l_info = QLabel("")
        self.l_info.setObjectName("infoLine")
        v.addWidget(self.l_info)

        toggles = QHBoxLayout()
        toggles.addWidget(self._legend(C_PEDALS, "Pedal power"))
        toggles.addWidget(self._legend(C_HR, "Heart rate"))
        self.cb_trainer = QCheckBox("Trainer power")
        self.cb_trainer.setChecked(self.settings["graph"]["show_trainer"])
        self.cb_cad = QCheckBox("Cadence")
        self.cb_cad.setChecked(self.settings["graph"]["show_cadence"])
        for cb, col in ((self.cb_trainer, C_TRAINER), (self.cb_cad, C_CAD)):
            cb.setStyleSheet(f"QCheckBox {{ color: {col}; }}")
            cb.toggled.connect(self._toggles)
            toggles.addWidget(cb)
        toggles.addStretch(1)
        v.addLayout(toggles)

        pg.setConfigOptions(antialias=True)
        self.plot = pg.PlotWidget(axisItems={"bottom": TimeAxis("bottom")})
        self.plot.setBackground("#151515")
        self.plot.showGrid(x=False, y=True, alpha=0.15)
        self.plot.setLabel("left", "W")
        self.plot.setMouseEnabled(x=False, y=False)
        self.plot.hideButtons()
        self.band = []                        # per step: a zone-coloured block + the tolerance window
        self.live_band = pg.LinearRegionItem(orientation="horizontal", movable=False,
                                             brush=pg.mkBrush(*C_BAND), pen=pg.mkPen(None))
        self.live_band.setVisible(False)
        self.plot.addItem(self.live_band)
        self.c_target = self.plot.plot([], [], pen=pg.mkPen(C_TARGET, width=1.6), connect="finite")
        self.c_target_gap = self.plot.plot([], [], pen=pg.mkPen(C_TARGET, width=1.2, style=Qt.DashLine),
                                           connect="finite")
        self.c_trainer = self.plot.plot([], [], pen=pg.mkPen(C_TRAINER, width=1.5))
        self.c_pedals_raw = self.plot.plot([], [], pen=pg.mkPen((51, 140, 237, 75), width=1))
        self.c_pedals = self.plot.plot([], [], pen=pg.mkPen(C_PEDALS, width=2.2))
        self._y_base = (0.0, 300.0)
        self.cursor = pg.InfiniteLine(angle=90, pen=pg.mkPen("#ffffff", width=1, style=Qt.DashLine))
        self.plot.addItem(self.cursor)
        v.addWidget(self.plot, 5)

        self.plot2 = pg.PlotWidget(axisItems={"bottom": TimeAxis("bottom")})
        self.plot2.setBackground("#151515")
        self.plot2.setLabel("left", "bpm / rpm")
        self.plot2.setMouseEnabled(x=False, y=False)
        self.plot2.hideButtons()
        self.plot2.setXLink(self.plot)
        self.plot2.setMaximumHeight(150)
        self.c_hr = self.plot2.plot([], [], pen=pg.mkPen(C_HR, width=2))
        self.c_cad = self.plot2.plot([], [], pen=pg.mkPen(C_CAD, width=1.5))
        self.cursor2 = pg.InfiniteLine(angle=90, pen=pg.mkPen("#ffffff", width=1, style=Qt.DashLine))
        self.plot2.addItem(self.cursor2)
        v.addWidget(self.plot2, 2)
        self._toggles()

        bar = QHBoxLayout()
        self.b_start = QPushButton("Start ride")
        self.b_start.setObjectName("primary")
        self.b_start.clicked.connect(self._start_or_finish)
        bar.addWidget(self.b_start)
        for text, act in (("|<< Prev", "prev_step"), ("Pause", "pause"), (">>| Next", "next_step"),
                          ("-", "minus"), ("+", "plus"), ("PiP", "pip")):
            b = QPushButton(text)
            b.clicked.connect(lambda _=False, a=act: self.do(a))
            if act == "pause":
                self.b_pause = b
            bar.addWidget(b)
        bar.addSpacing(16)
        self.modes = QButtonGroup(self)
        for text in (ERG, SLOPE, FREERIDE):
            b = QPushButton(text)
            b.setCheckable(True)
            b.setChecked(text == ERG)
            self.modes.addButton(b)
            b.clicked.connect(lambda _=False, m=text: self._set_mode(m))
            bar.addWidget(b)
        bar.addSpacing(16)
        bar.addWidget(QLabel("Manual target"))
        self.sp_target = QSpinBox()
        self.sp_target.setRange(30, 1000)
        self.sp_target.setSingleStep(5)
        self.sp_target.setSuffix(" W")
        self.sp_target.setValue(int(round(self.user["ftp"] * 0.6 / 5) * 5))
        self.sp_target.valueChanged.connect(self._manual_target)
        bar.addWidget(self.sp_target)
        bar.addSpacing(16)
        for text, act in (("Window -", "window_narrower"), ("Window +", "window_wider"),
                          ("% / W", "window_unit"), ("Strict", "strict")):
            b = QPushButton(text)
            b.clicked.connect(lambda _=False, a=act: self.do(a))
            bar.addWidget(b)
        bar.addStretch(1)
        v.addLayout(bar)

        self.l_status = QLabel("")
        self.l_status.setTextFormat(Qt.RichText)
        self.l_status.setObjectName("statusLine")
        self.l_status.setCursor(Qt.PointingHandCursor)
        self.l_status.mousePressEvent = lambda _e: self._devices_window()
        self.statusBar().addWidget(self.l_status, 1)

    def _legend(self, color, text):
        l = QLabel(f"<span style='color:{color}'>&#9632;</span> {text}")
        return l

    def _toggles(self):
        self.c_trainer.setVisible(self.cb_trainer.isChecked())
        self.c_cad.setVisible(self.cb_cad.isChecked())
        self.settings["graph"] = {"show_trainer": self.cb_trainer.isChecked(),
                                  "show_cadence": self.cb_cad.isChecked()}

    # ================================================================== devices
    @asyncSlot()
    async def _connect_all(self):
        await self._connect_all_now()

    async def _connect_all_now(self):
        if self._connecting:
            return
        self._connecting = True
        try:
            await self._connect_devices()
        finally:
            self._connecting = False
            self._status()

    async def _connect_devices(self):
        missing = await self.devs.connect_saved(on_change=self._status)
        self._status()
        if missing and not self._closing:
            log.info("not connected: %s - opening the devices window", ", ".join(missing))
            self._devices_window()

    def _devices_window(self):
        if self._closing:
            return
        if self._devwin is None:
            self._devwin = DevicesWindow(self)
        self._devwin.show()
        self._devwin.raise_()
        self._devwin.activateWindow()

    def notice_ride_busy(self):
        notice(self, "Devices", "Finish the ride first, then change devices.")

    def _fill_trainers(self):
        m = self.m_trainers
        m.clear()
        cur = self.devs.trainer_cfg()
        for t in self.settings["trainers"]:
            a = QAction(f"{t.get('name') or t.get('address')}  "
                        f"({'ANT+' if t.get('via') == 'ant' else 'Bluetooth'})", self)
            a.setCheckable(True)
            a.setChecked(DV.same_trainer(t, cur))
            a.triggered.connect(lambda _=False, t=t: self._use_trainer(t))
            m.addAction(a)
        if self.settings["trainers"]:
            m.addSeparator()
        a = QAction("Search for trainers...", self)
        a.triggered.connect(self._devices_window)
        m.addAction(a)
        if len(self.settings["trainers"]) > 1:
            a = QAction("Forget the current trainer", self)
            a.triggered.connect(self._forget_trainer)
            m.addAction(a)

    def _use_trainer(self, t):
        if self.engine:
            QMessageBox.information(self, "Devices", "Finish the ride first, then switch trainers.")
            return
        if DV.same_trainer(t, self.devs.trainer_cfg()) and self.devs.status["trainer"] == "ok":
            return
        self.devs.remember_trainer(t)
        self._reconnect("trainer")

    def _forget_trainer(self):
        cur = self.devs.trainer_cfg()
        self.settings["trainers"] = [t for t in self.settings["trainers"] if not DV.same_trainer(t, cur)]
        self.settings.save()

    @asyncSlot()
    async def _reconnect(self, kind):
        if self.engine:
            return
        while self._connecting:            # let a running search finish first
            await asyncio.sleep(0.2)
        self._connecting = True
        try:
            await self.devs.reconnect(kind)
        except Exception as e:
            log.warning("%s: %s", kind, e)
        finally:
            self._connecting = False
            self._status()

    def _status(self):
        s = self.devs.status
        labels = {"trainer": "Trainer", "pedals": "Pedals", "hrm": "Heart Rate"}
        saved = {"trainer": self.devs.trainer_cfg(), "pedals": self.user["pedals"], "hrm": self.user["hrm"]}
        parts, tips = [], []
        for k in ("trainer", "pedals", "hrm"):
            st = s[k]
            if st in ("ok", "demo"):
                name = saved[k].get("name") or self.devs.describe(k) or "connected"
                if st == "demo":
                    name = f"demo {labels[k].lower()}"
                val = f"<span style='color:{GREEN_NAME}'>{html.escape(name)}</span>"
            elif st.startswith("failed"):
                val = f"<span style='color:{AMBER}'>not found</span>"
                tips.append(f"{labels[k]}: {st[8:]}")
            else:
                val = f"<span style='color:{GREY}'>{html.escape(st)}</span>"
            parts.append(f"{labels[k]}: {val}")
        rec = ""
        if self.engine and self.engine.csv_path:
            rec = f"&nbsp;&nbsp;&nbsp;<span style='color:{GREY}'>recording to " \
                  f"{html.escape(str(self.engine.csv_path.parent))}</span>"
        text = "&nbsp;&nbsp;&nbsp;|&nbsp;&nbsp;&nbsp;".join(parts) + rec
        if text != self.l_status.text():
            self.l_status.setText(text)
            self.l_status.setToolTip("\n".join(tips))

    # ================================================================== workout / mode
    def _load_workout(self):
        start = PR.DATA / "workouts"
        path, _ = QFileDialog.getOpenFileName(self, "Load FIT workout", str(start if start.exists() else Path.home()),
                                              "FIT workouts (*.fit);;All files (*)")
        if not path:
            return
        try:
            w = parse_fit(path)
        except Exception as e:
            QMessageBox.warning(self, "Workout", f"Couldn't read this workout: {e}")
            return
        if self.engine:
            QMessageBox.information(self, "Workout", "Finish this ride first, then load the workout.")
            return
        self.workout = w
        notes = sorted({s.note for s in w.steps if s.note})
        if notes:
            QMessageBox.information(self, "Workout", "Loaded, with notes:\n- " + "\n- ".join(notes))
        self._profile_key = None
        self._update_header()

    def _clear_workout(self):
        if self.engine:
            return
        self.workout = None
        self._profile_key = None
        self._update_header()

    def _set_mode(self, m):
        self.mode = m
        if self.engine:
            self.engine.set_mode(m)

    def _manual_target(self, v):
        if self.engine and not self.engine.player:
            self.engine.manual_target = float(v)

    # ================================================================== ride
    def _start_or_finish(self):
        if self.engine is None:
            self._start()
        else:
            choice = self._ask_save("Finish ride", "Finish this ride?")
            if choice == "save":
                self._finish()
            elif choice == "discard":
                self._discard()

    def _ask_save(self, title, text, quitting=False):
        """-> "save", "discard" or None (keep riding)."""
        box = QMessageBox(QMessageBox.Question, title, text, parent=self)
        save = box.addButton("Save and quit" if quitting else "Save ride", QMessageBox.AcceptRole)
        drop = box.addButton("Quit without saving" if quitting else "Discard ride",
                             QMessageBox.DestructiveRole)
        box.addButton("Keep riding", QMessageBox.RejectRole)
        box.setDefaultButton(save)
        box.setInformativeText("Discard keeps nothing: no FIT or CSV, and the power match "
                               "learned in this ride is not saved.")
        box.exec()
        return {save: "save", drop: "discard"}.get(box.clickedButton())

    def _start(self):
        if self.devs.trainer is None:
            QMessageBox.warning(self, "Start ride", "The trainer isn't connected yet.")
            return
        if self.devs.pedals is None and not self.demo:
            if QMessageBox.question(self, "Start ride", "The pedals aren't connected. Ride on the "
                                    "trainer's power only?") != QMessageBox.Yes:
                return
        key = None
        if self.devs.pedals is not None and not self.demo:   # demo rides don't touch the real match
            key = self.user.pm_key(self.devs.trainer_cfg(), self.user["pedals"])
        if self._resume is None:
            self._save_stale_snapshot()           # an interrupted ride nobody resumed: keep it
        self.engine = RideEngine(self.user, self.settings, self.devs.trainer, self.devs.pedals,
                                 self.devs.hrm, workout=self.workout, mode=self.mode,
                                 manual_target=float(self.sp_target.value()), data_dir=PR.DATA,
                                 pm_key=key)
        self.engine.snapshot_path = resume.path(PR.DATA)
        if self._resume:
            snap, where = self._resume
            self._resume = None
            self.engine.restore(snap, where)
            log.info("ride resumed (%s)", where)
        self._finished_engine = None
        self._profile_key = None
        self.b_start.setText("Finish ride")
        if self.hotkeys:
            self.hotkeys.activate(True)

    @asyncSlot()
    async def _finish(self):
        if self.engine is None:
            return
        e, self.engine = self.engine, None
        if self.hotkeys:
            self.hotkeys.activate(False)
        s = await e.finish()
        self.b_start.setText("Start ride")
        self.b_pause.setText("Pause")
        msg = (f"Ride time {mmss(s.get('seconds'))}, {s.get('distance_km', 0):.1f} km\n"
               f"Average power {fmt(s.get('avg_power'))} W (pedals), "
               f"normalized power {fmt(s.get('np'))} W\n"
               f"Average heart rate {fmt(s.get('avg_hr'))} bpm\n"
               f"Power match learned: {s.get('offset', 0):+.1f} W\n\n"
               f"Saved:\n{s.get('fit') or '(nothing recorded)'}\n{s.get('csv') or ''}")
        notice(self, "Ride saved", msg)
        self._finished_engine = e        # keep the graph of the last ride on screen

    @asyncSlot()
    async def _discard(self):
        if self.engine is None:
            return
        e, self.engine = self.engine, None
        if self.hotkeys:
            self.hotkeys.activate(False)
        await e.discard()
        self.b_start.setText("Start ride")
        self.b_pause.setText("Pause")
        self._finished_engine = None
        log.info("ride discarded")
        notice(self, "Ride discarded", "The ride was stopped and nothing was saved.")

    # ================================================================== resume after a crash
    def _check_resume(self):
        snap = resume.load(PR.DATA)
        if not snap or snap.get("user") != self.user.name:
            return                                 # another rider's: offered when they ride
        if resume.age_s(snap) > resume.MAX_AGE_S:
            self._save_stale_snapshot(snap, tell=True)
            return
        w = resume.workout_of(snap)
        from datetime import datetime
        started = datetime.fromtimestamp(snap.get("start_unix") or snap["saved_at"]).strftime("%H:%M")
        ago = max(1, round(resume.age_s(snap) / 60))
        ride = f"{mmss(snap.get('ride_t'))} into the ride"
        if w and snap.get("player"):
            s = snap["player"]
            step = w.steps[min(s["index"], len(w.steps) - 1)]
            where = ("the workout was done" if s["finished"] else
                     f"step {s['index'] + 1}/{len(w.steps)} \"{step.name}\""
                     + (f", {mmss(max(0, step.seconds - s['in_step']))} left" if step.seconds else ""))
            text = f"Your ride \"{w.name}\" from {started} stopped {ago} min ago, {ride}, at {where}."
        else:
            text = f"Your {snap.get('mode', 'ERG')} ride from {started} stopped {ago} min ago, {ride}."
        box = QMessageBox(self)
        box.setWindowTitle("Resume ride")
        box.setIcon(QMessageBox.Question)
        box.setText(text)
        box.setInformativeText("Where do you want to resume? It all goes into the same recording.")
        opts = []
        if w:
            opts = [("Where it stopped", "stopped"), ("Start of that step", "step"), ("Start over", "start")]
        else:
            opts = [("Continue ride", "stopped")]
        buttons = {}
        for i, (label, where) in enumerate(opts):
            b = box.addButton(label, QMessageBox.AcceptRole)
            buttons[b] = where
            if i == 0:
                box.setDefaultButton(b)
        b_discard = box.addButton("Discard ride", QMessageBox.DestructiveRole)
        b_later = box.addButton("Not now", QMessageBox.RejectRole)
        box.setEscapeButton(b_later)
        box.exec()
        clicked = box.clickedButton()
        if clicked is b_discard:
            if QMessageBox.question(self, "Discard ride", "Delete the interrupted ride? "
                                    "This can't be undone.") == QMessageBox.Yes:
                resume.discard(snap)
                resume.clear(PR.DATA)
                log.info("interrupted ride discarded")
            return
        if clicked not in buttons:
            return                                  # asked again at the next start (within 1 h)
        self.workout = w
        self._profile_key = None
        mode = snap.get("mode", ERG)
        for b in self.modes.buttons():
            b.setChecked(b.text() == mode)
        self.mode = mode
        if not w and snap.get("manual_target"):
            self.sp_target.blockSignals(True)
            self.sp_target.setValue(int(snap["manual_target"]))
            self.sp_target.blockSignals(False)
        self._resume = (snap, buttons[clicked])
        self.b_start.setText("Resume ride")

    def _save_stale_snapshot(self, snap=None, tell=False):
        snap = snap or resume.load(PR.DATA)
        if not snap:
            return
        try:
            fit = resume.salvage(snap)
        except Exception:
            log.exception("saving an interrupted ride")
            fit = None
        resume.clear(PR.DATA)
        if tell and fit:
            notice(self, "Interrupted ride saved", "A ride that stopped unexpectedly more than an hour "
                   f"ago was saved as it was:\n{fit}")

    # ================================================================== PiP
    def toggle_pip(self):
        if self.pip is not None:
            self.pip.close()
            return
        self.pip = PipWindow(self)
        self.pip.closed.connect(self._pip_closed)
        self._update_pip()
        self.pip.show()
        self.pip.raise_()
        self.pip.activateWindow()
        self.showMinimized()

    def _pip_closed(self):
        self.pip = None
        if not self._closing:
            self.showNormal()
            self.raise_()
            self.activateWindow()

    def _update_pip(self):
        if self.pip is None:
            return
        e = self.engine
        if e:
            L = e.live
            watts, hr, cad, paused = self._avg_now, L.hr, L.cadence, e.paused
            p = e.player
            elapsed = e.ride_t if not p else (None if p.finished else p.in_step)
        else:
            _p, _t, cad, hr = self._live_without_engine()
            watts, paused, elapsed = self._avg_now, False, None
            p = Player(self.workout, self.user["ftp"], self.user.zone_watts) if self.workout else None
        z = zone_of(watts, self.user["ftp"], self.user["zones"])
        left = frac = fill = None
        if p and not p.finished and p.step:
            ww = p.watts()
            zt = zone_of(ww[0] if ww else None, p.ftp, self.user["zones"])
            fill = ZONE_COLORS[zt] if zt is not None else "#8d9098"
            if p.step.seconds:
                left = p.left
                frac = 1 - (p.left or 0) / p.step.seconds
        self.pip.refresh(watts, ZONE_COLORS[z] if z is not None else None, hr, cad, elapsed, left,
                         frac, fill, paused)

    def do(self, action: str):
        if action == "pip":
            self.toggle_pip()
            return
        e = self.engine
        if action == "pause":
            if e:
                e.toggle_pause()
                self.b_pause.setText("Resume" if e.paused else "Pause")
            return
        if e is None:
            if action in ("plus", "minus") and not self.workout:
                self.sp_target.setValue(self.sp_target.value() + (5 if action == "plus" else -5))
            return
        {"plus": e.plus, "minus": e.minus, "next_step": e.next_step, "prev_step": e.prev_step,
         "strict": e.toggle_strict, "window_unit": e.window_unit,
         "window_narrower": lambda: e.window_step(-1),
         "window_wider": lambda: e.window_step(+1)}.get(action, lambda: None)()
        if action in ("plus", "minus") and not e.player and e.mode == ERG:
            self.sp_target.blockSignals(True)
            self.sp_target.setValue(int(e.manual_target))
            self.sp_target.blockSignals(False)

    # ================================================================== keys inside the window
    def keyPressEvent(self, ev):
        if self.focusWidget() is self.sp_target and ev.key() not in (Qt.Key_PageUp, Qt.Key_PageDown):
            return super().keyPressEvent(ev)
        names = {ev.text(), ev.text().upper(), QKeySequence(ev.key()).toString()}
        for act, keys in self.settings["keys"].items():
            if names & set(keys):
                self.do(act)
                return
        super().keyPressEvent(ev)

    # ================================================================== refresh
    def _tick(self):
        e = self.engine
        if e:
            e.tick()
        self._update_numbers()
        self._update_pip()
        self._update_header()
        self._update_graph()
        self._status()

    def _live_without_engine(self):
        tr, pm, hrm = self.devs.trainer, self.devs.pedals, self.devs.hrm
        return (pm.power_w if pm and pm.fresh else None, tr.power_w if tr and tr.fresh else None,
                (pm.cadence if pm and pm.fresh else None) or (tr.cadence if tr else None),
                hrm.bpm if hrm and hrm.fresh else None)

    def _avg5(self, value):
        now = time.monotonic()
        if value is not None:
            self._pw.append((now, float(value)))
        while self._pw and now - self._pw[0][0] > 5.0:
            self._pw.popleft()
        return sum(v for _, v in self._pw) / len(self._pw) if self._pw else None

    @staticmethod
    def _sub(target_html, trainer):
        return (f"{target_html}&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;<span style='color:{GREY}'>Trainer</span> "
                f"<span style='color:{C_TRAINER}'>{fmt(trainer)} W</span>")

    def _update_progress(self, p, riding):
        bar = self.pb_step
        if p is None:
            bar.setVisible(False)
            return
        bar.setVisible(True)
        ww = None if p.finished else p.watts()
        z = zone_of(ww[0] if ww else None, p.ftp, self.user["zones"])
        col = ZONE_COLORS[z] if z is not None else "#1f4f80"
        if bar.property("zone") != col:
            bar.setProperty("zone", col)
            bar.setStyleSheet(f"QProgressBar#stepBar::chunk {{ background: {col}; }}")
            bar.setToolTip(ZONE_NAMES[z] if z is not None else "")
        if p.finished:
            bar.setValue(1000)
            bar.setFormat("Workout done")
        elif p.step.seconds:
            done = 1 - (p.left or 0) / p.step.seconds
            bar.setValue(int(max(0.0, min(1.0, done)) * 1000))
            bar.setFormat(f"{p.step.name}  ·  {mmss(p.left)} left" if riding else
                          f"{p.step.name}  ·  {mmss(p.step.seconds)}  ·  press Start ride")
        else:
            bar.setValue(0)
            bar.setFormat(f"{p.step.name}  ·  open step, press Next to go on")

    def _update_numbers(self):
        e = self.engine
        if e is None:
            p, t, cad, hr = self._live_without_engine()
            avg = self._avg_now = self._avg5(p)
            tgt = (f"<span style='color:{GREY}'>Target</span> {self.sp_target.value()} W"
                   if not self.workout and self.mode == ERG else
                   f"<span style='color:{GREY}'>press Start ride</span>")
            self.t_power.set(fmt(avg), self._sub(tgt, t))
            self.t_cad.set(fmt(cad), "rpm")
            self.t_hr.set(fmt(hr), "bpm")
            self.l_info.setText("")
            last = getattr(self, "_finished_engine", None)      # keep the last ride's NP on screen
            self.t_power.set_np(last.live.np_lap if last else None, last.live.np_ride if last else None,
                                bool(self.workout))
            self._update_progress(Player(self.workout, self.user["ftp"], self.user.zone_watts)
                                  if self.workout else None, False)
            return
        L = e.live
        avg = self._avg_now = self._avg5(L.pedals if L.pedals is not None else L.trainer)
        state = None if L.in_window is None else ("ok" if L.in_window else "out")
        if e.mode == SLOPE:
            tgt = f"<span style='color:{GREY}'>Slope</span> {e.grade:+.1f} %"
        elif L.target is None:
            tgt = f"<span style='color:{GREY}'>Free ride</span>"
        else:
            inten = f" · {e.player.intensity * 100:.0f} %" if e.player else ""
            tgt = (f"<span style='color:{GREY}'>Target</span> {L.target:.0f} W "
                   f"<span style='color:{GREY}'>{html.escape(L.window_label)}{inten}</span>")
        self.t_power.set(fmt(avg), self._sub(tgt, L.trainer), state)
        self.t_power.set_np(L.np_lap, L.np_ride, e.player is not None)
        self.t_cad.set(fmt(L.cadence), "rpm")
        self.t_hr.set(fmt(L.hr), "bpm")
        p = e.player
        self._update_progress(p, True)
        parts = []
        if p and not p.finished:
            nx = p.next_step
            if nx:
                ww = p.watts(nx)
                parts.append(f"next: {mmss(nx.seconds) if nx.seconds else 'open'} @ "
                             f"{fmt(ww[0]) + ' W' if ww else 'free'}")
        if e.mode == ERG and e.pm is not None:
            parts.append(f"match {L.offset:+.1f} W")
        parts.append(L.control)
        if L.tx_failed:
            parts.append(f"{L.tx_failed} trainer commands failed")
        parts += L.messages
        if p and p.step and p.step.notes:
            parts.append(p.step.notes)
        self.l_info.setText("     ".join(parts))

    def _update_header(self):
        e = self.engine
        w = e.player.w if e and e.player else self.workout
        self.l_workout.setText(w.name if w else ("Manual ERG" if self.mode == ERG else self.mode.title()))
        if e and e.player:
            p = e.player
            self.l_step.setText("Workout done" if p.finished else
                                f"Step {p.index + 1}/{len(p.w.steps)}  \"{p.step.name}\"")
            self.l_time.setText(f"{mmss(e.ride_t)} / {mmss(p.w.total_seconds)}")
        elif e:
            self.l_step.setText("")
            self.l_time.setText(mmss(e.ride_t))
        else:
            self.l_step.setText(f"{len(w.steps)} steps, {mmss(w.total_seconds)}" if w else "")
            self.l_time.setText("")

    def _update_graph(self):
        e = self.engine or getattr(self, "_finished_engine", None)
        player = e.player if e else (Player(self.workout, self.user["ftp"], self.user.zone_watts)
                                     if self.workout else None)
        if player:
            key = (id(player.w), player.intensity, player.ftp)
            if key != self._profile_key:
                self._profile_key = key
                nan = float("nan")
                xs, t, gx, gy = [], [], [], []
                bx0, bx1, by0, by1, brushes, fills = [], [], [], [], [], []
                prof = list(player.profile())
                prev = None
                for i, (s0, s1, tg, l, h) in enumerate(prof):
                    if tg is None:               # no target: dashed join to the next step
                        xs.append(s0); t.append(nan)
                        nxt = next((q[2] for q in prof[i + 1:] if q[2] is not None), None)
                        lvl = prev if prev is not None else nxt
                        if lvl is not None:
                            gx += [s0, s1]; gy += [lvl, lvl]
                            if nxt is not None:
                                gx.append(s1); gy.append(nxt)
                            gx.append(s1); gy.append(nan)
                        continue
                    xs += [s0, s1]               # consecutive steps join with a vertical line
                    t += [tg, tg]
                    prev = tg
                    if tg is not None:
                        if not (self.user["window"].get("from_file", True)) or h - l < 2:
                            hw = tg * self.user["window"]["pct"] / 100 \
                                if self.user["window"]["mode"] == "pct" else self.user["window"]["w"]
                            l, h = tg - hw, tg + hw
                        bx0.append(s0); bx1.append(s1); by0.append(l); by1.append(h)
                        z = zone_of(tg, player.ftp, self.user["zones"])
                        c = pg.mkColor(ZONE_COLORS[z])
                        c.setAlpha(110)
                        brushes.append(pg.mkBrush(c))
                        c = pg.mkColor(ZONE_COLORS[z])
                        c.setAlpha(42)
                        fills.append(pg.mkBrush(c))
                self.c_target.setData(xs, t, connect="finite")
                self.c_target_gap.setData(gx, gy, connect="finite")
                tgs = [q[2] for q in prof if q[2] is not None]
                if tgs:
                    self._y_base = (max(0.0, 0.5 * min(tgs)), max(by1 or tgs) * 1.12)
                for it in self.band:
                    self.plot.removeItem(it)
                self.band = [pg.BarGraphItem(x0=bx0, x1=bx1, y0=[0.0] * len(by0), y1=by0,
                                             brushes=fills, pen=pg.mkPen(None)),
                             pg.BarGraphItem(x0=bx0, x1=bx1, y0=by0, y1=by1,
                                             brushes=brushes, pen=pg.mkPen(None))]
                for it in self.band:
                    it.setZValue(-10)
                    self.plot.addItem(it)
                self.plot.setXRange(0, prof[-1][1] if prof else 60, padding=0.01)
        elif self._profile_key is not None:
            self._profile_key = None
            self.c_target_gap.setData([], [])
            for it in self.band:
                self.plot.removeItem(it)
            self.band = []
        if not player:
            self._y_base = (0.0, max(300.0, self.user["ftp"] * 1.3))
        h = e.history if e else []
        y0, y1 = self._y_base
        if h:
            xs = [s.x for s in h]
            nan = float("nan")
            for curve, key in ((self.c_trainer, "trainer"), (self.c_hr, "hr"), (self.c_cad, "cadence")):
                ys = [getattr(s, key) if getattr(s, key) is not None else nan for s in h]
                curve.setData(*_broken(xs, ys), connect="finite")
            # pedals: a dropout (no reading, or 0 W while the trainer feels effort) is a gap
            raw = [nan if s.pedals is None or (s.pedals <= 0 and (s.trainer or 0) > 30) else s.pedals
                   for s in h]
            self.c_pedals_raw.setData(*_broken(xs, raw), connect="finite")
            avg = _avg_line(xs, raw)
            self.c_pedals.setData(*_broken(xs, avg), connect="finite")
            seen = [a for a in avg if a == a]
            if seen:                             # widen only if the ride goes outside the plan
                y0, y1 = min(y0, min(seen) - 10), max(y1, max(seen) + 10)
            if not player:
                tg = [s.target if s.target is not None else nan for s in h]
                self.c_target.setData(*_broken(xs, tg), connect="finite")
                self.plot.setXRange(max(0, xs[-1] - 1200), max(60, xs[-1] + 30), padding=0)
        else:
            for c in (self.c_pedals, self.c_pedals_raw, self.c_trainer, self.c_hr, self.c_cad):
                c.setData([], [])
            if not player:
                self.c_target.setData([], [])
        self.cursor.setVisible(self.engine is not None)
        self.cursor2.setVisible(self.engine is not None)
        self.plot.setYRange(max(0.0, y0), y1, padding=0)
        if not player and not h:
            self.plot.setXRange(0, 3600, padding=0)
            self.plot2.setYRange(40, 200, padding=0)
        else:
            self.plot2.enableAutoRange(axis="y")
        if self.engine:
            x = self.engine.graph_x()
            self.cursor.setValue(x)
            self.cursor2.setValue(x)
            w = self.engine.live.window
            show = bool(w and not player and w[1] > w[0])
            self.live_band.setVisible(show)
            if show:
                self.live_band.setRegion(w)
        else:
            self.live_band.setVisible(False)

    # ================================================================== misc
    def _settings(self):
        remotes = self.hotkeys.list_keyboards() if self.hotkeys else []
        if SettingsDialog(self.settings, remotes, self).exec():
            if self.hotkeys:
                self.hotkeys.configure(self.settings)
            if self.pip is not None:
                self.pip.set_style(self.settings["pip"]["style"])

    def _open_recordings(self):
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.user.recordings(PR.DATA))))

    def closeEvent(self, ev):
        if self._closing:
            ev.ignore()
            return
        self._discard_on_quit = False
        if self.engine:
            choice = self._ask_save("Quit", "A ride is running.", quitting=True)
            if choice is None:
                ev.ignore()
                return
            self._discard_on_quit = choice == "discard"
        ev.ignore()
        self._closing = True
        if self.pip is not None:
            self.pip.close()
        if self._devwin is not None:
            self._devwin.close()
        # last resort: whatever hangs while saving / disconnecting, quit after 20 s
        QTimer.singleShot(20000, lambda: self.on_quit and self.on_quit())
        self._shutdown()

    @asyncSlot()
    async def _shutdown(self):
        """Save, disconnect (with time limits) and quit - whatever goes wrong on the way."""
        from PySide6.QtWidgets import QApplication
        self.setWindowTitle(self.windowTitle() + "  - closing...")
        self.l_status.setText("Saving and disconnecting...")
        try:
            self.timer.stop()
            if self.engine:
                e, self.engine = self.engine, None
                try:
                    await asyncio.wait_for(e.discard() if self._discard_on_quit else e.finish(), 10)
                except Exception:
                    log.exception("finishing the ride on quit")
            if self.hotkeys:
                self.hotkeys.activate(False)
            self.settings.save()
            try:
                await asyncio.wait_for(self.devs.close(), 6)
            except Exception:
                log.warning("devices didn't close in time")
        finally:
            self.hide()
            if self.on_quit:
                self.on_quit()
            else:
                QApplication.instance().quit()
