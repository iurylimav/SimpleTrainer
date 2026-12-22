"""The ride engine: everything a ride does, independent of the GUI.

Call `tick()` every 0.25 s (the GUI's timer does). It reads the devices, runs the mode
(loose ERG with power match / slope / free ride), plays the workout, records once per second
and keeps the history the graph draws. Actions (+/-, window, next/prev, pause, mode) are
plain methods, so the window buttons, keys and global hotkeys all call the same thing.
"""
from __future__ import annotations

import asyncio
import csv
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

from .control import FREE, Config, LooseErg
from . import resume
from .fitwrite import write_activity
from .stats import NormalizedPower
from .workout import Player, Workout

ERG, SLOPE, FREERIDE = "ERG", "SLOPE", "FREE RIDE"
RESEND = 2.0
LOWCAD_BACK_RPM = 5      # cadence must be this much above the limit ...
LOWCAD_BACK_S = 2.0      # ... for this long before ramping back
LOWCAD_RAMP_S = 10.0     # ramp from fixed resistance back to the target


class Sender:
    """Sends trainer commands in the background. Control commands: only the newest matters.
    One-off setup commands (send_once) are queued and always go out first."""

    def __init__(self, tr):
        self.tr = tr
        self.want = None
        self.once: list = []
        self.ok = self.failed = 0
        self._evt = asyncio.Event()
        self._task = asyncio.ensure_future(self._run())

    def send(self, kind, value):
        self.want = (kind, value)
        self._evt.set()

    def send_once(self, kind, value):
        self.once.append((kind, value))
        self._evt.set()

    async def _run(self):
        while True:
            await self._evt.wait()
            self._evt.clear()
            if self.once:
                kind, value = self.once.pop(0)
                self._evt.set()                   # come back for the rest
            elif self.want:
                kind, value = self.want
                self.want = None
            else:
                continue
            try:
                if kind == "erg":
                    ok = await self.tr.set_target_power(max(0, value))
                elif kind == "res":
                    ok = await self.tr.set_resistance(value)
                elif kind == "grade":
                    ok = await self.tr.set_grade(*value)
                else:
                    ok = await self.tr.set_user_config(*value)
            except Exception:
                ok = False
            self.ok += bool(ok)
            self.failed += not ok

    async def close(self):
        self._task.cancel()
        try:
            await self._task
        except (asyncio.CancelledError, Exception):
            pass


@dataclass
class Sample:          # one per second, for the graph and the recording
    t: float           # ride time, s (excludes pauses)
    x: float           # graph position: workout position, or ride time without a workout
    pedals: float | None
    trainer: float | None
    hr: int | None
    cadence: int | None
    target: float | None


@dataclass
class Live:            # what the window shows, refreshed every tick
    pedals: float | None = None
    pedals_avg: float | None = None
    trainer: float | None = None
    cadence: int | None = None
    hr: int | None = None
    speed: float = 0.0
    target: float | None = None
    window: tuple | None = None          # (low, high) W
    window_label: str = ""
    control: str = ""                    # FREE / GUARD-HI / GUARD-LO / STRICT / FALLBACK
    offset: float = 0.0
    grade: float = 0.0
    tx_failed: int = 0
    in_window: bool | None = None
    np_lap: float | None = None          # normalized power of this interval
    np_ride: float | None = None         # ... and of the whole ride
    messages: list = field(default_factory=list)


class RideEngine:
    def __init__(self, user, settings, trainer, pedals=None, hrm=None, workout: Workout | None = None,
                 mode: str = ERG, manual_target: float = 150.0, data_dir: Path | None = None,
                 pm_key: str | None = None, clock=time.monotonic, wallclock=time.time):
        self.user, self.settings = user, settings
        self.tr, self.pm, self.hrm = trainer, pedals, hrm
        self.clock, self.wall = clock, wallclock
        self.player = Player(workout, user["ftp"], user.zone_watts) if workout else None
        self.mode = mode
        self.manual_target = manual_target
        self.grade = 0.0
        self.paused = False
        self.strict = False
        self.pm_key = pm_key
        win = user["window"]
        self.window_from_file = bool(win.get("from_file", True))
        pm = user.power_match(pm_key) if pm_key else {"a": 10.0, "b": 0.0}
        cfg = Config(window_pct=win["pct"], window_w=None if win["mode"] == "pct" else win["w"],
                     offset_init=pm["a"], offset_slope=pm["b"])
        self.ctl = LooseErg(cfg)
        self._own_window = (cfg.window_w, cfg.window_pct)
        self.sender = Sender(trainer)
        self.live = Live()
        self.history: list[Sample] = []
        self.ride_t = 0.0
        self.distance = 0.0
        self._last = None
        self._last_rec = -1.0
        self._last_cmd = (None, None, -99.0)
        self._step_key = None
        self._target = None
        self._samples: list[dict] = []
        self._laps: list[dict] = []
        self._lap_start = None
        self._lap_step = None
        self._np_lap, self._np_ride = NormalizedPower(), NormalizedPower()
        self.start_unix = self.wall()
        self._data_dir = Path(data_dir) if data_dir else None
        self.csv_path = self.fit_path = None
        self._csv = self._csv_w = None
        self.finished = False
        self.snapshot_path: Path | None = None   # set by the window: resume after a crash
        self._lc_state = None                    # None / "low" / "ramp"
        self._lc_below = self._lc_ok = None
        self._lc_ramp = (0.0, 0.0)               # (start time, start W)
        self.sender.send_once("cfg", (user["weight_kg"], user["bike_kg"]))   # for slope mode

    # ------------------------------------------------------------------ recording files
    def _open_csv(self):
        if self._csv or not self._data_dir:
            return
        if self.csv_path:                        # resumed ride: carry on in the same file
            self._csv = self.csv_path.open("a", newline="", encoding="utf-8")
            self._csv_w = csv.writer(self._csv)
            return
        folder = self.user.recordings(self._data_dir)
        stamp = datetime.fromtimestamp(self.start_unix).strftime("%Y%m%d_%H%M%S")
        name = self.player.w.name if self.player else self.mode.lower().replace(" ", "")
        safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in name)[:40]
        base = folder / f"{stamp}_{safe}"
        self.csv_path, self.fit_path = base.with_suffix(".csv"), base.with_suffix(".fit")
        self._csv = self.csv_path.open("w", newline="", encoding="utf-8")
        self._csv_w = csv.writer(self._csv)
        self._csv_w.writerow(["time", "ride_s", "mode", "control", "step", "target_w", "pedals_w",
                              "trainer_w", "cadence", "hr", "speed_kmh", "distance_m", "offset_w",
                              "resistance_pct", "grade_pct", "intensity_pct", "graph_x"])

    # ------------------------------------------------------------------ targets
    def _current_target(self):
        """-> (target W or None, file window (lo, hi) or None, kind) for the current state."""
        if self.mode == SLOPE:
            return None, None, "slope"
        if self.mode == FREERIDE:
            return None, None, "free"
        if self.player:
            if self.player.finished:
                return None, None, "free"
            ww = self.player.watts()
            if ww is None:
                return None, None, "free"
            t, lo, hi = ww
            return t, (lo, hi) if hi - lo >= 2 else None, "erg"
        return self.manual_target, None, "erg"

    def _apply_target(self, now):
        t, rng, kind = self._current_target()
        key = (self.player.index if self.player else None, round(t, 1) if t else None, kind)
        if t is not None and key != self._step_key:
            if self.strict:
                self.ctl.set_window(0)
            elif rng and self.window_from_file:
                self.ctl.cfg.window_w = (rng[1] - rng[0]) / 2.0
            else:
                self.ctl.cfg.window_w, self.ctl.cfg.window_pct = self._own_window
            if self.ctl.target is None or abs(self.ctl.target - t) > 0.05:
                self.ctl.set_target(t, now)
        self._step_key = key
        self._target = t
        return kind

    # ------------------------------------------------------------------ main loop
    def tick(self):
        now = self.clock()
        dt = 0.0 if self._last is None else max(0.0, min(1.0, now - self._last))
        self._last = now
        tr, pm, hrm = self.tr, self.pm, self.hrm
        pedals_ok = bool(pm and pm.fresh and pm.power_w is not None)
        p_w = pm.power_w if pedals_ok else None
        t_w = tr.power_w if tr.fresh else None
        cad = (pm.cadence if pedals_ok and pm.cadence is not None else tr.cadence)
        hr = hrm.bpm if hrm and hrm.fresh else None
        L = self.live
        L.pedals, L.trainer, L.cadence, L.hr, L.speed = p_w, t_w, cad, hr, tr.speed_kmh or 0.0
        L.messages = []
        if not pedals_ok and pm is not None:
            L.messages.append("pedals not sending: ERG on trainer power")

        if self.paused or self.finished:
            self._send("res", 0.0, now)
            L.control = "PAUSED" if self.paused else "DONE"
            return

        self.ride_t += dt
        self.distance += (tr.speed_kmh or 0) / 3.6 * dt
        if self.player and self.player.tick(dt):
            self._lap(now)

        kind = self._apply_target(now)
        low = self._low_cadence(now, cad, t_w) if kind == "erg" else None
        if kind != "erg":
            self._lc_state = self._lc_below = None
        if low:
            self._send(*low, now)
            self.ctl._last_t = None              # no learning, no big dt when control comes back
            lc = self.user["low_cadence"]
            L.control = "LOW CADENCE" if self._lc_state == "low" else "RAMP UP"
            L.target, L.window, L.in_window = self.ctl.target, self.ctl.window, None
            L.messages.append(f"cadence under {lc['rpm']} rpm: fixed {lc['resistance']:.0f} % "
                              f"until you're back above {lc['rpm'] + LOWCAD_BACK_RPM} rpm"
                              if self._lc_state == "low" else "cadence back: ramping up to the target")
        elif kind == "erg":
            cmd = self.ctl.update(now, p_w, t_w, cad, pedals_ok=pedals_ok or pm is None,
                                  speed_kmh=tr.speed_kmh)
            if pm is None:                       # no pedals at all: plain ERG on the trainer
                cmd.kind, cmd.value = "erg", self.ctl.target
            self._send(cmd.kind, cmd.value, now)
            m = self.ctl.mode
            L.control = m if m != "GUARD" or not self.ctl.side else \
                ("GUARD-HI" if self.ctl.side > 0 else "GUARD-LO")
            L.target = self.ctl.target
            L.window = self.ctl.window
            L.window_label = "strict" if self.ctl.half_window <= 0 else (
                f"±{self.ctl.half_window:.0f} W (file)" if self._file_window_active() else
                self.ctl.window_label())
            L.pedals_avg = self.ctl.pedal_avg
            L.offset = self.ctl.offset
            if L.pedals_avg is not None and L.window:
                L.in_window = L.window[0] <= L.pedals_avg <= L.window[1]
        elif kind == "slope":
            self._send("grade", (self.grade, self.settings["crr"]), now)
            L.control, L.target, L.window, L.grade = "SLOPE", None, None, self.grade
        else:
            self._send("res", float(self.user["free_ride_resistance"]), now)
            L.control, L.target, L.window = "FREE RIDE", None, None
        L.tx_failed = self.sender.failed

        if self.ride_t - self._last_rec >= 1.0:
            self._last_rec = self.ride_t
            self._record(p_w, t_w, cad, hr)

    def _low_cadence(self, now, cad, t_w):
        """ERG "spiral of death": cadence under the limit for a few seconds -> fixed resistance;
        when the cadence is back, ramp the trainer up to the target. -> command or None."""
        lc = self.user["low_cadence"]
        if not lc.get("enabled", True):
            self._lc_state = self._lc_below = None
            return None
        rpm = float(lc["rpm"])
        if self._lc_state is None:
            if cad is not None and cad < rpm:
                self._lc_below = self._lc_below if self._lc_below is not None else now
                if now - self._lc_below >= float(lc["seconds"]):
                    self._lc_state, self._lc_ok = "low", None
            else:
                self._lc_below = None
            if self._lc_state is None:
                return None
        if self._lc_state == "low":
            if cad is not None and cad >= rpm + LOWCAD_BACK_RPM:
                self._lc_ok = self._lc_ok if self._lc_ok is not None else now
                if now - self._lc_ok >= LOWCAD_BACK_S:
                    self._lc_state = "ramp"
                    self._lc_ramp = (now, float(t_w) if t_w else 0.0)
            else:
                self._lc_ok = None
            if self._lc_state == "low":
                return ("res", float(lc["resistance"]))
        t0, w0 = self._lc_ramp                    # ramp
        if cad is not None and cad < rpm:         # dropped again: count the seconds afresh
            self._lc_state, self._lc_below = None, now
        f = (now - t0) / LOWCAD_RAMP_S
        goal = (self.ctl.target or 0.0) - self.ctl.offset
        if f >= 1.0 or goal <= w0:
            self._lc_state = None
            return None
        return ("erg", w0 + (goal - w0) * f)

    def _file_window_active(self):
        return bool(self.player and self.window_from_file and not self.strict and
                    self._current_target()[1] and self.ctl.cfg.window_w is not None)

    def _send(self, kind, value, now):
        k = (kind, value if not isinstance(value, float) else round(value * 2) / 2)
        last_kind, last_val, last_t = self._last_cmd
        if (kind, k[1]) != (last_kind, last_val) or now - last_t >= RESEND:
            self.sender.send(kind, value)
            self._last_cmd = (kind, k[1], now)

    def graph_x(self):
        if not self.player:
            return self.ride_t
        prof = self.player.profile()
        if self.player.finished:
            return prof[-1][1]
        start, end = prof[self.player.index][0], prof[self.player.index][1]
        return min(end, start + self.player.in_step)

    def _record(self, p_w, t_w, cad, hr):
        w = p_w if p_w is not None else t_w       # NP: pedals, or the trainer if they drop
        self._np_lap.add(w)
        self._np_ride.add(w)
        self.live.np_lap, self.live.np_ride = self._np_lap.value, self._np_ride.value
        self.history.append(Sample(self.ride_t, self.graph_x(), p_w, t_w, hr, cad, self._target))
        unix = self.wall()
        if self._lap_start is None:
            self._lap_start, self._lap_step = unix, self.player.index if self.player else None
        self._samples.append(dict(t=unix, power=p_w, trainer_power=t_w, target=self._target,
                                  hr=hr, cadence=cad, speed=(self.tr.speed_kmh or 0) / 3.6,
                                  distance=self.distance))
        self._open_csv()
        if self._csv_w:
            step = self.player.step.name if self.player and self.player.step else ""
            self._csv_w.writerow([datetime.fromtimestamp(unix).isoformat(timespec="seconds"),
                                  round(self.ride_t), self.mode, self.live.control, step,
                                  None if self._target is None else round(self._target, 1), p_w, t_w,
                                  cad, hr, round(self.tr.speed_kmh or 0, 1), round(self.distance),
                                  round(self.ctl.offset, 1), round(self.ctl.resistance, 1),
                                  self.grade if self.mode == SLOPE else "",
                                  round(self.player.intensity * 100) if self.player else "",
                                  round(self.history[-1].x, 1)])
            self._csv.flush()
        self._save_snapshot()

    def _lap(self, now=None):
        unix = self.wall()
        if self._lap_start is not None and unix - self._lap_start >= 1:
            intensity = None
            if self._lap_step is not None and self.player:
                intensity = self.player.w.steps[self._lap_step].intensity
            self._laps.append(dict(start=self._lap_start, end=unix, step=self._lap_step,
                                   intensity=intensity))
        self._lap_start = unix
        self._np_lap = NormalizedPower()
        self.live.np_lap = None
        self._lap_step = self.player.index if self.player and not self.player.finished else None
        self._save_snapshot()

    # ------------------------------------------------------------------ resume after a crash
    def snapshot(self) -> dict:
        p = self.player
        lap_int = None
        if p and self._lap_step is not None:
            lap_int = p.w.steps[self._lap_step].intensity
        return {"version": 1, "saved_at": self.wall(), "user": self.user.name,
                "workout": asdict(p.w) if p else None,
                "player": {"index": p.index, "in_step": p.in_step, "intensity": p.intensity,
                           "finished": p.finished} if p else None,
                "mode": self.mode, "manual_target": self.manual_target, "grade": self.grade,
                "strict": self.strict, "window_from_file": self.window_from_file,
                "own_window": list(self._own_window), "ride_t": self.ride_t,
                "distance": self.distance, "start_unix": self.start_unix, "laps": self._laps,
                "lap_start": self._lap_start, "lap_step": self._lap_step, "lap_intensity": lap_int,
                "csv": str(self.csv_path) if self.csv_path else None}

    def _save_snapshot(self):
        if self.snapshot_path and self.csv_path and not self.finished:
            try:
                resume.save(self.snapshot_path, self.snapshot())
            except OSError:
                pass

    def restore(self, snap: dict, where: str = "stopped"):
        """Carry on an interrupted ride. where: "stopped" (where it was), "step" (start of that
        step) or "start" (the workout from the beginning). Same recording either way."""
        p, s = self.player, snap.get("player")
        if p and s:
            p.intensity = s.get("intensity", 1.0)
            if where == "start":
                p.index, p.in_step, p.finished = 0, 0.0, False
            else:
                p.index, p.finished = int(s["index"]), bool(s["finished"])
                p.in_step = 0.0 if where == "step" else float(s["in_step"])
        self.mode = snap.get("mode", self.mode)
        self.manual_target = snap.get("manual_target", self.manual_target)
        self.grade = snap.get("grade", 0.0)
        self.strict = snap.get("strict", False)
        self.window_from_file = snap.get("window_from_file", self.window_from_file)
        ow = snap.get("own_window")
        if ow:
            self._own_window = tuple(ow)
            self.ctl.cfg.window_w, self.ctl.cfg.window_pct = self._own_window
        rows = resume.rows_from_csv(snap["csv"]) if snap.get("csv") else []
        self.start_unix = snap.get("start_unix") or self.start_unix
        self.ride_t = max(float(snap.get("ride_t") or 0), rows[-1]["ride_s"] if rows else 0)
        self.distance = max(float(snap.get("distance") or 0),
                            (rows[-1]["distance"] or 0) if rows else 0)
        self._laps = resume.laps_of(snap, rows)
        self._lap_start = self._lap_step = None
        for r in rows:
            w = r["power"] if r["power"] is not None else r["trainer_power"]
            self._np_ride.add(w)
            self.history.append(Sample(r["ride_s"], r["x"], r["power"], r["trainer_power"],
                                       r["hr"], r["cadence"], r["target"]))
        self.live.np_ride = self._np_ride.value
        self._samples = [{k: r[k] for k in ("t", "power", "trainer_power", "target", "hr",
                                            "cadence", "speed", "distance")} for r in rows]
        if snap.get("csv"):
            self.csv_path = Path(snap["csv"])
            self.fit_path = self.csv_path.with_suffix(".fit")
        self._last_rec = self.ride_t
        self._step_key = None

    # ------------------------------------------------------------------ actions
    def plus(self, sign: int = 1):
        st = self.user["steps"]
        if self.mode == SLOPE:
            self.grade = max(-10.0, min(20.0, round(self.grade + sign * st["slope_pct"], 1)))
        elif self.mode == ERG and self.player:
            self.player.adjust_intensity(sign * st["intensity_pct"])
        elif self.mode == ERG:
            self.manual_target = max(30, self.manual_target + sign * st["target_w"])

    def minus(self):
        self.plus(-1)

    def window_step(self, direction: int):
        if self.strict or self.mode != ERG:
            return
        if self._file_window_active():            # leave the file's window for your own
            self.window_from_file = False
            self.ctl.cfg.window_w, self.ctl.cfg.window_pct = self._own_window
        else:
            self.ctl.step_window(direction)
            self._own_window = (self.ctl.cfg.window_w, self.ctl.cfg.window_pct)

    def window_unit(self):
        if self.strict or self.mode != ERG:
            return
        if self._file_window_active():
            self.window_from_file = False
            self.ctl.cfg.window_w, self.ctl.cfg.window_pct = self._own_window
        self.ctl.toggle_window_unit()
        self._own_window = (self.ctl.cfg.window_w, self.ctl.cfg.window_pct)

    def toggle_strict(self):
        self.strict = not self.strict
        self._step_key = None                     # re-apply the window on the next tick

    def next_step(self):
        if self.player:
            self.player.next()
            self._lap()
            self._step_key = None

    def prev_step(self):
        if self.player:
            self.player.prev()
            self._lap()
            self._step_key = None

    def toggle_pause(self):
        self.paused = not self.paused
        self._last = self.clock()

    def set_mode(self, mode: str):
        if mode != self.mode:
            self.mode = mode
            self._step_key = None
            self._last_cmd = (None, None, -99.0)

    # ------------------------------------------------------------------ end
    async def discard(self):
        """Stop without saving: no FIT, the CSV written so far is deleted, power match and rider
        are left untouched."""
        if self.finished:
            return
        self.finished = True
        await self.sender.close()
        try:
            await self.tr.set_resistance(0.0)
        except Exception:
            pass
        if self._csv:
            self._csv.close()
            self._csv = None
        for p in (self.csv_path, self.fit_path):
            try:
                if p and p.exists():
                    p.unlink()
            except OSError:
                pass
        self.csv_path = self.fit_path = None
        if self.snapshot_path:
            resume.clear(self.snapshot_path)

    async def finish(self) -> dict:
        """Stop: cool-down resistance, save FIT + power match. Returns a summary."""
        if self.finished:
            return {}
        self.finished = True
        if self._lap_start is not None:
            self._lap()
        await self.sender.close()
        try:
            await self.tr.set_resistance(0.0)
        except Exception:
            pass
        if self._csv:
            self._csv.close()
        if self._samples and self.fit_path:
            write_activity(self.fit_path, self._samples, self._laps, self.start_unix,
                           timer_s=self.ride_t)
        if self.snapshot_path:
            resume.clear(self.snapshot_path)
        if self.pm_key and self.pm is not None:
            self.user.set_power_match(self.pm_key, self.ctl.model.a, self.ctl.model.b)
        u = self.user
        u["last_ride"] = datetime.now().isoformat(timespec="seconds")
        if u.path:
            u.save()
        pw = [s["power"] for s in self._samples if s["power"] is not None]
        hr = [s["hr"] for s in self._samples if s["hr"] is not None]
        return {"seconds": self.ride_t, "avg_power": sum(pw) / len(pw) if pw else None,
                "avg_hr": sum(hr) / len(hr) if hr else None, "np": self._np_ride.value, "distance_km": self.distance / 1000,
                "fit": self.fit_path, "csv": self.csv_path, "offset": self.ctl.model.a,
                "laps": len(self._laps)}
