"""Loose ERG with power match - the controller (pure logic, no I/O).

Inside the window [target - w, target + w] (judged on PEDAL power) the trainer runs in
fixed-resistance mode, so power floats with the rider's effort. A slow integrator nudges the
resistance so the long-term average drifts toward the target.

Outside the window the trainer switches to ERG and holds the rider just inside the edge they
crossed; after a few seconds it releases back to free mode with the resistance rescaled for
that effort (so a persistent surge ends up near the target, like an automatic gear change).

ERG targets are power-matched: the trainer is asked for `edge - offset`, where
offset = pedal power - trainer power, modelled as a + b * (flywheel speed - 25 km/h).
Data from three sessions (2026-12-15/17, 100-250 W, 20-34 km/h) showed the offset barely
depends on speed or power (pooled slope ~0.14 W per km/h, ~0 per W); it differs more between
sessions (+7.9 to +11.6 W), likely warm-up / temperature. So b starts at 0 with a tight prior
(it only moves on clear evidence within a ride) and a drifts slowly during the ride.

The window defaults to +/-10 % of the target; a fixed +/-W can be set instead.
Window 0 = strict ERG at the target (power-matched).
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass

FREE, GUARD, STRICT, FALLBACK = "FREE", "GUARD", "STRICT", "FALLBACK"


@dataclass
class Config:
    window_pct: float = 10.0       # +/- % of the target (used when window_w is None)
    window_w: float | None = None  # fixed +/- W around the target (overrides window_pct); 0 = strict
    avg_s: float = 5.0             # pedal power average used for window decisions
    enter_guard_s: float = 3.0     # outside the window this long -> guard
    exit_guard_s: float = 3.0      # inside the window this long -> free
    exit_margin_w: float = 2.0     # "inside" must be this far inside the window
    settle_s: float = 6.0          # after a target change: ERG at the target at least this long
    res_start: float = 25.0        # % resistance when nothing has been learned yet
    res_min: float = 0.0
    res_max: float = 100.0
    res_gain: float = 0.02         # % resistance per W of error per second (slow drift fix)
    res_avg_s: float = 15.0        # average used by the drift fix
    offset_init: float = 10.0      # pedals - trainer at offset_ref_kmh, W
    offset_slope: float = 0.0      # W per km/h of flywheel speed (data: ~0, see docstring)
    offset_ref_kmh: float = 25.0
    offset_clamp: float = 40.0
    learn_after_s: float = 5.0     # offset is learned only after this long in the same mode
    min_cadence: float = 30.0      # below this: not pedalling, freeze learning


@dataclass
class Command:
    kind: str      # "erg" (watts for the trainer) or "res" (percent)
    value: float


class Rolling:
    """Time-window average of (t, value) samples."""

    def __init__(self, span_s: float):
        self.span = span_s
        self.q: deque = deque()

    def add(self, t: float, v: float):
        self.q.append((t, v))
        while self.q and self.q[0][0] < t - self.span:
            self.q.popleft()

    def mean(self):
        return sum(v for _, v in self.q) / len(self.q) if self.q else None

    def clear(self):
        self.q.clear()


class SpeedOffset:
    """offset(speed) = a + b * (speed - ref), learned with a small Kalman filter.

    a and b may drift slowly (random walk) so the model follows the trainer warming up; b only
    moves when the rider actually rides at different flywheel speeds, otherwise it stays near
    its prior. Samples come at 4 Hz and are strongly correlated, hence the large noise r."""

    def __init__(self, a=10.0, b=0.0, ref=25.0, clamp=40.0,
                 var_a=25.0, var_b=0.04, q_a=0.05, q_b=2e-5, r=1200.0):
        self.a, self.b, self.ref, self.clamp = a, b, ref, clamp
        self.P = [[var_a, 0.0], [0.0, var_b]]
        self.q_a, self.q_b, self.r = q_a, q_b, r
        self._var_b0 = var_b

    def at(self, speed_kmh):
        if speed_kmh is None:
            return self.a
        return max(-self.clamp, min(self.clamp, self.a + self.b * (speed_kmh - self.ref)))

    def learn(self, speed_kmh, gap_w, dt):
        P = self.P
        P[0][0] += self.q_a * dt
        P[1][1] = min(self._var_b0, P[1][1] + self.q_b * dt)   # slope never looser than its prior
        x1 = speed_kmh - self.ref
        Px0 = P[0][0] + P[0][1] * x1
        Px1 = P[1][0] + P[1][1] * x1
        s = Px0 + x1 * Px1 + self.r
        k0, k1 = Px0 / s, Px1 / s
        err = max(-30.0, min(30.0, gap_w - (self.a + self.b * x1)))  # one wild sample can't drag it
        self.a = max(-self.clamp, min(self.clamp, self.a + k0 * err))
        self.b = max(-3.0, min(3.0, self.b + k1 * err))
        self.P = [[P[0][0] - k0 * Px0, P[0][1] - k0 * Px1],
                  [P[1][0] - k1 * Px0, P[1][1] - k1 * Px1]]


class LooseErg:
    def __init__(self, cfg: Config | None = None):
        self.cfg = c = cfg or Config()
        self.model = SpeedOffset(c.offset_init, c.offset_slope, c.offset_ref_kmh, c.offset_clamp)
        self.speed = None
        self.resistance = c.res_start
        self.target = None
        self.mode = GUARD
        self.side = 0            # +1 above window, -1 below, 0 = at target
        self.switches = 0
        self._p3 = Rolling(c.avg_s)
        self._t3 = Rolling(c.avg_s)
        self._p15 = Rolling(c.res_avg_s)
        self._since = 0.0        # time of last mode change
        self._out_since = None   # free: when we left the window
        self._in_since = None    # guard: when we came back inside
        self._target_since = 0.0
        self._entry_power = None
        self._last_t = None

    # ------------------------------------------------------------------ inputs
    def set_target(self, watts: float, now: float):
        old = self.target
        self.target = watts
        self._target_since = now
        if old and self.resistance and old > 0:
            # power ~ resistance at the same speed: rescale the learned resistance
            self.resistance = self._clamp_res(self.resistance * watts / old)
        self._p15.clear()
        self._set_mode(GUARD, now, side=0)

    def set_window(self, w: float):
        """Fix the half-window in W (0 = strict ERG)."""
        self.cfg.window_w = max(0.0, w)

    @property
    def window_in_pct(self) -> bool:
        return self.cfg.window_w is None

    def step_window(self, direction: int, pct_step: float = 1.0, w_step: float = 2.0):
        """Widen (+1) / narrow (-1) the window in its own unit: % of target or fixed W."""
        c = self.cfg
        if self.window_in_pct:
            c.window_pct = max(0.0, round(c.window_pct + direction * pct_step, 1))
        else:
            c.window_w = max(0.0, c.window_w + direction * w_step)

    def toggle_window_unit(self):
        """Switch between a % window and a fixed-W window, keeping today's width at this target
        (rounded to the new unit's step)."""
        c = self.cfg
        if self.window_in_pct:
            c.window_w = float(round(self.half_window))
        else:
            if self.target:
                c.window_pct = max(0.0, round(100.0 * c.window_w / self.target))
            c.window_w = None

    def window_label(self) -> str:
        if self.window_in_pct:
            return f"±{self.cfg.window_pct:g}% ({self.half_window:g} W)"
        return f"±{self.cfg.window_w:g} W"

    @property
    def half_window(self):
        c = self.cfg
        if c.window_w is not None:
            return c.window_w
        return round((self.target or 0) * c.window_pct / 100.0, 1)

    @property
    def window(self):
        w = self.half_window
        return self.target - w, self.target + w

    @property
    def offset(self):
        """Power-match offset (pedals - trainer) at the current flywheel speed."""
        return self.model.at(self.speed)

    def update(self, now: float, pedal_w, trainer_w, cadence, pedals_ok: bool = True,
               speed_kmh=None) -> Command:
        """Feed one sample (call ~4x per second). Returns the command the trainer should have."""
        if speed_kmh is not None and speed_kmh > 1:
            self.speed = speed_kmh
        dt = 0.0 if self._last_t is None else max(0.0, now - self._last_t)
        self._last_t = now
        pedalling = (cadence or 0) >= self.cfg.min_cadence
        cfg = self.cfg

        if not pedals_ok or pedal_w is None:
            # no pedal data: strict ERG on the trainer's own power, last known offset
            self.mode = FALLBACK
            return Command("erg", self.target - self.offset)

        self._p3.add(now, pedal_w)
        self._p15.add(now, pedal_w)
        if trainer_w is not None:
            self._t3.add(now, trainer_w)
        p3, t3 = self._p3.mean(), self._t3.mean()

        # power match: learn offset(speed) = pedals - trainer, only while pedalling steadily in
        # one mode (mode changes make both readings swing) with fresh trainer data.
        # dt is capped so a late sample can't carry a big weight.
        steady = now - self._since >= cfg.learn_after_s
        if (pedalling and steady and trainer_w is not None and t3 is not None and dt
                and self.speed is not None):
            self.model.learn(self.speed, p3 - t3, min(dt, 0.5))

        if self.half_window <= 0:
            if self.mode != STRICT:
                self._set_mode(STRICT, now, side=0)
            return Command("erg", self.target - self.offset)
        if self.mode in (STRICT, FALLBACK):
            self._set_mode(GUARD, now, side=0)

        lo, hi = self.window
        if self.mode == FREE:
            outside = p3 > hi or p3 < lo
            if outside and pedalling:
                self._out_since = self._out_since if self._out_since is not None else now
                if now - self._out_since >= cfg.enter_guard_s:
                    self._entry_power = p3
                    self._set_mode(GUARD, now, side=1 if p3 > hi else -1)
            else:
                self._out_since = None
                # slow drift fix toward the target, only while pedalling
                p15 = self._p15.mean()
                if pedalling and p15 is not None and dt:
                    self.resistance = self._clamp_res(
                        self.resistance + cfg.res_gain * (self.target - p15) * dt)
        if self.mode == GUARD:
            m = cfg.exit_margin_w
            inside = lo + m <= p3 <= hi - m
            settled = now - self._target_since >= cfg.settle_s
            if inside and settled and pedalling:
                self._in_since = self._in_since if self._in_since is not None else now
                if now - self._in_since >= cfg.exit_guard_s:
                    if self._entry_power and self.side:
                        # free resistance gave too much/too little power: rescale (max +/-20 %)
                        ratio = max(0.8, min(1.2, self.target / self._entry_power))
                        self.resistance = self._clamp_res(self.resistance * ratio)
                    self._p15.clear()
                    self._set_mode(FREE, now, side=0)
            else:
                self._in_since = None
                # crossed to the other side while guarded: follow it
                if self.side and ((self.side > 0 and p3 < lo) or (self.side < 0 and p3 > hi)):
                    self.side = -self.side

        if self.mode == FREE:
            return Command("res", self.resistance)
        # ERG locks power, so hold the rider just inside the edge they crossed: that lets the
        # "back inside" condition be met and control return to free mode after exit_guard_s,
        # with the resistance rescaled to what that effort needs.
        inset = cfg.exit_margin_w + 3   # clear of the release threshold despite pedal noise
        edge = self.target if self.side == 0 else (hi - inset if self.side > 0 else lo + inset)
        return Command("erg", edge - self.offset)

    # ------------------------------------------------------------------ helpers
    def _set_mode(self, mode, now, side):
        if mode != self.mode:
            self.switches += 1
        self.mode, self.side, self._since = mode, side, now
        self._out_since = self._in_since = None

    def _clamp_res(self, r):
        return max(self.cfg.res_min, min(self.cfg.res_max, r))

    @property
    def pedal_avg(self):
        return self._p3.mean()
