"""Users (riders) and app-wide settings, stored as small JSON files.

data\\settings.json            app-wide: known trainers, keys, graph options, last rider
data\\users\\<slug>.json        one per rider: FTP, weights, own pedals / strap, power match...
data\\recordings\\<slug>\\        each rider's FIT + CSV rides (unless the user picks a folder)

`data` sits next to the program (the .exe when packaged, the project folder from source).
In the Mac app it is ~/Library/Application Support/SimpleTrainer (an .app bundle is read-only).
"""
from __future__ import annotations

import copy
import json
import re
import sys
import time
from pathlib import Path


def app_dir() -> Path:
    if getattr(sys, "frozen", False):           # PyInstaller .exe
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def data_dir() -> Path:
    if getattr(sys, "frozen", False) and sys.platform == "darwin":
        d = Path.home() / "Library" / "Application Support" / "SimpleTrainer"
        w = d / "workouts"
        if not w.exists():                      # first start: copy the bundled sample workouts
            w.mkdir(parents=True, exist_ok=True)
            src = Path(getattr(sys, "_MEIPASS", "")) / "workouts"
            for f in src.glob("*.fit") if src.is_dir() else []:
                (w / f.name).write_bytes(f.read_bytes())
        return d
    return app_dir() / "data"


DATA = data_dir()

DEFAULT_KEYS = {               # action -> list of key names (Qt names / Windows VK names)
    "plus": ["+", "=", "Add"],
    "minus": ["-", "Subtract"],
    "window_narrower": ["["],
    "window_wider": ["]"],
    "window_unit": ["W"],
    "next_step": ["PgDown", "Next"],
    "prev_step": ["PgUp", "Prior"],
    "pause": ["Space"],
    "strict": ["S"],
    "pip": ["P"],
}

APP_DEFAULTS = {
    "trainer": {"via": "ble", "address": None, "name": None, "ant_id": None},   # last used by anyone
    "trainers": [],             # every trainer the app has connected to: switch from the Devices menu
    "last_user": None,
    "keys": DEFAULT_KEYS,
    "remote": {"device": None, "name": None},    # dedicated keyboard (Raw Input device path)
    "global_hotkeys": True,
    "graph": {"show_trainer": False, "show_cadence": False},
    "crr": 0.004,                                   # slope mode rolling resistance
    "pip": {"style": "whole", "pos": None},        # PiP progress: "whole" window fill or "bar"
}

USER_DEFAULTS = {
    "name": "",
    "ftp": 200,
    "zones": [55, 75, 90, 105, 120, 150, 999],      # upper bounds, % FTP (Coggan 7 zones)
    "weight_kg": 75.0,
    "bike_kg": 9.0,
    "trainer": {"via": "ble", "address": None, "name": None, "ant_id": None},   # this rider's last
    "pedals": {"via": "ble", "address": None, "name": None, "ant_id": None},
    "hrm": {"via": "ble", "address": None, "name": None, "ant_id": None},
    "power_match": {},          # "<trainer>|<pedals>" -> {"a": W, "b": W per km/h}
    "window": {"mode": "pct", "pct": 10.0, "w": 15.0, "from_file": True},
    "steps": {"target_w": 5, "intensity_pct": 1, "slope_pct": 0.5},
    "free_ride_resistance": 20.0,
    # ERG "spiral of death": under rpm for seconds -> fixed resistance, ramp back when cadence returns
    "low_cadence": {"enabled": True, "rpm": 50, "seconds": 3, "resistance": 10.0},
    "recordings_dir": None,
    "last_ride": None,
}


def _merge(defaults: dict, data: dict) -> dict:
    out = copy.deepcopy(defaults)
    for k, v in (data or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict) and k not in ("power_match", "keys"):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def slug(name: str) -> str:
    s = re.sub(r"[^A-Za-z0-9_-]+", "_", name.strip()).strip("_")
    return s or "rider"


def _read(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _write(path: Path, data: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


class Settings:
    def __init__(self, data_dir: Path | None = None):
        self.dir = Path(data_dir or DATA)
        self.path = self.dir / "settings.json"
        self.data = _merge(APP_DEFAULTS, _read(self.path))
        for act, keys in DEFAULT_KEYS.items():          # actions added in newer versions
            self.data["keys"].setdefault(act, list(keys))

    def save(self):
        _write(self.path, self.data)

    def __getitem__(self, k):
        return self.data[k]

    def __setitem__(self, k, v):
        self.data[k] = v


class User:
    def __init__(self, data: dict, path: Path):
        self.data, self.path = data, path

    def __getitem__(self, k):
        return self.data[k]

    def __setitem__(self, k, v):
        self.data[k] = v

    @property
    def name(self):
        return self.data["name"]

    def save(self):
        _write(self.path, self.data)

    def recordings(self, data_dir: Path) -> Path:
        d = Path(self.data["recordings_dir"]) if self.data["recordings_dir"] else \
            Path(data_dir) / "recordings" / self.path.stem
        d.mkdir(parents=True, exist_ok=True)
        return d

    # power match per trainer + pedals combination
    @staticmethod
    def pm_key(trainer: dict, pedals: dict) -> str:
        t = trainer.get("address") or trainer.get("ant_id") or trainer.get("name") or "trainer"
        p = pedals.get("address") or pedals.get("ant_id") or pedals.get("name") or "pedals"
        return f"{t}|{p}"

    def power_match(self, key: str) -> dict:
        return self.data["power_match"].get(key, {"a": 10.0, "b": 0.0})

    def set_power_match(self, key: str, a: float, b: float):
        self.data["power_match"][key] = {"a": round(a, 2), "b": round(b, 3),
                                         "updated": time.strftime("%Y-%m-%d")}

    def zone_watts(self, zone: int) -> tuple[float, float]:
        """Zone 1..7 -> (low W, high W) from FTP and the zone bounds."""
        z = self.data["zones"]
        lo = 0 if zone <= 1 else z[zone - 2]
        hi = z[min(zone, len(z)) - 1]
        hi = min(hi, 200)
        f = self.data["ftp"] / 100.0
        return lo * f, hi * f


class Users:
    def __init__(self, data_dir: Path | None = None):
        self.dir = Path(data_dir or DATA) / "users"

    def list(self) -> list[User]:
        if not self.dir.exists():
            return []
        out = [User(_merge(USER_DEFAULTS, _read(p)), p) for p in sorted(self.dir.glob("*.json"))]
        return sorted(out, key=lambda u: u.name.lower())

    def get(self, name: str) -> User | None:
        p = self.dir / f"{slug(name)}.json"
        return User(_merge(USER_DEFAULTS, _read(p)), p) if p.exists() else None

    def create(self, name: str, **fields) -> User:
        if not name.strip():
            raise ValueError("Enter a name.")
        p = self.dir / f"{slug(name)}.json"
        if p.exists():
            raise ValueError(f"A rider called {name} already exists.")
        u = User(_merge(USER_DEFAULTS, {"name": name.strip(), **fields}), p)
        u.save()
        return u

    def rename(self, user: User, new_name: str) -> User:
        new_p = self.dir / f"{slug(new_name)}.json"
        if new_p != user.path and new_p.exists():
            raise ValueError(f"A rider called {new_name} already exists.")
        user["name"] = new_name.strip()
        old = user.path
        user.path = new_p
        user.save()
        if old != new_p and old.exists():
            old.unlink()
        return user

    def delete(self, user: User):
        if user.path.exists():
            user.path.unlink()
