"""Resume after a crash or an unexpected close.

While a ride runs, the engine writes a small snapshot (`resume.json` in the data folder) once a
second: where the workout is, the mode, the laps and the path of the ride's CSV. The samples
themselves are read back from that CSV, which is written and flushed every second anyway.
A normal finish or discard deletes the snapshot, so finding one at start means the app didn't
close cleanly. Snapshots older than MAX_AGE_S aren't offered any more: that ride is saved as it
was (FIT from the CSV) so nothing is lost.
"""
from __future__ import annotations

import csv
import json
import time
from datetime import datetime
from pathlib import Path

from .fitwrite import write_activity
from .workout import Step, Workout

MAX_AGE_S = 3600
NAME = "resume.json"


def path(data_dir) -> Path:
    return Path(data_dir) / NAME


def load(data_dir) -> dict | None:
    p = path(data_dir)
    try:
        snap = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return snap if isinstance(snap, dict) and snap.get("version") == 1 else None


def save(p: Path, snap: dict):
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(snap), encoding="utf-8")
    tmp.replace(p)


def clear(data_dir_or_path):
    p = Path(data_dir_or_path)
    if p.is_dir():
        p = p / NAME
    try:
        p.unlink()
    except OSError:
        pass


def age_s(snap: dict, now: float | None = None) -> float:
    return (now or time.time()) - float(snap.get("saved_at") or 0)


def workout_of(snap: dict) -> Workout | None:
    w = snap.get("workout")
    if not w:
        return None
    return Workout(w["name"], [Step(**s) for s in w["steps"]], w.get("source", ""))


def _num(v, cast=float):
    if v in (None, ""):
        return None
    try:
        return cast(float(v))
    except ValueError:
        return None


def rows_from_csv(csv_path) -> list[dict]:
    """The ride's CSV -> one dict per second: t (unix), ride_s, x (graph position), power,
    trainer_power, target, hr, cadence, speed (m/s), distance (m)."""
    out = []
    try:
        with open(csv_path, newline="", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                try:
                    t = datetime.fromisoformat(r["time"]).timestamp()
                except (KeyError, ValueError):
                    continue
                ride_s = _num(r.get("ride_s")) or 0.0
                speed = _num(r.get("speed_kmh"))
                out.append(dict(t=t, ride_s=ride_s, x=_num(r.get("graph_x")) or ride_s,
                                power=_num(r.get("pedals_w")), trainer_power=_num(r.get("trainer_w")),
                                target=_num(r.get("target_w")), hr=_num(r.get("hr"), int),
                                cadence=_num(r.get("cadence"), int),
                                speed=None if speed is None else speed / 3.6,
                                distance=_num(r.get("distance_m"))))
    except OSError:
        pass
    return out


def laps_of(snap: dict, rows: list[dict]) -> list[dict]:
    """The snapshot's laps plus the lap that was running when the ride stopped."""
    laps = [dict(lp) for lp in snap.get("laps") or []]
    start = snap.get("lap_start")
    end = rows[-1]["t"] if rows else snap.get("saved_at")
    if start is not None and end and end - start >= 1:
        laps.append(dict(start=start, end=end, step=snap.get("lap_step"),
                         intensity=snap.get("lap_intensity")))
    return laps


def salvage(snap: dict) -> Path | None:
    """Save the interrupted ride as it was: FIT next to its CSV. Returns the FIT path."""
    csv_path = snap.get("csv")
    if not csv_path:
        return None
    rows = rows_from_csv(csv_path)
    if not rows:
        return None
    fit = Path(csv_path).with_suffix(".fit")
    write_activity(fit, rows, laps_of(snap, rows), snap.get("start_unix") or rows[0]["t"],
                   timer_s=rows[-1]["ride_s"])
    return fit


def discard(snap: dict):
    """Delete the interrupted ride's files."""
    csv_path = snap.get("csv")
    if csv_path:
        for p in (Path(csv_path), Path(csv_path).with_suffix(".fit")):
            try:
                p.unlink()
            except OSError:
                pass
