Simple Trainer: a trainer app with loose ERG and power match to your power pedals, for smart trainers that speak FE-C.

**Downloads**
- **Windows:** `SimpleTrainer-windows.zip`. Unzip it anywhere and run `SimpleTrainer.exe`. It isn't signed, so Windows SmartScreen may warn you: choose *More info → Run anyway*.
- **Mac (Apple Silicon, M1 and later):** `SimpleTrainer-mac-arm64.zip`
- **Mac (Intel):** `SimpleTrainer-mac-x86_64.zip`
  It isn't signed by Apple. Move `SimpleTrainer.app` to Applications, open it once, then go to *System Settings → Privacy & Security → Open Anyway*. Allow Bluetooth when asked.
- **Web (Chrome or Edge):** `SimpleTrainer-web.html`. Put it on an https web host, or open it from `localhost`. Bluetooth only, no ANT+.

**What it does**
- Loose ERG: power floats inside a tolerance window (% or W), and ERG takes over only outside it.
- Power match: the trainer is steered by your pedals' power, and the learned offset is saved per rider.
- FIT workouts (TrainingPeaks, Garmin Connect), +/- intensity, previous/next step, ERG / SLOPE / FREE RIDE.
- Big numbers, a whole-workout graph coloured by power zone, NP per interval and for the whole ride.
- Riders with their own FTP, zones and devices. Rides are recorded as FIT and CSV, and you can save or discard a ride at the end.
