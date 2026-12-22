"""Ride statistics: normalized power and power zones."""
from __future__ import annotations

from collections import deque

# zone colours (Coggan 7 zones), as used on the workout graph and the step bar
ZONE_COLORS = ["#8a8a8a", "#3d8fd6", "#3fae5a", "#e3c22b", "#ef8a2a", "#e0473c", "#a05cd6"]
ZONE_NAMES = ["Z1 Recovery", "Z2 Endurance", "Z3 Tempo", "Z4 Threshold", "Z5 VO2max",
              "Z6 Anaerobic", "Z7 Neuromuscular"]


class NormalizedPower:
    """NP from 1 Hz power: 30 s rolling average, raised to the 4th power, averaged, 4th root.
    Needs 30 samples before it has a value. Missing readings count as 0 W."""

    def __init__(self, window: int = 30):
        self.window = window
        self._buf = deque()
        self._sum = 0.0
        self._sum4 = 0.0
        self._n = 0

    def add(self, watts):
        w = float(watts or 0.0)
        self._buf.append(w)
        self._sum += w
        if len(self._buf) > self.window:
            self._sum -= self._buf.popleft()
        if len(self._buf) == self.window:
            avg = self._sum / self.window
            self._sum4 += avg ** 4
            self._n += 1

    @property
    def value(self):
        return (self._sum4 / self._n) ** 0.25 if self._n else None


def normalized_power(values, window: int = 30):
    acc = NormalizedPower(window)
    for v in values:
        acc.add(v)
    return acc.value


def zone_of(watts, ftp, bounds):
    """Zone index 0..6 for a power, from the upper bounds in % FTP (last one open)."""
    if watts is None or not ftp:
        return None
    pct = 100.0 * watts / ftp
    for i, b in enumerate(bounds[:6]):
        if pct < b:
            return i
    return 6
