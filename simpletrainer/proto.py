"""Loose-ERG prototype ride (command line).

Live keys in the console window:  + / -  target +/-5 W
    [ / ]  window narrower / wider (1 % steps in % mode, 2 W steps in W mode)
    w      switch the window between % of target and fixed W
    n  next step   s  strict ERG on/off   q  quit
"""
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

from trainercal import cli as tc
from trainercal.devices import status_line

from .control import FREE, Config, LooseErg

ROOT = Path(__file__).resolve().parent.parent
RUNS = ROOT / "runs"
TICK = 0.25          # controller rate (s)
RESEND = 2.0         # re-send the current command at least this often (s)


class Sender:
    """Sends trainer commands in the background so the control loop never waits on the radio.
    Only the newest command matters: a newer one replaces any that hasn't gone out yet."""

    def __init__(self, tr):
        self.tr = tr
        self.want = None
        self.ok = self.failed = 0
        self._evt = asyncio.Event()
        self._task = asyncio.create_task(self._run())

    def send(self, cmd):
        self.want = cmd
        self._evt.set()

    async def _run(self):
        while True:
            await self._evt.wait()
            self._evt.clear()
            cmd = self.want
            try:
                if cmd.kind == "erg":
                    ok = await self.tr.set_target_power(max(0, cmd.value))
                else:
                    ok = await self.tr.set_resistance(cmd.value)
            except Exception:
                ok = False
            if ok:
                self.ok += 1
            else:
                self.failed += 1

    async def close(self):
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass


def read_keys():
    """Non-blocking console keys (Windows)."""
    try:
        import msvcrt
    except ImportError:  # pragma: no cover
        return []
    keys = []
    while msvcrt.kbhit():
        keys.append(msvcrt.getwch())
    return keys


async def ride(args):
    steps = tc.parse_steps(args.targets, args.step_seconds)
    cfg = Config(window_w=args.window, window_pct=args.window_pct, res_start=args.res_start, res_gain=args.res_gain,
                 offset_init=args.offset, exit_guard_s=args.exit_guard,
                 enter_guard_s=args.enter_guard, offset_slope=args.offset_slope)
    ctl = LooseErg(cfg)
    run_id = datetime.now().strftime("%Y%m%d_%H%M%S")
    RUNS.mkdir(exist_ok=True)
    path = RUNS / f"looseerg_{run_id}.csv"

    async with AsyncExitStack() as stack:
        hub_box: dict = {}
        tr = await tc.open_trainer(args.trainer_via, stack, args, hub_box)
        pm = await tc.open_pedals(args.pedals_via, stack, args, hub_box, tr)

        win = f"+/-{cfg.window_w:g} W" if cfg.window_w is not None else f"+/-{cfg.window_pct:g} % of target"
        print(f"\nSteps: {', '.join(f'{w:.0f} W/{d}s' for w, d in steps)}   window {win}"
              f"   start offset {cfg.offset_init:+g} W @25 km/h ({cfg.offset_slope:+g} W per km/h)   start resistance {cfg.res_start:g} %")
        print("Keys: +/- target 5 W  [ ] window narrower/wider  w window % <-> W  n next step"
              "  s strict ERG  q quit")
        await tc.ask("Start pedalling, then press Enter...")

        f = path.open("w", newline="", encoding="utf-8")
        stack.callback(f.close)
        w = csv.writer(f)
        w.writerow(["t", "step", "target", "window", "mode", "cmd_kind", "cmd_value", "pedal_w",
                    "pedal_avg", "trainer_w", "offset", "resistance", "cadence", "speed_kmh",
                    "offset_a", "offset_b"])

        summary = []
        sender = Sender(tr)
        t0 = time.monotonic()
        strict_on, strict_saved = False, None
        quit_ = False
        try:
            for si, (target, dur) in enumerate(steps, 1):
                now = time.monotonic() - t0
                ctl.set_target(target, now)
                step_start, last_sent, last_cmd = now, -99.0, None
                inwin = samples = 0
                pw = []
                sw0 = ctl.switches
                next_step = False
                while True:
                    now = time.monotonic() - t0
                    if dur and now - step_start >= dur:
                        break
                    for k in read_keys():
                        if k in "+=":
                            ctl.set_target(ctl.target + 5, now)
                        elif k in "-_":
                            ctl.set_target(max(20, ctl.target - 5), now)
                        elif k in "[]" and not strict_on:
                            ctl.step_window(1 if k == "]" else -1)
                        elif k in "wW" and not strict_on:
                            ctl.toggle_window_unit()
                        elif k in "sS":
                            if not strict_on:
                                strict_on = True
                                strict_saved = (ctl.cfg.window_w, ctl.cfg.window_pct)
                                ctl.set_window(0)
                            else:
                                strict_on = False
                                ctl.cfg.window_w, ctl.cfg.window_pct = strict_saved
                        elif k in "nN":
                            next_step = True
                        elif k in "qQ":
                            quit_ = True
                    if quit_ or next_step:
                        break

                    cad = pm.cadence if pm.cadence else tr.cadence
                    cmd = ctl.update(now, pm.power_w if pm.fresh else None,
                                     tr.power_w if tr.fresh else None, cad, pedals_ok=pm.fresh,
                                     speed_kmh=tr.speed_kmh)
                    key = (cmd.kind, round(cmd.value * 2) / 2)
                    if key != last_cmd or now - last_sent >= RESEND:
                        sender.send(cmd)
                        last_cmd, last_sent = key, now

                    p3 = ctl.pedal_avg
                    lo, hi = ctl.window
                    if p3 is not None and (cad or 0) >= ctl.cfg.min_cadence:
                        samples += 1
                        inwin += lo <= p3 <= hi
                        pw.append(pm.power_w or 0)
                    w.writerow([round(now, 2), si, ctl.target, ctl.half_window, ctl.mode, cmd.kind,
                                round(cmd.value, 1), pm.power_w, None if p3 is None else round(p3, 1),
                                tr.power_w, round(ctl.offset, 1), round(ctl.resistance, 1), cad,
                                round(tr.speed_kmh or 0, 1), round(ctl.model.a, 2),
                                round(ctl.model.b, 3)])
                    mode = ctl.mode if ctl.mode != "GUARD" or not ctl.side else \
                        ("GUARD-HI" if ctl.side > 0 else "GUARD-LO")
                    cmd_s = f"res {cmd.value:4.1f}%" if cmd.kind == "res" else f"erg {cmd.value:4.0f}W"
                    left = f"{dur - (now - step_start):4.0f}s" if dur else "  -- "
                    status_line(
                        f"{ctl.target:.0f} {'strict' if strict_on else ctl.window_label()} {left} | {mode:8s} {cmd_s} | pedals "
                        f"{tc.fmt(pm.power_w)} W (avg {tc.fmt(p3, 0)}) {tc.fmt(cad)} rpm | trainer "
                        f"{tc.fmt(tr.power_w)} W {tc.fmt(tr.speed_kmh, 0)} km/h | offset {ctl.offset:+.1f}"
                        + (f" | tx fail {sender.failed}" if sender.failed else ""))
                    await asyncio.sleep(TICK)
                print()
                summary.append(dict(step=si, target=ctl.target, window=ctl.half_window,
                                    avg=st.mean(pw) if pw else None,
                                    in_window=100 * inwin / samples if samples else None,
                                    switches=ctl.switches - sw0))
                if quit_:
                    break
        except asyncio.CancelledError:
            task = asyncio.current_task()
            if task is not None:
                task.uncancel()
            print("\nStopped.")
        finally:
            await sender.close()
            try:
                await tr.set_target_power(args.cooldown_w)
            except Exception:
                pass

        print("\n  step | target | window | avg pedals | time in window | mode switches")
        for s in summary:
            inw = "strict ERG" if not s["window"] else f"{tc.fmt(s['in_window'], 0)}%"
            print(f"  {s['step']:4d} | {s['target']:6.0f} | ±{s['window']:<5g} | {tc.fmt(s['avg'], 0):>10} | "
                  f"{inw:>14} | {s['switches']}")
        print(f"\n  learned offset (pedals - trainer): {ctl.model.a:+.1f} W at 25 km/h, "
              f"{ctl.model.b:+.2f} W per km/h\n  "
              f"final free resistance: {ctl.resistance:.1f} %   "
              f"trainer commands: {sender.ok} ok, {sender.failed} failed")
        print(f"  per-tick log: {path}\n  Trainer set to {args.cooldown_w:.0f} W for cool-down.")


def build_parser():
    p = argparse.ArgumentParser(prog="simpletrainer", description="Loose-ERG prototype ride")
    p.add_argument("-v", "--verbose", action="store_true")
    p.add_argument("--trainer-via", choices=["ble", "ant"], default="ble")
    p.add_argument("--pedals-via", choices=["ble", "ant"], default="ble")
    p.add_argument("--targets", default="150:300",
                   help="WATTS[:SECONDS],... (seconds 0 = until q / n). Default 150:300")
    p.add_argument("--step-seconds", type=int, default=300)
    p.add_argument("--window", type=float, default=None,
                   help="fixed +/- W around the target (0 = strict ERG); default: --window-pct")
    p.add_argument("--window-pct", type=float, default=10, help="+/- %% of the target. Default 10")
    p.add_argument("--offset", type=float, default=10,
                   help="starting pedals - trainer offset at 25 km/h flywheel speed, W")
    p.add_argument("--offset-slope", type=float, default=0.0,
                   help="starting offset change per km/h of flywheel speed, W")
    p.add_argument("--res-start", type=float, default=25, help="starting free resistance, %%")
    p.add_argument("--res-gain", type=float, default=0.02,
                   help="drift fix: %% resistance per W error per second")
    p.add_argument("--enter-guard", type=float, default=3.0, help="s outside before ERG takes over")
    p.add_argument("--exit-guard", type=float, default=3.0, help="s inside before ERG releases")
    p.add_argument("--cooldown-w", type=float, default=80)
    p.add_argument("--ble", metavar="ADDRESS")
    p.add_argument("--ant-id", type=int)
    p.add_argument("--pedals-ble", metavar="ADDRESS")
    p.add_argument("--pedals-name")
    p.add_argument("--pedals-ant-id", type=int)
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    tc.setup_logging(args.verbose)
    try:
        asyncio.run(ride(args))
    except KeyboardInterrupt:
        print("\nStopped.")
    except RuntimeError as e:
        print(f"\nError: {e}")
        sys.exit(1)
