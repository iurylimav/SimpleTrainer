"""FIT workout files (TrainingPeaks / Garmin exports): import and step player.

Import keeps targets in the file's own terms (% FTP, watts or zone) so a change of FTP or
intensity applies at ride time. Repeat blocks are expanded (nested repeats too).
Unsupported durations (distance, heart rate, power-until...) become open steps that run until
Next; non-power targets (heart rate, cadence, speed) become free-ride steps.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class Step:
    name: str
    seconds: float | None            # None = open (until Next)
    kind: str = "power"              # "power" or "free"
    low: float | None = None         # in `unit`
    high: float | None = None
    unit: str = "pct"                # "pct" (of FTP), "w" (watts) or "zone"
    intensity: str = "active"        # warmup / active / rest / cooldown / ...
    notes: str = ""
    note: str = ""                   # importer remark (e.g. unsupported target)


@dataclass
class Workout:
    name: str
    steps: list[Step] = field(default_factory=list)
    source: str = ""

    @property
    def total_seconds(self) -> float:
        """Known length (open steps count as 0)."""
        return sum(s.seconds or 0 for s in self.steps)


# ---------------------------------------------------------------- import
_UNSUPPORTED_DURATION = {"distance": "distance", "hr_less_than": "heart rate",
                         "hr_greater_than": "heart rate", "calories": "calories"}


def _power_spec(m: dict):
    """-> (low, high, unit) or None for a power target."""
    lo, hi = m.get("custom_target_power_low"), m.get("custom_target_power_high")
    zone = m.get("target_power_zone")
    if lo or hi:
        lo, hi = lo or hi, hi or lo
        if lo >= 1000 and hi >= 1000:
            return lo - 1000, hi - 1000, "w"
        return lo, hi, "pct"
    if zone:
        return zone, zone, "zone"
    tv = m.get("target_value")
    if tv:
        return (tv, tv, "zone") if tv <= 10 else (tv - 1000, tv - 1000, "w") if tv >= 1000 \
            else (tv, tv, "pct")
    return None


def _make_step(m: dict, idx: int) -> Step:
    name = m.get("wkt_step_name") or ""
    dt = m.get("duration_type")
    secs, note = None, ""
    if dt in ("time", "repetition_time", "time_only") and m.get("duration_time"):
        secs = float(m["duration_time"])
    elif dt not in (None, "open"):
        note = f"{_UNSUPPORTED_DURATION.get(str(dt), str(dt))} duration: press Next to move on"
    tt = m.get("target_type")
    spec = _power_spec(m) if str(tt).startswith("power") else None
    step = Step(name=name or f"Step {idx + 1}", seconds=secs, intensity=str(m.get("intensity") or "active"),
                notes=str(m.get("notes") or ""), note=note)
    if spec:
        step.low, step.high, step.unit = spec
    else:
        step.kind = "free"
        if tt not in (None, "open"):
            step.note = (step.note + "; " if step.note else "") + f"{tt} target ridden as free ride"
    if not name:
        step.name = {"warmup": "Warm up", "cooldown": "Cool down", "rest": "Recover"}.get(
            step.intensity, step.name)
    return step


def parse_fit(path) -> Workout:
    import fitdecode
    name, raw = Path(path).stem, []
    with fitdecode.FitReader(str(path)) as fr:
        for f in fr:
            if not isinstance(f, fitdecode.FitDataMessage):
                continue
            vals = {fl.name: fl.value for fl in f.fields if fl.value is not None}
            if f.name == "workout" and vals.get("wkt_name"):
                name = vals["wkt_name"]
            elif f.name == "workout_step":
                raw.append(vals)
    if not raw:
        raise ValueError("This FIT file has no workout steps (is it a workout, not an activity?).")
    raw.sort(key=lambda m: m.get("message_index", 0))

    out: list[Step] = []
    start_of: dict[int, int] = {}            # raw index -> position in `out` where it began
    for i, m in enumerate(raw):
        idx = m.get("message_index", i)
        start_of[idx] = len(out)
        if str(m.get("duration_type", "")).startswith("repeat_until"):
            times = int(m.get("repeat_steps") or m.get("target_repeat_steps") or
                        m.get("target_value") or 1)
            frm = m.get("duration_step", m.get("duration_value", 0)) or 0
            block = out[start_of.get(frm, 0):]
            if m.get("duration_type") != "repeat_until_steps_cmplt":
                times = 1                      # repeat-until-time/HR...: ride the block once
            for _ in range(max(0, times - 1)):
                out.extend(Step(**vars(s)) for s in block)
            continue
        out.append(_make_step(m, len(out)))
    return Workout(name=name, steps=out, source=str(path))


# ---------------------------------------------------------------- targets
def step_watts(step: Step, ftp: float, zone_watts=None, intensity: float = 1.0):
    """-> (target, low, high) in watts, or None for a free-ride step."""
    if step.kind != "power" or step.low is None:
        return None
    if step.unit == "w":
        lo, hi = step.low, step.high
    elif step.unit == "zone":
        if zone_watts is None:
            return None
        lo, hi = zone_watts(int(step.low))
    else:
        lo, hi = step.low * ftp / 100.0, step.high * ftp / 100.0
    lo, hi = lo * intensity, hi * intensity
    return (lo + hi) / 2.0, lo, hi


# ---------------------------------------------------------------- player
class Player:
    """Where we are in a workout. Call tick(dt) while riding (not while paused)."""

    def __init__(self, workout: Workout, ftp: float, zone_watts=None):
        self.w, self.ftp, self.zone_watts = workout, ftp, zone_watts
        self.index = 0
        self.in_step = 0.0          # seconds into the current step
        self.intensity = 1.0
        self.finished = False

    @property
    def step(self) -> Step | None:
        return None if self.finished else self.w.steps[self.index]

    @property
    def next_step(self) -> Step | None:
        i = self.index + 1
        return self.w.steps[i] if i < len(self.w.steps) else None

    def watts(self, step: Step | None = None):
        step = step or self.step
        return step_watts(step, self.ftp, self.zone_watts, self.intensity) if step else None

    @property
    def left(self) -> float | None:
        s = self.step
        return None if s is None or s.seconds is None else max(0.0, s.seconds - self.in_step)

    def tick(self, dt: float) -> bool:
        """Advance; returns True when the step changed."""
        if self.finished:
            return False
        self.in_step += dt
        s = self.step
        if s.seconds is not None and self.in_step >= s.seconds:
            carry = self.in_step - s.seconds
            self._go(self.index + 1)
            if not self.finished:
                self.in_step = min(carry, 1.0)
            return True
        return False

    def next(self):
        self._go(self.index + 1)

    def prev(self):
        """Back to the start of this step, or to the previous one if just started."""
        if self.finished:
            self.finished = False
            self.index = len(self.w.steps) - 1
            self.in_step = 0.0
        elif self.in_step > 5 or self.index == 0:
            self.in_step = 0.0
        else:
            self._go(self.index - 1)

    def _go(self, i):
        if i >= len(self.w.steps):
            self.finished = True
            self.index = len(self.w.steps) - 1
            self.in_step = 0.0
        else:
            self.index, self.in_step = max(0, i), 0.0

    def adjust_intensity(self, pct_points: float):
        self.intensity = max(0.3, min(2.0, round(self.intensity + pct_points / 100.0, 3)))

    def elapsed_planned(self) -> float:
        """Planned seconds before the current position (open steps count as 0)."""
        return sum(s.seconds or 0 for s in self.w.steps[:self.index]) + \
            min(self.in_step, self.step.seconds or 0 if self.step else 0)

    def profile(self, open_seconds: float = 60.0):
        """Blocks for the graph: (start_s, end_s, target, low, high) per step; free/open steps
        get target None; open steps are drawn `open_seconds` long."""
        t, out = 0.0, []
        for s in self.w.steps:
            d = s.seconds or open_seconds
            ww = self.watts(s)
            out.append((t, t + d, *(ww if ww else (None, None, None))))
            t += d
        return out
