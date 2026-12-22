"""Transports: ANT+ USB stick (openant) and Bluetooth LE (bleak)."""
from __future__ import annotations

import asyncio
import logging
import os
import re
import threading
import time

from . import protocol as P

log = logging.getLogger("trainercal")
raw = logging.getLogger("trainercal.raw")


# =============================================================== ANT+
def _prepare_libusb():
    """openant uses pyusb, which needs libusb-1.0.dll on Windows; libusb-package ships one."""
    try:
        import libusb_package
        lib = libusb_package.get_library_path()
        if lib:
            d = os.path.dirname(str(lib))
            os.environ["PATH"] = d + os.pathsep + os.environ.get("PATH", "")
            if hasattr(os, "add_dll_directory"):
                os.add_dll_directory(d)
            # pyusb caches the first libusb it loads: load this one by path, so a packaged app
            # (where the library sits inside the bundle, off the search path) finds it too
            import usb.backend.libusb1 as libusb1
            libusb1.get_backend(find_library=lambda _name: str(lib))
    except Exception as e:  # pragma: no cover
        log.debug("libusb-package not usable: %s", e)


def _safe_node_class():
    """openant's Node parses some stick replies (capabilities, version) without length checks;
    a short reply raises inside its receive thread, which then dies silently. Wrap it."""
    from openant.easy.node import Node

    class SafeNode(Node):
        def _worker_response(self, channel, event, data):
            try:
                super()._worker_response(channel, event, data)
            except (IndexError, ValueError, UnicodeDecodeError) as e:
                log.debug("ignored malformed ANT response event=%#x data=%r (%s)", event, data, e)
                with self._responses_cond:
                    self._responses.append((channel, event, data))
                    self._responses_cond.notify()

    return SafeNode


class AntHub:
    """One ANT+ USB stick; several channels (trainer, pedals) can share it."""

    def __init__(self):
        self.node = None
        self.loop = None
        self._thread = None
        self._send_lock = threading.Lock()
        self.channels = []

    async def open(self):
        self.loop = asyncio.get_running_loop()
        await asyncio.to_thread(self._open_blocking)

    def _open_blocking(self):
        _prepare_libusb()
        Node = _safe_node_class()
        try:
            self.node = Node()
        except Exception as e:
            drv = ("make sure it uses the WinUSB driver (install it once with Zadig - see "
                   "README)" if os.name == "nt" else "unplug it and plug it back in")
            raise RuntimeError(
                f"Could not open the ANT+ USB stick. Plug it in, and {drv}. Close Zwift, "
                f"Garmin Express and other apps that may hold the stick. ({e!r})") from e
        try:
            self.node.set_network_key(0x00, P.ANTPLUS_NETWORK_KEY)
        except Exception as e:
            try:
                self.node.stop()  # its worker thread would otherwise keep the process alive
            except Exception:
                pass
            self.node = None
            raise RuntimeError(
                "The ANT+ stick was found but did not answer. "
                + ("If it still uses the libusb-win32 driver, switch it to WinUSB with Zadig "
                   "(see README). " if os.name == "nt" else "") +
                "Otherwise unplug it, wait "
                "5 s, plug it back in, and close any other app that uses it (Zwift, Garmin "
                f"Express, TrainerRoad...). ({e!r})") from e
        self._thread = threading.Thread(target=self.node.start, name="ant-dispatch", daemon=True)
        self._thread.start()

    async def channel(self, device_type: int, period: int, device_number: int, on_page, label: str):
        link = AntLink(self, device_type, period, device_number, on_page, label)
        await asyncio.to_thread(link._open_blocking)
        self.channels.append(link)
        return link

    async def close(self):
        if not self.node:
            return

        def _close():
            for ch in self.channels:
                try:
                    ch.ch.close()
                except Exception:
                    pass
            try:
                self.node.stop()
            except Exception:
                pass
        await asyncio.wait_for(asyncio.to_thread(_close), 15)
        self.node = None


class AntLink:
    def __init__(self, hub: AntHub, device_type, period, device_number, on_page, label):
        self.hub, self.device_type, self.period = hub, device_type, period
        self.device_number, self.on_page, self.label = device_number, on_page, label
        self.ch = None
        self.paired_id = None

    def _open_blocking(self):
        from openant.easy.channel import Channel
        node = self.hub.node
        ch = node.new_channel(Channel.Type.BIDIRECTIONAL_RECEIVE, 0x00)
        loop = self.hub.loop

        def cb(data):
            data = bytes(data)
            dev_id = data[9] | (data[10] << 8) if len(data) >= 13 else None
            raw.debug("ANT %s rx %s id=%s", self.label, data[:8].hex(" "), dev_id)
            loop.call_soon_threadsafe(self._dispatch, data[:8], dev_id)

        ch.on_broadcast_data = cb
        ch.on_acknowledge_data = cb
        ch.on_burst_data = lambda d: None
        ch.set_search_timeout(0xFF)
        ch.set_id(self.device_number, self.device_type, 0)
        try:
            ch.enable_extended_messages(1)  # adds device number to each message
        except Exception as e:
            log.debug("extended messages not supported: %s", e)
        ch.set_period(self.period)
        ch.set_rf_freq(P.ANT_RF_FREQ)
        ch.open()
        self.ch = ch

    async def open(self, on_page):
        """Channel is already open (created by AntHub.channel); just (re)bind the handler."""
        self.on_page = on_page

    def _dispatch(self, page, dev_id):
        if dev_id is not None:
            self.paired_id = dev_id
        self.on_page(page)

    async def send(self, payload: bytes) -> bool:
        return await asyncio.to_thread(self._send_blocking, bytes(payload))

    def _send_blocking(self, payload: bytes, attempts: int = 3, timeout: float = 1.0) -> bool:
        """Acknowledged send with a short wait for the trainer's confirmation.
        (openant's own wait is up to 10 s per attempt, which stalled the ride loop.)"""
        raw.debug("ANT %s tx %s", self.label, payload.hex(" "))
        with self.hub._send_lock:
            for attempt in range(attempts):
                try:
                    self.hub.node.ant.send_acknowledged_data(self.ch.id, list(payload))
                except Exception as e:
                    raw.debug("ANT %s send error: %s", self.label, e)
                    continue
                result = self._wait_tx(timeout)
                if result:
                    return True
                raw.debug("ANT %s ack %s (attempt %d)", self.label,
                          "failed" if result is False else "timed out", attempt + 1)
        return False

    def _wait_tx(self, timeout: float):
        """True = confirmed, False = failed, None = no answer within timeout."""
        from openant.base.message import Message
        ok_code = Message.Code.EVENT_TRANSFER_TX_COMPLETED
        fail_code = Message.Code.EVENT_TRANSFER_TX_FAILED
        node = self.hub.node
        end = time.monotonic() + timeout
        with node._event_cond:
            while True:
                for m in list(node._events):
                    ch, _ev, data = m
                    if ch == self.ch.id and data and data[0] in (ok_code, fail_code):
                        node._events.remove(m)
                        return data[0] == ok_code
                while len(node._events) > 200:  # unrelated channel events pile up: drop oldest
                    node._events.popleft()
                left = end - time.monotonic()
                if left <= 0:
                    return None
                node._event_cond.wait(left)

    @property
    def description(self):
        return f"ANT+ #{self.paired_id}" if self.paired_id else "ANT+"


async def ant_scan(seconds: float = 15.0) -> list[dict]:
    """List every ANT+ device in range (uses openant's background scanner)."""
    hub = AntHub()
    await hub.open()
    from openant.devices.scanner import Scanner  # noqa: E402 (uses hub.node, a SafeNode)
    found: dict = {}

    def run():
        sc = Scanner(hub.node, device_id=0, device_type=0)
        time.sleep(seconds)
        for t in list(sc.found):
            c = sc.common.get(f"{t[0]}:{t[1]}")
            info = {}
            if c is not None and c.manufacturer_id not in (None, 0xFFFF):  # 0xFFFF = not received
                info.update(manufacturer=P.manufacturer_name(c.manufacturer_id), model=c.model_no)
            if c is not None and c.serial_no not in (None, 0xFFFFFFFF):
                info.update(sw=c.software_ver, serial=c.serial_no)
            found[t] = info
    try:
        await asyncio.to_thread(run)
    finally:
        await hub.close()
    names = {P.ANT_TYPE_FEC: "FE-C trainer", P.ANT_TYPE_POWER: "power meter",
             121: "speed/cadence", 122: "cadence", 123: "speed", 120: "heart rate"}
    return [{"device_number": t[0], "type": names.get(t[1], f"type {t[1]}"), **info}
            for t, info in sorted(found.items())]


# =============================================================== Bluetooth LE
TRAINER_NAME = re.compile(r"tacx|flux", re.I)


_scan_lock = None


def _ble_lock():
    global _scan_lock
    if _scan_lock is None:
        _scan_lock = asyncio.Lock()
    return _scan_lock


async def ble_scan(seconds: float = 8.0):
    from bleak import BleakScanner
    async with _ble_lock():
        found = await BleakScanner.discover(timeout=seconds, return_adv=True)
    out = []
    for dev, adv in found.values():
        uuids = [u.lower() for u in (adv.service_uuids or [])]
        name = adv.local_name or dev.name or ""
        out.append({
            "device": dev, "address": dev.address, "name": name, "rssi": adv.rssi,
            "fec": P.FEC_BLE_SERVICE in uuids, "ftms": P.FTMS_SERVICE in uuids,
            "cps": P.CPS_SERVICE in uuids, "hr": P.HR_SERVICE in uuids,
        })
    return out


async def ble_watch(on_found, seconds: float = 20.0, stop: asyncio.Event | None = None):
    """Scan for `seconds` (or until `stop` is set), calling on_found(d) each time a device is
    heard. d has the same keys as ble_scan(); flags and name merge over a device's packets."""
    from bleak import BleakScanner
    seen: dict = {}

    def cb(dev, adv):
        uuids = [u.lower() for u in (adv.service_uuids or [])]
        d = seen.setdefault(dev.address, {"address": dev.address, "name": "", "fec": False,
                                          "ftms": False, "cps": False, "hr": False})
        d["device"], d["rssi"] = dev, adv.rssi
        d["name"] = adv.local_name or dev.name or d["name"]
        d["fec"] |= P.FEC_BLE_SERVICE in uuids
        d["ftms"] |= P.FTMS_SERVICE in uuids
        d["cps"] |= P.CPS_SERVICE in uuids
        d["hr"] |= P.HR_SERVICE in uuids
        try:
            on_found(dict(d))
        except Exception:
            log.exception("scan callback")

    async with _ble_lock():
        scanner = BleakScanner(detection_callback=cb)
        await scanner.start()
        try:
            if stop is None:
                await asyncio.sleep(seconds)
            else:
                try:
                    await asyncio.wait_for(stop.wait(), seconds)
                except asyncio.TimeoutError:
                    pass
        finally:
            await scanner.stop()


def _looks_like_trainer(d) -> bool:
    return d["fec"] or d["ftms"] or bool(TRAINER_NAME.search(d["name"]))


async def find_ble_trainer(address: str | None = None):
    from bleak import BleakScanner
    if address:
        async with _ble_lock():
            dev = await BleakScanner.find_device_by_address(address, timeout=15)
        if not dev:
            raise RuntimeError(f"Trainer {address} not found over Bluetooth.")
        return dev
    for _ in range(2):
        cands = [d for d in await ble_scan(8) if _looks_like_trainer(d)]
        if cands:
            cands.sort(key=lambda d: (not d["fec"], -(d["rssi"] or -999)))
            log.info("Bluetooth trainer: %s [%s]", cands[0]["name"], cands[0]["address"])
            return cands[0]["device"]
    raise RuntimeError("No FE-C trainer found over Bluetooth. Pedal to wake it up, and make "
                       "sure Zwift / the maker's app / phone are not connected to it.")


async def find_ble_pedals(address: str | None = None, name: str | None = None):
    from bleak import BleakScanner
    if address:
        async with _ble_lock():
            dev = await BleakScanner.find_device_by_address(address, timeout=15)
        if not dev:
            raise RuntimeError(f"Power meter {address} not found over Bluetooth.")
        return dev
    for _ in range(2):
        cands = [d for d in await ble_scan(8) if d["cps"] and not _looks_like_trainer(d)]
        if name:
            cands = [d for d in cands if name.lower() in d["name"].lower()]
        if len(cands) == 1:
            log.info("Bluetooth power meter: %s [%s]", cands[0]["name"], cands[0]["address"])
            return cands[0]["device"]
        if len(cands) > 1:
            lst = ", ".join(f"{d['name']} [{d['address']}]" for d in cands)
            raise RuntimeError(f"Several power meters found ({lst}); pick one with --pedals-ble.")
    raise RuntimeError("No Bluetooth power meter found. Spin the cranks to wake the pedals and "
                       "disconnect them from the phone / head unit apps.")


class BleFecLink:
    """FE-C over BLE: ANT FE-C pages tunnelled through a custom GATT service."""

    def __init__(self, device):
        self.device = device
        self.client = None
        self._response = True

    async def open(self, on_page):
        from .devices import ble_connect
        self.client = await ble_connect(self.device, "trainer")
        tx = self.client.services.get_characteristic(P.FEC_BLE_TX)
        if tx is None or self.client.services.get_characteristic(P.FEC_BLE_RX) is None:
            await self.client.disconnect()
            raise RuntimeError("Connected, but this device has no FE-C-over-Bluetooth service. "
                               "Update the trainer firmware or use --via ant.")
        self._response = "write" in tx.properties

        def handler(_c, data):
            raw.debug("BLE fec rx %s", bytes(data).hex(" "))
            for page in P.ant_unframe(data):
                on_page(page)
        await self.client.start_notify(P.FEC_BLE_RX, handler)

    async def send(self, payload: bytes) -> bool:
        frame = P.ant_frame(payload)
        raw.debug("BLE fec tx %s", frame.hex(" "))
        try:
            await self.client.write_gatt_char(P.FEC_BLE_TX, frame, response=self._response)
            return True
        except Exception as e:
            log.debug("BLE write failed: %s", e)
            return False

    async def close(self):
        if self.client and self.client.is_connected:
            try:
                await self.client.disconnect()
            except Exception:
                pass

    @property
    def description(self):
        return f"Bluetooth {getattr(self.device, 'name', '') or ''} [{getattr(self.device, 'address', self.device)}]"


async def find_ble_device(address: str, timeout: float = 15):
    """Find a known device by address (pedals, strap, trainer), or None."""
    from bleak import BleakScanner
    async with _ble_lock():
        return await BleakScanner.find_device_by_address(address, timeout=timeout)
