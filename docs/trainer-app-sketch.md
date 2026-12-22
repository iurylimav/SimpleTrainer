# Trainer app sketch (design complete — nothing built yet)

A standalone Windows app to ride the trainer with **power match** against the power pedals.
It reuses the `trainercal` connection code (Bluetooth / ANT+, FE-C, pedals) from this project.

## 1. Main window

```
+--------------------------------------------------------------------------------+
| Workout: Sweet spot 3x10          Step 4/9  "Sweet spot 1"        12:34 / 58:00 |
+--------------------------------------------------------------------------------+
|   POWER (pedals)        TARGET          CADENCE        HEART RATE              |
|      218 W            220 W ±10          88 rpm          146 bpm               |
|   3 s avg · in band     ERG + match                                            |
+--------------------------------------------------------------------------------+
|  step time left 06:21     next: 2:00 @ 130 W      trainer 208 W  corr +12 W     |
+--------------------------------------------------------------------------------+
|  [graph: workout profile (target blocks + tolerance band), pedal power,        |
|   trainer power, HR, cadence; cursor at current position]                      |
+--------------------------------------------------------------------------------+
| |<< prev step   >|| pause   >>| next step   -/+ adjust     ERG | SLOPE | FREE    |
| devices: trainer ANT+ ok · pedals BLE ok · HRM BLE ok        recording ●        |
+--------------------------------------------------------------------------------+
```

- Big numbers: pedal power (3 s average), target with tolerance, cadence, heart rate.
- Secondary line: step time left, next step, trainer power, current power-match correction.
- Graph: whole workout profile; live pedal power, trainer power, HR and cadence drawn over it.
- Controls: previous/next step, pause/resume, mode switch, +/- adjust.

### Graph (decided)

- Always shows the **whole workout**: target blocks with the tolerance band, a cursor at
  the current position, and what you've ridden drawn over it (like the mockup).
- Default lines: **pedal power** and **heart rate**. Trainer power and cadence are toggles
  (click their legend entries), off by default to keep it readable.
- Without a workout (free ride / manual ERG / slope), the graph grows with the ride.

## 2. Modes

| Mode | What the trainer does | What +/- does |
|---|---|---|
| **ERG** (workout) | Loose ERG around the target, corrected by power match | ±1 % intensity for the whole workout |
| **ERG** (manual, no workout) | Same, around a target you set | ±5 W on the target |
| **Slope** | Simulates a gradient (FE-C page 0x33) | ±0.5 % gradient |
| **Free ride** | Fixed light resistance | nothing |

### Workout intensity (decided)

- `+` / `-` scale **every step of the workout** by ±1 % (e.g. 103 % makes a 200 W step 206 W).
- The intensity shows next to the target (e.g. `206 W · 103 %`) and the graph's target blocks
  rescale, so the rest of the workout shows what's coming.
- The tolerance window scales with it when it comes from the file (a % range); a fixed ±N W
  window stays the same width.
- The recording keeps the intensity used, so the FIT file's targets match what you rode.
- Intensity resets to 100 % for each new workout.

## 3. Power match with tolerance

- The app learns `offset = pedal power − trainer power` and sends the trainer `target − offset`
  in ERG, so the **pedals** land on the target.
- Three sessions (Dec 15–17, 100–250 W, 20–34 km/h) showed the offset barely depends on power
  or flywheel speed (pooled ~+0.14 W per km/h, ~0 per W) but differs between sessions
  (+7.9 to +11.6 W), probably warm-up / temperature. A first guess of +0.75 W per km/h (from
  one ride where the small-ring part was also the last, warmest part) was wrong: replaying
  the 160 W ride showed it would correct only ~+1 W after a shift to the small ring.
- So the offset is one value drifting during the ride, learned by a small Kalman filter on
  `a + b × (speed − 25 km/h)` with `b` starting at 0 under a tight prior (it moves only on
  clear evidence). `a` and `b` are saved per trainer between rides.
### Loose ERG (decided)

Inside the tolerance window your power floats freely with effort and cadence; the trainer only
takes control when you leave it. A strict ERG trainer can't do this by itself (it cancels any
change in effort), so the app switches between two trainer modes:

```
                 pedal avg inside window             pedal avg outside window
  FREE  ----------------------------------->  GUARD  (ERG at the window edge)
   ^   fixed resistance chosen to give         |  ERG just inside the edge you crossed
   |   ~target at your usual cadence           |  (power-matched: edge − offset)
   +------- back inside for 3 s ---------------+
```

- **Free (inside the window):** basic resistance (FE-C page 0x30) set to the level that gave
  the target power at your cadence. The level is learned during the step and kept per step.
- **Guard (outside the window):** ERG holds you at the edge you crossed (e.g. 160 W when you
  went above 150 ± 10), with the power-match correction, until you're back inside for ~3 s.
- **Hysteresis:** a short rolling average (3 s) and a minimum time between switches, so a
  single hard pedal stroke doesn't flip modes.
- **Window setting:** ±N % of target (default 10 %) or a fixed ±N W, set in Settings and
  changeable during the ride: `[` / `]` step 1 % or 2 W, `w` switches between % and W keeping
  the current width. **0 = strict ERG** (the trainer always holds the target).
- The window is drawn on the graph as a band around the target.

### Power-match safeguards

- No correction during the first seconds of a step (trainer settling).
- Freeze the correction if the pedals drop out; fall back to the last learned value.
- Clamp the correction (e.g. ±40 W).
- Learn only after 5 s in the same mode (mode changes make both readings swing).
- Warn when the trainer can't reach a low target in the current gear.

## 4. Workouts

**Format (decided): FIT workout files**, exported from TrainingPeaks or Garmin. Other formats
(.zwo, .erg/.mrc) can be added later if needed.

What the importer reads from a FIT workout (`workout` + `workout_step` messages):

| FIT step field | How the app uses it |
|---|---|
| Duration: time | Step length |
| Duration: open / lap button | Step runs until you press Next step |
| Duration: repeat until steps complete | Expands the repeat block (e.g. 3x10 min) |
| Target: power range, % FTP or watts | Target = middle of the range; **window = the range** (see below) |
| Target: power zone 1–7 | Converted with your power zones (needs FTP / zones) |
| Target: open / none | Free ride for that step (or slope mode) |
| Step name, notes, intensity | Shown on screen; warm-up/cool-down labels |

- **Tolerance window from the file:** FIT workouts usually give a range (e.g. 88–94 % FTP).
  By default the app uses that range as the loose-ERG window; a setting lets your own window
  (±N W / ±N %) override it. `[` / `]` still adjust it during the ride.
- % FTP targets need an **FTP** setting (and zones, if a workout uses zone targets).
- During a ride: previous/next step, restart step, pause.
- Library: `fitdecode` (reads any FIT message, workout files included).

## 5. Recording

- FIT activity file (Strava / Garmin Connect / TrainingPeaks upload):
  - power = **pedals**; trainer power as an extra field;
  - cadence (pedals; trainer if pedals drop), heart rate (selected strap), speed, distance;
  - a lap for each workout step.
- Plus the per-second CSV, as the power test does now.

## 6. Users, devices and settings

### Who's riding? (start screen)

```
+------------------------------------------+
|  Who's riding?                           |
|                                          |
|  ( ) Rider A     FTP 250 W   last: today |
|  ( ) Rider B     FTP 190 W   last: 3 d   |
|                                          |
|  [+ Add user]  [Edit]      [Start ->]    |
+------------------------------------------+
```

- Lists the saved users; the last rider is preselected. Add, edit and delete users here.
- After choosing, the app connects automatically to the shared trainer and to **that user's**
  pedals and chest strap. If one isn't found, it offers a scan to pick another (and remembers it).

### Saved per user

| Setting | Why |
|---|---|
| Name, FTP (and optional power zones) | % FTP and zone targets in workouts |
| Weight (rider + bike) | Slope mode: the trainer uses it to simulate gradients (FE-C user config) |
| Last pedals (name, BLE address or ANT+ number) | Auto-connect |
| Last chest strap (BLE or ANT+) | Auto-connect |
| Power-match correction for this trainer + pedals | Starts each ride from the learned value |
| Tolerance window preference, +/- step sizes | Personal feel |
| Recordings folder | Each user's FIT files kept apart |

### Shared (app-wide)

- The trainer (one per household): connection type and address/number.
- Keyboard mapping, graph options, smoothing.
- Stored as small JSON files in the project's `data\` folder (e.g. `data\users\<name>.json`).

## 7. Keyboard control

**Decided: global hotkeys**, so the keys work while another window (video, browser) is in front.

| Action | Key |
|---|---|
| Intensity / slope / target +, − | `+` / `-` |
| Tolerance window narrower / wider | `[` / `]` |
| Next / previous step | `Page Down` / `Page Up` |
| Pause / resume | `Space` |

To keep global keys from breaking typing in other programs:

- **Active only during a ride.** They're released when the ride is paused or ended, and when
  the app is closed.
- **Dedicated keyboard (recommended):** in Settings, pick your Bluetooth keyboard / numpad /
  clicker. Windows can tell keyboards apart (Raw Input), so the app captures only that
  device's keys; your main keyboard keeps working normally everywhere.
- **No dedicated keyboard:** the global keys use a modifier (e.g. `Ctrl+Alt` + key) so plain
  `+`, `-` and `Space` still type normally. Inside the app window, plain keys always work.
- All keys can be remapped in Settings.

## 8. Technology (proposal)

- Python, in this project; GUI with **PySide6 (Qt)** + **pyqtgraph** for a fast live graph;
  **qasync** to run the Bluetooth/ANT+ code inside the Qt window.
- FIT reading/writing with a FIT library (to pick: e.g. `fitdecode` for reading,
  `fit-tool` for writing).
- New package `simpletrainer/` next to `trainercal/`, sharing `protocol.py`, `links.py`, `devices.py`.

## 9. Open questions

1. ~~Tolerance meaning~~ — decided: loose ERG with an adjustable window (section 3).
2. ~~Workout files~~ — decided: FIT workout files (section 4).
3. ~~FTP~~ — decided: per-user profiles with FTP and remembered devices (section 6).
4. ~~+/- in ERG~~ — decided: whole-workout intensity, ±1 % (section 2).
5. ~~Graph~~ — decided: whole workout; pedal power + HR shown, trainer power and cadence as toggles.
6. ~~Keys~~ — decided: global hotkeys during a ride (section 7).
7. ~~Bluetooth keyboard~~ — decided: dedicated remote. The app captures all its keys during a
   ride (plain keys, no modifiers); the main keyboard is untouched.

All design questions are settled; next step is build step 1 (loose-ERG prototype).

## 10. Build order (proposal)

1. **Loose-ERG prototype** (command line, no GUI): switching the trainer between resistance
   and ERG, power match, window. Ride-tested before anything else, since it decides the feel.
2. Profiles, device auto-connect (trainer, pedals, chest strap) and HR reading.
3. FIT workout import + player (steps, repeats, intensity, prev/next).
4. GUI window: big numbers, whole-workout graph, controls.
5. FIT recording (both powers, cadence, HR, laps).
6. Slope mode and free ride; global hotkeys and dedicated keyboard.

## 11. Added after the first build (decided)

- **Resume after a crash:** a snapshot every second (`data/resume.json`; in the browser,
  localStorage), deleted by a normal finish or discard. At start, the same rider gets a question
  if it is at most 1 h old: where it stopped / start of that step / start over / discard (not now
  = ask again). Same recording, one FIT. Older: saved as it was.
- **Low cadence in ERG ("spiral of death"):** below 50 rpm for 3 s -> fixed resistance (10 %);
  above 55 rpm for 2 s -> 10 s ramp back to the target. Per rider.
- **PiP:** always-on-top, frameless, draggable, opened only by its button or `P`. One row:
  `-` `+` | zone-coloured watts, small bpm and rpm | pause/resume, next step. Step progress: faded
  zone fill across the whole PiP (default; elapsed under `-` `+`, left under the right buttons) or
  a thicker bar with the times inside. Close: double-click, hover `×`, `P`. Web: Document
  Picture-in-Picture.
