# Simple Trainer

A trainer app with loose ERG and power match to your power pedals (`simpletrainer`), and a
calibration tool (`trainercal`). For smart trainers that speak FE-C over Bluetooth or ANT+.

## Calibration tool (`trainercal`)

Command-line tool that talks to the trainer over **Bluetooth** (FE-C over BLE) or
**ANT+ FE-C** (USB stick) to:

- run **spindown** / **zero-offset** calibration and log the results,
- **zero** your power pedals (ANT+ manual zero or Bluetooth offset compensation),
- run an **ERG power test** that holds the trainer at fixed watts while logging trainer
  and pedal power side by side,
- **report** calibration consistency per connection type and power-test history.

Everything is logged to CSV in this folder: `calibrations.csv`, `powertests.csv`,
per-second data in `runs/`, and optional raw protocol logs in `logs/` (`-v`).

## Before every session

- Close Zwift, the trainer maker's app, TrainerRoad etc. **on all devices** (phone too):
  the trainer and the pedals often accept only one Bluetooth connection.
- Pedal a few strokes to wake the trainer, and spin the cranks to wake the pedals.

## One-time ANT+ stick setup (Zadig)

Your ANT USB Stick 2 currently uses the old **libusb-win32** driver. With it, the stick
opens but never answers this tool. Switch it to **WinUSB** once:

1. Download Zadig from <https://zadig.akeo.ie> and run it.
2. Menu **Options → List All Devices**, select **ANT USB Stick 2**.
3. Choose **WinUSB** as the target driver and click **Replace Driver**.
4. Unplug the stick, wait 5 s, plug it back in.

If another app stops seeing the stick afterwards, run Zadig again and pick libusb-win32
to switch back. Use a USB extension cable so the stick sits close to the trainer.

## Commands

Run from the project folder:

```powershell
.\trainercal.cmd scan
```
Lists trainers and power meters (Bluetooth and ANT+ with device numbers). The trainer
also broadcasts as an ANT+ *power meter*: the pedals are the other entry.

```powershell
.\trainercal.cmd calibrate --via ble --mode spindown --repeat 3
.\trainercal.cmd calibrate --via ant --mode spindown --repeat 3
```
Live guidance shows what the trainer asks for (pedal up to the target speed, then stop
and coast). The trainer only reports pass/fail, not a spindown time, so the app times
the coast-down itself: seconds from 30 to 10 km/h (`--coast-hi`, `--coast-lo`), using
the trainer's own clock so Bluetooth and ANT+ runs are comparable. Each run's speed
trace is saved in `runs/spindown_*.csv`. A raw log can be replayed offline with
`.\.venv\Scripts\python.exe tests\replay_log.py logs\raw_....log --show`. `--mode zero` or `both` are also available. `--note "after 10 min warm-up"`
saves a comment with the result.

```powershell
.\trainercal.cmd zero-pedals --via ant --pedals-ant-id 12345
.\trainercal.cmd zero-pedals --via ble
```
Unclip, cranks vertical, hands off.

```powershell
.\trainercal.cmd powertest --trainer-via ble --pedals-via ant --pedals-ant-id 12345
```
Default steps (6.5 min): 100, 125, 150, 175, 200 W for 1 min each, then
250 and 300 W for 45 s each. Before starting it asks whether to zero the pedals;
`--zero-pedals` / `--no-zero-pedals` answer that up front. Use the small chainring so
the trainer can reach the low-watt steps. The first 15 s of each step are ignored while the
trainer settles (never more than half the step). Change it with `--steps` using
`WATTS:SECONDS`, e.g. `--steps 75:60,100:60,150:45,200:30`; `--settle` sets the
ignored seconds. Ride seated in the same gear at a steady ~85–90 rpm.
The trainer and the pedals may each use either connection; using different radios
(trainer on Bluetooth, pedals on ANT+) is the most reliable combination.

```powershell
.\trainercal.cmd report
```
Spindown mean / standard deviation / failures **per connection type**, plus every
power test.

## Suggested workflow

1. Warm up 10 min (the trainer's temperature affects spindown).
2. `calibrate --via ble --repeat 3`, then `calibrate --via ant --repeat 3`.
3. `report`: both connections run the same routine inside the trainer, so spindown
   times should be similar. A large spread within one connection points at the
   trainer (or at how the spindown was ridden), not at the app.
4. `powertest ... --zero-pedals --note "after BLE spindown"`.
5. Repeat the power test after a calibration over the other connection and compare
   in `report`.

## Reading the power test

- **diff %**: pedals vs trainer at each step. Pedals measure at the cranks and the
  trainer after the chain, so pedals reading **about 0 to +5 % higher** is normal when
  both are in spec (trainer: ±2.5 %, pedals typically ±1–2 %).
- **Fit `pedals = a × trainer + b`**: `a` ≠ 1 means a scale error (grows with watts),
  `b` means a fixed offset (often a pedal zero issue: re-zero the pedals).
- An error that changes between calibrations points at the trainer's calibration; an
  error that stays the same after calibrations and pedal zeros is the trainer's own
  scaling.

**Limitation:** no app can write a correction factor into the trainer. The trainer only
offers spindown (and zero offset); the pedals only offer zero offset. If the trainer
stays off after calibrating, use the pedals as the power source in your training app
and the trainer only for resistance ("power match" in TrainerRoad, Zwift and others).

## Loose-ERG prototype (`simpletrainer`)

First building block of the trainer app ([docs/trainer-app-sketch.md](docs/trainer-app-sketch.md)).
Inside the window your power floats freely: the trainer is on a fixed resistance that slowly
drifts so your average settles on the target. Leave the window (judged on a 5 s average) for
3 s and ERG takes over, holding you 5 W inside the edge; 3 s back inside and it hands back with
the resistance re-scaled. The window is ±10 % of the target by default (±15 W at 150 W);
`--window N` sets a fixed ±N W instead.

Window decisions use **pedal power**; ERG targets are power-matched. Across three sessions
(Dec 15–17, 100–250 W, 20–34 km/h) the offset (pedals − trainer) barely depended on power or
flywheel speed (~+0.14 W per km/h) but differed between sessions (+7.9 to +11.6 W), probably
warm-up. So it is learned as one value that drifts during the ride, starting at +10 W. A
speed slope (`a + b × (speed − 25 km/h)`) is still allowed, starting at 0, and only moves on
clear evidence within a ride.

```powershell
.\simpletrainer.cmd --targets 150:0
```

Trainer and pedals default to Bluetooth (`--trainer-via` / `--pedals-via ble`), which has been
the most reliable on this PC. Trainer commands are sent in the background, so a slow radio
never freezes the control loop; failed sends show as `tx fail N` on the status line.

Live keys (console window focused): `+`/`-` target ±5 W, `[`/`]` window narrower / wider
(1 % steps in % mode, 2 W steps in W mode), `w` switch the window between % of target and fixed
W (keeping the current width), `s` strict ERG on/off, `n` next step, `q` quit.
`--targets 150:0` rides one target until `q`.

The status line shows the mode: `FREE` (resistance %), `GUARD-HI` / `GUARD-LO` (ERG at the
edge), `STRICT` (window 0) or `FALLBACK` (pedals lost: plain ERG with the last offset).
At the end: average pedal power, % of time inside the window and number of mode switches per
step, plus `runs\looseerg_*.csv` with every tick for tuning.

Tuning options: `--res-start` (free resistance to start from, %), `--res-gain` (how fast the
free resistance drifts toward the target), `--enter-guard` / `--exit-guard` (seconds before
ERG takes over / hands back), `--window-pct` / `--window`, `--offset` (starting
pedals − trainer at 25 km/h), `--offset-slope` (W per km/h). The log has `offset_a` and
`offset_b` (the learned line) on every tick.

## Trainer app (`SimpleTrainer.exe`)

Run `dist\SimpleTrainer\SimpleTrainer.exe` (double-click). Rebuild it after code changes with
`packaging\build.cmd`. Everything it saves lives in `dist\SimpleTrainer\data` (riders, settings,
recordings, log), so the folder can be moved as a whole.

- **Start screen:** pick who is riding, or add a rider (FTP, weight, zones, tolerance window,
  +/- step sizes). Tick *Demo mode* to try the app without the bike.
- **Devices:** one Bluetooth scan looks for the trainer, pedals and strap together and connects
  each saved device as soon as it is heard. If one is missing, the *Devices* window opens by
  itself (also *Devices → Devices...*, Ctrl+D, or click the status line): three boxes, Trainer,
  Pedals and Heart Rate, filled live by one scan. Pick another device with *Use selected*; the
  other two stay connected. Each rider remembers their own pedals, strap and trainer.
- **Workouts:** *Ride > Load FIT workout* (exported from TrainingPeaks or Garmin Connect).
  Without a workout it rides manual ERG at the *Manual target*.
- **Modes:** ERG (loose ERG with power match), SLOPE (+/- changes grade), FREE RIDE.
- **Low cadence in ERG:** below 50 rpm for 3 s the trainer switches to a fixed, easy
  resistance (10 %), so ERG can't lock you into the "spiral of death". When you're back above
  55 rpm for 2 s it ramps up to the target over 10 s. Per rider (on/off, rpm, seconds,
  resistance) in the rider settings.
- **PiP:** the *PiP* button (or `P`) opens a small window that stays on top of everything, for
  riding with a video in front: watts coloured by power zone, heart rate and cadence, `-`/`+`,
  pause/resume and next step. The step's progress fills the whole PiP with a faded zone colour,
  with elapsed time under `-`/`+` and time left under the right buttons; *Settings → PiP step
  progress* switches to a bar along the bottom with the times inside. Drag it anywhere. Back to
  the full window: double-click it, the `×` that shows while the mouse is over it, or `P`. The
  ride keeps going either way.
- **Keys:** `+`/`-` (target, workout intensity, or slope), `[`/`]` window, `W` % or W,
  `PgDown`/`PgUp` next/previous step, `Space` pause, `S` strict ERG, `P` PiP. Change them in
  *Ride > Settings*.
- **Global keys:** during a ride, `Ctrl+Alt+<key>` works from any window. If you choose a
  *dedicated remote keyboard* in Settings, that keyboard's plain keys work from any window and
  your main keyboard is left alone. Windows still passes the remote's keys to the window in
  front, so use keys that do nothing there (e.g. the numpad, PgUp/PgDown, F-keys).
- **Finish:** *Save ride*, *Discard ride* (nothing saved, power match unchanged) or *Keep
  riding*. Quitting during a ride asks the same.
- **Resume after a crash:** if the app or the computer stops during a ride, the next start (as
  the same rider, within 1 hour) asks where to carry on: *Where it stopped*, *Start of that
  step*, *Start over* or *Discard ride*. *Not now* asks again next time. Press *Resume ride* once
  the trainer is connected; the ride goes on in the same recording, so you get one FIT. A ride
  that stopped more than an hour ago is saved as it was.
- **Recording:** each ride saves a `.fit` (pedal power as power, trainer power and target as
  extra fields, cadence, heart rate, laps per step) and a `.csv` in
  `data\recordings\<rider>`. The learned power match is saved per rider, trainer and pedals.

## Mac app (`SimpleTrainer.app`)

GitHub builds it: every push to `main` runs *Build* (`.github/workflows/build.yml`)
on GitHub's Mac machines, for Apple Silicon and Intel. Download the zip from the run's
*Artifacts* (Actions tab), or from a Release after pushing a tag such as `v0.2`. On a Mac you
can also build it yourself with `./packaging/build-mac.sh` (needs Python 3.12).

- **First start:** the app is not signed by Apple, so macOS blocks it. Unzip, move
  `SimpleTrainer.app` to Applications, open it once, then *System Settings → Privacy & Security →
  Open Anyway*. Allow Bluetooth when asked.
- **Data:** riders, settings and recordings live in `~/Library/Application Support/SimpleTrainer`
  (*Ride → Open recordings folder* opens it).
- **Devices:** macOS hides Bluetooth addresses, so pick the trainer, pedals and strap once in
  the *Devices* window on the Mac. The ANT+ stick needs no driver change on a Mac.
- **Keys:** work while the app's window is in front. Global keys and the dedicated remote
  keyboard are Windows-only for now.

## Web version (`web/`)

The same trainer app in the browser, over Web Bluetooth: loose ERG with power match, FIT
workouts, NP, zone colours, riders, recording (FIT + CSV downloaded at the end). It runs in
**Chrome or Edge** on Windows, Mac, ChromeOS and Android; not on iPhone/iPad (Safari has no Web
Bluetooth). Bluetooth only, no ANT+.

- **Run it:** `web\serve.cmd` opens it at http://localhost:8765 (Bluetooth works only on
  localhost or https, not from a file you double-click). `python web/bundle.py` makes the
  single file `dist/SimpleTrainer-web.html` to put on any https web host.
- **Riders and settings** stay in that browser (per address). Rides are downloaded, not stored.
- **Devices:** pick each one once with *Search*; after that Chrome reconnects them by itself
  when they are heard. Keys work while the tab is in front.
- **PiP, low cadence and resume** work as in the desktop app. The PiP uses Chrome's Document
  Picture-in-Picture (Chrome or Edge 116 or newer on a computer), which adds its own close and
  back-to-tab buttons. The resume snapshot is kept in the browser; a ride older than an hour is
  downloaded as it was.

## Troubleshooting

- `-v` writes every raw message to `logs/raw_*.log`. Send me that file if something
  behaves oddly.
- "no FE-C-over-Bluetooth service": update the trainer firmware (maker's utility app) or use
  `--via ant`.
- "paired with the trainer's own power broadcast": run `scan` and pass the pedals' number
  with `--pedals-ant-id`.
- Calibration never starts: stop pedalling, wait for the trainer to come to a stop, and
  try again. Some firmware only accepts the request while the flywheel is stationary.

Offline tests (no hardware needed): `.\.venv\Scripts\python.exe tests\test_offline.py`
