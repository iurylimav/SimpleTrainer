"""Minimal FIT activity writer (indoor cycling): records, laps, session, activity.

Power = pedals. The trainer's own power and the workout target are written as developer
fields ("trainer_power", "target_power"), which Garmin Connect / Strava ignore but analysis
tools (and fitdecode) can read.
"""
from __future__ import annotations

import struct
from datetime import datetime, timezone

from .stats import normalized_power

FIT_EPOCH = 631065600          # 1989-12-31T00:00:00Z in Unix time

# base types
ENUM, U8, U16, U32, STR, BYTE, U32Z = 0x00, 0x02, 0x84, 0x86, 0x07, 0x0D, 0x8C
_FMT = {ENUM: "B", U8: "B", U16: "H", U32: "I", U32Z: "I"}
_INVALID = {ENUM: 0xFF, U8: 0xFF, U16: 0xFFFF, U32: 0xFFFFFFFF, U32Z: 0}

_CRC = [0x0000, 0xCC01, 0xD801, 0x1400, 0xF001, 0x3C00, 0x2800, 0xE401,
        0xA001, 0x6C00, 0x7800, 0xB401, 0x5000, 0x9C01, 0x8801, 0x4400]


def crc16(data: bytes, crc: int = 0) -> int:
    for b in data:
        tmp = _CRC[crc & 0xF]
        crc = (crc >> 4) & 0x0FFF
        crc = crc ^ tmp ^ _CRC[b & 0xF]
        tmp = _CRC[crc & 0xF]
        crc = (crc >> 4) & 0x0FFF
        crc = crc ^ tmp ^ _CRC[(b >> 4) & 0xF]
    return crc


def fit_time(dt_or_unix) -> int:
    t = dt_or_unix.timestamp() if isinstance(dt_or_unix, datetime) else float(dt_or_unix)
    return int(t) - FIT_EPOCH


# message definitions: global number, [(field num, base type, size or None)]
MSG = {
    "file_id": (0, [(0, ENUM, None), (1, U16, None), (2, U16, None), (3, U32Z, None), (4, U32, None)]),
    "developer_data_id": (207, [(1, BYTE, 16), (3, U8, None)]),
    "field_description": (206, [(0, U8, None), (1, U8, None), (2, U8, None), (3, STR, 24),
                                (8, STR, 8)]),
    "event": (21, [(253, U32, None), (0, ENUM, None), (1, ENUM, None)]),
    "record": (20, [(253, U32, None), (7, U16, None), (3, U8, None), (4, U8, None),
                    (6, U16, None), (5, U32, None)]),
    "lap": (19, [(254, U16, None), (253, U32, None), (0, ENUM, None), (1, ENUM, None),
                 (2, U32, None), (7, U32, None), (8, U32, None), (9, U32, None), (19, U16, None),
                 (20, U16, None), (15, U8, None), (16, U8, None), (17, U8, None), (23, ENUM, None),
                 (24, ENUM, None), (25, ENUM, None), (71, U16, None), (33, U16, None)]),
    "session": (18, [(254, U16, None), (253, U32, None), (0, ENUM, None), (1, ENUM, None),
                     (2, U32, None), (5, ENUM, None), (6, ENUM, None), (7, U32, None),
                     (8, U32, None), (9, U32, None), (16, U8, None), (17, U8, None),
                     (18, U8, None), (20, U16, None), (21, U16, None), (25, U16, None),
                     (26, U16, None), (28, ENUM, None), (34, U16, None)]),
    "activity": (34, [(253, U32, None), (0, U32, None), (1, U16, None), (2, ENUM, None),
                      (3, ENUM, None), (4, ENUM, None), (5, U32, None)]),
}
DEV_FIELDS = [(0, "trainer_power", "W"), (1, "target_power", "W")]   # uint16, on records
INTENSITY = {"active": 0, "rest": 1, "warmup": 2, "cooldown": 3, "recovery": 4}
APP_ID = bytes.fromhex("73696d706c65747261696e657200c0de")         # "simpletrainer"


def _size(bt, size):
    return size if size else struct.calcsize("<" + _FMT[bt])


def _pack(bt, size, v):
    if bt in (STR, BYTE):
        b = (v.encode("utf-8") if isinstance(v, str) else bytes(v or b""))[:size - (bt == STR)]
        return b + b"\x00" * (size - len(b))
    if v is None:
        v = _INVALID[bt]
    else:
        v = max(0, min(_INVALID[bt] - (bt != U32Z), int(round(v))))
    return struct.pack("<" + _FMT[bt], v)


class FitActivityWriter:
    def __init__(self):
        self.body = bytearray()
        self._local = {}

    def _define(self, name, dev=False):
        key = (name, dev)
        if key in self._local:
            return self._local[key]
        local = len(self._local) % 16
        gnum, fields = MSG[name]
        rec = bytearray([0x40 | (0x20 if dev else 0) | local, 0, 0])
        rec += struct.pack("<HB", gnum, len(fields))
        for num, bt, size in fields:
            rec += bytes([num, _size(bt, size), bt])
        if dev:
            rec += bytes([len(DEV_FIELDS)])
            for num, _n, _u in DEV_FIELDS:
                rec += bytes([num, 2, 0])
        self.body += rec
        self._local = {k: v for k, v in self._local.items() if v != local}
        self._local[key] = local
        return local

    def write(self, name, values: dict, dev_values: list | None = None):
        local = self._define(name, dev=dev_values is not None)
        rec = bytearray([local])
        for num, bt, size in MSG[name][1]:
            rec += _pack(bt, _size(bt, size), values.get(num))
        for v in dev_values or []:
            rec += _pack(U16, 2, v)
        self.body += rec

    def to_bytes(self) -> bytes:
        hdr = struct.pack("<BBHI4s", 14, 0x20, 2132, len(self.body), b".FIT")
        hdr += struct.pack("<H", crc16(hdr))
        data = hdr + bytes(self.body)
        return data + struct.pack("<H", crc16(data))


def _stats(rows, key):
    vals = [r[key] for r in rows if r.get(key) is not None]
    return (sum(vals) / len(vals), max(vals)) if vals else (None, None)


def _np(rows):
    return normalized_power([r.get("power") if r.get("power") is not None else r.get("trainer_power")
                             for r in rows])


def write_activity(path, samples: list[dict], laps: list[dict], start_unix: float,
                   timer_s: float | None = None):
    """samples: one per second: {t (unix), power, trainer_power, target, hr, cadence,
    speed (m/s), distance (m)}. laps: {start (unix), end (unix), step (index), intensity,
    name}. Returns the path."""
    w = FitActivityWriter()
    t0 = fit_time(start_unix)
    w.write("file_id", {0: 4, 1: 255, 2: 1, 3: 1, 4: t0})
    w.write("developer_data_id", {1: APP_ID, 3: 0})
    for num, name, units in DEV_FIELDS:
        w.write("field_description", {0: 0, 1: num, 2: U16, 3: name, 8: units})
    w.write("event", {253: t0, 0: 0, 1: 0})
    for s in samples:
        w.write("record", {253: fit_time(s["t"]), 7: s.get("power"), 3: s.get("hr"),
                           4: s.get("cadence"),
                           6: None if s.get("speed") is None else s["speed"] * 1000,
                           5: None if s.get("distance") is None else s["distance"] * 100},
                [s.get("trainer_power"), s.get("target")])
    t_end = fit_time(samples[-1]["t"]) if samples else t0
    w.write("event", {253: t_end, 0: 0, 1: 4})
    if not laps:
        laps = [{"start": start_unix, "end": samples[-1]["t"] if samples else start_unix}]
    for i, lp in enumerate(laps):
        rows = [s for s in samples if lp["start"] <= s["t"] < lp["end"]] or \
               [s for s in samples if lp["start"] <= s["t"] <= lp["end"]]
        ap, mp = _stats(rows, "power")
        ah, mh = _stats(rows, "hr")
        ac, _ = _stats(rows, "cadence")
        dist = (rows[-1]["distance"] - rows[0]["distance"]) if len(rows) > 1 and \
            rows[0].get("distance") is not None else 0
        dur = lp["end"] - lp["start"]
        w.write("lap", {254: i, 253: fit_time(lp["end"]), 0: 9, 1: 1, 2: fit_time(lp["start"]),
                        7: dur * 1000, 8: dur * 1000, 9: dist * 100, 19: ap, 20: mp, 15: ah,
                        16: mh, 17: ac, 23: INTENSITY.get(lp.get("intensity"), 0),
                        24: 0 if i < len(laps) - 1 else 7, 25: 2, 71: lp.get("step"),
                        33: _np(rows)})
    ap, mp = _stats(samples, "power")
    ah, mh = _stats(samples, "hr")
    ac, _ = _stats(samples, "cadence")
    total = (samples[-1]["t"] - start_unix) if samples else 0
    timer = total if timer_s is None else timer_s
    dist = samples[-1].get("distance") or 0 if samples else 0
    w.write("session", {254: 0, 253: t_end, 0: 8, 1: 1, 2: t0, 5: 2, 6: 6, 7: total * 1000,
                        8: timer * 1000, 9: dist * 100, 16: ah, 17: mh, 18: ac, 20: ap, 21: mp,
                        25: 0, 26: len(laps), 28: 0, 34: _np(samples)})
    local = datetime.fromtimestamp(start_unix).replace(tzinfo=timezone.utc).timestamp()
    w.write("activity", {253: t_end, 0: timer * 1000, 1: 1, 2: 0, 3: 26, 4: 1,
                         5: fit_time(local) + int(total)})
    with open(path, "wb") as f:
        f.write(w.to_bytes())
    return path
