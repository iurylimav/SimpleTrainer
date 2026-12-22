"""One window for all devices: Trainer, Pedals and Heart Rate boxes fed by one shared scan."""
from __future__ import annotations

import asyncio
import html
import logging
import time

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (QCheckBox, QDialog, QFrame, QGridLayout, QHBoxLayout, QLabel,
                               QListWidget, QListWidgetItem, QPushButton, QVBoxLayout)
from qasync import asyncSlot

from trainercal import links as L
from . import devices as DV

log = logging.getLogger("simpletrainer")

GREEN, AMBER, GREY = "#b5f2b5", "#fbb315", "#9c9c9c"
TITLES = {"trainer": "TRAINER", "pedals": "PEDALS", "hrm": "HEART RATE"}
SCAN_S = 25.0


class DeviceBox(QFrame):
    def __init__(self, slot, win: DevicesWindow):
        super().__init__()
        self.slot, self.win = slot, win
        self.setObjectName("tile")
        self.setStyleSheet("QLabel { background: transparent; }")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 8, 10, 10)
        lay.setSpacing(6)
        t = QLabel(TITLES[slot])
        t.setObjectName("tileTitle")
        lay.addWidget(t)
        self.state = QLabel("")
        self.state.setTextFormat(Qt.RichText)
        self.state.setWordWrap(True)
        lay.addWidget(self.state)
        self.list = QListWidget()
        self.list.setMinimumHeight(130)
        self.list.itemDoubleClicked.connect(lambda *_: self.win.use_selected(self.slot))
        lay.addWidget(self.list, 1)
        hint = QLabel(DV.HINTS[slot])
        hint.setStyleSheet(f"color:{GREY}")
        lay.addWidget(hint)
        row = QHBoxLayout()
        self.b_off = QPushButton("No strap" if slot == "hrm" else "Disconnect")
        self.b_off.clicked.connect(lambda: self.win.disconnect(self.slot))
        self.b_use = QPushButton("Use selected")
        self.b_use.clicked.connect(lambda: self.win.use_selected(self.slot))
        row.addWidget(self.b_off)
        row.addStretch(1)
        row.addWidget(self.b_use)
        lay.addLayout(row)
        self.items: dict[str, QListWidgetItem] = {}     # key (address / ant id) -> row
        self.saved_key = None

    def put(self, key, label, choice, rssi=None, top=False):
        it = self.items.get(key)
        if it is None:
            it = QListWidgetItem()
            self.items[key] = it
            if top:
                self.list.insertItem(0, it)
            else:
                self.list.addItem(it)
        it.setText(label)
        it.setData(Qt.UserRole, choice)
        it.setData(Qt.UserRole + 1, 1000 if top else (rssi if rssi is not None else -200))
        self._order()
        if self.list.currentItem() is None:
            self.list.setCurrentRow(0)

    def _order(self):
        """Saved / connected device first, then strongest signal first."""
        n = self.list.count()
        rank = [self.list.item(i).data(Qt.UserRole + 1) for i in range(n)]
        if rank == sorted(rank, reverse=True):
            return
        cur = self.list.currentItem()
        rows = sorted((self.list.takeItem(0) for _ in range(n)),
                      key=lambda i: -i.data(Qt.UserRole + 1))
        for r in rows:
            self.list.addItem(r)
        if cur is not None:
            self.list.setCurrentItem(cur)

    def drop(self, key):
        it = self.items.pop(key, None)
        if it is not None:
            self.list.takeItem(self.list.row(it))


class DevicesWindow(QDialog):
    """Non-modal. Scans once for all three kinds; saved devices connect as soon as heard."""

    def __init__(self, main):
        super().__init__(main)
        self.main, self.devs = main, main.devs
        self.setWindowTitle(f"Devices  ·  {main.user.name}")
        self.setMinimumSize(860, 380)
        v = QVBoxLayout(self)
        top = QHBoxLayout()
        self.l_scan = QLabel("")
        self.l_scan.setStyleSheet(f"color:{GREY}")
        top.addStretch(1)
        top.addWidget(self.l_scan)
        v.addLayout(top)
        g = QGridLayout()
        self.boxes = {s: DeviceBox(s, self) for s in DV.SLOTS}
        for i, s in enumerate(DV.SLOTS):
            g.addWidget(self.boxes[s], 0, i)
            g.setColumnStretch(i, 1)
        v.addLayout(g, 1)
        bot = QHBoxLayout()
        self.cb_ant = QCheckBox("Also search ANT+ (USB stick)")
        bot.addWidget(self.cb_ant)
        bot.addStretch(1)
        self.b_scan = QPushButton("Scan again")
        self.b_scan.clicked.connect(self.scan)
        done = QPushButton("Done")
        done.setObjectName("primary")
        done.clicked.connect(self.close)
        bot.addWidget(self.b_scan)
        bot.addWidget(done)
        v.addLayout(bot)
        self._scanning = False
        self._stop = None
        self._tried: dict[str, float] = {}
        self._tasks: set = set()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh)
        self.timer.start(300)

    # ------------------------------------------------------------------ display
    def showEvent(self, e):
        super().showEvent(e)
        self.refresh()
        if not self._scanning:
            QTimer.singleShot(50, self.scan)

    def closeEvent(self, e):
        if self._stop:
            self._stop.set()
        super().closeEvent(e)

    def refresh(self):
        for slot, box in self.boxes.items():
            st = self.devs.status[slot]
            cfg = self.devs.saved(slot)
            name = html.escape(cfg.get("name") or self.devs.describe(slot) or "")
            if st in ("ok", "demo"):
                txt = f"<span style='color:{GREEN}'>Connected: {name or st}</span>"
            elif self.devs.busy(slot) or st.startswith("connecting"):
                txt = f"<span style='color:{AMBER}'>Connecting to {name or 'it'}...</span>"
            elif st.startswith("failed"):
                txt = f"<span style='color:{AMBER}'>{html.escape(st[8:].split(' - ')[0])}</span>"
            elif st == "none chosen":
                txt = f"<span style='color:{GREY}'>No strap chosen</span>"
            elif cfg.get("address") or cfg.get("ant_id"):
                txt = f"<span style='color:{GREY}'>{name or 'Saved device'} not heard yet</span>"
            else:
                txt = f"<span style='color:{GREY}'>Nothing chosen: pick one below</span>"
            box.state.setText(txt)
            box.setProperty("state", "ok" if st in ("ok", "demo") else "")
            box.style().unpolish(box)
            box.style().polish(box)
            # the connected (or saved) device always heads the list: connected devices go quiet
            key = cfg.get("address") or (f"ant{cfg.get('ant_id')}" if cfg.get("ant_id") else None)
            if box.saved_key and box.saved_key != key:   # another device was chosen
                box.drop(box.saved_key)
            box.saved_key = key
            if key:
                up = st in ("ok", "demo")
                it = box.items.get(key)
                old = it.data(Qt.UserRole) if it is not None else {}
                if it is None or up or old.get("current"):
                    box.put(key, f"{cfg.get('name') or key}    ·  {'connected' if up else 'saved'}",
                            dict(cfg, current=up, device=old.get("device")), top=True)
            box.b_off.setEnabled(slot == "hrm" or st in ("ok", "demo"))

    # ------------------------------------------------------------------ scanning
    def _found(self, d):
        for slot in DV.kinds_of(d):
            box = self.boxes[slot]
            if self.devs.is_saved(slot, d):
                box.put(d["address"], f"{d['name'] or d['address']}    ·  saved  {d['rssi']} dBm",
                        dict(self.devs.saved(slot), device=d["device"]), top=True)
                self._auto(slot, d["device"])
                continue
            box.put(d["address"], f"{d['name'] or '(no name)'}    {d['rssi']} dBm",
                    {"via": "ble", "address": d["address"], "ant_id": None,
                     "name": d["name"] or d["address"], "device": d["device"]}, rssi=d["rssi"])

    def _auto(self, slot, dev):
        """A saved device was heard and isn't up: connect it now (at most every 8 s)."""
        if self.devs.is_up(slot) or self.devs.busy(slot) or self.devs.demo:
            return
        if time.monotonic() - self._tried.get(slot, 0) < 8:
            return
        self._tried[slot] = time.monotonic()
        self._spawn(self._connect(slot, dev))

    def _spawn(self, coro):
        t = asyncio.ensure_future(coro)
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)

    async def _connect(self, slot, dev=None, force=False):
        try:
            await self.devs.ensure(slot, dev, force=force)
        except Exception as e:
            log.warning("%s: %s", slot, e)
        self.main._status()

    @asyncSlot()
    async def scan(self):
        if self._scanning or self.devs.demo:
            if self.devs.demo:
                self.l_scan.setText("Demo devices")
            return
        self._scanning = True
        self.b_scan.setEnabled(False)
        self._stop = asyncio.Event()
        t0 = time.monotonic()
        tick = QTimer(self)
        tick.timeout.connect(lambda: self.l_scan.setText(
            f"Scanning Bluetooth...  {max(0, SCAN_S - (time.monotonic() - t0)):.0f} s"))
        tick.start(500)
        try:
            jobs = [L.ble_watch(self._found, SCAN_S, self._stop)]
            if self.cb_ant.isChecked():
                jobs.append(self._ant())
            res = await asyncio.gather(*jobs, return_exceptions=True)
            for r in res:
                if isinstance(r, Exception):
                    log.warning("scan failed: %s", r)
        finally:
            tick.stop()
            self._scanning = False
            self.b_scan.setEnabled(True)
            self.l_scan.setText("Scan finished: press Scan again to look once more")

    async def _ant(self):
        kinds = {"FE-C trainer": "trainer", "power meter": "pedals", "heart rate": "hrm"}
        for d in await L.ant_scan(SCAN_S - 4):
            slot = kinds.get(d["type"])
            if slot:
                extra = f"  {d.get('manufacturer', '')}".rstrip()
                self.boxes[slot].put(f"ant{d['device_number']}",
                                     f"ANT+ #{d['device_number']}{extra}",
                                     {"via": "ant", "address": None, "ant_id": d["device_number"],
                                      "name": f"ANT+ #{d['device_number']}"}, rssi=-100)

    # ------------------------------------------------------------------ actions
    def use_selected(self, slot):
        it = self.boxes[slot].list.currentItem()
        if it is None:
            return
        d = it.data(Qt.UserRole)
        if d.get("current"):
            return
        if self.main.engine:
            self.main.notice_ride_busy()
            return
        dev = d.get("device")
        choice = {k: d.get(k) for k in ("via", "address", "ant_id", "name")}
        if slot == "trainer":
            self.devs.remember_trainer(choice)
        else:
            self.main.user[slot] = choice
            self.main.user.save()
        self._tried[slot] = time.monotonic()
        self._spawn(self._connect(slot, dev, force=True))

    def disconnect(self, slot):
        if self.main.engine:
            self.main.notice_ride_busy()
            return
        if slot == "hrm":
            self.main.user["hrm"] = {"via": "ble", "address": None, "ant_id": None, "name": None}
            self.main.user.save()
            self.boxes["hrm"].list.clear()
            self.boxes["hrm"].items.clear()
        self._spawn(self._off(slot))

    async def _off(self, slot):
        await self.devs.disconnect(slot, "none chosen" if slot == "hrm" else "not connected")
        self.main._status()
