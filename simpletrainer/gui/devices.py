"""Finding and connecting the trainer, the rider's pedals and heart-rate strap (async).

Also a demo set of simulated devices, so the app can be tried without the bike.
"""
from __future__ import annotations

import asyncio
import logging
import math
import random
import time

from trainercal import devices as D
from trainercal import links as L

log = logging.getLogger("simpletrainer")


SLOTS = ("trainer", "pedals", "hrm")
HINTS = {"trainer": "Pedal a few strokes to wake it", "pedals": "Spin the cranks to wake them",
         "hrm": "Wet the strap and put it on"}


def kinds_of(d: dict) -> list[str]:
    """Which boxes a scanned Bluetooth device belongs in."""
    trainer_like = d["fec"] or d["ftms"] or bool(L.TRAINER_NAME.search(d["name"] or ""))
    out = ["trainer"] if trainer_like else []
    if d["cps"] and not trainer_like:
        out.append("pedals")
    if d["hr"]:
        out.append("hrm")
    return out


def same_trainer(a: dict, b: dict) -> bool:
    if a.get("via") != b.get("via"):
        return False
    if a.get("via") == "ant":
        return bool(a.get("ant_id")) and a.get("ant_id") == b.get("ant_id")
    return bool(a.get("address")) and a.get("address") == b.get("address")


class DeviceSet:
    """The devices of one session. Each slot: object or None, plus a status text."""

    def __init__(self, settings, user, demo: bool = False):
        self.settings, self.user, self.demo = settings, user, demo
        self.trainer = self.pedals = self.hrm = None
        self.status = {"trainer": "not connected", "pedals": "not connected", "hrm": "not connected"}
        self._hub = None
        self._closers = {"hub": [], "trainer": [], "pedals": [], "hrm": []}
        self._locks = {k: asyncio.Lock() for k in SLOTS}

    # ------------------------------------------------------------------ helpers
    async def _ant_hub(self):
        if self._hub is None:
            self._hub = L.AntHub()
            await self._hub.open()
            self._closers["hub"].append(self._hub.close)
        return self._hub

    def trainer_cfg(self) -> dict:
        """This rider's last trainer; else the last one anybody used; else 'any trainer'."""
        u = self.user["trainer"]
        return u if (u.get("address") or u.get("ant_id")) else self.settings["trainer"]

    def remember_trainer(self, cfg: dict):
        cfg = {k: cfg.get(k) for k in ("via", "address", "name", "ant_id")}
        self.user["trainer"] = dict(cfg)
        self.user.save()
        self.settings["trainer"] = dict(cfg)
        known = [k for k in self.settings["trainers"] if not same_trainer(k, cfg)]
        self.settings["trainers"] = known + [dict(cfg)]
        self.settings.save()

    def saved(self, slot) -> dict:
        return self.trainer_cfg() if slot == "trainer" else self.user[slot]

    def is_up(self, slot) -> bool:
        return getattr(self, slot) is not None and self.status[slot] in ("ok", "demo")

    def busy(self, slot) -> bool:
        return self._locks[slot].locked()

    def is_saved(self, slot, d: dict) -> bool:
        cfg = self.saved(slot)
        return cfg.get("via", "ble") != "ant" and bool(cfg.get("address")) and \
            cfg["address"] == d.get("address")

    def describe(self, slot):
        dev = getattr(self, slot)
        return getattr(dev, "description", "") if dev else ""

    # ------------------------------------------------------------------ connect
    async def connect_trainer(self, dev=None):
        if self.demo:
            self.trainer = DemoTrainer()
            self.status["trainer"] = "demo"
            return
        t = dict(self.trainer_cfg())
        self.status["trainer"] = "connecting..."
        try:
            if t["via"] == "ant":
                hub = await self._ant_hub()
                tr = D.Trainer(None, "ant")
                tr.link = await hub.channel(17, 8192, int(t.get("ant_id") or 0), tr.on_page, "trainer")
                t["name"] = t.get("name") or (f"ANT+ #{t['ant_id']}" if t.get("ant_id") else "ANT+ trainer")
            else:
                if dev is None and t.get("address"):
                    dev = await L.find_ble_device(t["address"])
                if dev is None:                     # not on: take whichever trainer is
                    if t.get("address"):
                        log.info("trainer %s not found, looking for any trainer", t.get("name"))
                    dev = await L.find_ble_trainer(None)
                link = L.BleFecLink(dev)
                self._closers["trainer"].append(link.close)
                tr = D.Trainer(link, "ble")
                t["address"], t["name"] = dev.address, dev.name
            await tr.start()
            self.remember_trainer(t)
            self.trainer = tr
            self.status["trainer"] = "ok"
            log.info("trainer ready (%s)", tr.via)
        except Exception as e:
            self.status["trainer"] = f"failed: {e}"
            raise

    async def connect_pedals(self, dev=None):
        if self.demo:
            self.pedals = DemoPedals(self.trainer)
            self.status["pedals"] = "demo"
            return
        p = self.user["pedals"]
        self.status["pedals"] = "connecting..."
        try:
            if p["via"] == "ant":
                pm = D.AntPowerMeter(await self._ant_hub(), int(p.get("ant_id") or 0))
                tid = self.trainer_cfg().get("ant_id")
                await pm.start(trainer_ant_id=int(tid) if tid else None)
            else:
                if dev is None and p.get("address"):
                    dev = await L.find_ble_device(p["address"])
                if dev is None and not p.get("address"):
                    dev = await L.find_ble_pedals(None, None)
                if dev is None:
                    raise RuntimeError(f"{p.get('name') or 'pedals'} not found - spin the cranks, "
                                       "or pick other pedals")
                pm = D.BlePowerMeter(dev)
                await pm.start()
                self._closers["pedals"].append(pm.close)
                p["address"], p["name"] = dev.address, dev.name
                self.user.save()
            self.pedals = pm
            self.status["pedals"] = "ok"
            log.info("pedals ready")
        except Exception as e:
            self.status["pedals"] = f"failed: {e}"
            raise

    async def connect_hrm(self, dev=None):
        if self.demo:
            self.hrm = DemoHr(self.trainer)
            self.status["hrm"] = "demo"
            return
        h = self.user["hrm"]
        if not (h.get("address") or h.get("ant_id")):
            self.status["hrm"] = "none chosen"
            return
        self.status["hrm"] = "connecting..."
        try:
            if h["via"] == "ant":
                hr = D.AntHeartRate(await self._ant_hub(), int(h.get("ant_id") or 0))
            else:
                if dev is None:
                    dev = await L.find_ble_device(h["address"])
                if dev is None:
                    raise RuntimeError(f"{h.get('name') or 'strap'} not found - put it on")
                hr = D.BleHeartRate(dev)
                self._closers["hrm"].append(hr.close)
            await hr.start()
            self.hrm = hr
            self.status["hrm"] = "ok"
            log.info("heart-rate strap ready")
        except Exception as e:
            self.status["hrm"] = f"failed: {e}"
            raise

    async def reconnect(self, slot: str, dev=None):
        """Drop and reconnect one device only (after picking another one)."""
        log.info("reconnecting %s only", slot)
        await self.ensure(slot, dev, force=True)

    async def ensure(self, slot: str, dev=None, force: bool = False):
        """Connect one slot, unless it is up already or being connected (force: redo it)."""
        lock = self._locks[slot]
        if lock.locked() and not force:
            return
        async with lock:
            if self.is_up(slot) and not force:
                return
            await self._drop(slot)
            await getattr(self, f"connect_{slot}")(dev)

    async def disconnect(self, slot: str, status="not connected"):
        async with self._locks[slot]:
            await self._drop(slot)
            self.status[slot] = status
            log.info("%s disconnected by the rider", slot)

    async def _drop(self, slot):
        if getattr(self, slot) is not None or self._closers[slot]:
            await self._close_slot(slot)
        setattr(self, slot, None)

    async def connect_saved(self, seconds: float = 20.0, on_change=None):
        """Connect every saved device that isn't up, with ONE Bluetooth scan: each device is
        connected the moment it is heard. Returns the slots that were not found."""
        if self.demo:
            for slot in SLOTS:
                await self.ensure(slot)
            return []
        tasks, want = [], {}
        for slot in SLOTS:
            if self.is_up(slot) or self.busy(slot):
                continue
            cfg = self.saved(slot)
            if cfg.get("via") == "ant":
                tasks.append(asyncio.create_task(self._try(slot)))
            elif cfg.get("address"):
                want[slot] = cfg["address"]
            elif slot != "hrm":
                want[slot] = None                    # nothing saved yet: the first one heard
            else:
                self.status["hrm"] = "none chosen"
        for slot in want:
            self.status[slot] = "searching..."
        if on_change:
            on_change()
        stop = asyncio.Event()

        def found(d):
            for slot, addr in list(want.items()):
                if (addr and d["address"] == addr) or (addr is None and slot in kinds_of(d)):
                    del want[slot]
                    log.info("%s heard: %s", slot, d["name"] or d["address"])
                    tasks.append(asyncio.create_task(self._try(slot, d["device"], on_change)))
            if not want:
                stop.set()

        if want:
            try:
                await L.ble_watch(found, seconds, stop)
            except Exception as e:
                log.warning("Bluetooth scan failed: %s", e)
        missing = list(want)
        for slot in missing:
            name = self.saved(slot).get("name") or {"trainer": "trainer", "pedals": "pedals",
                                                    "hrm": "strap"}[slot]
            self.status[slot] = f"failed: {name} not found - {HINTS[slot].lower()}"
        if on_change:
            on_change()
        if tasks:
            await asyncio.gather(*tasks)
        return missing + [s for s in SLOTS if self.status[s].startswith("failed") and s not in missing]

    async def _try(self, slot, dev=None, on_change=None):
        try:
            await self.ensure(slot, dev)
        except Exception as e:
            log.warning("%s: %s", slot, e)
        if on_change:
            on_change()

    async def close(self):
        for slot in ("hrm", "pedals", "trainer", "hub"):
            await self._close_slot(slot)

    async def _close_slot(self, slot):
        closers, self._closers[slot] = list(reversed(self._closers[slot])), []
        for c in closers:
            try:
                r = c()
                if asyncio.iscoroutine(r):
                    await asyncio.wait_for(r, 3)
            except Exception as e:
                log.info("closing a device: %s", e)


async def scan(kind: str, use_ant: bool, seconds: float = 10.0) -> list[dict]:
    """kind: 'trainer' | 'pedals' | 'hrm'. Returns choices {via, address, ant_id, name, label}."""
    out = []
    try:
        for d in await L.ble_scan(seconds):
            trainer_like = d["fec"] or d["ftms"] or bool(L.TRAINER_NAME.search(d["name"]))
            ok = {"trainer": trainer_like, "pedals": d["cps"] and not trainer_like,
                  "hrm": d["hr"]}[kind]
            if ok:
                out.append({"via": "ble", "address": d["address"], "ant_id": None,
                            "name": d["name"] or d["address"],
                            "label": f"Bluetooth  {d['name'] or '(no name)'}  [{d['address']}]  "
                                     f"{d['rssi']} dBm"})
    except Exception as e:
        log.warning("Bluetooth scan failed: %s", e)
    if use_ant:
        want = {"trainer": "FE-C trainer", "pedals": "power meter", "hrm": "heart rate"}[kind]
        try:
            for d in await L.ant_scan(seconds + 4):
                if d["type"] == want:
                    extra = f"  {d.get('manufacturer', '')}".rstrip()
                    out.append({"via": "ant", "address": None, "ant_id": d["device_number"],
                                "name": f"ANT+ #{d['device_number']}",
                                "label": f"ANT+  #{d['device_number']}{extra}"})
        except Exception as e:
            log.warning("ANT+ scan failed: %s", e)
    return out


# ====================================================================== demo devices
class DemoTrainer:
    """A pretend trainer: obeys ERG / resistance / grade, reads ~9 W under the pedals."""
    description = "demo trainer"
    via = "demo"

    def __init__(self):
        self.power_w, self.cadence, self.speed_kmh = 0, 0, 0.0
        self.fresh = True
        self._mode, self._value = "res", 10.0
        self._t0 = time.monotonic()
        self._p = 120.0
        self._task = asyncio.ensure_future(self._run())

    async def _run(self):
        while True:
            await asyncio.sleep(0.25)
            t = time.monotonic() - self._t0
            cad = 84 + 4 * math.sin(t / 23) + random.gauss(0, 1.5)
            speed = cad * 0.36
            if self._mode == "erg":
                want = self._value
            elif self._mode == "res":
                want = 0.0075 * self._value * speed * speed
            else:
                want = max(40.0, 150 + 32 * self._value)
            effort = 1 + 0.06 * math.sin(t / 11)          # the rider's effort wanders
            want = want * (effort if self._mode != "erg" else 1)
            self._p += (want - self._p) * 0.25
            self.power_w = round(self._p + random.gauss(0, 3))
            self.cadence, self.speed_kmh = round(cad), speed

    async def set_target_power(self, w):
        self._mode, self._value = "erg", w
        return True

    async def set_resistance(self, r):
        self._mode, self._value = "res", r
        return True

    async def set_grade(self, g, crr=0.004):
        self._mode, self._value = "grade", g
        return True

    async def set_user_config(self, kg, bike):
        return True


class DemoPedals:
    description = "demo pedals"
    via = "demo"
    fresh = True

    def __init__(self, trainer):
        self.tr = trainer

    @property
    def power_w(self):
        return None if self.tr.power_w is None else round(self.tr.power_w + 9 + random.gauss(0, 6))

    @property
    def cadence(self):
        return self.tr.cadence


class DemoHr:
    description = "demo strap"
    via = "demo"
    fresh = True

    def __init__(self, trainer):
        self.tr = trainer
        self._hr = 95.0

    @property
    def bpm(self):
        p = self.tr.power_w or 0
        self._hr += ((70 + p * 0.38) - self._hr) * 0.01
        return round(self._hr)
