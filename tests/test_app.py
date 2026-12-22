"""Trainer-app pieces without hardware: profiles, FIT workouts, ride engine, recording."""
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from simpletrainer import profiles as PR  # noqa: E402


def test_profiles_roundtrip():
    d = Path(tempfile.mkdtemp())
    users = PR.Users(d)
    assert users.list() == []
    a = users.create("Rider A", ftp=250)
    users.create("rider b", ftp=190)
    try:
        users.create("Rider A")
        raise AssertionError("duplicate name accepted")
    except ValueError:
        pass
    names = [u.name for u in users.list()]
    assert names == ["Rider A", "rider b"], names
    a["pedals"] = {"via": "ble", "address": "F8:B4:F0:0E:F7:57", "name": "V3 BLE", "ant_id": None}
    key = PR.User.pm_key({"address": "C5:93"}, a["pedals"])
    assert a.power_match(key) == {"a": 10.0, "b": 0.0}
    a.set_power_match(key, 8.123, 0.0412)
    a.save()
    a2 = users.get("Rider A")
    assert a2["ftp"] == 250 and a2.power_match(key)["a"] == 8.12
    assert a2["window"]["pct"] == 10.0               # defaults filled in
    users.rename(a2, "Rider C")
    assert users.get("Rider A") is None and users.get("Rider C")["ftp"] == 250
    lo, hi = a2.zone_watts(4)                        # 90-105 % of 250
    assert (lo, hi) == (225.0, 262.5), (lo, hi)
    s = PR.Settings(d)
    s["last_user"] = "Rider C"
    s["trainer"]["address"] = "C5:93:44:38:D7:20"
    s.save()
    s2 = PR.Settings(d)
    assert s2["last_user"] == "Rider C" and s2["trainer"]["address"].startswith("C5")
    assert s2["keys"]["pause"] == ["Space"]


def _sample(tmp):
    import make_sample_workout as M
    return M.build(Path(tmp) / "w.fit")


def test_fit_workout_import():
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from simpletrainer.workout import parse_fit
    w = parse_fit(_sample(tempfile.mkdtemp()))
    assert w.name == "Sweet spot 3x10"
    names = [s.name for s in w.steps]
    assert names == ["Warm up"] + ["Sweet spot", "Recover"] * 3 + \
        ["Spin until ready", "Zone 2", "Cool down"], names
    assert w.total_seconds == 600 + 3 * 780 + 300 + 300
    ss = w.steps[1]
    assert (ss.low, ss.high, ss.unit, ss.notes) == (88, 94, "pct", "Steady, seated")
    assert w.steps[7].seconds is None and w.steps[7].kind == "free"
    assert (w.steps[8].unit, w.steps[8].low) == ("zone", 2)
    assert (w.steps[9].unit, w.steps[9].low, w.steps[9].high) == ("w", 100, 130)


def test_nested_repeats():
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import make_sample_workout as M
    from fit_tool.fit_file_builder import FitFileBuilder
    from fit_tool.profile.messages.workout_message import WorkoutMessage
    from simpletrainer.workout import parse_fit
    # 2 x [ A, 3 x (B, C) ]  ->  A B C B C B C A B C B C B C
    steps = [M.step(0, "A", 60, 50, 60), M.step(1, "B", 30, 100, 110), M.step(2, "C", 30, 60, 70),
             M.repeat(3, 1, 3), M.repeat(4, 0, 2)]
    w = WorkoutMessage(); w.workout_name = "nested"; w.num_valid_steps = len(steps)
    b = FitFileBuilder(auto_define=True, min_string_size=50); b.add(w); b.add_all(steps)
    path = Path(tempfile.mkdtemp()) / "n.fit"; b.build().to_file(str(path))
    got = "".join(s.name for s in parse_fit(path).steps)
    assert got == "ABCBCBCABCBCBC", got


def test_player():
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from simpletrainer.workout import Player, parse_fit
    w = parse_fit(_sample(tempfile.mkdtemp()))
    zw = lambda z: {2: (137.5, 187.5)}[z]
    p = Player(w, 250, zw)
    assert p.watts() == (143.75, 125.0, 162.5)
    for _ in range(599):
        p.tick(1.0)
    assert p.index == 0 and abs(p.left - 1) < 1e-6
    assert p.tick(1.0) and p.index == 1 and p.step.name == "Sweet spot"
    p.adjust_intensity(+3)                          # whole workout +3 %
    t, lo, hi = p.watts()
    assert abs(t - 227.5 * 1.03) < 1e-6 and abs(lo - 220 * 1.03) < 1e-6
    assert abs(p.watts(w.steps[9])[0] - 115 * 1.03) < 1e-6     # watts targets scale too
    p.tick(3.0); p.prev()                           # within 5 s: back to previous step
    assert p.index == 0
    p.tick(10.0); p.prev()                          # later: restart this step
    assert p.index == 0 and p.in_step == 0
    for _ in range(7):
        p.next()
    assert p.step.seconds is None and p.watts() is None      # open free-ride step
    p.tick(10000)
    assert p.index == 7                             # open step waits for Next
    p.next(); p.next(); p.next()
    assert p.finished and p.step is None
    prof = p.profile(open_seconds=60)
    assert len(prof) == 10 and prof[7][2] is None and prof[-1][1] == w.total_seconds + 60


# ---------------------------------------------------------------- ride engine (fake devices)
class FakeTrainer:
    """Reacts to commands like a trainer: ERG holds the value; resistance gives ~6 W per %;
    slope gives 150 W + 30 W per % grade. Reads OFFSET W below the pedals."""
    def __init__(self):
        self.power_w, self.cadence, self.speed_kmh, self.fresh = 100, 85, 30.0, True
        self.cmds = []
    async def set_target_power(self, w):
        self.cmds.append(("erg", w)); self.power_w = round(w); return True
    async def set_resistance(self, r):
        self.cmds.append(("res", r)); self.power_w = round(6 * r); return True
    async def set_grade(self, g, crr):
        self.cmds.append(("grade", g)); self.power_w = round(150 + 30 * g); return True
    async def set_user_config(self, kg, bike):
        self.cmds.append(("cfg", kg, bike)); return True


class FakePedals:
    fresh = True
    def __init__(self, tr, offset=8.0):
        self.tr, self.offset, self.cadence = tr, offset, 85
    @property
    def power_w(self):
        return self.tr.power_w + self.offset


class FakeHr:
    fresh, bpm = True, 140


class Clock:
    def __init__(self):
        self.t = 0.0
    def __call__(self):
        return self.t


def _ride(engine, clock, seconds, dt=0.25):
    import asyncio
    async def go():
        for _ in range(int(seconds / dt)):
            clock.t += dt
            engine.tick()
            await asyncio.sleep(0)
            await asyncio.sleep(0)
    return go()


def test_engine_workout_ride():
    import asyncio
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import fitdecode
    from simpletrainer.engine import RideEngine, SLOPE
    from simpletrainer.workout import parse_fit
    d = Path(tempfile.mkdtemp())
    user = PR.Users(d).create("Rider A", ftp=250, weight_kg=72)
    settings = PR.Settings(d)
    w = parse_fit(_sample(d))
    clock, wall = Clock(), Clock()
    wall.t = 1766000000.0
    wallclock = lambda: wall.t + clock.t

    async def main():
        tr = FakeTrainer(); pm = FakePedals(tr); hr = FakeHr()
        e = RideEngine(user, settings, tr, pm, hr, workout=w, data_dir=d, pm_key="T|P",
                       clock=clock, wallclock=wallclock)
        await _ride(e, clock, 60)
        assert ("cfg", 72, 9.0) in tr.cmds                     # rider weight sent for slope
        assert abs(e.live.target - 143.75) < 0.01
        assert e.live.window == (125.0, 162.5), e.live.window   # window = the file's range
        assert "file" in e.live.window_label
        e.next_step()                                          # sweet spot 88-94 % of 250
        await _ride(e, clock, 30)
        assert abs(e.live.target - 227.5) < 0.01 and e.live.window == (220.0, 235.0)
        e.plus()                                               # whole workout +1 %
        await _ride(e, clock, 2)
        assert abs(e.live.target - 227.5 * 1.01) < 0.01
        e.window_step(+1)                                      # leave the file's window
        await _ride(e, clock, 2)
        assert e.live.window_label.startswith("±10%"), e.live.window_label
        e.toggle_strict()
        await _ride(e, clock, 10)
        assert e.live.control == "STRICT" and e.live.window_label == "strict"
        erg = [c for c in tr.cmds if c[0] == "erg"][-1][1]
        assert abs(erg - (227.5 * 1.01 - e.live.offset)) < 1.0, (erg, e.live.offset)
        t_before = e.ride_t
        e.toggle_pause()
        await _ride(e, clock, 20)
        assert e.ride_t == t_before and e.live.control == "PAUSED"
        e.toggle_pause()
        await _ride(e, clock, 5)
        e.set_mode(SLOPE)
        e.plus(); e.plus()
        await _ride(e, clock, 5)
        assert ("grade", 1.0) in tr.cmds and e.live.control == "SLOPE"
        summary = await e.finish()
        return e, summary

    e, s = asyncio.run(main())
    assert s["fit"].exists() and s["csv"].exists()
    assert 113 <= s["seconds"] <= 114.5, s["seconds"]          # 114 s ridden, pause excluded
    assert s["laps"] == 2, s["laps"]                          # warm-up (part) + sweet spot
    msgs = {}
    with fitdecode.FitReader(str(s["fit"]), check_crc=fitdecode.CrcCheck.RAISE) as fr:
        for f in fr:
            if isinstance(f, fitdecode.FitDataMessage):
                msgs.setdefault(f.name, []).append({fl.name: fl.value for fl in f.fields})
    recs = msgs["record"]
    assert len(recs) >= 112 and recs[30]["heart_rate"] == 140, len(recs)
    assert recs[30]["power"] - recs[30]["trainer_power"] == 8     # pedals vs trainer
    assert msgs["session"][0]["sub_sport"] == "indoor_cycling"
    u2 = PR.Users(d).get("Rider A")
    assert abs(u2.power_match("T|P")["a"] - 8) < 2.5, u2.power_match("T|P")  # learned, saved
    assert u2["last_ride"]



def test_low_cadence_switch():
    """ERG spiral of death: under 50 rpm for 3 s -> fixed resistance; back -> ramp to target."""
    import asyncio
    from simpletrainer.engine import RideEngine
    d = Path(tempfile.mkdtemp())
    user = PR.Users(d).create("Rider A", ftp=250)
    settings = PR.Settings(d)
    clock = Clock()

    async def main():
        tr = FakeTrainer(); pm = FakePedals(tr); hr = FakeHr()
        e = RideEngine(user, settings, tr, pm, hr, manual_target=200, clock=clock)
        await _ride(e, clock, 20)
        assert e.live.control not in ("LOW CADENCE", "RAMP UP")
        pm.cadence = 40
        await _ride(e, clock, 2.5)
        assert e.live.control not in ("LOW CADENCE", "RAMP UP"), e.live.control   # not yet 3 s
        await _ride(e, clock, 1.0)
        assert e.live.control == "LOW CADENCE", e.live.control
        assert tr.cmds[-1] == ("res", 10.0), tr.cmds[-1]
        await _ride(e, clock, 10)
        assert e.live.control == "LOW CADENCE"
        pm.cadence = 53                                 # above 50 but not 55: stays low
        await _ride(e, clock, 5)
        assert e.live.control == "LOW CADENCE"
        pm.cadence = 80
        await _ride(e, clock, 2.5)
        assert e.live.control == "RAMP UP", e.live.control
        ergs = []
        for _ in range(20):
            await _ride(e, clock, 0.5)
            if tr.cmds[-1][0] == "erg" and e.live.control == "RAMP UP":
                ergs.append(tr.cmds[-1][1])
        assert len(ergs) >= 5 and ergs == sorted(ergs) and ergs[0] < 120, ergs   # climbs from ~60 W
        assert e.live.control not in ("LOW CADENCE", "RAMP UP"), e.live.control
        user["low_cadence"]["enabled"] = False         # setting off: never switches
        pm.cadence = 30
        await _ride(e, clock, 10)
        assert e.live.control not in ("LOW CADENCE", "RAMP UP")
        await e.discard()
    asyncio.run(main())


def test_resume_after_crash():
    import asyncio
    import fitdecode
    from simpletrainer import resume
    from simpletrainer.engine import RideEngine
    from simpletrainer.workout import parse_fit
    d = Path(tempfile.mkdtemp())
    user = PR.Users(d).create("Rider A", ftp=250)
    settings = PR.Settings(d)
    w = parse_fit(_sample(d))
    clock, wall = Clock(), Clock()
    wall.t = 1766000000.0
    wallclock = lambda: wall.t + clock.t
    snap_path = resume.path(d)

    async def crash():
        tr = FakeTrainer(); pm = FakePedals(tr); hr = FakeHr()
        e = RideEngine(user, settings, tr, pm, hr, workout=w, data_dir=d, pm_key="T|P",
                       clock=clock, wallclock=wallclock)
        e.snapshot_path = snap_path
        await _ride(e, clock, 70)
        e.next_step()
        await _ride(e, clock, 40)
        e.plus()
        await _ride(e, clock, 5)
        return e                                         # no finish: the app "crashed"
    e1 = asyncio.run(crash())
    snap = resume.load(d)
    assert snap and snap["user"] == "Rider A" and snap["player"]["index"] == 1, snap
    assert abs(snap["player"]["in_step"] - 45) < 1.5 and abs(snap["player"]["intensity"] - 1.01) < 1e-6
    assert resume.age_s(snap, wallclock()) < 2
    assert resume.workout_of(snap).steps[1].name == w.steps[1].name

    for where, idx, in_step in (("stopped", 1, 45), ("step", 1, 0), ("start", 0, 0)):
        async def again():
            tr = FakeTrainer(); pm = FakePedals(tr); hr = FakeHr()
            e = RideEngine(user, settings, tr, pm, hr, workout=resume.workout_of(snap), data_dir=d,
                           pm_key="T|P", clock=clock, wallclock=wallclock)
            e.snapshot_path = snap_path
            e.restore(snap, where)
            assert e.player.index == idx and abs(e.player.in_step - in_step) < 1.5, (where, e.player.index, e.player.in_step)
            assert abs(e.ride_t - 115) < 1.5 and len(e.history) >= 110 and e.live.np_ride
            return e
        e2 = asyncio.run(again())

    async def finish():                                  # carry on from "start over" e2 and save
        clock.t += 300                                   # 5 min between crash and resume
        await _ride(e2, clock, 30)
        return await e2.finish()
    s = asyncio.run(finish())
    assert not snap_path.exists()                        # a clean finish removes the snapshot
    assert abs(s["seconds"] - 145) < 2, s["seconds"]
    recs, laps = [], []
    with fitdecode.FitReader(str(s["fit"]), check_crc=fitdecode.CrcCheck.RAISE) as fr:
        for f in fr:
            if isinstance(f, fitdecode.FitDataMessage) and f.name == "record":
                recs.append(f)
            if isinstance(f, fitdecode.FitDataMessage) and f.name == "lap":
                laps.append(f)
    assert len(recs) >= 140, len(recs)                   # before and after the crash, one file
    assert len(laps) >= 3, len(laps)

    # an old snapshot is saved as it was
    snap["saved_at"] -= 7200
    fit = resume.salvage(snap)
    assert fit and fit.exists()


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok ", name)
