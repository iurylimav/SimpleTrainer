"""trainercal - trainer calibration / spindown and power-pedal comparison tool (FE-C trainers)."""
from __future__ import annotations

import argparse
import asyncio
import csv
import logging
import statistics as st
import sys
import time
from contextlib import AsyncExitStack
from datetime import datetime
from pathlib import Path

from . import links
from . import protocol as P
from .devices import AntPowerMeter, BlePowerMeter, Trainer, status_line

ROOT = Path(__file__).resolve().parent.parent
CAL_CSV = ROOT / "calibrations.csv"
PT_CSV = ROOT / "powertests.csv"
RUNS = ROOT / "runs"
LOGS = ROOT / "logs"
log = logging.getLogger("trainercal")

CAL_FIELDS = ["timestamp", "via", "mode", "spindown_ok", "zero_offset_ok", "coast_s",
              "coast_range", "spindown_ms", "zero_offset", "temperature_c", "temp_condition", "target_speed_kmh",
              "target_spindown_ms", "error", "trainer_sw", "trainer_serial", "note"]
PT_FIELDS = ["timestamp", "run_id", "trainer_via", "pedals_via", "target_w", "trainer_w",
             "pedals_w", "diff_w", "diff_pct", "trainer_cadence", "pedals_cadence",
             "samples", "note"]


# ---------------------------------------------------------------- helpers
def append_csv(path: Path, fields, row: dict):
    if path.exists():
        with path.open(encoding="utf-8") as f:
            header = next(csv.reader(f), None)
        if header and header != list(fields):  # columns were added: rewrite with new header
            old = list(csv.DictReader(path.open(encoding="utf-8")))
            with path.open("w", newline="", encoding="utf-8") as f:
                w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
                w.writeheader()
                w.writerows(old)
    new = not path.exists()
    with path.open("a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        if new:
            w.writeheader()
        w.writerow(row)


def fmt(v, nd=1):
    if v is None or v == "":
        return "-"
    return f"{v:.{nd}f}" if isinstance(v, float) else str(v)


async def ask(prompt: str) -> str:
    return (await asyncio.to_thread(input, prompt)).strip()


async def open_trainer(via: str, stack: AsyncExitStack, args, hub_box: dict) -> Trainer:
    print(f"Connecting to the trainer over {'ANT+' if via == 'ant' else 'Bluetooth'}...")
    if via == "ant":
        hub = await get_hub(stack, hub_box)
        tr = Trainer(None, "ant")
        tr.link = await hub.channel(P.ANT_TYPE_FEC, P.ANT_PERIOD_FEC, args.ant_id or 0,
                                    tr.on_page, "trainer")
        await tr.start()
    else:
        dev = await links.find_ble_trainer(args.ble)
        link = links.BleFecLink(dev)
        stack.push_async_callback(link.close)
        tr = Trainer(link, "ble")
        await tr.start()
    await tr.read_info()
    i = tr.info
    fw = i.get("sw_version", "?")
    if i.get("manufacturer_id") == 89 and i.get("sw_supp") is not None:
        fw = f"{fw} (maker style likely 3.{i['sw_supp']}.{i['sw_main']})"  # e.g. main 45, supp 3 -> 3.3.45
    print(f"  Trainer: {tr.link.description}  manufacturer {P.manufacturer_name(i.get('manufacturer_id'))}"
          f"  model {i.get('model', '?')}  firmware {fw}  serial {i.get('serial', '?')}")
    if tr.flags:
        need = [k for k, v in tr.flags.items() if v]
        print(f"  Trainer status flags: {', '.join(need) if need else 'no calibration required'}")
    return tr


async def get_hub(stack: AsyncExitStack, hub_box: dict):
    if "hub" not in hub_box:
        hub = links.AntHub()
        await hub.open()
        stack.push_async_callback(hub.close)
        hub_box["hub"] = hub
    return hub_box["hub"]


async def open_pedals(via: str, stack: AsyncExitStack, args, hub_box: dict, trainer=None):
    print(f"Connecting to the power pedals over {'ANT+' if via == 'ant' else 'Bluetooth'}...")
    if via == "ant":
        hub = await get_hub(stack, hub_box)
        pm = AntPowerMeter(hub, args.pedals_ant_id or 0)
        trainer_id = trainer.link.paired_id if trainer and trainer.via == "ant" else None
        await pm.start(trainer_id)
    else:
        dev = await links.find_ble_pedals(args.pedals_ble, args.pedals_name)
        pm = BlePowerMeter(dev)
        stack.push_async_callback(pm.close)
        await pm.start()
    i = pm.info
    extra = f"  manufacturer {P.manufacturer_name(i['manufacturer_id'])}" if "manufacturer_id" in i else ""
    print(f"  Pedals: {pm.description}{extra}")
    return pm


# ---------------------------------------------------------------- commands
async def cmd_scan(args):
    print("Scanning Bluetooth for 8 s...")
    for d in sorted(await links.ble_scan(8), key=lambda d: -(d["rssi"] or -999)):
        tags = [t for t, on in (("FE-C", d["fec"]), ("FTMS", d["ftms"]),
                                ("CyclingPower", d["cps"])) if on]
        if tags or links.TRAINER_NAME.search(d["name"]):
            print(f"  {d['name'] or '(no name)':24s} {d['address']}  rssi {d['rssi']}  {' '.join(tags)}")
    if args.no_ant:
        return
    print(f"Scanning ANT+ for {args.seconds:.0f} s...")
    try:
        for d in await links.ant_scan(args.seconds):
            extra = "  ".join(f"{k} {d[k]}" for k in ("manufacturer", "sw", "serial") if d.get(k))
            print(f"  {d['type']:14s} device number {d['device_number']:<6} {extra}")
    except RuntimeError as e:
        print(f"  ANT+ unavailable: {e}")
    print("Tip: the trainer also broadcasts as an ANT+ 'power meter' - the pedals are the other one.")


async def cmd_calibrate(args):
    mode = {"spindown": P.CAL_SPINDOWN, "zero": P.CAL_ZERO_OFFSET,
            "both": P.CAL_SPINDOWN | P.CAL_ZERO_OFFSET}[args.mode]
    async with AsyncExitStack() as stack:
        tr = await open_trainer(args.via, stack, args, {})
        print("\nTips: warm up ~10 min first so the trainer temperature is stable.")
        for n in range(1, args.repeat + 1):
            await ask(f"\nCalibration {n}/{args.repeat} ({args.mode}) - press Enter to start...")
            res = await tr.calibrate(mode, coast_hi=args.coast_hi, coast_lo=args.coast_lo)
            samples = res.pop("speed_samples", None)
            if samples:
                RUNS.mkdir(exist_ok=True)
                sp = RUNS / f"spindown_{datetime.now():%Y%m%d_%H%M%S}_{args.via}.csv"
                with sp.open("w", newline="", encoding="utf-8") as f:
                    cw = csv.writer(f)
                    cw.writerow(["trainer_time_s", "speed_kmh"])
                    cw.writerows((round(t, 2), round(v, 2)) for t, v in samples)
            row = {"timestamp": datetime.now().isoformat(timespec="seconds"), "via": args.via,
                   "mode": args.mode, "trainer_sw": tr.info.get("sw_version"),
                   "trainer_serial": tr.info.get("serial"), "note": args.note or ""}
            if "error" in res:
                print(f"  FAILED: {res['error']}")
                row["error"] = res["error"]
            else:
                row.update({k: res.get(k) for k in CAL_FIELDS if k in res})
                ok = []
                if mode & P.CAL_SPINDOWN:
                    t = ("time not reported by trainer" if res["spindown_ms"] is None
                         else f"time {res['spindown_ms']} ms")
                    ok.append(f"spindown {'OK' if res['spindown_ok'] else 'FAILED'}, {t}")
                    if res.get("coast_s") is not None:
                        ok.append(f"coast-down {args.coast_hi:g}->{args.coast_lo:g} km/h "
                                  f"{res['coast_s']:.2f} s (measured by this app)")
                    else:
                        ok.append(f"coast-down not measured (speed must pass "
                                  f"{args.coast_hi:g} then {args.coast_lo:g} km/h without pedalling)")
                if mode & P.CAL_ZERO_OFFSET:
                    ok.append(f"zero offset {'OK' if res['zero_offset_ok'] else 'FAILED'} "
                              f"value {fmt(res['zero_offset'])}")
                if res.get("temperature_c") is not None:
                    ok.append(f"temperature {res['temperature_c']:.1f} C")
                print("  RESULT: " + "\n          ".join(ok))
            append_csv(CAL_CSV, CAL_FIELDS, row)
        print(f"\nSaved to {CAL_CSV}")


async def cmd_zero_pedals(args):
    async with AsyncExitStack() as stack:
        pm = await open_pedals(args.via, stack, args, {})
        await ask("\nUnclip, put the cranks vertical, don't touch the pedals - press Enter...")
        res = await pm.zero_offset()
        if "error" in res:
            print(f"  FAILED: {res['error']}")
        else:
            print(f"  Zero offset {'OK' if res['success'] else 'FAILED'}: value {fmt(res.get('offset'))}"
                  f" {res.get('detail', '')}")


async def cmd_powertest(args):
    steps = parse_steps(args.steps, args.step_seconds)
    run_id = datetime.now().strftime("%Y%m%d_%H%M%S")
    RUNS.mkdir(exist_ok=True)
    samples_path = RUNS / f"powertest_{run_id}.csv"
    async with AsyncExitStack() as stack:
        hub_box: dict = {}
        tr = await open_trainer(args.trainer_via, stack, args, hub_box)
        pm = await open_pedals(args.pedals_via, stack, args, hub_box, tr)

        do_zero = args.zero_pedals
        if do_zero is None:
            do_zero = (await ask("\nZero the pedals before the test? [y/N] ")).lower() in ("y", "yes", "s", "sim")
        if do_zero:
            await ask("Pedal zero: unclip, cranks vertical, hands off - press Enter...")
            res = await pm.zero_offset()
            if "error" in res:
                print(f"  Pedal zero FAILED: {res['error']}")
            else:
                print(f"  Pedal zero {'OK' if res['success'] else 'FAILED'}: offset {fmt(res.get('offset'))}")
            if args.note is None or "zeroed" not in args.note:
                args.note = (args.note + "; " if args.note else "") + "pedals zeroed"

        total = sum(d for _, d in steps)
        print(f"\nERG test: {', '.join(f'{w:.0f} W/{d}s' for w, d in steps)}; "
              f"about {total / 60:.1f} min. The first {args.settle} s of each step "
              "(at most half the step) are ignored while the trainer settles.")
        print("Ride seated at a steady cadence (~85-90 rpm) in the same gear throughout.")
        await ask("Start pedalling, then press Enter to begin...")

        f = samples_path.open("w", newline="", encoding="utf-8")
        stack.callback(f.close)
        w = csv.writer(f)
        w.writerow(["t", "step", "target_w", "counted", "trainer_w", "pedals_w",
                    "trainer_cadence", "pedals_cadence", "speed_kmh", "balance"])
        results = []
        t0 = time.monotonic()
        acc, target, interrupted = None, None, False
        try:
            for si, (target, dur) in enumerate(steps, 1):
                settle = min(args.settle, dur // 2)
                acc = {"tr": [], "pm": [], "trc": [], "pmc": []}
                step_start = time.monotonic()
                last_cmd = -99.0
                while (el := time.monotonic() - step_start) < dur:
                    if el - last_cmd >= 5:
                        await tr.set_target_power(target)
                        last_cmd = el
                    await asyncio.sleep(1.0)
                    pedalling = (tr.cadence or 0) >= 30
                    counted = el >= settle and tr.fresh and pm.fresh and pedalling \
                        and tr.power_w is not None and pm.power_w is not None
                    if counted:
                        acc["tr"].append(tr.power_w)
                        acc["pm"].append(pm.power_w)
                        if tr.cadence:
                            acc["trc"].append(tr.cadence)
                        if pm.cadence:
                            acc["pmc"].append(pm.cadence)
                    w.writerow([round(time.monotonic() - t0, 1), si, target, int(counted), tr.power_w,
                                pm.power_w, tr.cadence, pm.cadence, round(tr.speed_kmh, 1), pm.balance])
                    diff = ""
                    if acc["tr"]:
                        a, b = st.mean(acc["tr"]), st.mean(acc["pm"])
                        diff = f"avg T {a:4.0f} P {b:4.0f} ({(b - a) / a * 100:+.1f}%)" if a else ""
                    if not pedalling:
                        phase = "NOT PEDALLING"
                    elif el >= settle and acc["tr"] and st.mean(acc["tr"]) > target * 1.1 + 3:
                        phase = "ABOVE TARGET - shift easier"
                    else:
                        phase = "settling" if el < settle else "measuring"
                    status_line(f"Step {si}/{len(steps)} {target:.0f} W {phase} {el:3.0f}/{dur}s | "
                                f"trainer {fmt(tr.power_w)} W {fmt(tr.cadence)} rpm | "
                                f"pedals {fmt(pm.power_w)} W {fmt(pm.cadence)} rpm | {diff}")
                print()
                results.append(summarise_step(target, acc))
                acc = None
        except asyncio.CancelledError:  # Ctrl+C: keep what was measured
            interrupted = True
            task = asyncio.current_task()
            if task is not None:
                task.uncancel()  # we handle it; let later awaits/timeouts work normally
            print("\nInterrupted - saving the steps measured so far.")
            if acc and acc["tr"]:
                results.append({**summarise_step(target, acc), "partial": True})
        finally:
            try:
                await tr.set_target_power(args.cooldown_w)
            except Exception:
                pass

        too_high = [r for r in results if r.get("trainer_w") and r["trainer_w"] > r["target_w"] * 1.1 + 3]
        if too_high:
            print(f"\nNote: at {', '.join(f'{r['target_w']:.0f} W' for r in too_high)} the trainer stayed "
                  "above target - its minimum resistance at that flywheel speed was higher. Use an "
                  "easier gear (lower speed) for low-watt steps. The comparison is still valid.")
        print_power_summary(results)
        if interrupted:
            note = (args.note + "; " if args.note else "") + "interrupted"
            args.note = note
        for r in results:
            append_csv(PT_CSV, PT_FIELDS, {"timestamp": datetime.now().isoformat(timespec="seconds"),
                                           "run_id": run_id, "trainer_via": args.trainer_via,
                                           "pedals_via": args.pedals_via, "note": args.note or "", **r})
        print(f"\nPer-second data: {samples_path}\nSummary appended to {PT_CSV}")
        print(f"Trainer set to {args.cooldown_w:.0f} W for cool-down.")


DEFAULT_STEPS = "100:60,125:60,150:60,175:60,200:60,250:45,300:45"


def parse_steps(spec: str, default_seconds: int) -> list[tuple[float, int]]:
    """'75:60,100,250:30' -> [(75, 60), (100, default_seconds), (250, 30)]"""
    out = []
    for item in spec.split(","):
        item = item.strip()
        if not item:
            continue
        w, _, s = item.partition(":")
        out.append((float(w), int(s) if s else default_seconds))
    if not out:
        raise RuntimeError("--steps is empty")
    return out


def summarise_step(target, acc):
    n = len(acc["tr"])
    if not n:
        return {"target_w": target, "samples": 0}
    a, b = st.mean(acc["tr"]), st.mean(acc["pm"])
    return {"target_w": target, "trainer_w": round(a, 1), "pedals_w": round(b, 1),
            "diff_w": round(b - a, 1), "diff_pct": round((b - a) / a * 100, 2) if a else None,
            "trainer_cadence": round(st.mean(acc["trc"]), 1) if acc["trc"] else None,
            "pedals_cadence": round(st.mean(acc["pmc"]), 1) if acc["pmc"] else None,
            "samples": n}


def print_power_summary(results):
    print("\n  target | trainer | pedals |  diff W | diff % | cadence T/P | samples")
    for r in results:
        if not r["samples"]:
            print(f"  {r['target_w']:6.0f} | no valid samples")
            continue
        print(f"  {r['target_w']:6.0f} | {r['trainer_w']:7.1f} | {r['pedals_w']:6.1f} | "
              f"{r['diff_w']:+7.1f} | {fmt(r['diff_pct'], 1):>6} | "
              f"{fmt(r['trainer_cadence'], 0):>5}/{fmt(r['pedals_cadence'], 0):<5} | {r['samples']}"
              f"{' (partial step)' if r.get('partial') else ''}")
    good = [r for r in results if r["samples"]]
    if not good:
        return
    ratio = sum(r["pedals_w"] for r in good) / sum(r["trainer_w"] for r in good)
    print(f"\n  Overall pedals / trainer = {ratio:.3f}  ({(ratio - 1) * 100:+.1f}%)")
    if len(good) >= 2:
        xs = [r["trainer_w"] for r in good]
        ys = [r["pedals_w"] for r in good]
        slope, intercept = st.linear_regression(xs, ys)
        print(f"  Fit: pedals = {slope:.3f} x trainer {intercept:+.1f} W"
              "  (slope = scale error, intercept = fixed offset)")
    print("  Pedals measure at the cranks, the trainer after the chain, so pedals reading a few % "
          "higher\n  (roughly 0 to +5%) is expected even when both are within spec.")


def cmd_report(args):
    if CAL_CSV.exists():
        rows = list(csv.DictReader(CAL_CSV.open(encoding="utf-8")))
        print(f"Calibrations ({CAL_CSV.name}, {len(rows)} runs)")
        for via in ("ble", "ant"):
            r = [x for x in rows if x["via"] == via]
            if not r:
                continue
            fails = sum(1 for x in r if x.get("error") or
                        (x["mode"] != "zero" and x.get("spindown_ok") != "True"))
            sd = [float(x["spindown_ms"]) for x in r if x.get("spindown_ms") and x.get("spindown_ok") == "True"]
            zo = [float(x["zero_offset"]) for x in r if x.get("zero_offset") and x.get("zero_offset_ok") == "True"]
            ranges = sorted({x["coast_range"] for x in r if x.get("coast_s")})
            print(f"  {'Bluetooth' if via == 'ble' else 'ANT+':9s} runs {len(r):3d}  failed {fails:3d}")
            for rg in ranges:
                cs = [float(x["coast_s"]) for x in r if x.get("coast_s") and x.get("coast_range") == rg]
                sdev = st.stdev(cs) if len(cs) > 1 else 0.0
                print(f"     coast {rg + ' km/h':11s} n={len(cs):<3d} mean {st.mean(cs):6.2f} s  sd {sdev:5.2f}"
                      f"  min {min(cs):5.2f}  max {max(cs):5.2f}  last {cs[-1]:5.2f}")
            for name, vals in (("spindown ms", sd), ("zero offset", zo)):
                if vals:
                    sdev = st.stdev(vals) if len(vals) > 1 else 0.0
                    print(f"     {name:12s} n={len(vals):<3d} mean {st.mean(vals):8.1f}  sd {sdev:6.1f}"
                          f"  min {min(vals):6.0f}  max {max(vals):6.0f}  last {vals[-1]:6.0f}")
    else:
        print("No calibrations logged yet.")
    if PT_CSV.exists():
        rows = list(csv.DictReader(PT_CSV.open(encoding="utf-8")))
        runs: dict = {}
        for x in rows:
            runs.setdefault(x["run_id"], []).append(x)
        print(f"\nPower tests ({PT_CSV.name})")
        for rid, r in runs.items():
            good = [x for x in r if x.get("trainer_w")]
            if not good:
                continue
            ratio = sum(float(x["pedals_w"]) for x in good) / sum(float(x["trainer_w"]) for x in good)
            per = "  ".join(f"{float(x['target_w']):.0f}W:{float(x['diff_pct']):+.1f}%" for x in good)
            print(f"  {rid}  trainer {r[0]['trainer_via']:3s} pedals {r[0]['pedals_via']:3s}  "
                  f"overall {(ratio - 1) * 100:+.1f}%   {per}  {r[0].get('note', '')}")


# ---------------------------------------------------------------- main
def build_parser():
    p = argparse.ArgumentParser(prog="trainercal", description=__doc__)
    p.add_argument("-v", "--verbose", action="store_true", help="log raw messages to logs/")
    sub = p.add_subparsers(dest="cmd", required=True)

    def trainer_opts(sp):
        sp.add_argument("--ble", metavar="ADDRESS", help="trainer Bluetooth address (default: auto)")
        sp.add_argument("--ant-id", type=int, help="trainer ANT+ device number (default: any)")

    def pedal_opts(sp):
        sp.add_argument("--pedals-ble", metavar="ADDRESS", help="pedals Bluetooth address")
        sp.add_argument("--pedals-name", help="part of the pedals' Bluetooth name")
        sp.add_argument("--pedals-ant-id", type=int, help="pedals ANT+ device number (see scan)")

    s = sub.add_parser("scan", help="list trainers and power meters in range")
    s.add_argument("--seconds", type=float, default=15)
    s.add_argument("--no-ant", action="store_true")

    s = sub.add_parser("calibrate", help="spindown / zero-offset calibration of the trainer")
    s.add_argument("--via", choices=["ble", "ant"], required=True)
    s.add_argument("--mode", choices=["spindown", "zero", "both"], default="spindown")
    s.add_argument("--repeat", type=int, default=1, help="run several times to check consistency")
    s.add_argument("--coast-hi", type=float, default=30, help="coast-down timing start, km/h")
    s.add_argument("--coast-lo", type=float, default=10, help="coast-down timing end, km/h")
    s.add_argument("--note", help="free text saved with the result")
    trainer_opts(s)

    s = sub.add_parser("zero-pedals", help="zero offset (manual zero) of the power pedals")
    s.add_argument("--via", choices=["ble", "ant"], required=True)
    pedal_opts(s)

    s = sub.add_parser("powertest", help="ERG steps comparing trainer vs pedal power")
    s.add_argument("--trainer-via", choices=["ble", "ant"], required=True)
    s.add_argument("--pedals-via", choices=["ble", "ant"], required=True)
    s.add_argument("--steps", default=DEFAULT_STEPS,
                   help="comma-separated WATTS or WATTS:SECONDS (default: %(default)s)")
    s.add_argument("--step-seconds", type=int, default=60,
                   help="duration for steps given without :SECONDS")
    s.add_argument("--settle", type=int, default=15,
                   help="seconds ignored at the start of each step (max half the step)")
    s.add_argument("--cooldown-w", type=float, default=80)
    s.add_argument("--zero-pedals", action=argparse.BooleanOptionalAction, default=None,
                   help="zero the pedals before the test (default: ask)")
    s.add_argument("--note", help="free text saved with the result")
    trainer_opts(s)
    pedal_opts(s)

    sub.add_parser("report", help="summarise logged calibrations and power tests")
    return p


def setup_logging(verbose: bool):
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    logging.getLogger("openant").setLevel(logging.WARNING)
    logging.getLogger("bleak").setLevel(logging.WARNING)
    rawlog = logging.getLogger("trainercal.raw")
    rawlog.propagate = False
    if verbose:
        LOGS.mkdir(exist_ok=True)
        path = LOGS / f"raw_{datetime.now():%Y%m%d_%H%M%S}.log"
        h = logging.FileHandler(path, encoding="utf-8")
        h.setFormatter(logging.Formatter("%(asctime)s.%(msecs)03d %(name)s %(message)s", "%H:%M:%S"))
        rawlog.addHandler(h)
        rawlog.setLevel(logging.DEBUG)
        log.addHandler(h)
        logging.getLogger("openant").addHandler(h)
        print(f"Raw log: {path}")


def main(argv=None):
    args = build_parser().parse_args(argv)
    setup_logging(args.verbose)
    try:
        if args.cmd == "report":
            cmd_report(args)
        else:
            fn = {"scan": cmd_scan, "calibrate": cmd_calibrate, "zero-pedals": cmd_zero_pedals,
                  "powertest": cmd_powertest}[args.cmd]
            asyncio.run(fn(args))
    except KeyboardInterrupt:
        print("\nStopped.")
    except RuntimeError as e:
        print(f"\nError: {e}")
        sys.exit(1)
    except Exception as e:  # unexpected: short message, details in the -v log
        log.debug("unexpected error", exc_info=True)
        print(f"\nError: {type(e).__name__}: {e}  (run with -v and send me the log)")
        sys.exit(1)


if __name__ == "__main__":
    main()
