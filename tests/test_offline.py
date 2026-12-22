"""Offline tests: protocol decoding plus a simulated trainer driving the calibration loop."""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from trainercal import protocol as P  # noqa: E402
from trainercal.devices import Trainer  # noqa: E402


def test_frame_roundtrip():
    page = P.fec_calibration_request(P.CAL_SPINDOWN)
    frame = P.ant_frame(page)
    assert frame[:4] == bytes([0xA4, 0x09, 0x4F, 0x05])
    cs = 0
    for b in frame[:-1]:
        cs ^= b
    assert frame[-1] == cs
    assert P.ant_unframe(frame) == [page]
    # two messages in one notification
    assert P.ant_unframe(frame + P.ant_frame(page, 0x4E)) == [page, page]


def test_decode_fec():
    # page 0x02: spindown pending, temp ok (2<<4), speed too low (1<<6), 22.5C, 30 km/h, 2000 ms
    spd = round(30 / 3.6 * 1000)
    p = bytes([0x02, 0x80, (1 << 6) | (2 << 4), int((22.5 + 25) / 0.5), spd & 0xFF, spd >> 8, 0xD0, 0x07])
    d = P.decode_fec(p)
    assert d["spindown_pending"] and not d["zero_offset_pending"]
    assert d["speed_condition"] == "too low" and d["temp_condition"] == "ok"
    assert d["temperature_c"] == 22.5 and abs(d["target_speed_kmh"] - 30) < 0.01
    assert d["target_spindown_ms"] == 2000
    # page 0x01 response: spindown ok, 1234 ms, zero offset invalid
    r = P.decode_fec(bytes([0x01, 0x80, 0xFF, 95, 0xFF, 0xFF, 0xD2, 0x04]))
    assert r["spindown_ok"] and r["spindown_ms"] == 1234 and r["zero_offset"] is None
    assert r["temperature_c"] == 22.5
    # page 0x19 trainer data: 250 W, power calibration required flag
    t = P.decode_fec(bytes([0x19, 1, 90, 0, 0, 250, 0x10 | 0, 0x30]))
    assert t["power_w"] == 250 and t["cadence"] == 90 and t["power_cal_required"]
    assert t["fe_state"] == "in use"
    # target power encoding: 0.25 W units
    assert P.fec_target_power(200)[6:] == bytes([0x20, 0x03])


def test_power_pages():
    d = P.decode_ant_power(bytes([0x10, 5, 0xB2, 88, 0x10, 0x27, 0x2C, 0x01]))
    assert d["power_w"] == 300 and d["cadence"] == 88 and d["balance"] == 0xB2
    c = P.decode_ant_power(bytes([0x01, 0xAC, 0, 0, 0, 0, 0xF6, 0xFF]))
    assert c["cal_success"] and c["cal_value"] == -10
    # BLE CPS: flags balance + crank data; 215 W
    m = P.decode_cps_measurement(bytes([0x21, 0x00, 0xD7, 0x00, 100, 0x0A, 0x00, 0x00, 0x04]))
    assert m["power_w"] == 215 and m["balance"] == 50 and m["crank_revs"] == 10
    cad = P.CadenceFromCrank()
    cad.update(10, 0)
    assert round(cad.update(11, 683)) == 90  # 1 rev in 683/1024 s = 90 rpm
    r = P.decode_cps_control_response(bytes([0x20, 0x0C, 0x01, 0x05, 0x00]))
    assert r["result"] == "success" and r["offset"] == 5


def test_coast_down_real_trainer():
    # speed samples from the first real trainer spindown (2026-12-15), trainer clock seconds
    s = [(12.5, 31.8), (14, 33.6), (15, 36.0), (15.5, 36.7), (16.5, 31.7), (17, 29.7),
         (18, 25.5), (18.5, 23.5), (19, 21.3), (19.5, 17.0), (20, 15.0), (20.5, 12.9),
         (21, 10.9), (21.5, 7.4), (22, 6.0)]
    assert abs(P.coast_down_time(s, 30, 10) - 4.203) < 0.01
    # pedalling back above 30 restarts timing; no complete coast -> None
    assert P.coast_down_time([(0, 31), (1, 25), (2, 32), (3, 20)], 30, 10) is None
    clk = P.SpeedClock()
    assert [clk.update(r) for r in (250, 254, 2)] == [0, 1.0, 2.0]  # rollover


class FakeLink:
    """Simulates a trainer: progress pages, then a spindown result."""

    def __init__(self):
        self.sent = []
        self.on_page = None
        self.description = "fake"
        self.paired_id = None

    async def open(self, on_page):
        self.on_page = on_page
        on_page(bytes([0x10, 25, 0, 0, 0, 0, 0xFF, 0x30]))

    async def send(self, payload):
        self.sent.append(bytes(payload))
        if payload[0] == P.P_CALIBRATION:
            asyncio.get_running_loop().create_task(self._simulate())
        return True

    async def _simulate(self):
        spd = round(35 / 3.6 * 1000)
        for cond in (1, 1, 2):
            await asyncio.sleep(0.2)
            self.on_page(bytes([0x02, 0x80, (cond << 6) | (2 << 4), 90, spd & 0xFF, spd >> 8, 0xFF, 0xFF]))
        await asyncio.sleep(0.2)
        self.on_page(bytes([0x01, 0x80, 0xFF, 90, 0xFF, 0xFF, 0x3C, 0x0A]))


def test_calibration_flow():
    async def run():
        tr = Trainer(FakeLink(), "fake")
        await tr.start(timeout=2)
        return await tr.calibrate(P.CAL_SPINDOWN, timeout=10), tr.link.sent

    res, sent = asyncio.run(run())
    assert sent == [P.fec_calibration_request(P.CAL_SPINDOWN)]  # not re-sent once acknowledged
    assert res["spindown_ok"] and res["spindown_ms"] == 2620
    assert abs(res["target_speed_kmh"] - 35) < 0.01 and res["temp_condition"] == "ok"


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok ", name)
