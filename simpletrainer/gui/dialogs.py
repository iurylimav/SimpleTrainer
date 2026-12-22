"""Dialogs: who's riding, rider settings, app settings."""
from __future__ import annotations

import sys
from datetime import datetime

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox,
                               QFormLayout, QGridLayout, QHBoxLayout, QLabel, QLineEdit,
                               QListWidget, QListWidgetItem, QMessageBox, QPushButton,
                               QSpinBox, QVBoxLayout)

from .. import profiles as PR


def _ago(iso):
    if not iso:
        return "never"
    try:
        d = (datetime.now() - datetime.fromisoformat(iso)).days
    except ValueError:
        return "?"
    return "today" if d <= 0 else "yesterday" if d == 1 else f"{d} d ago"


# ====================================================================== who's riding
class RiderDialog(QDialog):
    def __init__(self, users: PR.Users, settings: PR.Settings, parent=None):
        super().__init__(parent)
        self.users, self.settings = users, settings
        self.setWindowTitle("Who's riding?")
        self.setMinimumWidth(460)
        lay = QVBoxLayout(self)
        title = QLabel("Who's riding?")
        title.setObjectName("dialogTitle")
        lay.addWidget(title)
        self.list = QListWidget()
        self.list.itemDoubleClicked.connect(self.accept)
        lay.addWidget(self.list)
        self.demo = QCheckBox("Demo mode (simulated trainer, pedals and strap: no bike needed)")
        lay.addWidget(self.demo)
        row = QHBoxLayout()
        for text, fn in (("Add rider", self._add), ("Edit", self._edit), ("Delete", self._delete)):
            b = QPushButton(text)
            b.clicked.connect(fn)
            row.addWidget(b)
        row.addStretch(1)
        self.start = QPushButton("Start")
        self.start.setDefault(True)
        self.start.setObjectName("primary")
        self.start.clicked.connect(self.accept)
        row.addWidget(self.start)
        lay.addLayout(row)
        self._fill()

    def _fill(self, select=None):
        self.list.clear()
        select = select or self.settings["last_user"]
        for u in self.users.list():
            it = QListWidgetItem(f"{u.name}     FTP {u['ftp']} W     last ride: {_ago(u['last_ride'])}")
            it.setData(Qt.UserRole, u.name)
            self.list.addItem(it)
            if u.name == select:
                self.list.setCurrentItem(it)
        if self.list.currentRow() < 0 and self.list.count():
            self.list.setCurrentRow(0)
        self.start.setEnabled(self.list.count() > 0)

    def selected(self):
        it = self.list.currentItem()
        return self.users.get(it.data(Qt.UserRole)) if it else None

    def _add(self):
        dlg = UserDialog(None, self.users, self)
        if dlg.exec():
            self._fill(dlg.user.name)

    def _edit(self):
        u = self.selected()
        if u:
            dlg = UserDialog(u, self.users, self)
            if dlg.exec():
                self._fill(dlg.user.name)

    def _delete(self):
        u = self.selected()
        if u and QMessageBox.question(self, "Delete rider",
                                      f"Delete {u.name}? Their recordings are kept.") \
                == QMessageBox.Yes:
            self.users.delete(u)
            self._fill()


# ====================================================================== rider settings
class UserDialog(QDialog):
    def __init__(self, user, users: PR.Users, parent=None):
        super().__init__(parent)
        self.user, self.users = user, users
        self.setWindowTitle("Rider" if user else "Add rider")
        f = QFormLayout(self)
        d = user.data if user else PR.USER_DEFAULTS
        self.name = QLineEdit(d["name"])
        self.ftp = QSpinBox(); self.ftp.setRange(50, 600); self.ftp.setValue(int(d["ftp"]))
        self.ftp.setSuffix(" W")
        self.weight = QDoubleSpinBox(); self.weight.setRange(30, 200); self.weight.setValue(d["weight_kg"])
        self.weight.setSuffix(" kg")
        self.bike = QDoubleSpinBox(); self.bike.setRange(3, 30); self.bike.setValue(d["bike_kg"])
        self.bike.setSuffix(" kg")
        self.zones = QLineEdit(", ".join(str(z) for z in d["zones"][:6]))
        self.zones.setToolTip("Upper bound of zones 1-6 in % FTP (zone 7 is everything above)")
        self.wmode = QComboBox(); self.wmode.addItems(["% of target", "fixed watts"])
        self.wmode.setCurrentIndex(0 if d["window"]["mode"] == "pct" else 1)
        self.wpct = QDoubleSpinBox(); self.wpct.setRange(0, 50); self.wpct.setValue(d["window"]["pct"])
        self.wpct.setSuffix(" %")
        self.ww = QDoubleSpinBox(); self.ww.setRange(0, 100); self.ww.setValue(d["window"]["w"])
        self.ww.setSuffix(" W")
        self.wfile = QCheckBox("Use the workout file's range as the window")
        self.wfile.setChecked(d["window"].get("from_file", True))
        self.free = QDoubleSpinBox(); self.free.setRange(0, 100); self.free.setSuffix(" %")
        self.free.setValue(d["free_ride_resistance"])
        st = d["steps"]
        self.st_w = QSpinBox(); self.st_w.setRange(1, 50); self.st_w.setValue(st["target_w"]); self.st_w.setSuffix(" W")
        self.st_i = QSpinBox(); self.st_i.setRange(1, 10); self.st_i.setValue(st["intensity_pct"]); self.st_i.setSuffix(" %")
        self.st_s = QDoubleSpinBox(); self.st_s.setRange(0.1, 5); self.st_s.setSingleStep(0.1)
        self.st_s.setValue(st["slope_pct"]); self.st_s.setSuffix(" %")
        lc = d["low_cadence"]
        self.lc_on = QCheckBox("Switch ERG to fixed resistance when cadence drops")
        self.lc_on.setToolTip("Avoids the ERG \"spiral of death\": at low cadence ERG makes it ever "
                              "harder to turn the pedals. Back to the target with a 10 s ramp.")
        self.lc_on.setChecked(lc["enabled"])
        self.lc_rpm = QSpinBox(); self.lc_rpm.setRange(20, 90); self.lc_rpm.setValue(int(lc["rpm"]))
        self.lc_rpm.setSuffix(" rpm")
        self.lc_s = QSpinBox(); self.lc_s.setRange(1, 15); self.lc_s.setValue(int(lc["seconds"]))
        self.lc_s.setSuffix(" s")
        self.lc_res = QDoubleSpinBox(); self.lc_res.setRange(0, 60); self.lc_res.setDecimals(0)
        self.lc_res.setValue(lc["resistance"]); self.lc_res.setSuffix(" %")
        for label, w in (("Name", self.name), ("FTP", self.ftp), ("Rider weight", self.weight),
                         ("Bike weight", self.bike), ("Zones 1-6 (% FTP)", self.zones),
                         ("Tolerance window", self.wmode), ("  window %", self.wpct),
                         ("  window W", self.ww), ("", self.wfile),
                         ("Free ride resistance", self.free), ("+/- in manual ERG", self.st_w),
                         ("+/- in a workout", self.st_i), ("+/- in slope mode", self.st_s),
                         ("Low cadence", self.lc_on), ("  below", self.lc_rpm), ("  for", self.lc_s),
                         ("  fixed resistance", self.lc_res)):
            f.addRow(label, w)
        if user:
            p, h = user["pedals"], user["hrm"]
            f.addRow("Pedals", QLabel(p.get("name") or "chosen at first connection"))
            f.addRow("Heart-rate strap", QLabel(h.get("name") or "none (pick one in the ride window)"))
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(self._ok)
        bb.rejected.connect(self.reject)
        f.addRow(bb)

    def _ok(self):
        try:
            zones = [float(z) for z in self.zones.text().replace(";", ",").split(",") if z.strip()]
            if len(zones) != 6 or zones != sorted(zones):
                raise ValueError
        except ValueError:
            QMessageBox.warning(self, "Zones", "Enter 6 increasing numbers, e.g. 55, 75, 90, 105, 120, 150.")
            return
        fields = dict(ftp=self.ftp.value(), weight_kg=self.weight.value(), bike_kg=self.bike.value(),
                      zones=zones + [999],
                      window={"mode": "pct" if self.wmode.currentIndex() == 0 else "w",
                              "pct": self.wpct.value(), "w": self.ww.value(),
                              "from_file": self.wfile.isChecked()},
                      free_ride_resistance=self.free.value(),
                      steps={"target_w": self.st_w.value(), "intensity_pct": self.st_i.value(),
                             "slope_pct": self.st_s.value()},
                      low_cadence={"enabled": self.lc_on.isChecked(), "rpm": self.lc_rpm.value(),
                                   "seconds": self.lc_s.value(), "resistance": self.lc_res.value()})
        try:
            if self.user is None:
                self.user = self.users.create(self.name.text(), **fields)
            else:
                for k, v in fields.items():
                    self.user[k] = v
                if self.name.text().strip() != self.user.name:
                    self.users.rename(self.user, self.name.text())
                self.user.save()
        except ValueError as e:
            QMessageBox.warning(self, "Rider", str(e))
            return
        self.accept()


# ====================================================================== device picker
# ====================================================================== app settings
ACTION_NAMES = {"plus": "+ (target / intensity / slope)", "minus": "- (target / intensity / slope)",
                "window_narrower": "Window narrower", "window_wider": "Window wider",
                "window_unit": "Window % <-> W", "next_step": "Next step",
                "prev_step": "Previous step", "pause": "Pause / resume", "strict": "Strict ERG",
                "pip": "PiP window (open / close)"}


class SettingsDialog(QDialog):
    def __init__(self, settings: PR.Settings, remotes: list[dict], parent=None):
        super().__init__(parent)
        self.settings = settings
        self.setWindowTitle("Settings")
        lay = QVBoxLayout(self)
        g = QGridLayout()
        g.addWidget(QLabel("<b>Keys</b> (several keys per action: separate with commas)"), 0, 0, 1, 2)
        self.key_edits = {}
        for i, (act, label) in enumerate(ACTION_NAMES.items(), 1):
            e = QLineEdit(", ".join(settings["keys"].get(act, [])))
            self.key_edits[act] = e
            g.addWidget(QLabel(label), i, 0)
            g.addWidget(e, i, 1)
        lay.addLayout(g)
        self.global_keys = QCheckBox("Keys work while other windows are in front (during a ride)")
        self.global_keys.setChecked(settings["global_hotkeys"])
        lay.addWidget(self.global_keys)
        f = QFormLayout()
        win = sys.platform == "win32"
        self.global_keys.setVisible(win)
        self.remote = QComboBox()
        self.remote.addItem("Any keyboard (uses Ctrl+Alt + key outside this window)", None)
        for r in remotes:
            self.remote.addItem(r["name"], r["device"])
            if r["device"] == settings["remote"].get("device"):
                self.remote.setCurrentIndex(self.remote.count() - 1)
        if win:
            f.addRow("Dedicated remote keyboard", self.remote)
        else:
            self.remote.hide()
        self.crr = QDoubleSpinBox(); self.crr.setDecimals(4); self.crr.setRange(0.001, 0.02)
        self.crr.setSingleStep(0.0005); self.crr.setValue(settings["crr"])
        f.addRow("Slope mode rolling resistance", self.crr)
        self.pip_style = QComboBox()
        self.pip_style.addItem("Faded fill across the whole PiP", "whole")
        self.pip_style.addItem("Bar along the bottom", "bar")
        self.pip_style.setCurrentIndex(0 if settings["pip"].get("style", "whole") == "whole" else 1)
        f.addRow("PiP step progress", self.pip_style)
        names = [t.get("name") or t.get("address") or "?" for t in settings["trainers"]]
        f.addRow("Known trainers", QLabel(", ".join(names) if names else
                                          "none yet (found automatically)"))
        lay.addLayout(f)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(self._ok)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)

    def _ok(self):
        self.settings["keys"] = {a: [k.strip() for k in e.text().split(",") if k.strip()]
                                 for a, e in self.key_edits.items()}
        self.settings["global_hotkeys"] = self.global_keys.isChecked()
        dev = self.remote.currentData()
        self.settings["remote"] = {"device": dev, "name": self.remote.currentText() if dev else None}
        self.settings["crr"] = self.crr.value()
        self.settings["pip"]["style"] = self.pip_style.currentData()
        self.settings.save()
        self.accept()
