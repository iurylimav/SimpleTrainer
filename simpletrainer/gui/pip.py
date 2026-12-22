"""PiP: a small always-on-top window with only the essentials, to ride with a video in front.

One row: - + on the left, the watts (5 s pedal average, coloured by power zone) with heart rate
and cadence small beside them, pause/resume and next step on the right. Step progress is either
a faded fill across the whole PiP ("whole", the default) or a thicker bar along the bottom
("bar"). Elapsed and remaining step time sit under the buttons (whole) or inside the bar.
Close it (back to the full window) by double-clicking it, with the x that shows while the
mouse is over it, or with the PiP key. Closing never stops the ride.
"""
from __future__ import annotations

import sys

from PySide6.QtCore import QPoint, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

BG, BORDER, DIM, SEC, FG = "#17181b", "#3a3e46", "#8d9098", "#a3a6ad", "#e8e8ea"
RADIUS = 10.0

BTN = (f"QPushButton {{ background: rgba(23,24,27,150); color: #c4c6cc; border: 1px solid {BORDER};"
       f" border-radius: 6px; font-size: 15px; padding: 0; }}"
       f"QPushButton:hover {{ background: #2a2d33; }}")


def _mmss(s):
    if s is None:
        return ""
    s = int(round(s))
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


class _Bar(QWidget):
    """Bar mode: a thicker progress bar with elapsed / remaining time inside."""

    def __init__(self, parent):
        super().__init__(parent)
        self.setFixedHeight(16)
        self.frac, self.color, self.left_txt, self.right_txt = 0.0, None, "", ""

    def paintEvent(self, _e):
        p = QPainter(self)
        r = self.rect()
        p.fillRect(r, QColor("#2a2d33"))
        if self.color and self.frac > 0:
            p.fillRect(0, 0, int(r.width() * min(1.0, self.frac)), r.height(), QColor(self.color))
        p.setPen(QColor(FG))
        f = p.font()
        f.setPixelSize(11)
        p.setFont(f)
        p.drawText(r.adjusted(7, 0, -7, 0), Qt.AlignVCenter | Qt.AlignLeft, self.left_txt)
        p.drawText(r.adjusted(7, 0, -7, 0), Qt.AlignVCenter | Qt.AlignRight, self.right_txt)


class PipWindow(QWidget):
    closed = Signal()

    def __init__(self, main):
        flags = Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint
        flags |= Qt.Tool if sys.platform == "win32" else Qt.Window   # no taskbar button on Windows
        super().__init__(None, flags)
        self.main = main
        self.setWindowTitle("Simple Trainer PiP")
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_MacAlwaysShowToolWindow)
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.setFocusPolicy(Qt.StrongFocus)
        self.style_ = main.settings["pip"].get("style", "whole")
        self.frac, self.fill = 0.0, None
        self._drag = None

        outer = QVBoxLayout(self)
        outer.setContentsMargins(1, 1, 1, 1)
        outer.setSpacing(0)
        row = QHBoxLayout()
        row.setContentsMargins(8, 5, 8, 5)
        row.setSpacing(5)

        def button(text, act, tip):
            b = QPushButton(text)
            b.setFixedSize(28, 28)
            b.setStyleSheet(BTN)
            b.setToolTip(tip)
            b.setFocusPolicy(Qt.NoFocus)
            b.clicked.connect(lambda _=False: main.do(act))
            return b

        def group(buttons):
            col = QVBoxLayout()
            col.setSpacing(2)
            line = QHBoxLayout()
            line.setSpacing(5)
            for b in buttons:
                line.addWidget(b)
            col.addLayout(line)
            lab = QLabel("")
            lab.setAlignment(Qt.AlignCenter)
            lab.setStyleSheet(f"color: {SEC}; font-size: 11px; background: transparent;")
            col.addWidget(lab)
            return col, lab

        lcol, self.l_elapsed = group([button("\u2212", "minus", "Easier"), button("+", "plus", "Harder")])
        self.b_pause = button("\u275a\u275a", "pause", "Pause / resume")
        rcol, self.l_left = group([self.b_pause, button("\u25b6\u2759", "next_step", "Next step")])
        self.l_watts = QLabel("--")
        self.l_watts.setTextFormat(Qt.RichText)
        self.l_watts.setStyleSheet("background: transparent;")
        self.l_watts.setFixedHeight(38)              # the 34 px number without its tall line box
        self.l_watts.setAlignment(Qt.AlignVCenter)
        self.l_sec = QLabel("")
        self.l_sec.setTextFormat(Qt.RichText)
        self.l_sec.setStyleSheet(f"color: {DIM}; font-size: 11px; background: transparent;")
        mid = QHBoxLayout()
        mid.setContentsMargins(8, 0, 8, 0)
        mid.setSpacing(8)
        mid.addWidget(self.l_watts)
        mid.addWidget(self.l_sec)
        row.addLayout(lcol)
        row.addLayout(mid)
        row.addLayout(rcol)
        outer.addLayout(row)
        self.bar = _Bar(self)
        outer.addWidget(self.bar)

        self.b_close = QPushButton("\u00d7", self)       # shows only while the mouse is over it
        self.b_close.setFixedSize(18, 18)
        self.b_close.setToolTip("Back to the full window")
        self.b_close.setFocusPolicy(Qt.NoFocus)
        self.b_close.setStyleSheet(f"QPushButton {{ background: {BG}; color: {SEC}; border: 1px solid "
                                   f"{BORDER}; border-radius: 9px; font-size: 13px; padding: 0 0 2px 0; }}"
                                   f"QPushButton:hover {{ color: {FG}; background: #2a2d33; }}")
        self.b_close.clicked.connect(self.close)
        self.b_close.hide()
        self.set_style(self.style_)
        self._place()

    # ------------------------------------------------------------------ look
    def set_style(self, style):
        self.style_ = style if style in ("whole", "bar") else "whole"
        bar = self.style_ == "bar"
        self.bar.setVisible(bar)
        self.l_elapsed.setVisible(not bar)
        self.l_left.setVisible(not bar)
        self.layout().activate()
        self.setFixedSize(self.layout().sizeHint())   # shrink too, not only grow
        self.update()

    def _place(self):
        self.adjustSize()
        pos = self.main.settings["pip"].get("pos")
        scr = self.main.screen().availableGeometry()
        if pos and any(s.availableGeometry().contains(QPoint(*pos)) for s in self.screen().virtualSiblings()):
            self.move(*pos)
        else:
            self.move(scr.right() - self.width() - 24, scr.top() + 24)

    def resizeEvent(self, e):
        self.b_close.move(self.width() - self.b_close.width() - 4, 4)
        super().resizeEvent(e)

    def paintEvent(self, _e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        path = QPainterPath()
        path.addRoundedRect(r, RADIUS, RADIUS)
        bg = QColor(BG)
        bg.setAlpha(240)
        p.fillPath(path, bg)
        if self.style_ == "whole" and self.fill and self.frac > 0:
            p.save()
            p.setClipPath(path)
            c = QColor(self.fill)
            c.setAlpha(48)                       # very faded zone colour
            p.fillRect(QRectF(r.left(), r.top(), r.width() * min(1.0, self.frac), r.height()), c)
            p.restore()
        p.setPen(QPen(QColor(BORDER), 1))
        p.drawPath(path)

    # ------------------------------------------------------------------ data
    def refresh(self, watts, watts_color, hr, cad, elapsed, left, frac, fill, paused):
        w = "--" if watts is None else f"{watts:.0f}"
        col = watts_color or FG
        self.l_watts.setText(f"<span style='font-size:34px; font-weight:500; color:{col}'>{w}</span>"
                             f"<span style='font-size:13px; color:{col}'>W</span>")
        self.l_sec.setText(f"{'--' if hr is None else hr} bpm<br>{'--' if cad is None else cad} rpm")
        e, lft = _mmss(elapsed), ("" if left is None else _mmss(left))
        self.l_elapsed.setText(e)
        self.l_left.setText(lft)
        self.bar.left_txt, self.bar.right_txt = e, lft
        self.bar.frac, self.bar.color = frac or 0.0, fill
        self.b_pause.setText("\u25b6" if paused else "\u275a\u275a")
        self.b_pause.setToolTip("Resume" if paused else "Pause")
        self.frac, self.fill = frac or 0.0, fill
        self.bar.update()
        self.update()

    # ------------------------------------------------------------------ mouse and keys
    def enterEvent(self, e):
        self.b_close.show()
        self.b_close.raise_()
        super().enterEvent(e)

    def leaveEvent(self, e):
        self.b_close.hide()
        super().leaveEvent(e)

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            self._drag = e.globalPosition().toPoint() - self.frameGeometry().topLeft()

    def mouseMoveEvent(self, e):
        if self._drag is not None and e.buttons() & Qt.LeftButton:
            self.move(e.globalPosition().toPoint() - self._drag)

    def mouseReleaseEvent(self, e):
        self._drag = None

    def mouseDoubleClickEvent(self, e):
        self.close()

    def keyPressEvent(self, ev):
        self.main.keyPressEvent(ev)           # same keys as the full window, P closes

    def closeEvent(self, e):
        s = self.main.settings
        s["pip"]["pos"] = [self.x(), self.y()]
        s.save()
        self.closed.emit()
        super().closeEvent(e)
