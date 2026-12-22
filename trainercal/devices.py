"""Trainer (FE-C) and power meter (pedals) device logic, independent of transport."""
from __future__ import annotations

import asyncio
import logging
import time

from . import protocol as P

log = logging.getLogger("trainercal")
raw = logging.getLogger("trainercal.raw")


async def ble_connect(device, what: str, attempts: int = 3):
    """Connect with retries; later attempts ignore Windows' cached GATT services."""
    from bleak import BleakClient
    last = None
    for i in range(attempts):
        client = BleakClient(device, timeout=20, winrt={"use_cached_services": i == 0},
                             disconnected_callback=lambda c, w=what: log.warning(
                                 "%s disconnected (Bluetooth link lost or closed)", w))
        try:
            await client.connect()
            log.info("%s connected over Bluetooth [%s]", what, getattr(device, "address", device))
            return client
        except Exception as e:  # TimeoutError, BleakError, OSError...
            last = e
            log.info("  %s: connection attempt %d/%d failed (%s)", what, i + 1, attempts,
                     type(e).__name__)
            try:
                await client.disconnect()
            except Exception:
                pass
            await asyncio.sleep(2)
    raise RuntimeError(
        f"Could not connect to the {what} over Bluetooth ({type(last).__name__}). Make sure "
        "nothing else is connected to them (phone app, head unit, watch, Zwift), keep the "
        "cranks turning so they stay awake, and try again.")


def status_line(text: str):
    print("\r" + text.ljust(110)[:110], end="", flush=True)


# =============================================================== trainer
class Trainer:
    def __init__(self, link, via: str):
        self.link, self.via = link, via
        self.speed_kmh = 0.0
        self.power_w = None
        self.cadence = None
        self.fe_state = "?"
        self.flags = {}
        self.info = {}
        self.last_seen = 0.0
        self._got_data = asyncio.Event()
        self._cal_q: asyncio.Queue = asyncio.Queue()
        self._clock = P.SpeedClock()
        self.speed_samples: list[tuple[float, float]] | None = None  # set while recording

    # ---- data in
    def on_page(self, page: bytes):
        d = P.decode_fec(page)
        self.last_seen = time.monotonic()
        self._got_data.set()
        pg = d["page"]
        if pg == P.P_GENERAL_FE:
            self.speed_kmh, self.fe_state = d["speed_kmh"], d["fe_state"]
            t = self._clock.update(d["elapsed_raw"])
            if self.speed_samples is not None:
                self.speed_samples.append((t, d["speed_kmh"]))
        elif pg == P.P_TRAINER:
            self.power_w, self.cadence = d["power_w"], d["cadence"]
            self.flags = {k: d[k] for k in ("power_cal_required", "resistance_cal_required",
                                            "user_config_required")}
        elif pg in (P.P_MANUFACTURER, P.P_PRODUCT):
            d.pop("page")
            self.info.update(d)
        elif pg in (P.P_CALIBRATION, P.P_CAL_PROGRESS):
            raw.debug("calibration page %s", d)
            self._cal_q.put_nowait(d)

    async def start(self, timeout=40):
        await self.link.open(self.on_page)
        try:
            await asyncio.wait_for(self._got_data.wait(), timeout)
        except asyncio.TimeoutError:
            raise RuntimeError("Connected but the trainer sent no FE-C data. Pedal a few strokes "
                               "to wake it, and check that no other app is connected.") from None

    async def read_info(self):
        for _ in range(3):  # requests are occasionally ignored: retry what is missing
            missing = [pg for pg, key in ((P.P_MANUFACTURER, "manufacturer_id"),
                                          (P.P_PRODUCT, "sw_version")) if key not in self.info]
            if not missing:
                break
            for page in missing:
                await self.link.send(P.fec_request_page(page))
                await asyncio.sleep(1.0)
            await asyncio.sleep(1.0)
        return self.info

    @property
    def fresh(self):
        return time.monotonic() - self.last_seen < 3

    async def set_target_power(self, watts: float) -> bool:
        return await self.link.send(P.fec_target_power(watts))

    async def set_resistance(self, percent: float) -> bool:
        return await self.link.send(P.fec_basic_resistance(percent))

    async def set_grade(self, grade_pct: float, crr: float = 0.004) -> bool:
        return await self.link.send(P.fec_track_resistance(grade_pct, crr))

    async def set_user_config(self, user_kg: float, bike_kg: float) -> bool:
        return await self.link.send(P.fec_user_config(user_kg, bike_kg))

    # ---- calibration
    async def calibrate(self, mode: int, timeout: float = 180,
                        coast_hi: float = 30, coast_lo: float = 10) -> dict:
        self.speed_samples = []
        try:
            res = await self._calibrate(mode, timeout)
            if mode & P.CAL_SPINDOWN:
                # the trainer may report before the flywheel is below coast_lo: keep listening
                for _ in range(16):
                    if P.coast_down_time(self.speed_samples, coast_hi, coast_lo) is not None \
                            or self.speed_kmh < coast_lo:
                        break
                    await asyncio.sleep(0.5)
                res["coast_s"] = P.coast_down_time(self.speed_samples, coast_hi, coast_lo)
                res["coast_range"] = f"{coast_hi:g}-{coast_lo:g}"
                res["speed_samples"] = list(self.speed_samples)
            return res
        finally:
            self.speed_samples = None

    async def _calibrate(self, mode: int, timeout: float) -> dict:
        while not self._cal_q.empty():
            self._cal_q.get_nowait()
        progress = None
        started = time.monotonic()
        last_send = -99.0
        sends = 0
        acknowledged = False

        while time.monotonic() - started < timeout:
            now = time.monotonic()
            # Re-send a couple of times in case the request was lost, but not too often:
            # some trainers run the routine without sending progress pages, and a repeated
            # request could restart it.
            if not acknowledged and sends < 3 and now - last_send > 5:
                ok = await self.link.send(P.fec_calibration_request(mode))
                log.debug("calibration request sent (ok=%s)", ok)
                sends += 1
                last_send = now
            try:
                d = await asyncio.wait_for(self._cal_q.get(), 0.5)
            except asyncio.TimeoutError:
                d = None
            if d and d["page"] == P.P_CAL_PROGRESS:
                acknowledged = True
                progress = d
            elif d and d["page"] == P.P_CALIBRATION:
                print()
                if progress:
                    d.setdefault("target_speed_kmh", progress.get("target_speed_kmh"))
                    d.setdefault("target_spindown_ms", progress.get("target_spindown_ms"))
                    d.setdefault("temp_condition", progress.get("temp_condition"))
                return d
            status_line(self._guidance(mode, progress, acknowledged, now - started))
        print()
        return {"error": f"no calibration result within {timeout:.0f}s"}

    def _guidance(self, mode, pr, acknowledged, elapsed):
        cur = f"{self.speed_kmh:5.1f} km/h"
        if not acknowledged:
            return f"[{elapsed:4.0f}s] Waiting for the trainer to start calibration...  speed {cur}"
        tgt = pr.get("target_speed_kmh")
        tgt_s = f"{tgt:.1f} km/h" if tgt else "?"
        temp = pr.get("temperature_c")
        temp_s = f"{temp:.1f}C ({pr['temp_condition']})" if temp is not None else pr["temp_condition"]
        sc = pr["speed_condition"]
        if pr["spindown_pending"]:
            if sc == "too low":
                act = f"PEDAL UP to {tgt_s}"
            elif sc == "ok":
                act = "STOP PEDALLING - let it coast"
            else:
                act = f"follow trainer (target {tgt_s})"
        elif pr["zero_offset_pending"]:
            act = "DON'T PEDAL - measuring zero offset"
        else:
            act = "finishing..."
        return f"[{elapsed:4.0f}s] {act:34s} speed {cur}  temp {temp_s}"


# =============================================================== power meters
class PowerMeterBase:
    def __init__(self, via: str):
        self.via = via
        self.power_w = None
        self.cadence = None
        self.balance = None
        self.info = {}
        self.last_seen = 0.0
        self._got_data = asyncio.Event()

    @property
    def fresh(self):
        return time.monotonic() - self.last_seen < 3

    async def _wait_data(self, timeout=40):
        try:
            await asyncio.wait_for(self._got_data.wait(), timeout)
        except asyncio.TimeoutError:
            raise RuntimeError("Power meter connected but sent no data - spin the cranks.") from None


class AntPowerMeter(PowerMeterBase):
    def __init__(self, hub, device_number: int = 0):
        super().__init__("ant")
        self.hub, self.device_number = hub, device_number
        self.link = None
        self._cal_q: asyncio.Queue = asyncio.Queue()

    def on_page(self, page: bytes):
        d = P.decode_ant_power(page)
        pg = d["page"]
        if pg == 0x10:
            self.last_seen = time.monotonic()
            self._got_data.set()
            self.power_w, self.cadence, self.balance = d["power_w"], d["cadence"], d["balance"]
        elif pg == 0x01:
            self._cal_q.put_nowait(d)
        elif pg in (P.P_MANUFACTURER, P.P_PRODUCT):
            d.pop("page")
            self.info.update(d)

    async def start(self, trainer_ant_id: int | None = None):
        self.link = await self.hub.channel(P.ANT_TYPE_POWER, P.ANT_PERIOD_POWER,
                                           self.device_number, self.on_page, "pedals")
        await self._wait_data()
        if self.device_number == 0:
            # wildcard pairing: make sure we did not grab the trainer's own power broadcast
            if trainer_ant_id and self.link.paired_id == trainer_ant_id:
                raise RuntimeError(self._wrong_device_msg())
            await self.link.send(P.fec_request_page(P.P_MANUFACTURER))
            for _ in range(40):
                if "manufacturer_id" in self.info:
                    break
                await asyncio.sleep(0.5)
            if self.info.get("manufacturer_id") == 89:
                raise RuntimeError(self._wrong_device_msg())

    def _wrong_device_msg(self):
        return ("ANT+ paired with the trainer's own power broadcast instead of the pedals. "
                "Run `scan` and pass the pedals' number with --pedals-ant-id.")

    async def zero_offset(self, timeout=20) -> dict:
        while not self._cal_q.empty():
            self._cal_q.get_nowait()
        if not await self.link.send(P.power_manual_zero_request()):
            return {"error": "pedals did not acknowledge the zero request"}
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            try:
                d = await asyncio.wait_for(self._cal_q.get(), 1)
            except asyncio.TimeoutError:
                continue
            if "cal_success" in d:
                return {"success": d["cal_success"], "offset": d["cal_value"]}
        return {"error": "no zero-offset response from pedals"}

    @property
    def description(self):
        return self.link.description if self.link else "ANT+"


class BlePowerMeter(PowerMeterBase):
    def __init__(self, device):
        super().__init__("ble")
        self.device = device
        self.client = None
        self._cad = P.CadenceFromCrank()
        self._last_crank = 0.0
        self._cp_q: asyncio.Queue = asyncio.Queue()

    async def start(self):
        self.client = await ble_connect(self.device, "power pedals")

        def on_measure(_c, data):
            raw.debug("BLE cps rx %s", bytes(data).hex(" "))
            d = P.decode_cps_measurement(data)
            self.last_seen = time.monotonic()
            self._got_data.set()
            self.power_w = d["power_w"]
            self.balance = d.get("balance")
            if "crank_revs" in d:
                rpm = self._cad.update(d["crank_revs"], d["crank_time"])
                if rpm is not None:
                    self.cadence = round(rpm)
                    self._last_crank = time.monotonic()
                elif time.monotonic() - self._last_crank > 3:
                    self.cadence = 0  # no new crank revolution: stopped pedalling
        await self.client.start_notify(P.CPS_MEASUREMENT, on_measure)
        if self.client.services.get_characteristic(P.CPS_CONTROL_POINT):
            def on_cp(_c, data):
                raw.debug("BLE cps cp rx %s", bytes(data).hex(" "))
                r = P.decode_cps_control_response(data)
                if r:
                    self._cp_q.put_nowait(r)
            try:
                await self.client.start_notify(P.CPS_CONTROL_POINT, on_cp)
            except Exception as e:
                log.debug("cannot subscribe to CPS control point: %s", e)
        await self._wait_data()

    async def zero_offset(self, timeout=20) -> dict:
        if not self.client.services.get_characteristic(P.CPS_CONTROL_POINT):
            return {"error": "pedals expose no Cycling Power control point over Bluetooth"}
        while not self._cp_q.empty():
            self._cp_q.get_nowait()
        try:
            await self.client.write_gatt_char(P.CPS_CONTROL_POINT,
                                              bytes([P.CPS_OP_OFFSET_COMPENSATION]), response=True)
        except Exception as e:
            return {"error": f"write failed: {e}"}
        try:
            r = await asyncio.wait_for(self._cp_q.get(), timeout)
        except asyncio.TimeoutError:
            return {"error": "no zero-offset response from pedals"}
        return {"success": r["result"] == "success", "offset": r.get("offset"), "detail": r["result"]}

    async def close(self):
        if self.client and self.client.is_connected:
            try:
                await self.client.disconnect()
            except Exception:
                pass

    @property
    def description(self):
        return f"Bluetooth {getattr(self.device, 'name', '') or ''} [{getattr(self.device, 'address', self.device)}]"


# =============================================================== heart rate straps
class HeartRateBase:
    def __init__(self, via: str):
        self.via = via
        self.bpm = None
        self.last_seen = 0.0
        self._got_data = asyncio.Event()

    @property
    def fresh(self):
        return time.monotonic() - self.last_seen < 5

    def _set(self, bpm):
        if bpm:
            self.bpm = bpm
            self.last_seen = time.monotonic()
            self._got_data.set()

    async def _wait_data(self, timeout=30):
        try:
            await asyncio.wait_for(self._got_data.wait(), timeout)
        except asyncio.TimeoutError:
            raise RuntimeError("Heart-rate strap connected but sent no data - wet the "
                               "electrodes and put it on.") from None


class AntHeartRate(HeartRateBase):
    def __init__(self, hub, device_number: int = 0):
        super().__init__("ant")
        self.hub, self.device_number = hub, device_number
        self.link = None

    def on_page(self, page: bytes):
        self._set(P.decode_ant_hr(page))

    async def start(self):
        self.link = await self.hub.channel(P.ANT_TYPE_HR, P.ANT_PERIOD_HR, self.device_number,
                                           self.on_page, "heart rate")
        await self._wait_data()

    async def close(self):
        pass

    @property
    def description(self):
        return self.link.description if self.link else "ANT+"


class BleHeartRate(HeartRateBase):
    def __init__(self, device):
        super().__init__("ble")
        self.device = device
        self.client = None

    async def start(self):
        self.client = await ble_connect(self.device, "heart-rate strap")

        def on_hr(_c, data):
            raw.debug("BLE hr rx %s", bytes(data).hex(" "))
            self._set(P.decode_hr_measurement(data))
        await self.client.start_notify(P.HR_MEASUREMENT, on_hr)
        await self._wait_data()

    async def close(self):
        if self.client and self.client.is_connected:
            try:
                await self.client.disconnect()
            except Exception:
                pass

    @property
    def description(self):
        return f"Bluetooth {getattr(self.device, 'name', '') or ''} [{getattr(self.device, 'address', self.device)}]"
