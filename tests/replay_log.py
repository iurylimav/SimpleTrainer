"""Replay a raw log (from `trainercal -v`) and compute the coast-down time offline.

usage: python tests/replay_log.py logs/raw_XXXX.log [--hi 30] [--lo 10]
"""
import argparse
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from trainercal import protocol as P  # noqa: E402

LINE = re.compile(r"^(\S+) trainercal\.raw (?:BLE fec|ANT trainer) (rx|tx) ([0-9a-f ]+?)(?: id=\S+)?$")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("log")
    ap.add_argument("--hi", type=float, default=30)
    ap.add_argument("--lo", type=float, default=10)
    ap.add_argument("--show", action="store_true", help="print the speed samples")
    a = ap.parse_args()

    clock = P.SpeedClock()
    samples, recording = [], False
    for line in Path(a.log).read_text(encoding="utf-8").splitlines():
        m = LINE.match(line)
        if not m:
            continue
        data = bytes.fromhex(m.group(3))
        pages = P.ant_unframe(data) if data[:1] == b"\xa4" else [data[:8]]
        for p in pages:
            if m.group(2) == "tx":
                if p[0] == P.P_CALIBRATION:
                    recording, samples = True, []
                continue
            d = P.decode_fec(p)
            if d["page"] == P.P_GENERAL_FE:
                t = clock.update(d["elapsed_raw"])
                if recording:
                    samples.append((t, d["speed_kmh"]))
                    if a.show:
                        print(f"  {m.group(1)}  t={t:6.2f}s  {d['speed_kmh']:5.1f} km/h")
            elif d["page"] == P.P_CALIBRATION:
                print(f"{m.group(1)} trainer result: {d}")
    print(f"{len(samples)} speed samples; coast-down {a.hi:g}->{a.lo:g} km/h = "
          f"{P.coast_down_time(samples, a.hi, a.lo)}")


if __name__ == "__main__":
    main()
