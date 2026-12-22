// Simple Trainer (web) - the parts that don't touch the screen: protocols, loose ERG, workouts,
// ride engine, NP / zones, FIT reader and writer. Ported from the desktop app (simpletrainer/*.py).
"use strict";

// ====================================================================== stats
const ZONE_COLORS = ["#8a8a8a", "#3d8fd6", "#3fae5a", "#e3c22b", "#ef8a2a", "#e0473c", "#a05cd6"];
const ZONE_NAMES = ["Z1 Recovery", "Z2 Endurance", "Z3 Tempo", "Z4 Threshold", "Z5 VO2max",
  "Z6 Anaerobic", "Z7 Neuromuscular"];

class NormalizedPower {         // 30 s rolling average, ^4, mean, 4th root; missing = 0 W
  constructor(win = 30) { this.win = win; this.buf = []; this.sum = 0; this.sum4 = 0; this.n = 0; }
  add(w) {
    w = +(w || 0); this.buf.push(w); this.sum += w;
    if (this.buf.length > this.win) this.sum -= this.buf.shift();
    if (this.buf.length === this.win) { const a = this.sum / this.win; this.sum4 += a ** 4; this.n++; }
  }
  get value() { return this.n ? (this.sum4 / this.n) ** 0.25 : null; }
}
function normalizedPower(vals) { const n = new NormalizedPower(); vals.forEach(v => n.add(v)); return n.value; }
function zoneOf(watts, ftp, bounds) {
  if (watts == null || !ftp) return null;
  const pct = 100 * watts / ftp;
  for (let i = 0; i < 6; i++) if (pct < bounds[i]) return i;
  return 6;
}

// ====================================================================== protocols
const UUID = {
  fecSvc: "6e40fec1-b5a3-f393-e0a9-e50e24dcca9e",
  fecRx: "6e40fec2-b5a3-f393-e0a9-e50e24dcca9e",
  fecTx: "6e40fec3-b5a3-f393-e0a9-e50e24dcca9e",
  cps: "cycling_power", cpsMeas: "cycling_power_measurement",
  hr: "heart_rate", hrMeas: "heart_rate_measurement", ftms: "fitness_machine",
};
const u16 = (b, i) => b[i] | (b[i + 1] << 8);
const s16 = (b, i) => { const v = u16(b, i); return v & 0x8000 ? v - 0x10000 : v; };
const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));

const FEC = {
  targetPower(w) { const r = clamp(Math.round(w * 4), 0, 0xFFFF); return [0x31, 255, 255, 255, 255, 255, r & 255, r >> 8]; },
  resistance(pct) { return [0x30, 255, 255, 255, 255, 255, 255, clamp(Math.round(pct * 2), 0, 200)]; },
  grade(g, crr = 0.004) {
    const v = clamp(Math.round((g + 200) * 100), 0, 0xFFFF), c = clamp(Math.round(crr / 5e-5), 0, 0xFE);
    return [0x33, 255, 255, 255, 255, v & 255, v >> 8, c];
  },
  userConfig(kg, bike = 9, wheel = 0.7) {
    const uw = clamp(Math.round(kg * 100), 0, 0xFFFE), bw = clamp(Math.round(bike / 0.05), 0, 0xFFE),
      wd = clamp(Math.round(wheel * 100), 0, 0xFE);
    return [0x37, uw & 255, uw >> 8, 0x0F | ((bw & 15) << 4), bw >> 4, wd, 0, 0xFF];
  },
  frame(payload, id = 0x4F, ch = 5) {
    const body = [0xA4, 1 + payload.length, id, ch, ...payload];
    return new Uint8Array([...body, body.reduce((a, b) => a ^ b, 0)]);
  },
  unframe(d) {                    // ANT messages in one notification -> 8-byte pages
    const out = []; let i = 0;
    while (i + 12 <= d.length) {
      if (d[i] !== 0xA4) { i++; continue; }
      const len = d[i + 1], id = d[i + 2];
      if ((id === 0x4E || id === 0x4F || id === 0x50) && len >= 9) out.push(d.slice(i + 4, i + 12));
      i += 4 + len;
    }
    return out;
  },
};
function decodeCps(d) {
  const flags = u16(d, 0), o = { power: s16(d, 2) }; let i = 4;
  if (flags & 1) i += 1;
  if (flags & 4) i += 2;
  if (flags & 0x10) i += 6;
  if (flags & 0x20 && d.length >= i + 4) { o.revs = u16(d, i); o.time = u16(d, i + 2); }
  return o;
}
function decodeHr(d) {           // drops readings sent without skin contact
  if (d.length < 2) return null;
  const f = d[0];
  if (f & 4 && !(f & 2)) return null;
  const bpm = f & 1 ? (d.length >= 3 ? u16(d, 1) : null) : d[1];
  return bpm && bpm >= 25 && bpm <= 240 ? bpm : null;
}
class CadenceFromCrank {
  constructor() { this.prev = null; }
  update(revs, t) {
    let rpm = null;
    if (this.prev) {
      const dr = (revs - this.prev[0]) & 0xFFFF, dt = (t - this.prev[1]) & 0xFFFF;
      if (dt) rpm = dr * 60 * 1024 / dt; else if (dr === 0) return null;
    }
    this.prev = [revs, t];
    return rpm;
  }
}

// ====================================================================== loose ERG controller
const FREE = "FREE", GUARD = "GUARD", STRICT = "STRICT", FALLBACK = "FALLBACK";
class Rolling {
  constructor(span) { this.span = span; this.q = []; }
  add(t, v) { this.q.push([t, v]); while (this.q.length && this.q[0][0] < t - this.span) this.q.shift(); }
  mean() { return this.q.length ? this.q.reduce((a, x) => a + x[1], 0) / this.q.length : null; }
  clear() { this.q = []; }
}
class SpeedOffset {              // offset(speed) = a + b (speed - 25), small Kalman filter
  constructor(a = 10, b = 0) {
    Object.assign(this, { a, b, ref: 25, clampW: 40, qa: 0.05, qb: 2e-5, r: 1200, varB0: 0.04 });
    this.P = [[25, 0], [0, 0.04]];
  }
  at(speed) { return speed == null ? this.a : clamp(this.a + this.b * (speed - this.ref), -this.clampW, this.clampW); }
  learn(speed, gap, dt) {
    const P = this.P;
    P[0][0] += this.qa * dt; P[1][1] = Math.min(this.varB0, P[1][1] + this.qb * dt);
    const x1 = speed - this.ref, Px0 = P[0][0] + P[0][1] * x1, Px1 = P[1][0] + P[1][1] * x1;
    const s = Px0 + x1 * Px1 + this.r, k0 = Px0 / s, k1 = Px1 / s;
    const err = clamp(gap - (this.a + this.b * x1), -30, 30);
    this.a = clamp(this.a + k0 * err, -this.clampW, this.clampW);
    this.b = clamp(this.b + k1 * err, -3, 3);
    this.P = [[P[0][0] - k0 * Px0, P[0][1] - k0 * Px1], [P[1][0] - k1 * Px0, P[1][1] - k1 * Px1]];
  }
}
class LooseErg {
  constructor(cfg = {}) {
    this.cfg = Object.assign({
      window_pct: 10, window_w: null, avg_s: 5, enter_guard_s: 3, exit_guard_s: 3, exit_margin_w: 2,
      settle_s: 6, res_start: 25, res_gain: 0.02, res_avg_s: 15, offset_init: 10, offset_slope: 0,
      learn_after_s: 5, min_cadence: 30,
    }, cfg);
    const c = this.cfg;
    this.model = new SpeedOffset(c.offset_init, c.offset_slope);
    this.speed = null; this.resistance = c.res_start; this.target = null;
    this.mode = GUARD; this.side = 0; this.switches = 0;
    this.p3 = new Rolling(c.avg_s); this.t3 = new Rolling(c.avg_s); this.p15 = new Rolling(c.res_avg_s);
    this.since = 0; this.outSince = null; this.inSince = null; this.targetSince = 0;
    this.entry = null; this.lastT = null;
  }
  setTarget(w, now) {
    const old = this.target; this.target = w; this.targetSince = now;
    if (old && this.resistance && old > 0) this.resistance = this.clampRes(this.resistance * w / old);
    this.p15.clear(); this.setMode(GUARD, now, 0);
  }
  setWindow(w) { this.cfg.window_w = Math.max(0, w); }
  get windowInPct() { return this.cfg.window_w == null; }
  stepWindow(dir) {
    const c = this.cfg;
    if (this.windowInPct) c.window_pct = Math.max(0, Math.round((c.window_pct + dir) * 10) / 10);
    else c.window_w = Math.max(0, c.window_w + dir * 2);
  }
  toggleWindowUnit() {
    const c = this.cfg;
    if (this.windowInPct) c.window_w = Math.round(this.halfWindow);
    else { if (this.target) c.window_pct = Math.max(0, Math.round(100 * c.window_w / this.target)); c.window_w = null; }
  }
  windowLabel() {
    return this.windowInPct ? `±${this.cfg.window_pct}% (${Math.round(this.halfWindow)} W)` : `±${this.cfg.window_w} W`;
  }
  get halfWindow() {
    const c = this.cfg;
    return c.window_w != null ? c.window_w : Math.round((this.target || 0) * c.window_pct / 10) / 10;
  }
  get window() { const w = this.halfWindow; return [this.target - w, this.target + w]; }
  get offset() { return this.model.at(this.speed); }
  get pedalAvg() { return this.p3.mean(); }
  update(now, pedal, trainer, cad, pedalsOk = true, speed = null) {
    if (speed != null && speed > 1) this.speed = speed;
    const dt = this.lastT == null ? 0 : Math.max(0, now - this.lastT);
    this.lastT = now;
    const c = this.cfg, pedalling = (cad || 0) >= c.min_cadence;
    if (!pedalsOk || pedal == null) { this.mode = FALLBACK; return { kind: "erg", value: this.target - this.offset }; }
    this.p3.add(now, pedal); this.p15.add(now, pedal);
    if (trainer != null) this.t3.add(now, trainer);
    const p3 = this.p3.mean(), t3 = this.t3.mean();
    const steady = now - this.since >= c.learn_after_s;
    if (pedalling && steady && trainer != null && t3 != null && dt && this.speed != null)
      this.model.learn(this.speed, p3 - t3, Math.min(dt, 0.5));
    if (this.halfWindow <= 0) {
      if (this.mode !== STRICT) this.setMode(STRICT, now, 0);
      return { kind: "erg", value: this.target - this.offset };
    }
    if (this.mode === STRICT || this.mode === FALLBACK) this.setMode(GUARD, now, 0);
    const [lo, hi] = this.window;
    if (this.mode === FREE) {
      const outside = p3 > hi || p3 < lo;
      if (outside && pedalling) {
        if (this.outSince == null) this.outSince = now;
        if (now - this.outSince >= c.enter_guard_s) { this.entry = p3; this.setMode(GUARD, now, p3 > hi ? 1 : -1); }
      } else {
        this.outSince = null;
        const p15 = this.p15.mean();
        if (pedalling && p15 != null && dt)
          this.resistance = this.clampRes(this.resistance + c.res_gain * (this.target - p15) * dt);
      }
    }
    if (this.mode === GUARD) {
      const m = c.exit_margin_w, inside = lo + m <= p3 && p3 <= hi - m;
      const settled = now - this.targetSince >= c.settle_s;
      if (inside && settled && pedalling) {
        if (this.inSince == null) this.inSince = now;
        if (now - this.inSince >= c.exit_guard_s) {
          if (this.entry && this.side) this.resistance = this.clampRes(this.resistance * clamp(this.target / this.entry, 0.8, 1.2));
          this.p15.clear(); this.setMode(FREE, now, 0);
        }
      } else {
        this.inSince = null;
        if (this.side && ((this.side > 0 && p3 < lo) || (this.side < 0 && p3 > hi))) this.side = -this.side;
      }
    }
    if (this.mode === FREE) return { kind: "res", value: this.resistance };
    const inset = c.exit_margin_w + 3;
    const edge = this.side === 0 ? this.target : (this.side > 0 ? hi - inset : lo + inset);
    return { kind: "erg", value: edge - this.offset };
  }
  setMode(mode, now, side) {
    if (mode !== this.mode) this.switches++;
    this.mode = mode; this.side = side; this.since = now; this.outSince = this.inSince = null;
  }
  clampRes(r) { return clamp(r, 0, 100); }
}

// ====================================================================== riders (localStorage)
const USER_DEFAULTS = {
  name: "", ftp: 200, zones: [55, 75, 90, 105, 120, 150, 999], weight_kg: 75, bike_kg: 9,
  trainer: null, pedals: null, hrm: null,          // {id, name} of the Bluetooth device
  power_match: {}, window: { mode: "pct", pct: 10, w: 15, from_file: true },
  steps: { target_w: 5, intensity_pct: 1, slope_pct: 0.5 }, free_ride_resistance: 20, last_ride: null,
  // ERG "spiral of death": under rpm for seconds -> fixed resistance, ramp back when cadence returns
  low_cadence: { enabled: true, rpm: 50, seconds: 3, resistance: 10 },
};
const LOWCAD = { backRpm: 5, backS: 2, rampS: 10 };
const RESUME = { key: "simpletrainer.web.resume", maxAge: 3600 };
const Store = {
  key: "simpletrainer.web.v1",
  load() {
    try { return JSON.parse(localStorage.getItem(this.key)) || {}; } catch { return {}; }
  },
  save(d) { localStorage.setItem(this.key, JSON.stringify(d)); },
  data() { const d = this.load(); d.users ||= {}; d.settings ||= { crr: 0.004, last_user: null, show_trainer: false }; d.settings.pip_style ||= "whole"; return d; },
};
function merge(def, d) {
  const o = structuredClone(def);
  for (const [k, v] of Object.entries(d || {}))
    o[k] = v && typeof v === "object" && !Array.isArray(v) && o[k] && typeof o[k] === "object" && k !== "power_match" ? merge(o[k], v) : v;
  return o;
}
function zoneWatts(user, zone) {
  const z = user.zones, lo = zone <= 1 ? 0 : z[zone - 2], hi = Math.min(z[Math.min(zone, z.length) - 1], 200);
  return [lo * user.ftp / 100, hi * user.ftp / 100];
}

// ====================================================================== FIT reader (workouts)
const DURATION = ["time", "distance", "hr_less_than", "hr_greater_than", "calories", "open",
  "repeat_until_steps_cmplt", "repeat_until_time", "repeat_until_distance", "repeat_until_calories",
  "repeat_until_hr_less_than", "repeat_until_hr_greater_than", "repeat_until_power_less_than",
  "repeat_until_power_greater_than", "power_less_than", "power_greater_than", "training_peaks_tss",
  "repeat_until_power_last_lap_less_than", "repeat_until_max_power_last_lap_less_than", "power_3s_less_than",
  "power_10s_less_than", "power_30s_less_than", "power_3s_greater_than", "power_10s_greater_than",
  "power_30s_greater_than", "power_lap_less_than", "power_lap_greater_than", "repeat_until_training_peaks_tss",
  "repetition_time", "reps", "", "time_only"];
const TARGET = ["speed", "heart_rate", "open", "cadence", "power", "grade", "resistance", "power_3s",
  "power_10s", "power_30s", "power_lap", "swim_stroke", "speed_lap", "heart_rate_lap"];
const INTENSITY = ["active", "rest", "warmup", "cooldown", "recovery", "interval", "other"];

function readFitMessages(buf) {
  const b = new Uint8Array(buf), dv = new DataView(buf);
  if (b.length < 12 || String.fromCharCode(b[8], b[9], b[10], b[11]) !== ".FIT") throw new Error("Not a FIT file.");
  const hs = b[0], end = hs + dv.getUint32(4, true), defs = {}, out = [];
  const SZ = { 0: 1, 1: 1, 2: 1, 3: 2, 4: 2, 5: 4, 6: 4, 8: 4, 9: 8, 10: 1, 11: 2, 12: 4, 13: 1, 14: 8, 15: 8, 16: 8 };
  let i = hs;
  while (i < end && i < b.length) {
    const h = b[i++];
    if (h & 0x80) { readData(defs[(h >> 5) & 3]); continue; }
    if (h & 0x40) {
      const local = h & 15, dev = h & 0x20, le = b[i + 1] === 0, g = le ? dv.getUint16(i + 2, true) : dv.getUint16(i + 2, false);
      const n = b[i + 4]; i += 5;
      const fields = [];
      for (let k = 0; k < n; k++, i += 3) fields.push([b[i], b[i + 1], b[i + 2] & 0x1F]);
      let devSize = 0;
      if (dev) { const nd = b[i++]; for (let k = 0; k < nd; k++, i += 3) devSize += b[i + 1]; }
      defs[local] = { g, le, fields, devSize };
      continue;
    }
    readData(defs[h & 15]);
  }
  return out;
  function readData(d) {
    if (!d) throw new Error("Damaged FIT file.");
    const m = { _g: d.g };
    for (const [num, size, bt] of d.fields) {
      let v = null;
      if (bt === 7) {
        let s = ""; for (let k = 0; k < size && b[i + k]; k++) s += String.fromCharCode(b[i + k]);
        try { v = decodeURIComponent(escape(s)); } catch { v = s; } if (!v) v = null;
      } else if (SZ[bt] === size) {
        const le = d.le;
        v = ({ 0: () => b[i], 1: () => dv.getInt8(i), 2: () => b[i], 10: () => b[i], 13: () => b[i],
          3: () => dv.getInt16(i, le), 4: () => dv.getUint16(i, le), 11: () => dv.getUint16(i, le),
          5: () => dv.getInt32(i, le), 6: () => dv.getUint32(i, le), 12: () => dv.getUint32(i, le),
          8: () => dv.getFloat32(i, le), 9: () => dv.getFloat64(i, le) }[bt] || (() => null))();
        const inv = { 0: 0xFF, 1: 0x7F, 2: 0xFF, 3: 0x7FFF, 4: 0xFFFF, 5: 0x7FFFFFFF, 6: 0xFFFFFFFF, 10: 0, 11: 0, 12: 0, 13: 0xFF };
        if (v === inv[bt]) v = null;
      }
      m[num] = v; i += size;
    }
    i += d.devSize;
    out.push(m);
  }
}

function parseWorkout(buf, fallbackName = "Workout") {
  let name = fallbackName; const raw = [];
  for (const m of readFitMessages(buf)) {
    if (m._g === 26 && m[8]) name = m[8];
    else if (m._g === 27) raw.push(m);
  }
  if (!raw.length) throw new Error("This FIT file has no workout steps (is it a workout, not an activity?).");
  raw.sort((a, b) => (a[254] ?? 0) - (b[254] ?? 0));
  const out = [], startOf = {};
  raw.forEach((m, i) => {
    const idx = m[254] ?? i; startOf[idx] = out.length;
    const dt = DURATION[m[1]] ?? "open";
    if (dt.startsWith("repeat_until")) {
      let times = dt === "repeat_until_steps_cmplt" ? (m[4] || 1) : 1;
      const block = out.slice(startOf[m[2] || 0] ?? 0);
      for (let k = 0; k < times - 1; k++) out.push(...block.map(s => ({ ...s })));
      return;
    }
    out.push(makeStep(m, dt, out.length));
  });
  return { name, steps: out };
}
function makeStep(m, dt, idx) {
  const intensity = INTENSITY[m[7]] || "active", tt = TARGET[m[3]] ?? "open";
  const step = { name: m[0] || "", seconds: null, kind: "power", low: null, high: null, unit: "pct",
    intensity, notes: m[8] || "", note: "" };
  if (["time", "repetition_time", "time_only"].includes(dt) && m[2]) step.seconds = m[2] / 1000;
  else if (dt !== "open") step.note = `${dt.replace(/_/g, " ")} duration: press Next to move on`;
  let spec = null;
  if (tt.startsWith("power")) {
    let lo = m[5], hi = m[6];
    if (lo || hi) { lo = lo || hi; hi = hi || lo; spec = lo >= 1000 && hi >= 1000 ? [lo - 1000, hi - 1000, "w"] : [lo, hi, "pct"]; }
    else if (m[4]) { const v = m[4]; spec = v <= 10 ? [v, v, "zone"] : v >= 1000 ? [v - 1000, v - 1000, "w"] : [v, v, "pct"]; }
  }
  if (spec) [step.low, step.high, step.unit] = spec;
  else { step.kind = "free"; if (tt !== "open") step.note += (step.note ? "; " : "") + `${tt} target ridden as free ride`; }
  if (!step.name) step.name = { warmup: "Warm up", cooldown: "Cool down", rest: "Recover" }[intensity] || `Step ${idx + 1}`;
  return step;
}
const SAMPLE_WORKOUT = {
  name: "Sweet spot 3x10",
  steps: [
    { name: "Warm up", seconds: 600, kind: "power", low: 50, high: 65, unit: "pct", intensity: "warmup" },
    ...[1, 2, 3].flatMap(i => [
      { name: `Sweet spot ${i}`, seconds: 600, kind: "power", low: 88, high: 93, unit: "pct", intensity: "active" },
      ...(i < 3 ? [{ name: "Recover", seconds: 300, kind: "power", low: 50, high: 55, unit: "pct", intensity: "rest" }] : []),
    ]),
    { name: "Cool down", seconds: 600, kind: "power", low: 45, high: 55, unit: "pct", intensity: "cooldown" },
  ],
};

// ====================================================================== workout player
function stepWatts(step, user, intensity = 1) {
  if (!step || step.kind !== "power" || step.low == null) return null;
  let lo, hi;
  if (step.unit === "w") [lo, hi] = [step.low, step.high];
  else if (step.unit === "zone") [lo, hi] = zoneWatts(user, step.low | 0);
  else [lo, hi] = [step.low * user.ftp / 100, step.high * user.ftp / 100];
  lo *= intensity; hi *= intensity;
  return [(lo + hi) / 2, lo, hi];
}
class Player {
  constructor(w, user) { this.w = w; this.user = user; this.index = 0; this.inStep = 0; this.intensity = 1; this.finished = false; }
  get step() { return this.finished ? null : this.w.steps[this.index]; }
  get nextStep() { return this.w.steps[this.index + 1] || null; }
  watts(s) { s = s || this.step; return s ? stepWatts(s, this.user, this.intensity) : null; }
  get left() { const s = this.step; return !s || s.seconds == null ? null : Math.max(0, s.seconds - this.inStep); }
  tick(dt) {
    if (this.finished) return false;
    this.inStep += dt; const s = this.step;
    if (s.seconds != null && this.inStep >= s.seconds) {
      const carry = this.inStep - s.seconds; this.go(this.index + 1);
      if (!this.finished) this.inStep = Math.min(carry, 1);
      return true;
    }
    return false;
  }
  next() { this.go(this.index + 1); }
  prev() {
    if (this.finished) { this.finished = false; this.index = this.w.steps.length - 1; this.inStep = 0; }
    else if (this.inStep > 5 || this.index === 0) this.inStep = 0;
    else this.go(this.index - 1);
  }
  go(i) {
    if (i >= this.w.steps.length) { this.finished = true; this.index = this.w.steps.length - 1; this.inStep = 0; }
    else { this.index = Math.max(0, i); this.inStep = 0; }
  }
  adjustIntensity(p) { this.intensity = clamp(Math.round((this.intensity + p / 100) * 1000) / 1000, 0.3, 2); }
  profile(openS = 60) {
    let t = 0;
    return this.w.steps.map(s => { const d = s.seconds || openS, ww = this.watts(s) || [null, null, null]; const r = [t, t + d, ...ww]; t += d; return r; });
  }
}

// ====================================================================== ride engine
const ERG = "ERG", SLOPE = "SLOPE", FREERIDE = "FREE RIDE";
class Sender {                  // newest control command wins; one-off commands go first
  constructor(tr) { this.tr = tr; this.want = null; this.once = []; this.ok = 0; this.failed = 0; this.busy = false; this.closed = false; }
  send(kind, v) { this.want = [kind, v]; this.pump(); }
  sendOnce(kind, v) { this.once.push([kind, v]); this.pump(); }
  async pump() {
    if (this.busy || this.closed) return;
    this.busy = true;
    try {
      while (!this.closed && (this.once.length || this.want)) {
        let item;
        if (this.once.length) item = this.once.shift(); else { item = this.want; this.want = null; }
        const [kind, v] = item;
        let ok = false;
        try {
          ok = await (kind === "erg" ? this.tr.setTargetPower(Math.max(0, v)) : kind === "res" ? this.tr.setResistance(v)
            : kind === "grade" ? this.tr.setGrade(...v) : this.tr.setUserConfig(...v));
        } catch { ok = false; }
        ok ? this.ok++ : this.failed++;
      }
    } finally { this.busy = false; }
  }
  close() { this.closed = true; }
}

class RideEngine {
  constructor({ user, settings, trainer, pedals, hrm, workout, mode = ERG, manualTarget = 150, pmKey = null }) {
    Object.assign(this, { user, settings, tr: trainer, pm: pedals, hrm, mode, manualTarget, pmKey });
    this.player = workout ? new Player(workout, user) : null;
    this.grade = 0; this.paused = false; this.strict = false;
    const win = user.window;
    this.windowFromFile = win.from_file !== false;
    const pm = (pmKey && user.power_match[pmKey]) || { a: 10, b: 0 };
    this.ctl = new LooseErg({ window_pct: win.pct, window_w: win.mode === "pct" ? null : win.w, offset_init: pm.a, offset_slope: pm.b });
    this.ownWindow = [this.ctl.cfg.window_w, this.ctl.cfg.window_pct];
    this.sender = new Sender(trainer);
    this.live = { messages: [] }; this.history = [];
    this.rideT = 0; this.distance = 0; this.last = null; this.lastRec = -1; this.lastCmd = [null, null, -99];
    this.stepKey = null; this.target = null; this.samples = []; this.laps = []; this.lapStart = null; this.lapStep = null;
    this.npLap = new NormalizedPower(); this.npRide = new NormalizedPower();
    this.startUnix = Date.now() / 1000; this.finished = false;
    this.lc = { state: null, below: null, ok: null, t0: 0, w0: 0 };
    this.sender.sendOnce("cfg", [user.weight_kg, user.bike_kg]);
  }
  currentTarget() {
    if (this.mode === SLOPE) return [null, null, "slope"];
    if (this.mode === FREERIDE) return [null, null, "free"];
    if (this.player) {
      if (this.player.finished) return [null, null, "free"];
      const ww = this.player.watts(); if (!ww) return [null, null, "free"];
      const [t, lo, hi] = ww; return [t, hi - lo >= 2 ? [lo, hi] : null, "erg"];
    }
    return [this.manualTarget, null, "erg"];
  }
  applyTarget(now) {
    const [t, rng, kind] = this.currentTarget();
    const key = `${this.player ? this.player.index : ""}|${t ? Math.round(t * 10) : ""}|${kind}`;
    if (t != null && key !== this.stepKey) {
      if (this.strict) this.ctl.setWindow(0);
      else if (rng && this.windowFromFile) this.ctl.cfg.window_w = (rng[1] - rng[0]) / 2;
      else [this.ctl.cfg.window_w, this.ctl.cfg.window_pct] = this.ownWindow;
      if (this.ctl.target == null || Math.abs(this.ctl.target - t) > 0.05) this.ctl.setTarget(t, now);
    }
    this.stepKey = key; this.target = t;
    return kind;
  }
  fileWindowActive() {
    return !!(this.player && this.windowFromFile && !this.strict && this.currentTarget()[1] && this.ctl.cfg.window_w != null);
  }
  tick() {
    const now = performance.now() / 1000;
    const dt = this.last == null ? 0 : clamp(now - this.last, 0, 1); this.last = now;
    const { tr, pm, hrm } = this, L = this.live;
    const pedalsOk = !!(pm && pm.fresh && pm.power != null);
    const pW = pedalsOk ? pm.power : null, tW = tr.fresh ? tr.power : null;
    const cad = pedalsOk && pm.cadence != null ? pm.cadence : tr.cadence;
    const hr = hrm && hrm.fresh ? hrm.bpm : null;
    Object.assign(L, { pedals: pW, trainer: tW, cadence: cad, hr, speed: tr.speed || 0, messages: [] });
    if (!pedalsOk && pm) L.messages.push("pedals not sending: ERG on trainer power");
    if (this.paused || this.finished) { this.send("res", 0, now); L.control = this.paused ? "PAUSED" : "DONE"; return; }
    this.rideT += dt; this.distance += (tr.speed || 0) / 3.6 * dt;
    if (this.player && this.player.tick(dt)) this.lap();
    const kind = this.applyTarget(now);
    const low = kind === "erg" ? this.lowCadence(now, cad, tW) : null;
    if (kind !== "erg") { this.lc.state = null; this.lc.below = null; }
    if (low) {
      this.send(low[0], low[1], now);
      this.ctl.lastT = null;                         // no learning, no big dt when control comes back
      const lc = this.user.low_cadence, isLow = this.lc.state === "low";
      Object.assign(L, { control: isLow ? "LOW CADENCE" : "RAMP UP", target: this.ctl.target, window: this.ctl.window, inWindow: null,
        pedalsAvg: this.ctl.pedalAvg != null ? this.ctl.pedalAvg : this.avgPedals() });
      L.messages.push(isLow ? `cadence under ${lc.rpm} rpm: fixed ${Math.round(lc.resistance)} % until you're back above ${lc.rpm + LOWCAD.backRpm} rpm`
        : "cadence back: ramping up to the target");
    } else if (kind === "erg") {
      const cmd = this.ctl.update(now, pW, tW, cad, pedalsOk || !pm, tr.speed);
      if (!pm) { cmd.kind = "erg"; cmd.value = this.ctl.target; }
      this.send(cmd.kind, cmd.value, now);
      const m = this.ctl.mode;
      L.control = m !== GUARD || !this.ctl.side ? m : (this.ctl.side > 0 ? "GUARD-HI" : "GUARD-LO");
      L.target = this.ctl.target; L.window = this.ctl.window;
      L.windowLabel = this.ctl.halfWindow <= 0 ? "strict" : this.fileWindowActive() ? `±${Math.round(this.ctl.halfWindow)} W (file)` : this.ctl.windowLabel();
      L.pedalsAvg = this.ctl.pedalAvg; L.offset = this.ctl.offset;
      L.inWindow = L.pedalsAvg != null ? L.window[0] <= L.pedalsAvg && L.pedalsAvg <= L.window[1] : null;
    } else if (kind === "slope") {
      this.send("grade", [this.grade, this.settings.crr], now);
      Object.assign(L, { control: "SLOPE", target: null, window: null, grade: this.grade, pedalsAvg: this.avgPedals() });
    } else {
      this.send("res", +this.user.free_ride_resistance, now);
      Object.assign(L, { control: "FREE RIDE", target: null, window: null, pedalsAvg: this.avgPedals() });
    }
    L.txFailed = this.sender.failed;
    if (this.rideT - this.lastRec >= 1) { this.lastRec = this.rideT; this.record(pW, tW, cad, hr); }
  }
  lowCadence(now, cad, tW) {
    // ERG "spiral of death": under the limit for a few seconds -> fixed resistance; back -> ramp to the target
    const lc = this.user.low_cadence || USER_DEFAULTS.low_cadence, s = this.lc;
    if (!lc.enabled) { s.state = null; s.below = null; return null; }
    const rpm = +lc.rpm;
    if (s.state == null) {
      if (cad != null && cad < rpm) {
        if (s.below == null) s.below = now;
        if (now - s.below >= +lc.seconds) { s.state = "low"; s.ok = null; }
      } else s.below = null;
      if (s.state == null) return null;
    }
    if (s.state === "low") {
      if (cad != null && cad >= rpm + LOWCAD.backRpm) {
        if (s.ok == null) s.ok = now;
        if (now - s.ok >= LOWCAD.backS) { s.state = "ramp"; s.t0 = now; s.w0 = tW || 0; }
      } else s.ok = null;
      if (s.state === "low") return ["res", +lc.resistance];
    }
    if (cad != null && cad < rpm) { s.state = null; s.below = now; }
    const f = (now - s.t0) / LOWCAD.rampS, goal = (this.ctl.target || 0) - this.ctl.offset;
    if (f >= 1 || goal <= s.w0) { s.state = null; return null; }
    return ["erg", s.w0 + (goal - s.w0) * f];
  }
  // ---------------- resume after a crash: the whole state, samples included (localStorage)
  snapshot() {
    const p = this.player, lapInt = p && this.lapStep != null ? p.w.steps[this.lapStep].intensity : null;
    return { version: 1, savedAt: Date.now() / 1000, user: this.user.name, workout: p ? p.w : null,
      player: p ? { index: p.index, inStep: p.inStep, intensity: p.intensity, finished: p.finished } : null,
      mode: this.mode, manualTarget: this.manualTarget, grade: this.grade, strict: this.strict,
      windowFromFile: this.windowFromFile, ownWindow: this.ownWindow, rideT: this.rideT, distance: this.distance,
      startUnix: this.startUnix, laps: this.laps, lapStart: this.lapStart, lapStep: this.lapStep, lapIntensity: lapInt,
      samples: this.samples };
  }
  restore(snap, where = "stopped") {
    const p = this.player, s = snap.player;
    if (p && s) {
      p.intensity = s.intensity || 1;
      if (where === "start") { p.index = 0; p.inStep = 0; p.finished = false; }
      else { p.index = s.index; p.finished = s.finished; p.inStep = where === "step" ? 0 : s.inStep; }
    }
    Object.assign(this, { mode: snap.mode || this.mode, manualTarget: snap.manualTarget || this.manualTarget, grade: snap.grade || 0,
      strict: !!snap.strict, windowFromFile: snap.windowFromFile !== false, rideT: snap.rideT || 0, distance: snap.distance || 0,
      startUnix: snap.startUnix || this.startUnix });
    if (snap.ownWindow) { this.ownWindow = snap.ownWindow; [this.ctl.cfg.window_w, this.ctl.cfg.window_pct] = this.ownWindow; }
    this.samples = snap.samples || [];
    this.laps = resumeLaps(snap);
    this.lapStart = null; this.lapStep = null;
    for (const r of this.samples) {
      this.npRide.add(r.power != null ? r.power : r.trainer_power);
      this.history.push({ t: r.ride_s, x: r.x != null ? r.x : r.ride_s, pedals: r.power, trainer: r.trainer_power, hr: r.hr, cadence: r.cadence, target: r.target });
    }
    this.live.npRide = this.npRide.value;
    this.lastRec = this.rideT; this.stepKey = null;
  }
  avgPedals() { const h = this.history.slice(-5).map(s => s.pedals).filter(v => v != null); return h.length ? h.reduce((a, b) => a + b) / h.length : null; }
  send(kind, value, now) {
    const v = typeof value === "number" ? Math.round(value * 2) / 2 : JSON.stringify(value);
    const [lk, lv, lt] = this.lastCmd;
    if (kind !== lk || v !== lv || now - lt >= 2) { this.sender.send(kind, value); this.lastCmd = [kind, v, now]; }
  }
  graphX() {
    if (!this.player) return this.rideT;
    const prof = this.player.profile();
    if (this.player.finished) return prof[prof.length - 1][1];
    const [s, e] = prof[this.player.index]; return Math.min(e, s + this.player.inStep);
  }
  record(pW, tW, cad, hr) {
    const w = pW != null ? pW : tW;
    this.npLap.add(w); this.npRide.add(w);
    this.live.npLap = this.npLap.value; this.live.npRide = this.npRide.value;
    this.history.push({ t: this.rideT, x: this.graphX(), pedals: pW, trainer: tW, hr, cadence: cad, target: this.target });
    const unix = Date.now() / 1000;
    if (this.lapStart == null) { this.lapStart = unix; this.lapStep = this.player ? this.player.index : null; }
    this.samples.push({ t: unix, power: pW, trainer_power: tW, target: this.target, hr, cadence: cad,
      speed: (this.tr.speed || 0) / 3.6, distance: this.distance, ride_s: Math.round(this.rideT), x: this.graphX(), mode: this.mode,
      control: this.live.control || "", step: this.player && this.player.step ? this.player.step.name : "",
      offset: this.ctl.offset, resistance: this.ctl.resistance, grade: this.mode === SLOPE ? this.grade : "",
      intensity: this.player ? Math.round(this.player.intensity * 100) : "" });
  }
  lap() {
    const unix = Date.now() / 1000;
    if (this.lapStart != null && unix - this.lapStart >= 1) {
      const intensity = this.lapStep != null && this.player ? this.player.w.steps[this.lapStep].intensity : null;
      this.laps.push({ start: this.lapStart, end: unix, step: this.lapStep, intensity });
    }
    this.lapStart = unix; this.npLap = new NormalizedPower(); this.live.npLap = null;
    this.lapStep = this.player && !this.player.finished ? this.player.index : null;
  }
  plus(sign = 1) {
    const st = this.user.steps;
    if (this.mode === SLOPE) this.grade = clamp(Math.round((this.grade + sign * st.slope_pct) * 10) / 10, -10, 20);
    else if (this.mode === ERG && this.player) this.player.adjustIntensity(sign * st.intensity_pct);
    else if (this.mode === ERG) this.manualTarget = Math.max(30, this.manualTarget + sign * st.target_w);
  }
  minus() { this.plus(-1); }
  leaveFileWindow() { this.windowFromFile = false; [this.ctl.cfg.window_w, this.ctl.cfg.window_pct] = this.ownWindow; }
  windowStep(dir) {
    if (this.strict || this.mode !== ERG) return;
    if (this.fileWindowActive()) this.leaveFileWindow();
    else { this.ctl.stepWindow(dir); this.ownWindow = [this.ctl.cfg.window_w, this.ctl.cfg.window_pct]; }
  }
  windowUnit() {
    if (this.strict || this.mode !== ERG) return;
    if (this.fileWindowActive()) this.leaveFileWindow();
    this.ctl.toggleWindowUnit(); this.ownWindow = [this.ctl.cfg.window_w, this.ctl.cfg.window_pct];
  }
  toggleStrict() { this.strict = !this.strict; this.stepKey = null; }
  nextStep() { if (this.player) { this.player.next(); this.lap(); this.stepKey = null; } }
  prevStep() { if (this.player) { this.player.prev(); this.lap(); this.stepKey = null; } }
  togglePause() { this.paused = !this.paused; this.last = performance.now() / 1000; }
  setMode(m) { if (m !== this.mode) { this.mode = m; this.stepKey = null; this.lastCmd = [null, null, -99]; } }
  async discard() {               // stop without saving: rider and power match untouched
    if (this.finished) return;
    this.finished = true; this.sender.close();
    try { await this.tr.setResistance(0); } catch { }
    this.samples = []; this.laps = [];
  }
  async finish() {
    if (this.finished) return null;
    this.finished = true;
    if (this.lapStart != null) this.lap();
    this.sender.close();
    try { await this.tr.setResistance(0); } catch { }
    if (this.pmKey && this.pm) this.user.power_match[this.pmKey] = { a: +this.ctl.model.a.toFixed(2), b: +this.ctl.model.b.toFixed(3), updated: new Date().toISOString().slice(0, 10) };
    this.user.last_ride = new Date().toISOString().slice(0, 19);
    const pw = this.samples.map(s => s.power).filter(v => v != null), hr = this.samples.map(s => s.hr).filter(v => v != null);
    const avg = a => a.length ? a.reduce((x, y) => x + y) / a.length : null;
    return { seconds: this.rideT, avgPower: avg(pw), avgHr: avg(hr), np: this.npRide.value, km: this.distance / 1000,
      offset: this.ctl.model.a, laps: this.laps.length,
      fit: this.samples.length ? writeActivity(this.samples, this.laps, this.startUnix, this.rideT) : null,
      csv: this.samples.length ? toCsv(this.samples) : null };
  }
}

// the snapshot's laps plus the lap that was running when the ride stopped
function resumeLaps(snap) {
  const laps = (snap.laps || []).map(l => ({ ...l })), smp = snap.samples || [];
  const end = smp.length ? smp[smp.length - 1].t : snap.savedAt;
  if (snap.lapStart != null && end - snap.lapStart >= 1) laps.push({ start: snap.lapStart, end, step: snap.lapStep, intensity: snap.lapIntensity });
  return laps;
}
// an interrupted ride saved as it was -> { fit, csv } or null
function salvageRide(snap) {
  const smp = snap.samples || [];
  if (!smp.length) return null;
  return { fit: writeActivity(smp, resumeLaps(snap), snap.startUnix || smp[0].t, smp[smp.length - 1].ride_s), csv: toCsv(smp) };
}

function toCsv(samples) {
  const head = ["time", "ride_s", "mode", "control", "step", "target_w", "pedals_w", "trainer_w", "cadence", "hr",
    "speed_kmh", "distance_m", "offset_w", "resistance_pct", "grade_pct", "intensity_pct"];
  const q = v => v == null ? "" : /[",\n]/.test(String(v)) ? `"${String(v).replace(/"/g, '""')}"` : v;
  const iso = t => { const d = new Date(t * 1000); const p = n => String(n).padStart(2, "0");
    return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}T${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`; };
  const rows = samples.map(s => [iso(s.t), s.ride_s, s.mode, s.control, s.step, s.target == null ? null : s.target.toFixed(1),
    s.power, s.trainer_power, s.cadence, s.hr, (s.speed * 3.6).toFixed(1), Math.round(s.distance), s.offset.toFixed(1),
    s.resistance.toFixed(1), s.grade, s.intensity].map(q).join(","));
  return [head.join(","), ...rows].join("\r\n") + "\r\n";
}

// ====================================================================== FIT writer (activities)
const FIT_EPOCH = 631065600;
const FBT = { ENUM: 0x00, U8: 0x02, U16: 0x84, U32: 0x86, STR: 0x07, BYTE: 0x0D, U32Z: 0x8C };
const BT_SIZE = { 0x00: 1, 0x02: 1, 0x84: 2, 0x86: 4, 0x8C: 4 };
const BT_INV = { 0x00: 0xFF, 0x02: 0xFF, 0x84: 0xFFFF, 0x86: 0xFFFFFFFF, 0x8C: 0 };
const CRC_T = [0x0000, 0xCC01, 0xD801, 0x1400, 0xF001, 0x3C00, 0x2800, 0xE401, 0xA001, 0x6C00, 0x7800, 0xB401, 0x5000, 0x9C01, 0x8801, 0x4400];
function crc16(data, crc = 0) {
  for (const b of data) {
    let t = CRC_T[crc & 15]; crc = (crc >> 4) & 0x0FFF; crc = crc ^ t ^ CRC_T[b & 15];
    t = CRC_T[crc & 15]; crc = (crc >> 4) & 0x0FFF; crc = crc ^ t ^ CRC_T[(b >> 4) & 15];
  }
  return crc;
}
const { ENUM, U8, U16, U32, STR, BYTE, U32Z } = FBT;
const FIT_MSG = {
  file_id: [0, [[0, ENUM], [1, U16], [2, U16], [3, U32Z], [4, U32]]],
  developer_data_id: [207, [[1, BYTE, 16], [3, U8]]],
  field_description: [206, [[0, U8], [1, U8], [2, U8], [3, STR, 24], [8, STR, 8]]],
  event: [21, [[253, U32], [0, ENUM], [1, ENUM]]],
  record: [20, [[253, U32], [7, U16], [3, U8], [4, U8], [6, U16], [5, U32]]],
  lap: [19, [[254, U16], [253, U32], [0, ENUM], [1, ENUM], [2, U32], [7, U32], [8, U32], [9, U32], [19, U16], [20, U16],
    [15, U8], [16, U8], [17, U8], [23, ENUM], [24, ENUM], [25, ENUM], [71, U16], [33, U16]]],
  session: [18, [[254, U16], [253, U32], [0, ENUM], [1, ENUM], [2, U32], [5, ENUM], [6, ENUM], [7, U32], [8, U32], [9, U32],
    [16, U8], [17, U8], [18, U8], [20, U16], [21, U16], [25, U16], [26, U16], [28, ENUM], [34, U16]]],
  activity: [34, [[253, U32], [0, U32], [1, U16], [2, ENUM], [3, ENUM], [4, ENUM], [5, U32]]],
};
const DEV_FIELDS = [[0, "trainer_power", "W"], [1, "target_power", "W"]];
const FIT_INTENSITY = { active: 0, rest: 1, warmup: 2, cooldown: 3, recovery: 4 };
const APP_ID = [0x73, 0x69, 0x6d, 0x70, 0x6c, 0x65, 0x74, 0x72, 0x61, 0x69, 0x6e, 0x65, 0x72, 0x00, 0xc0, 0xde];

class FitWriter {
  constructor() { this.body = []; this.local = new Map(); }
  define(name, dev) {
    const key = name + (dev ? "+dev" : "");
    if (this.local.has(key)) return this.local.get(key);
    const local = this.local.size % 16, [g, fields] = FIT_MSG[name];
    const rec = [0x40 | (dev ? 0x20 : 0) | local, 0, 0, g & 255, g >> 8, fields.length];
    for (const [n, bt, sz] of fields) rec.push(n, sz || BT_SIZE[bt], bt);
    if (dev) { rec.push(DEV_FIELDS.length); for (const [n] of DEV_FIELDS) rec.push(n, 2, 0); }
    this.body.push(...rec);
    for (const [k, v] of [...this.local]) if (v === local) this.local.delete(k);
    this.local.set(key, local);
    return local;
  }
  pack(bt, size, v) {
    if (bt === STR || bt === BYTE) {
      const b = bt === STR ? [...new TextEncoder().encode(v || "")].slice(0, size - 1) : [...(v || [])].slice(0, size);
      while (b.length < size) b.push(0); return b;
    }
    if (v == null || Number.isNaN(v)) v = BT_INV[bt];
    else v = clamp(Math.round(v), 0, BT_INV[bt] - (bt !== U32Z ? 1 : 0));
    const n = BT_SIZE[bt], out = [];
    for (let k = 0; k < n; k++) out.push(Math.floor(v / 2 ** (8 * k)) & 255);
    return out;
  }
  write(name, vals, dev = null) {
    const local = this.define(name, dev != null), rec = [local];
    for (const [n, bt, sz] of FIT_MSG[name][1]) rec.push(...this.pack(bt, sz || BT_SIZE[bt], vals[n]));
    for (const v of dev || []) rec.push(...this.pack(U16, 2, v));
    for (const b of rec) this.body.push(b);
  }
  bytes() {
    const n = this.body.length;
    const hdr = [14, 0x20, 2132 & 255, 2132 >> 8, n & 255, (n >> 8) & 255, (n >> 16) & 255, (n >>> 24) & 255, 0x2E, 0x46, 0x49, 0x54];
    const hc = crc16(hdr); hdr.push(hc & 255, hc >> 8);
    const all = new Uint8Array(hdr.length + n + 2);
    all.set(hdr, 0); all.set(this.body, hdr.length);
    const c = crc16(all.subarray(0, hdr.length + n)); all[hdr.length + n] = c & 255; all[hdr.length + n + 1] = c >> 8;
    return all;
  }
}
const fitTime = unix => Math.floor(unix) - FIT_EPOCH;
function stats(rows, key) {
  const v = rows.map(r => r[key]).filter(x => x != null);
  return v.length ? [v.reduce((a, b) => a + b) / v.length, Math.max(...v)] : [null, null];
}
const npOf = rows => normalizedPower(rows.map(r => r.power != null ? r.power : r.trainer_power));
function writeActivity(samples, laps, startUnix, timerS) {
  const w = new FitWriter(), t0 = fitTime(startUnix);
  w.write("file_id", { 0: 4, 1: 255, 2: 1, 3: 1, 4: t0 });
  w.write("developer_data_id", { 1: APP_ID, 3: 0 });
  for (const [n, name, units] of DEV_FIELDS) w.write("field_description", { 0: 0, 1: n, 2: U16, 3: name, 8: units });
  w.write("event", { 253: t0, 0: 0, 1: 0 });
  for (const s of samples)
    w.write("record", { 253: fitTime(s.t), 7: s.power, 3: s.hr, 4: s.cadence, 6: s.speed == null ? null : s.speed * 1000,
      5: s.distance == null ? null : s.distance * 100 }, [s.trainer_power, s.target]);
  const tEnd = samples.length ? fitTime(samples[samples.length - 1].t) : t0;
  w.write("event", { 253: tEnd, 0: 0, 1: 4 });
  if (!laps.length) laps = [{ start: startUnix, end: samples.length ? samples[samples.length - 1].t : startUnix }];
  laps.forEach((lp, i) => {
    let rows = samples.filter(s => lp.start <= s.t && s.t < lp.end);
    if (!rows.length) rows = samples.filter(s => lp.start <= s.t && s.t <= lp.end);
    const [ap, mp] = stats(rows, "power"), [ah, mh] = stats(rows, "hr"), [ac] = stats(rows, "cadence");
    const dist = rows.length > 1 ? rows[rows.length - 1].distance - rows[0].distance : 0, dur = lp.end - lp.start;
    w.write("lap", { 254: i, 253: fitTime(lp.end), 0: 9, 1: 1, 2: fitTime(lp.start), 7: dur * 1000, 8: dur * 1000, 9: dist * 100,
      19: ap, 20: mp, 15: ah, 16: mh, 17: ac, 23: FIT_INTENSITY[lp.intensity] ?? 0, 24: i < laps.length - 1 ? 0 : 7, 25: 2,
      71: lp.step, 33: npOf(rows) });
  });
  const [ap, mp] = stats(samples, "power"), [ah, mh] = stats(samples, "hr"), [ac] = stats(samples, "cadence");
  const total = samples.length ? samples[samples.length - 1].t - startUnix : 0, timer = timerS ?? total;
  const dist = samples.length ? samples[samples.length - 1].distance || 0 : 0;
  w.write("session", { 254: 0, 253: tEnd, 0: 8, 1: 1, 2: t0, 5: 2, 6: 6, 7: total * 1000, 8: timer * 1000, 9: dist * 100,
    16: ah, 17: mh, 18: ac, 20: ap, 21: mp, 25: 0, 26: laps.length, 28: 0, 34: npOf(samples) });
  const localStart = startUnix - new Date(startUnix * 1000).getTimezoneOffset() * 60;
  w.write("activity", { 253: tEnd, 0: timer * 1000, 1: 1, 2: 0, 3: 26, 4: 1, 5: fitTime(localStart) + Math.floor(total) });
  return w.bytes();
}

if (typeof module !== "undefined") module.exports = { NormalizedPower, normalizedPower, zoneOf, FEC, decodeCps, decodeHr,
  CadenceFromCrank, LooseErg, Player, RideEngine, parseWorkout, readFitMessages, writeActivity, toCsv, crc16, merge,
  USER_DEFAULTS, SAMPLE_WORKOUT, stepWatts, zoneWatts, ERG, SLOPE, FREERIDE, ZONE_COLORS, ZONE_NAMES, UUID };
