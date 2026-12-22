"""Loose-ERG controller against a simulated trainer + rider (no hardware)."""
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from trainercal import protocol as P  # noqa: E402
from simpletrainer.control import FALLBACK, FREE, GUARD, STRICT, Config, LooseErg  # noqa: E402

TRUE_OFFSET = 10.0   # pedals - trainer at 25 km/h flywheel speed (like the real trainer)
TRUE_SLOPE = 0.14    # ... changing this much per km/h (pooled fit, 3 sessions, Dec 15-17)
DT = 0.25
BIG, SMALL = 0.33, 0.26   # km/h of flywheel speed per rpm in a big-ring / small-ring gear


def true_offset(speed):
    return TRUE_OFFSET + TRUE_SLOPE * (speed - 25)


class SimTrainer:
    """Resistance mode: power ~ R * speed^2 (speed from cadence, fixed gear).
    ERG mode: power follows the command with a ~2 s lag, whatever the cadence."""

    def __init__(self):
        self.power = 100.0

    def step(self, cmd, cadence, gear=BIG):
        v = cadence * gear                             # flywheel km/h
        if cmd.kind == "res":
            want = 0.00762 * cmd.value * v * v         # R=25 %, 85 rpm big ring -> ~150 W
        else:
            want = cmd.value
        self.power += (want - self.power) * min(1.0, DT / 2.0)
        return self.power


def run(ctl, cadence_at, seconds, pedals_ok_at=lambda t: True, seed=1, gear_at=lambda t: BIG,
        noise=4.0, t0=0.0, sim=None):
    """noise = pedal power sd per sample, mostly fast pedal-stroke noise plus a little slow
    wander. Matched to the real ride of 2026-12-17: noise=14 gives sd 14 W instantaneous and
    ~5.6 W on the 5 s average, as measured in FREE."""
    rnd = random.Random(seed)
    tr = sim or SimTrainer()
    log = []
    cmd = ctl.update(t0, 150, tr.power, 85, speed_kmh=85 * gear_at(t0))
    t, wander = t0, 0.0
    while t < t0 + seconds:
        t += DT
        cad, gear = cadence_at(t), gear_at(t)
        speed = cad * gear
        tp = tr.step(cmd, cad, gear)
        wander += -wander * DT / 4 + rnd.gauss(0, noise * 0.12)
        pedal = tp + true_offset(speed) + rnd.gauss(0, noise * 0.93) + wander
        ok = pedals_ok_at(t)
        cmd = ctl.update(t, pedal if ok else None, tp + rnd.gauss(0, 2), cad, pedals_ok=ok,
                         speed_kmh=speed)
        log.append((t, ctl.mode, ctl.side, cmd, pedal, ctl.pedal_avg))
    return log


def test_basic_resistance_page():
    assert P.fec_basic_resistance(25) == bytes([0x30, 255, 255, 255, 255, 255, 255, 50])
    assert P.fec_basic_resistance(150)[7] == 200 and P.fec_basic_resistance(-3)[7] == 0


def test_settles_into_free_and_holds_target():
    ctl = LooseErg(Config(window_w=10, res_start=18, offset_init=0))  # deliberately wrong start
    ctl.set_target(150, 0.0)
    log = run(ctl, lambda t: 85, 240)
    assert log[-1][1] == FREE
    late = [p for t, m, s, c, p, a in log if t > 150]
    avg = sum(late) / len(late)
    assert abs(avg - 150) < 6, avg                     # drift fix brought it to the target
    assert abs(ctl.offset - true_offset(85 * BIG)) < 2.5, ctl.offset   # power match learned


def test_surge_guards_then_releases_near_target():
    ctl = LooseErg(Config(window_w=10, res_start=25, offset_init=10))
    ctl.set_target(150, 0.0)
    cad = lambda t: 85 if t < 60 else 100           # persistent surge from 60 s
    log = run(ctl, cad, 120)
    modes = [(t, m, s) for t, m, s, *_ in log if t >= 60]
    assert any(m == GUARD and s > 0 for t, m, s in modes), "surge should trigger GUARD-HI"
    # reaction is deliberately delayed (3 s on a 5 s average), so a hard surge overshoots
    # briefly; once guarding, ERG must bring it back near the top edge within ~5 s
    entry = next(t for t, m, s, *_ in log if t >= 60 and m == GUARD and s > 0)
    later = [p for t, m, s, c, p, a in log if entry + 5 <= t <= entry + 9 and m == GUARD]
    assert later and sum(later) / len(later) < 162, later   # instantaneous power, not the average
    assert log[-1][1] == FREE                        # released back to free...
    late = [a for t, m, s, c, p, a in log if t > 105 and a]
    assert all(138 <= a <= 162 for a in late), late  # ...and the surge now sits in the window


def test_fade_guards_low():
    ctl = LooseErg(Config(window_w=10, res_start=25, offset_init=10))
    ctl.set_target(150, 0.0)
    log = run(ctl, lambda t: 85 if t < 60 else 70, 90)
    assert any(m == GUARD and s < 0 for t, m, s, *_ in log if t > 60)


def test_strict_and_fallback():
    ctl = LooseErg(Config(window_w=0, offset_init=10))
    ctl.set_target(200, 0.0)
    log = run(ctl, lambda t: 85, 20)
    assert log[-1][1] == STRICT and log[-1][3].kind == "erg"
    assert abs(log[-1][3].value - (200 - ctl.offset)) < 0.01
    ctl2 = LooseErg(Config(window_w=10, offset_init=10))
    ctl2.set_target(150, 0.0)
    log2 = run(ctl2, lambda t: 85, 40, pedals_ok_at=lambda t: t < 30)
    assert log2[-1][1] == FALLBACK and log2[-1][3].kind == "erg"


def test_no_mode_chatter_at_steady_effort():
    ctl = LooseErg(Config(res_start=25, offset_init=10))  # default +/-10 % window
    ctl.set_target(150, 0.0)
    run(ctl, lambda t: 85, 300, seed=7)
    assert ctl.switches <= 3, ctl.switches


def test_window_defaults_to_10_percent():
    ctl = LooseErg(Config())
    ctl.set_target(150, 0.0)
    assert ctl.window == (135.0, 165.0)
    ctl.set_target(250, 1.0)
    assert ctl.window == (225.0, 275.0)
    ctl.set_window(8)                                # fixed W overrides the percentage
    assert ctl.window == (242.0, 258.0)


def test_realistic_pedal_noise_stays_free():
    """The real ride: +/-14 W natural swings at steady effort. With the +/-10 % window and the
    calmer timing this must not bounce in and out of ERG (the old setup switched 36 times)."""
    ctl = LooseErg(Config(res_start=25, offset_init=10))
    ctl.set_target(150, 0.0)
    log = run(ctl, lambda t: 85, 600, noise=14, seed=3)
    free = sum(1 for t, m, *_ in log if t > 30 and m == FREE) / sum(1 for t, *_ in log if t > 30)
    assert ctl.switches <= 10, ctl.switches         # old settings: 23-41 in the same sim
    assert free > 0.9, free


def test_gear_change_keeps_correct_offset():
    """Learned only in a fast big-ring gear (~32 km/h, like the 160 W ride of Dec 17), then a
    shift to the small ring (~22 km/h): strict ERG must still land the PEDALS on target.
    (The real-log version of this, which the old prior fails, is
    test_real_160w_ride_then_small_ring.)"""
    global TRUE_OFFSET
    fast = 0.38
    ctl = LooseErg(Config(window_w=0, offset_init=10))        # default slope prior: 0
    ctl.set_target(150, 0.0)
    sim = SimTrainer()
    old, TRUE_OFFSET = TRUE_OFFSET, 8.0 - TRUE_SLOPE * (32.3 - 25)   # 8 W at 32 km/h
    try:
        run(ctl, lambda t: 85, 600, sim=sim, gear_at=lambda t: fast)
        log = run(ctl, lambda t: 85, 20, sim=sim, gear_at=lambda t: SMALL, t0=600.0, noise=2)
    finally:
        TRUE_OFFSET = old
    late = [p for t, m, s, c, p, a in log if t > 612]
    avg = sum(late) / len(late)
    assert abs(avg - 150) < 2.5, avg


def test_real_speed_effect_is_still_learned():
    """If a clear speed effect did exist (0.75 W per km/h), riding both rings for 20 min must
    move the slope well toward it despite the tight prior at 0."""
    global TRUE_SLOPE
    old, TRUE_SLOPE = TRUE_SLOPE, 0.75
    try:
        ctl = LooseErg(Config(window_w=0, offset_init=10))
        ctl.set_target(150, 0.0)
        run(ctl, lambda t: 85, 1200, gear_at=lambda t: BIG if (t // 120) % 2 == 0 else SMALL,
            noise=8, seed=5)
    finally:
        TRUE_SLOPE = old
    assert 0.35 < ctl.model.b < 1.0, ctl.model.b


def test_flat_offset_stays_flat():
    """With the measured (nearly flat) offset, riding both rings must not invent a slope."""
    ctl = LooseErg(Config(window_w=0, offset_init=10))
    ctl.set_target(150, 0.0)
    run(ctl, lambda t: 85, 1200, gear_at=lambda t: BIG if (t // 120) % 2 == 0 else SMALL,
        noise=8, seed=6)
    assert abs(ctl.model.b - TRUE_SLOPE) < 0.25, ctl.model.b
    assert abs(ctl.model.a - TRUE_OFFSET) < 2.5, ctl.model.a


def _replay_offset(model, path):
    """Feed a real ride log through the offset model, the way the controller learns."""
    import csv
    from simpletrainer.control import Rolling
    p5, t5 = Rolling(5), Rolling(5)
    last_mode, since, last_t = None, 0.0, None
    for d in csv.DictReader(open(path)):
        t = float(d["t"])
        if d["mode"] != last_mode:
            last_mode, since = d["mode"], t
        try:
            pw, tw, v = float(d["pedal_w"]), float(d["trainer_w"]), float(d["speed_kmh"])
            cad = float(d["cadence"] or 0)
        except ValueError:
            last_t = t
            continue
        p5.add(t, pw)
        t5.add(t, tw)
        if cad >= 30 and t - since >= 5 and last_t is not None and v > 1:
            model.learn(v, p5.mean() - t5.mean(), min(t - last_t, 0.5))
        last_t = t
    return model


def test_real_160w_ride_then_small_ring():
    """Replay of the real 160 W ride (Dec 17, big ring only, 30-34 km/h). The old 0.75 W/km/h
    prior let the slope run to +1.2 and would have corrected only ~+1 W after a shift to the
    small ring (~22 km/h), where +6-8 W was measured. The new prior must stay sensible."""
    from simpletrainer.control import SpeedOffset
    log = Path(__file__).resolve().parent.parent / "runs" / "looseerg_20261217_175223.csv"
    if not log.exists():
        print("   (skipped: real ride log not present)")
        return
    old = _replay_offset(SpeedOffset(10, 0.75, var_b=0.25), log)
    new = _replay_offset(SpeedOffset(), log)
    assert old.at(22) < 3, old.at(22)                 # the failure this guards against
    assert 4 <= new.at(22) <= 10, new.at(22)
    assert 5 <= new.at(32) <= 13, new.at(32)
    assert new.b < 0.6, new.b


def test_window_percent_or_watts():
    ctl = LooseErg(Config())                          # default: +/-10 % of target
    ctl.set_target(160, 0.0)
    assert ctl.window_in_pct and ctl.half_window == 16
    ctl.step_window(+1)                               # % mode steps 1 %
    assert ctl.cfg.window_pct == 11 and ctl.half_window == 17.6
    ctl.set_target(200, 1.0)                          # % window follows the target
    assert ctl.half_window == 22
    ctl.toggle_window_unit()                          # -> fixed W, same width now
    assert not ctl.window_in_pct and ctl.half_window == 22
    ctl.step_window(-1)                               # W mode steps 2 W
    assert ctl.half_window == 20
    ctl.set_target(150, 2.0)                          # fixed W ignores the target
    assert ctl.half_window == 20
    ctl.toggle_window_unit()                          # -> back to %, 20 W of 150 = 13 %
    assert ctl.window_in_pct and ctl.cfg.window_pct == 13
    for _ in range(20):
        ctl.step_window(-1)
    assert ctl.half_window == 0                       # floors at 0 = strict ERG


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok ", name)
