"""Byte-level encoding/decoding for ANT+ FE-C, ANT+ Bicycle Power and BLE Cycling Power.

Everything here is pure (no I/O) so it can be unit-tested without hardware.
"""
from __future__ import annotations

# ---------------------------------------------------------------- constants
ANTPLUS_NETWORK_KEY = [0xB9, 0xA5, 0x21, 0xFB, 0xBD, 0x72, 0xC3, 0x45]

ANT_TYPE_FEC = 17       # fitness equipment
ANT_TYPE_POWER = 11     # bicycle power
ANT_PERIOD_FEC = 8192
ANT_PERIOD_POWER = 8182
ANT_RF_FREQ = 57

# "FE-C over BLE" service: ANT messages tunnelled through GATT
FEC_BLE_SERVICE = "6e40fec1-b5a3-f393-e0a9-e50e24dcca9e"
FEC_BLE_RX = "6e40fec2-b5a3-f393-e0a9-e50e24dcca9e"   # notify: trainer -> app
FEC_BLE_TX = "6e40fec3-b5a3-f393-e0a9-e50e24dcca9e"   # write:  app -> trainer

# BLE Cycling Power Service
CPS_SERVICE = "00001818-0000-1000-8000-00805f9b34fb"
CPS_MEASUREMENT = "00002a63-0000-1000-8000-00805f9b34fb"
CPS_CONTROL_POINT = "00002a66-0000-1000-8000-00805f9b34fb"
FTMS_SERVICE = "00001826-0000-1000-8000-00805f9b34fb"

# FE-C pages
P_CALIBRATION = 0x01          # request (app->trainer) and response (trainer->app)
P_CAL_PROGRESS = 0x02
P_GENERAL_FE = 0x10
P_TRAINER = 0x19
P_TARGET_POWER = 0x31
P_REQUEST = 0x46
P_MANUFACTURER = 0x50
P_PRODUCT = 0x51

CAL_SPINDOWN = 0x80
CAL_ZERO_OFFSET = 0x40

TEMP_CONDITION = {0: "n/a", 1: "too low", 2: "ok", 3: "too high"}
SPEED_CONDITION = {0: "n/a", 1: "too low", 2: "ok", 3: "reserved"}
FE_STATE = {0: "reserved", 1: "asleep", 2: "ready", 3: "in use", 4: "finished/paused"}

MANUFACTURERS = {1: "Garmin", 7: "SRM", 9: "Power Tap", 32: "Wahoo", 48: "Pioneer",
                 69: "Stages", 89: "Tacx", 260: "Favero", 263: "Favero", 267: "Bryton",
                 268: "SRAM", 285: "Magene", 294: "XPEDO", 300: "Wattbike"}


def u16(b: bytes, i: int) -> int:
    return b[i] | (b[i + 1] << 8)


def s16(b: bytes, i: int) -> int:
    v = u16(b, i)
    return v - 0x10000 if v & 0x8000 else v


def manufacturer_name(mid: int | None) -> str:
    if mid is None:
        return "?"
    return f"{MANUFACTURERS.get(mid, 'unknown')} ({mid})"


# ---------------------------------------------------------------- FE-C encode
def fec_calibration_request(mode: int) -> bytes:
    return bytes([P_CALIBRATION, mode & 0xC0, 0, 0, 0, 0, 0, 0])


def fec_request_page(page: int, times: int = 2) -> bytes:
    """Common page 70: ask the device to send `page` `times` times."""
    return bytes([P_REQUEST, 0xFF, 0xFF, 0xFF, 0xFF, times & 0x7F, page, 0x01])


P_BASIC_RESISTANCE = 0x30


def fec_basic_resistance(percent: float) -> bytes:
    """FE-C page 48: fixed brake resistance, 0-100 % of the trainer's maximum (0.5 % units)."""
    raw = max(0, min(200, int(round(percent * 2))))
    return bytes([P_BASIC_RESISTANCE, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, raw])


def fec_target_power(watts: float) -> bytes:
    raw = max(0, min(0xFFFF, int(round(watts * 4))))
    return bytes([P_TARGET_POWER, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, raw & 0xFF, raw >> 8])


# ---------------------------------------------------------------- ANT framing (BLE tunnel)
def ant_frame(payload: bytes, msg_id: int = 0x4F, channel: int = 0x05) -> bytes:
    """Wrap an 8-byte page in a full ANT message (sync, len, id, ch, data, checksum)."""
    body = bytes([0xA4, 1 + len(payload), msg_id, channel]) + bytes(payload)
    cs = 0
    for b in body:
        cs ^= b
    return body + bytes([cs])


def ant_unframe(data: bytes) -> list[bytes]:
    """Extract 8-byte data pages from one or more ANT messages in a BLE notification."""
    out = []
    i = 0
    data = bytes(data)
    while i + 12 <= len(data):
        if data[i] != 0xA4:
            i += 1
            continue
        length = data[i + 1]
        msg_id = data[i + 2]
        if msg_id in (0x4E, 0x4F, 0x50) and length >= 9:
            out.append(data[i + 4:i + 12])
        i += 4 + length  # sync+len+id+content(len)+checksum = len+4
    return out


# ---------------------------------------------------------------- FE-C decode
def u16_value(b: bytes, i: int) -> int | None:
    """0xFFFF is 'invalid' in FE-C; some trainers also send 0xFFFA-style placeholders ('not reported')."""
    v = u16(b, i)
    return None if v >= 0xFFF0 else v


def temperature_c(raw: int) -> float | None:
    return None if raw == 0xFF else raw * 0.5 - 25


def decode_fec(p: bytes) -> dict:
    p = bytes(p)
    page = p[0]
    d: dict = {"page": page}
    if page == P_CALIBRATION:
        d.update(
            spindown_ok=bool(p[1] & CAL_SPINDOWN),
            zero_offset_ok=bool(p[1] & CAL_ZERO_OFFSET),
            temperature_c=temperature_c(p[3]),
            zero_offset=u16_value(p, 4),
            spindown_ms=u16_value(p, 6),
        )
    elif page == P_CAL_PROGRESS:
        d.update(
            spindown_pending=bool(p[1] & CAL_SPINDOWN),
            zero_offset_pending=bool(p[1] & CAL_ZERO_OFFSET),
            temp_condition=TEMP_CONDITION[(p[2] >> 4) & 3],
            speed_condition=SPEED_CONDITION[(p[2] >> 6) & 3],
            temperature_c=temperature_c(p[3]),
            target_speed_kmh=None if u16(p, 4) == 0xFFFF else u16(p, 4) * 0.0036,
            target_spindown_ms=None if u16(p, 6) == 0xFFFF else u16(p, 6),
        )
    elif page == P_GENERAL_FE:
        d.update(
            elapsed_raw=p[2],  # trainer clock, 0.25 s units, rolls over every 64 s
            speed_kmh=u16(p, 4) * 0.0036,
            fe_state=FE_STATE.get((p[7] >> 4) & 7, "?"),
        )
    elif page == P_TRAINER:
        status = p[6] >> 4
        d.update(
            event_count=p[1],
            cadence=None if p[2] == 0xFF else p[2],
            accumulated_power=u16(p, 3),
            power_w=u16(p, 5) & 0x0FFF,
            power_cal_required=bool(status & 1),
            resistance_cal_required=bool(status & 2),
            user_config_required=bool(status & 4),
            fe_state=FE_STATE.get((p[7] >> 4) & 7, "?"),
        )
    elif page in (P_MANUFACTURER, P_PRODUCT):
        d.update(decode_common(p))
    return d


def decode_common(p: bytes) -> dict:
    page = p[0]
    if page == P_MANUFACTURER:
        return {"page": page, "hw_rev": p[3], "manufacturer_id": u16(p, 4), "model": u16(p, 6)}
    if page == P_PRODUCT:
        sw_supp, sw_main = p[2], p[3]
        ver = sw_main / 10 if sw_supp == 0xFF else (sw_main * 100 + sw_supp) / 1000
        return {"page": page, "sw_version": f"{ver:g}", "sw_main": sw_main,
                "sw_supp": None if sw_supp == 0xFF else sw_supp,
                "serial": int.from_bytes(bytes(p[4:8]), "little")}
    return {"page": page}


class SpeedClock:
    """Unwraps the FE-C elapsed-time byte into seconds, so speed samples are timed by the
    trainer itself (independent of Bluetooth/ANT+ delivery jitter)."""

    def __init__(self):
        self.prev = None
        self.total = 0

    def update(self, raw: int) -> float:
        if self.prev is not None:
            self.total += (raw - self.prev) & 0xFF
        self.prev = raw
        return self.total * 0.25


def coast_down_time(samples: list[tuple[float, float]], hi: float, lo: float) -> float | None:
    """Seconds for speed to fall from `hi` to `lo` km/h on the last uninterrupted coast.

    samples: (time_s, speed_kmh) in time order. Crossing times are linearly interpolated.
    Returns None if no complete hi->lo coast is found.
    """
    pts = []
    for t, v in samples:  # drop repeats of the same trainer timestamp
        if not pts or t > pts[-1][0]:
            pts.append((t, v))
    t_hi = None
    result = None
    for (t0, v0), (t1, v1) in zip(pts, pts[1:]):
        if v1 >= hi:
            t_hi = None  # pedalling again: restart
            continue
        if v0 >= hi > v1:
            t_hi = t0 + (v0 - hi) / (v0 - v1) * (t1 - t0)
        if t_hi is not None and v0 >= lo > v1:
            t_lo = t0 + (v0 - lo) / (v0 - v1) * (t1 - t0)
            result = t_lo - t_hi
            t_hi = None
    return result


# ---------------------------------------------------------------- ANT+ bicycle power
PWR_CAL_MANUAL_ZERO = 0xAA
PWR_CAL_SUCCESS = 0xAC
PWR_CAL_FAIL = 0xAF


def power_manual_zero_request() -> bytes:
    return bytes([0x01, PWR_CAL_MANUAL_ZERO, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF])


def decode_ant_power(p: bytes) -> dict:
    p = bytes(p)
    page = p[0]
    d: dict = {"page": page}
    if page == 0x10:  # standard power-only
        d.update(event_count=p[1],
                 balance=None if p[2] == 0xFF else p[2],
                 cadence=None if p[3] == 0xFF else p[3],
                 accumulated_power=u16(p, 4),
                 power_w=u16(p, 6))
    elif page == 0x01:  # calibration response
        cid = p[1]
        if cid in (PWR_CAL_SUCCESS, PWR_CAL_FAIL):
            d.update(cal_success=cid == PWR_CAL_SUCCESS, cal_value=s16(p, 6))
        else:
            d.update(cal_id=cid)
    elif page in (P_MANUFACTURER, P_PRODUCT):
        d.update(decode_common(p))
    return d


# ---------------------------------------------------------------- BLE Cycling Power
def decode_cps_measurement(data: bytes) -> dict:
    data = bytes(data)
    flags = u16(data, 0)
    d = {"power_w": s16(data, 2)}
    i = 4
    if flags & 0x01:  # pedal power balance
        d["balance"] = data[i] / 2
        i += 1
    if flags & 0x04:  # accumulated torque
        i += 2
    if flags & 0x10:  # wheel revolution data
        i += 6
    if flags & 0x20 and len(data) >= i + 4:  # crank revolution data
        d["crank_revs"] = u16(data, i)
        d["crank_time"] = u16(data, i + 2)  # 1/1024 s
    return d


CPS_OP_OFFSET_COMPENSATION = 0x0C
CPS_OP_RESPONSE = 0x20
CPS_RESULTS = {1: "success", 2: "op code not supported", 3: "invalid parameter",
               4: "operation failed"}


def decode_cps_control_response(data: bytes) -> dict | None:
    data = bytes(data)
    if len(data) < 3 or data[0] != CPS_OP_RESPONSE:
        return None
    d = {"request_op": data[1], "result": CPS_RESULTS.get(data[2], f"code {data[2]}")}
    if data[1] == CPS_OP_OFFSET_COMPENSATION and len(data) >= 5:
        d["offset"] = s16(data, 3)
    return d


class CadenceFromCrank:
    """Turn BLE crank revolution counters into rpm."""

    def __init__(self):
        self.prev = None

    def update(self, revs: int, t: int) -> float | None:
        rpm = None
        if self.prev is not None:
            dr = (revs - self.prev[0]) & 0xFFFF
            dt = (t - self.prev[1]) & 0xFFFF
            if dt:
                rpm = dr * 60 * 1024 / dt
            elif dr == 0:
                return None  # no new event; keep previous value
        self.prev = (revs, t)
        return rpm


# ---------------------------------------------------------------- FE-C: slope (simulation) mode
P_TRACK_RESISTANCE = 0x33
P_USER_CONFIG = 0x37


def fec_track_resistance(grade_pct: float, crr: float = 0.004) -> bytes:
    """Page 0x33: simulated grade (0.01 % units, offset -200 %) and rolling resistance
    coefficient (5e-5 units)."""
    g = max(0, min(0xFFFF, int(round((grade_pct + 200.0) * 100))))
    c = max(0, min(0xFE, int(round(crr / 5e-5))))
    return bytes([P_TRACK_RESISTANCE, 0xFF, 0xFF, 0xFF, 0xFF, g & 0xFF, g >> 8, c])


def fec_user_config(user_kg: float, bike_kg: float = 9.0, wheel_m: float = 0.70) -> bytes:
    """Page 0x37: rider weight (0.01 kg), bike weight (0.05 kg, 12 bits), wheel diameter
    (0.01 m); gear ratio left invalid (0)."""
    uw = max(0, min(0xFFFE, int(round(user_kg * 100))))
    bw = max(0, min(0xFFE, int(round(bike_kg / 0.05))))
    wd = max(0, min(0xFE, int(round(wheel_m * 100))))
    return bytes([P_USER_CONFIG, uw & 0xFF, uw >> 8, 0x0F | ((bw & 0x0F) << 4), bw >> 4,
                  wd, 0x00, 0xFF])


# ---------------------------------------------------------------- heart rate
ANT_TYPE_HR = 120
ANT_PERIOD_HR = 8070
HR_SERVICE = "0000180d-0000-1000-8000-00805f9b34fb"
HR_MEASUREMENT = "00002a37-0000-1000-8000-00805f9b34fb"


def decode_hr_measurement(data: bytes) -> int | None:
    """BLE Heart Rate Measurement: flags bit 0 selects uint8 / uint16 heart rate.

    Flags bit 2 = the strap can detect skin contact, bit 1 = contact detected. Readings sent
    without contact (dry electrodes, strap just put on) are often wildly high: drop them.
    """
    data = bytes(data)
    if len(data) < 2:
        return None
    flags = data[0]
    if flags & 0x04 and not flags & 0x02:
        return None
    if flags & 0x01:
        bpm = u16(data, 1) if len(data) >= 3 else None
    else:
        bpm = data[1]
    return bpm if bpm and 25 <= bpm <= 240 else None


def decode_ant_hr(page: bytes) -> int | None:
    """ANT+ heart rate: byte 7 of every data page is the computed heart rate (0 = invalid)."""
    page = bytes(page)
    return page[7] or None if len(page) >= 8 else None
