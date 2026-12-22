// Simple Trainer (web) - devices (Web Bluetooth + demo) and the screen.
"use strict";
const $ = s => document.querySelector(s);
const fmt = (v, d = 0) => v == null || Number.isNaN(v) ? "--" : Number(v).toFixed(d);
const mmss = s => s == null ? "" : `${Math.floor(s / 60)}:${String(Math.floor(s % 60)).padStart(2, "0")}`;
const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[c]);
const BT = navigator.bluetooth;
const OPTIONAL = [UUID.fecSvc, UUID.cps, UUID.hr, UUID.ftms, "device_information"];
const now = () => performance.now() / 1000;

// ====================================================================== Bluetooth devices
class BleDevice {
  constructor(slot) { this.slot = slot; this.device = null; this.state = "none"; this.error = ""; this.lastSeen = 0; this.want = false; }
  get name() { return this.device ? this.device.name || "unnamed device" : ""; }
  get fresh() { return now() - this.lastSeen < 3; }
  async connect(device) {
    if (this.device && this.device !== device) await this.disconnect();
    this.device = device; this.want = true; this.state = "connecting"; this.error = ""; ui.refreshDevices();
    if (!device._stListen) {
      device._stListen = true;
      device.addEventListener("gattserverdisconnected", () => this.onDrop(device));
    }
    try {
      const server = await withTimeout(device.gatt.connect(), 25000, "no answer");
      await this.setup(server);
      this.state = "ok"; this.error = "";
    } catch (e) {
      this.state = "failed"; this.error = e.message || String(e);
      try { device.gatt.disconnect(); } catch { }
    }
    ui.refreshDevices();
    return this.state === "ok";
  }
  onDrop(device) {
    if (device !== this.device) return;
    this.state = this.want ? "lost" : "none"; ui.refreshDevices();
    if (this.want) setTimeout(() => { if (this.want && this.device === device && this.state !== "ok") this.connect(device); }, 3000);
  }
  async disconnect() {
    this.want = false;
    if (this.device) { try { this.device.gatt.disconnect(); } catch { } }
    this.device = null; this.state = "none"; this.error = "";
  }
}
function withTimeout(p, ms, msg) {
  return Promise.race([p, new Promise((_, rej) => setTimeout(() => rej(new Error(msg)), ms))]);
}
function bytesOf(dv) { return new Uint8Array(dv.buffer, dv.byteOffset, dv.byteLength); }

class BleTrainer extends BleDevice {
  constructor() { super("trainer"); this.power = null; this.cadence = null; this.speed = 0; this.tx = null; this.withResponse = true; }
  async setup(server) {
    let svc;
    try { svc = await server.getPrimaryService(UUID.fecSvc); }
    catch { throw new Error("no FE-C-over-Bluetooth service (this trainer is not supported)"); }
    const rx = await svc.getCharacteristic(UUID.fecRx);
    this.tx = await svc.getCharacteristic(UUID.fecTx);
    this.withResponse = !!this.tx.properties.write;
    rx.addEventListener("characteristicvaluechanged", e => {
      for (const p of FEC.unframe(bytesOf(e.target.value))) this.onPage(p);
    });
    await rx.startNotifications();
  }
  onPage(p) {
    this.lastSeen = now();
    if (p[0] === 0x10) this.speed = u16(p, 4) * 0.0036;
    else if (p[0] === 0x19) { this.cadence = p[2] === 0xFF ? null : p[2]; this.power = u16(p, 5) & 0x0FFF; }
  }
  async write(page) {
    if (this.state !== "ok" || !this.tx) return false;
    const f = FEC.frame(page);
    try {
      if (this.withResponse && this.tx.writeValueWithResponse) await this.tx.writeValueWithResponse(f);
      else if (this.tx.writeValueWithoutResponse) await this.tx.writeValueWithoutResponse(f);
      else await this.tx.writeValue(f);
      return true;
    } catch { return false; }
  }
  setTargetPower(w) { return this.write(FEC.targetPower(w)); }
  setResistance(r) { return this.write(FEC.resistance(r)); }
  setGrade(g, crr) { return this.write(FEC.grade(g, crr)); }
  setUserConfig(kg, bike) { return this.write(FEC.userConfig(kg, bike)); }
}
class BlePedals extends BleDevice {
  constructor() { super("pedals"); this.power = null; this.cadence = null; this.cad = new CadenceFromCrank(); this.lastCrank = 0; }
  async setup(server) {
    const svc = await server.getPrimaryService(UUID.cps), ch = await svc.getCharacteristic(UUID.cpsMeas);
    this.cad = new CadenceFromCrank();
    ch.addEventListener("characteristicvaluechanged", e => {
      const d = decodeCps(bytesOf(e.target.value)); this.lastSeen = now(); this.power = d.power;
      if (d.revs != null) {
        const rpm = this.cad.update(d.revs, d.time);
        if (rpm != null) { this.cadence = Math.round(rpm); this.lastCrank = now(); }
        else if (now() - this.lastCrank > 3) this.cadence = 0;
      }
    });
    await ch.startNotifications();
  }
}
class BleHr extends BleDevice {
  constructor() { super("hrm"); this.bpm = null; }
  async setup(server) {
    const svc = await server.getPrimaryService(UUID.hr), ch = await svc.getCharacteristic(UUID.hrMeas);
    ch.addEventListener("characteristicvaluechanged", e => {
      const v = decodeHr(bytesOf(e.target.value)); if (v != null) { this.bpm = v; this.lastSeen = now(); }
    });
    await ch.startNotifications();
  }
}

// ====================================================================== demo devices
const gauss = () => { let u = 0, v = 0; while (!u) u = Math.random(); while (!v) v = Math.random(); return Math.sqrt(-2 * Math.log(u)) * Math.cos(2 * Math.PI * v); };
class DemoTrainer {
  constructor() {
    Object.assign(this, { slot: "trainer", name: "Demo trainer", state: "ok", fresh: true, power: 0, cadence: 0, speed: 0, mode: "res", value: 10, p: 120, t0: now() });
    this.timer = setInterval(() => this.step(), 250);
  }
  step() {
    const t = now() - this.t0, cad = 84 + 4 * Math.sin(t / 23) + gauss() * 1.5, speed = cad * 0.36;
    let want = this.mode === "erg" ? this.value : this.mode === "res" ? 0.0075 * this.value * speed * speed : Math.max(40, 150 + 32 * this.value);
    if (this.mode !== "erg") want *= 1 + 0.06 * Math.sin(t / 11);
    this.p += (want - this.p) * 0.25;
    this.power = Math.round(this.p + gauss() * 3); this.cadence = Math.round(cad); this.speed = speed;
  }
  async setTargetPower(w) { this.mode = "erg"; this.value = w; return true; }
  async setResistance(r) { this.mode = "res"; this.value = r; return true; }
  async setGrade(g) { this.mode = "grade"; this.value = g; return true; }
  async setUserConfig() { return true; }
  disconnect() { clearInterval(this.timer); }
}
class DemoPedals {
  constructor(tr) { Object.assign(this, { slot: "pedals", name: "Demo pedals", state: "ok", fresh: true, tr }); }
  get power() { return this.tr.power == null ? null : Math.round(this.tr.power + 9 + gauss() * 6); }
  get cadence() { return this.tr.cadence; }
  disconnect() { }
}
class DemoHr {
  constructor(tr) { Object.assign(this, { slot: "hrm", name: "Demo strap", state: "ok", fresh: true, tr, hr: 95 }); }
  get bpm() { this.hr += ((70 + (this.tr.power || 0) * 0.38) - this.hr) * 0.01; return Math.round(this.hr); }
  disconnect() { }
}

// ====================================================================== app state
const app = {
  data: Store.data(), user: null, demo: false, dev: { trainer: null, pedals: null, hrm: null },
  workout: null, engine: null, mode: ERG, manualTarget: 150, wakeLock: null, lastResult: null,
  save() { if (this.user) this.data.users[this.user.name] = this.user; Store.save(this.data); },
};
function hasDev(slot) { const d = app.dev[slot]; return !!(d && d.state === "ok"); }

const SEARCH_FILTERS = {
  trainer: [{ services: [UUID.fecSvc] }, { namePrefix: "Tacx" }, { namePrefix: "FLUX" }, { services: [UUID.ftms] }],
  pedals: [{ services: [UUID.cps] }],
  hrm: [{ services: [UUID.hr] }],
};
const CLASSES = { trainer: BleTrainer, pedals: BlePedals, hrm: BleHr };

async function searchDevice(slot) {                 // browser's chooser (needs a click)
  if (app.engine && !app.engine.finished && app.engine.rideT > 0 && slot !== "hrm" && hasDev(slot)) {
    if (!confirm("You are riding. Switch device anyway?")) return;
  }
  let device;
  try { device = await BT.requestDevice({ filters: SEARCH_FILTERS[slot], optionalServices: OPTIONAL }); }
  catch (e) { if (e.name !== "NotFoundError") ui.note(e.message); return; }
  app.user[slot] = { id: device.id, name: device.name || "" }; app.save();
  const d = app.dev[slot] instanceof BleDevice ? app.dev[slot] : (app.dev[slot] = new CLASSES[slot]());
  await d.connect(device);
  if (slot === "trainer" || slot === "pedals") ui.resetEnginePm();
}

async function connectSaved() {                      // one pass: connect every saved device that is heard
  if (app.demo) {
    const tr = new DemoTrainer();
    app.dev = { trainer: tr, pedals: new DemoPedals(tr), hrm: new DemoHr(tr) };
    ui.refreshDevices(); return [];
  }
  for (const s of ["trainer", "pedals", "hrm"]) if (!app.dev[s]) app.dev[s] = new CLASSES[s]();
  const saved = ["trainer", "pedals", "hrm"].filter(s => app.user[s] && app.user[s].id);
  if (!saved.length || !BT.getDevices) return ["trainer", "pedals", "hrm"].filter(s => !hasDev(s));
  let known = [];
  try { known = await BT.getDevices(); } catch { }
  await Promise.all(saved.map(async slot => {
    const dev = known.find(d => d.id === app.user[slot].id), D = app.dev[slot];
    if (!dev) { D.state = "forgotten"; return; }
    D.device = dev; D.state = "waiting"; ui.refreshDevices();
    if (dev.watchAdvertisements) {                      // wait until it is heard, then connect
      const heard = await new Promise(res => {
        const ac = new AbortController(), t = setTimeout(() => { ac.abort(); res(false); }, 30000);
        dev.addEventListener("advertisementreceived", () => { clearTimeout(t); ac.abort(); res(true); }, { once: true });
        dev.watchAdvertisements({ signal: ac.signal }).catch(() => { clearTimeout(t); res(null); });
      });
      if (heard === false) { D.state = "failed"; D.error = "not heard - is it awake?"; ui.refreshDevices(); return; }
    }
    await D.connect(dev);
  }));
  return ["trainer", "pedals", "hrm"].filter(s => !hasDev(s) && !(s === "hrm" && !app.user.hrm));
}

// ====================================================================== screen
const ui = {
  init() {
    if (!BT) $("#nobt").innerHTML = '<span class="bad">This browser has no Web Bluetooth.</span> Use Chrome or Edge on Windows, Mac, ChromeOS or Android. Demo mode still works.<br><br>';
    else if (!window.isSecureContext) $("#nobt").innerHTML = '<span class="bad">Bluetooth needs https or localhost.</span> Open this page from a web address, not as a file.<br><br>';
    $("#demo").checked = !BT;
    this.riders();
    $("#addRider").onclick = () => this.editRider(null);
    $("#riderCancel").onclick = () => $("#riderDlg").close();
    $("#riderOk").onclick = () => this.saveRider();
    $("#riderDel").onclick = () => this.deleteRider();
    $("#riderBtn").onclick = () => this.editRider(app.user);
    $("#devBtn").onclick = $("#status").onclick = () => this.openDevices();
    $("#devClose").onclick = () => $("#devices").close();
    document.querySelectorAll(".dbox").forEach(b => {
      const slot = b.dataset.slot;
      b.querySelector(".search").onclick = () => app.demo ? this.note("Demo mode: devices are simulated.") : searchDevice(slot);
      b.querySelector(".drop").onclick = async () => {
        if (app.demo) return;
        if (app.dev[slot]) await app.dev[slot].disconnect();
        if (slot === "hrm") { app.user.hrm = null; app.save(); }
        this.refreshDevices();
      };
    });
    $("#loadWk").onclick = () => $("#fitFile").click();
    $("#fitFile").onchange = e => this.loadFit(e.target.files[0]);
    $("#sampleWk").onclick = () => this.setWorkout(structuredClone(SAMPLE_WORKOUT));
    $("#clearWk").onclick = () => this.setWorkout(null);
    document.querySelectorAll("#modes button").forEach(b => b.onclick = () => this.setMode(b.dataset.m));
    $("#startBtn").onclick = () => this.startRide();
    $("#finishBtn").onclick = () => this.finish();
    $("#fdKeep").onclick = () => $("#finishDlg").close();
    $("#fdSave").onclick = () => this.endRide(true);
    $("#fdDiscard").onclick = () => this.endRide(false);
    $("#plus").onclick = () => this.act("plus"); $("#minus").onclick = () => this.act("minus");
    $("#narrow").onclick = () => this.act("narrow"); $("#wider").onclick = () => this.act("wider");
    $("#unit").onclick = () => this.act("unit"); $("#strict").onclick = () => this.act("strict");
    $("#prev").onclick = () => this.act("prev"); $("#next").onclick = () => this.act("next");
    $("#pause").onclick = () => this.act("pause");
    $("#showTr").onchange = e => { app.data.settings.show_trainer = e.target.checked; app.save(); };
    $("#sumClose").onclick = () => $("#summary").close();
    $("#dlFit").onclick = () => app.lastResult && download(app.lastResult.fitName, app.lastResult.fit, "application/octet-stream");
    $("#dlCsv").onclick = () => app.lastResult && download(app.lastResult.csvName, app.lastResult.csv, "text/csv");
    document.addEventListener("keydown", e => this.key(e));
    window.addEventListener("beforeunload", e => { if (app.engine && !app.engine.finished && app.engine.rideT > 5) { e.preventDefault(); e.returnValue = ""; } });
    graph.init();
    // a worker keeps ticking 4x per second even when the tab is in the background
    const w = new Worker(URL.createObjectURL(new Blob(["setInterval(() => postMessage(0), 250)"], { type: "text/javascript" })));
    w.onmessage = () => this.tick();
  },

  // ---------------- riders
  riders() {
    const box = $("#riders"); box.innerHTML = "";
    const users = Object.values(app.data.users).sort((a, b) => a.name.localeCompare(b.name));
    if (!users.length) box.innerHTML = '<div class="note">No riders yet: add one.</div>';
    for (const u of users) {
      const row = document.createElement("div"); row.className = "rider";
      row.innerHTML = `<button class="pick"><b>${esc(u.name)}</b> <span class="sub">FTP ${u.ftp} W${u.last_ride ? " · last ride " + esc(u.last_ride.slice(0, 10)) : ""}</span></button><button class="edit">Edit</button>`;
      row.querySelector(".pick").onclick = () => this.begin(u.name);
      row.querySelector(".edit").onclick = () => this.editRider(merge(USER_DEFAULTS, u));
      box.appendChild(row);
    }
  },
  editRider(u) {
    this._editing = u; const d = u || merge(USER_DEFAULTS, {});
    $("#riderTitle").textContent = u ? `Rider: ${u.name}` : "New rider";
    $("#fName").value = d.name; $("#fFtp").value = d.ftp; $("#fKg").value = d.weight_kg; $("#fBike").value = d.bike_kg;
    $("#fWinMode").value = d.window.mode; $("#fWin").value = d.window.mode === "pct" ? d.window.pct : d.window.w;
    $("#fFromFile").checked = d.window.from_file !== false;
    $("#fStepW").value = d.steps.target_w; $("#fStepPct").value = d.steps.intensity_pct; $("#fStepSlope").value = d.steps.slope_pct;
    $("#fFree").value = d.free_ride_resistance; $("#fZones").value = d.zones.slice(0, 6).join(", ");
    $("#riderErr").textContent = ""; $("#riderDel").classList.toggle("hidden", !u || app.user === u);
    $("#riderDlg").showModal();
  },
  saveRider() {
    const old = this._editing, name = $("#fName").value.trim();
    if (!name) return ($("#riderErr").textContent = "Enter a name.");
    if ((!old || old.name !== name) && app.data.users[name]) return ($("#riderErr").textContent = `A rider called ${name} already exists.`);
    const zones = $("#fZones").value.split(/[,; ]+/).map(Number).filter(v => v > 0);
    if (zones.length !== 6 || zones.some((z, i) => i && z <= zones[i - 1])) return ($("#riderErr").textContent = "Zones: six rising numbers, e.g. 55, 75, 90, 105, 120, 150.");
    const u = merge(USER_DEFAULTS, old || {});
    Object.assign(u, { name, ftp: +$("#fFtp").value || 200, weight_kg: +$("#fKg").value || 75, bike_kg: +$("#fBike").value || 9,
      free_ride_resistance: +$("#fFree").value, zones: [...zones, 999] });
    const mode = $("#fWinMode").value, wv = +$("#fWin").value;
    u.window = { ...u.window, mode, from_file: $("#fFromFile").checked, ...(mode === "pct" ? { pct: wv } : { w: wv }) };
    u.steps = { target_w: +$("#fStepW").value || 5, intensity_pct: +$("#fStepPct").value || 1, slope_pct: +$("#fStepSlope").value || 0.5 };
    if (old && old.name !== name) delete app.data.users[old.name];
    app.data.users[name] = u;
    if (app.user && old && app.user.name === old.name) { app.user = u; this.header(); }
    Store.save(app.data); $("#riderDlg").close(); this.riders();
  },
  deleteRider() {
    const u = this._editing;
    if (u && confirm(`Delete rider ${u.name}? Their settings and power match are removed (rides you downloaded stay).`)) {
      delete app.data.users[u.name]; Store.save(app.data); $("#riderDlg").close(); this.riders();
    }
  },
  async begin(name) {
    app.user = merge(USER_DEFAULTS, app.data.users[name]); app.demo = $("#demo").checked;
    app.data.settings.last_user = name; app.save();
    $("#start").classList.add("hidden"); $("#ride").classList.remove("hidden");
    $("#showTr").checked = !!app.data.settings.show_trainer;
    this.header();
    try { const w = JSON.parse(localStorage.getItem("simpletrainer.web.workout") || "null"); if (w) this.setWorkout(w, false); } catch { }
    this.refreshDevices(); graph.resize();
    const missing = await connectSaved();
    if (missing.length && !app.demo) this.openDevices();
  },
  header() { $("#who").textContent = `${app.user.name} · FTP ${app.user.ftp} W${app.demo ? " · demo" : ""}`; },

  // ---------------- devices
  openDevices() { this.refreshDevices(); if (!$("#devices").open) $("#devices").showModal(); },
  refreshDevices() {
    for (const slot of ["trainer", "pedals", "hrm"]) {
      const d = app.dev[slot], saved = app.user && app.user[slot], box = document.querySelector(`.dbox[data-slot=${slot}]`);
      let html, st;
      if (d && d.state === "ok") { html = `<span class="ok">Connected: ${esc(d.name)}</span>`; st = `<span class="ok">${esc(d.name)}</span>`; }
      else if (d && (d.state === "connecting" || d.state === "waiting")) {
        html = `<span class="warn">${d.state === "waiting" ? "Listening for" : "Connecting to"} ${esc(d.name || (saved && saved.name))}…</span>`; st = '<span class="warn">connecting</span>';
      } else if (d && d.state === "lost") { html = `<span class="warn">Lost ${esc(d.name)} - reconnecting…</span>`; st = '<span class="warn">reconnecting</span>'; }
      else if (d && d.state === "failed") { html = `<span class="bad">${esc(d.name || (saved && saved.name) || "")} failed: ${esc(d.error)}</span>`; st = '<span class="bad">failed</span>'; }
      else if (d && d.state === "forgotten") { html = `<span class="dim">${esc(saved.name)} saved, but the browser needs you to pick it once: press Search.</span>`; st = '<span class="dim">press Search</span>'; }
      else if (slot === "hrm" && !saved) { html = '<span class="dim">No strap chosen</span>'; st = '<span class="dim">none</span>'; }
      else { html = saved ? `<span class="dim">Saved: ${esc(saved.name)} (not connected)</span>` : '<span class="dim">Nothing chosen yet: press Search.</span>'; st = '<span class="dim">not connected</span>'; }
      box.querySelector(".state").innerHTML = html;
      box.classList.toggle("ok", !!(d && d.state === "ok"));
      $("#st" + { trainer: "Trainer", pedals: "Pedals", hrm: "Hrm" }[slot]).innerHTML = st;
    }
    $("#devNote").textContent = app.demo ? "Demo devices." : BT && !BT.getDevices ? "This browser can't reconnect by itself: press Search for each device every time." : "";
    $("#startBtn").disabled = !hasDev("trainer") || !!(app.engine && !app.engine.finished);
  },
  resetEnginePm() { if (app.engine && !app.engine.finished) app.engine.pm = hasDev("pedals") ? app.dev.pedals : null; },

  // ---------------- workouts
  async loadFit(file) {
    if (!file) return;
    try { this.setWorkout(parseWorkout(await file.arrayBuffer(), file.name.replace(/\.fit$/i, ""))); }
    catch (e) { this.note(e.message); }
    $("#fitFile").value = "";
  },
  setWorkout(w, store = true) {
    if (app.engine && !app.engine.finished && app.engine.rideT > 0) return this.note("Finish the ride first.");
    app.workout = w;
    if (store) localStorage.setItem("simpletrainer.web.workout", JSON.stringify(w));
    app.engine = null; graph.draw();
    this.updateStep(); this.refreshDevices();
  },
  setMode(m) {
    app.mode = m;
    document.querySelectorAll("#modes button").forEach(b => b.classList.toggle("on", b.dataset.m === m));
    if (app.engine) app.engine.setMode(m);
  },

  // ---------------- ride
  makeEngine() {
    const { trainer, pedals, hrm } = app.dev, u = app.user;
    const pmKey = hasDev("pedals") ? `${u.trainer ? u.trainer.id : "trainer"}|${u.pedals ? u.pedals.id : "pedals"}` : null;
    return new RideEngine({ user: u, settings: app.data.settings, trainer, pedals: hasDev("pedals") ? pedals : null,
      hrm: hasDev("hrm") ? hrm : null, workout: app.workout, mode: app.mode, manualTarget: app.manualTarget, pmKey: app.demo ? null : pmKey });
  },
  async startRide() {
    if (!hasDev("trainer")) return this.openDevices();
    app.engine = this.makeEngine();
    $("#startBtn").disabled = true; $("#finishBtn").disabled = false;
    try { app.wakeLock = await navigator.wakeLock?.request("screen"); } catch { }
  },
  finish() {
    const e = app.engine; if (!e || e.finished) return;
    $("#finishDlg").showModal();
  },
  async endRide(save) {
    $("#finishDlg").close();
    const e = app.engine; if (!e || e.finished) return;
    if (!save) {
      await e.discard(); app.engine = null;
      $("#finishBtn").disabled = true; this.refreshDevices(); graph.draw();
      try { app.wakeLock && app.wakeLock.release(); } catch { }
      return;
    }
    const r = await e.finish(); app.save();
    $("#finishBtn").disabled = true; this.refreshDevices();
    try { app.wakeLock && app.wakeLock.release(); } catch { }
    if (!r || !r.fit) return this.note("Nothing recorded.");
    const d = new Date(e.startUnix * 1000), p = n => String(n).padStart(2, "0");
    const base = `${d.getFullYear()}${p(d.getMonth() + 1)}${p(d.getDate())}_${p(d.getHours())}${p(d.getMinutes())}${p(d.getSeconds())}_` +
      (app.workout ? app.workout.name : e.mode.toLowerCase().replace(/ /g, "")).replace(/[^A-Za-z0-9_-]+/g, "_").slice(0, 40);
    app.lastResult = { fit: r.fit, csv: r.csv, fitName: base + ".fit", csvName: base + ".csv" };
    download(app.lastResult.fitName, r.fit, "application/octet-stream");
    $("#sumText").textContent = `Time ${mmss(r.seconds)}   Distance ${r.km.toFixed(1)} km\n` +
      `Average power ${fmt(r.avgPower)} W (pedals), normalized power ${fmt(r.np)} W\n` +
      `Average heart rate ${fmt(r.avgHr)} bpm   Laps ${r.laps}\n` +
      (e.pm ? `Power match learned: pedals - trainer ${r.offset >= 0 ? "+" : ""}${r.offset.toFixed(1)} W (saved for next ride)\n` : "") +
      `\nThe FIT file was downloaded (${app.lastResult.fitName}). Upload it to Garmin Connect, Strava or TrainingPeaks.`;
    $("#summary").showModal();
  },
  act(a) {
    const e = app.engine;
    if (a === "plus" || a === "minus") {
      if (e && !e.finished) e[a]();
      else if (app.mode === ERG && !app.workout) app.manualTarget = Math.max(30, app.manualTarget + (a === "plus" ? 1 : -1) * app.user.steps.target_w);
      return;
    }
    if (!e || e.finished) return;
    ({ narrow: () => e.windowStep(-1), wider: () => e.windowStep(1), unit: () => e.windowUnit(), strict: () => e.toggleStrict(),
      prev: () => e.prevStep(), next: () => e.nextStep(), pause: () => e.togglePause() })[a]();
  },
  key(ev) {
    if (ev.target.matches("input, select, textarea") || document.querySelector("dialog[open]") || $("#ride").classList.contains("hidden")) return;
    const k = ev.key, map = { "+": "plus", "=": "plus", "-": "minus", "_": "minus", "[": "narrow", "]": "wider", w: "unit", W: "unit",
      PageDown: "next", PageUp: "prev", " ": "pause", s: "strict", S: "strict" };
    if (map[k]) { ev.preventDefault(); this.act(map[k]); }
  },

  // ---------------- every 0.25 s
  tick() {
    if (!app.user) return;
    const e = app.engine;
    if (e && !e.finished) {
      if (!app.dev.trainer || app.dev.trainer.state !== "ok") {
        // trainer gone: keep the clock but don't send; it reconnects by itself
        e.live.messages = ["trainer not connected"];
      } else e.tick();
    }
    this.updatePower(); this.updateStep(); graph.draw();
  },
  updatePower() {
    const e = app.engine, L = e ? e.live : null, d = app.dev;
    const pedals = d.pedals && d.pedals.fresh && d.pedals.state === "ok" ? d.pedals : null;
    const tr = d.trainer && d.trainer.state === "ok" ? d.trainer : null;
    const live = L && !e.finished;
    const avg = live ? L.pedalsAvg : pedals ? pedals.power : null;
    const cad = live ? L.cadence : pedals && pedals.cadence != null ? pedals.cadence : tr ? tr.cadence : null;
    const hr = live ? L.hr : d.hrm && d.hrm.state === "ok" && d.hrm.fresh ? d.hrm.bpm : null;
    $("#pw").textContent = fmt(avg); $("#cad").textContent = fmt(cad); $("#hr").textContent = fmt(hr);
    const pw = $("#pw"); pw.className = "";
    if (live && L.window && avg != null) pw.className = avg > L.window[1] ? "hi" : avg < L.window[0] ? "lo" : "in";
    const target = live ? L.target : (app.mode === ERG && !app.workout ? app.manualTarget : null);
    const trW = live ? L.trainer : tr && tr.fresh ? tr.power : null;
    const tgt = live && e.mode === SLOPE ? `grade <b>${fmt(e.grade, 1)} %</b>` : target != null ? `target <b>${fmt(target)} W</b>` : (live ? "free ride" : "");
    $("#sub1").innerHTML = `${tgt}${tgt ? " · " : ""}trainer <b>${fmt(trW)} W</b>`;
    const np = e ? (e.finished ? e.npRide.value : L.npRide) : null;
    $("#sub2").textContent = e ? (e.player ? `NP interval ${fmt(L.npLap)} W · NP ride ${fmt(np)} W` : `NP ride ${fmt(np)} W`) : "";
    $("#win").textContent = live && L.window ? L.windowLabel : (live ? "" : this.windowText());
    $("#ctl").textContent = live ? `${L.control}${L.offset != null && e.pm ? ` · match ${L.offset >= 0 ? "+" : ""}${fmt(L.offset, 1)} W` : ""}${L.txFailed ? ` · tx fail ${L.txFailed}` : ""}` : "";
    $("#msg").textContent = live ? L.messages.join(" · ") : "";
    $("#pause").textContent = e && e.paused ? "Resume" : "Pause";
    $("#pause").classList.toggle("on", !!(e && e.paused)); $("#strict").classList.toggle("on", !!(e && e.strict));
    const playing = !!(e && !e.finished && e.player);
    $("#prev").disabled = $("#next").disabled = !playing;
    $("#lgTr").classList.toggle("hidden", !app.data.settings.show_trainer);
  },
  windowText() {
    const w = app.user.window; return w.mode === "pct" ? `±${w.pct}%` : `±${w.w} W`;
  },
  updateStep() {
    const e = app.engine, p = e && e.player, w = app.workout, u = app.user;
    let name, left = "", frac = 0, color = "#4b8bf5", tip = "";
    if (p) {
      const s = p.step;
      if (p.finished) { name = "Workout done: free ride"; frac = 1; }
      else {
        const ww = p.watts(s), nx = p.nextStep, nw = nx && p.watts(nx);
        name = `${s.name}${ww ? ` · ${Math.round(ww[0])} W` : " · free"}${p.intensity !== 1 ? ` (${Math.round(p.intensity * 100)} %)` : ""}`;
        left = (p.left != null ? mmss(p.left) + " left" : "open: press Step ▶") + (nx ? `  ·  next ${nx.name}${nw ? " " + Math.round(nw[0]) + " W" : ""}` : "");
        frac = s.seconds ? Math.min(1, p.inStep / s.seconds) : 0;
        const z = ww ? zoneOf(ww[0], u.ftp, u.zones) : null;
        if (z != null) { color = ZONE_COLORS[z]; tip = ZONE_NAMES[z]; }
        if (s.note) left = s.note + "  ·  " + left;
      }
    } else if (w) {
      const s = w.steps[0], ww = stepWatts(s, u);
      name = `${w.name}: ${w.steps.length} steps, ${mmss(w.steps.reduce((a, s) => a + (s.seconds || 0), 0))} · first ${s.name}${ww ? " " + Math.round(ww[0]) + " W" : ""}`;
      left = "press Start";
    } else {
      name = e && !e.finished ? (e.mode === ERG ? `Manual ERG · ${fmt(e.manualTarget)} W` : e.mode) : `No workout: manual ERG at ${app.manualTarget} W`;
      left = e && !e.finished ? mmss(e.rideT) : "press Start";
      const z = zoneOf(e ? e.manualTarget : app.manualTarget, u.ftp, u.zones); if (z != null) { color = ZONE_COLORS[z]; tip = ZONE_NAMES[z]; }
      frac = e && !e.finished ? 1 : 0;
    }
    $("#stepName").textContent = name; $("#stepLeft").textContent = left;
    $("#stepFill").style.width = (frac * 100).toFixed(1) + "%"; $("#stepFill").style.background = color; $("#step").title = tip;
  },
  note(t) { alert(t); },
};

function download(name, data, type) {
  const url = URL.createObjectURL(new Blob([data], { type })), a = document.createElement("a");
  a.href = url; a.download = name; document.body.appendChild(a); a.click(); a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 5000);
}

// ====================================================================== graph (canvas)
const graph = {
  init() {
    this.c = $("#graph"); this.ctx = this.c.getContext("2d"); this.mouse = null;
    new ResizeObserver(() => this.resize()).observe($("#graphBox"));
    this.c.addEventListener("mousemove", e => { const r = this.c.getBoundingClientRect(); this.mouse = e.clientX - r.left; this.draw(); });
    this.c.addEventListener("mouseleave", () => { this.mouse = null; $("#tip").classList.add("hidden"); this.draw(); });
  },
  resize() {
    const b = $("#graphBox").getBoundingClientRect(), r = devicePixelRatio || 1;
    this.w = b.width; this.h = b.height; this.c.width = b.width * r; this.c.height = b.height * r;
    this.ctx.setTransform(r, 0, 0, r, 0, 0); this.draw();
  },
  draw() {
    if (!this.ctx || !app.user || !this.w) return;
    const ctx = this.ctx, W = this.w, H = this.h, u = app.user, e = app.engine;
    const L = 46, R = 12, T = 26, B = 24, pw = W - L - R, ph = H - T - B;
    ctx.clearRect(0, 0, W, H);
    const player = e && e.player ? e.player : app.workout ? new Player(app.workout, u) : null;
    const prof = player ? player.profile() : null;
    const hist = e ? e.history : [];
    let x0 = 0, x1;
    if (prof) x1 = prof[prof.length - 1][1];
    else { const t = e ? e.rideT : 0; x1 = Math.max(600, t + 30); x0 = Math.max(0, x1 - 1200); }
    const win = s => { const w = u.window; return w.mode === "pct" ? s * w.pct / 100 : w.w; };
    let ymax = 100;
    if (prof) for (const [, , t, lo, hi] of prof) if (t != null) ymax = Math.max(ymax, hi, t + win(t));
    for (const s of hist) if (s.x >= x0) ymax = Math.max(ymax, s.pedals || 0, app.data.settings.show_trainer ? s.trainer || 0 : 0);
    if (!prof && e) ymax = Math.max(ymax, (e.manualTarget || 0) * 1.2);
    ymax = Math.ceil(ymax * 1.15 / 50) * 50;
    const X = x => L + (x - x0) / (x1 - x0) * pw, Y = y => T + ph - y / ymax * ph;
    // grid
    ctx.font = "11px Segoe UI, system-ui, sans-serif"; ctx.fillStyle = "#9a9ca3"; ctx.strokeStyle = "#30333a"; ctx.lineWidth = 1;
    const gs = ymax > 600 ? 200 : ymax > 300 ? 100 : 50;
    ctx.textAlign = "right"; ctx.textBaseline = "middle";
    for (let y = 0; y <= ymax; y += gs) { ctx.beginPath(); ctx.moveTo(L, Y(y) + .5); ctx.lineTo(W - R, Y(y) + .5); ctx.stroke(); ctx.fillText(y, L - 6, Y(y)); }
    ctx.textAlign = "center"; ctx.textBaseline = "top";
    const span = x1 - x0, ts = span > 5400 ? 900 : span > 2400 ? 600 : span > 900 ? 300 : 60;
    for (let x = Math.ceil(x0 / ts) * ts; x <= x1; x += ts) ctx.fillText(mmss(x), X(x), H - B + 6);
    // workout blocks, coloured by zone: dim fill to the window, window band, connected target line
    if (prof) {
      const cur = e && e.player && !e.player.finished ? e.player.index : -1;
      prof.forEach(([a, b, t, lo, hi], i) => {
        if (t == null) { ctx.fillStyle = "#ffffff10"; ctx.fillRect(X(a), T, X(b) - X(a), ph); return; }
        const z = zoneOf(t, u.ftp, u.zones), col = ZONE_COLORS[z ?? 0];
        const step = player.w.steps[i], fileRange = hi - lo >= 2 && u.window.from_file !== false;
        let blo = fileRange ? lo : t - win(t), bhi = fileRange ? hi : t + win(t);
        if (i === cur && e.live.window) [blo, bhi] = e.live.window;
        const xa = X(a), xb = Math.max(X(b) - 1, xa + 1);
        ctx.fillStyle = col + "2a"; ctx.fillRect(xa, Y(blo), xb - xa, Y(0) - Y(blo));
        ctx.fillStyle = col + (i === cur ? "8c" : "6e"); ctx.fillRect(xa, Y(bhi), xb - xa, Y(blo) - Y(bhi));
      });
      ctx.strokeStyle = "#9aa0aa"; ctx.lineWidth = 1.5; ctx.setLineDash([6, 4]); ctx.beginPath();
      let started = false;
      for (const [a, b, t] of prof) {
        if (t == null) { started = false; continue; }
        if (!started) { ctx.moveTo(X(a), Y(t)); started = true; } else ctx.lineTo(X(a), Y(t));
        ctx.lineTo(X(b), Y(t));
      }
      ctx.stroke(); ctx.setLineDash([]);
    } else if (e && hist.length) {
      ctx.strokeStyle = "#9aa0aa"; ctx.lineWidth = 1.5; ctx.beginPath(); let on = false;
      for (const s of hist) { if (s.x < x0 || s.target == null) { on = false; continue; } on ? ctx.lineTo(X(s.x), Y(s.target)) : ctx.moveTo(X(s.x), Y(s.target)); on = true; }
      ctx.stroke();
    }
    // ridden power: 5 s average so the line reads smoothly
    const line = (key, color, width) => {
      ctx.strokeStyle = color; ctx.lineWidth = width; ctx.lineJoin = "round"; ctx.beginPath(); let on = false, buf = [];
      for (let i = 0; i < hist.length; i++) {
        const s = hist[i];
        if (s[key] == null) { on = false; buf = []; continue; }
        buf.push(s[key]); if (buf.length > 5) buf.shift();
        if (s.x < x0) continue;
        const v = buf.reduce((a, b) => a + b) / buf.length;
        if (on && i && Math.abs(s.x - hist[i - 1].x) > 3) on = false;   // step skipped: don't join
        on ? ctx.lineTo(X(s.x), Y(v)) : ctx.moveTo(X(s.x), Y(v)); on = true;
      }
      ctx.stroke();
    };
    if (app.data.settings.show_trainer) line("trainer", "#c9a36b", 1.5);
    line("pedals", "#ffffff", 2);
    // now
    if (e) { const x = X(e.graphX()); ctx.strokeStyle = "#ffffff55"; ctx.lineWidth = 1; ctx.beginPath(); ctx.moveTo(x + .5, T); ctx.lineTo(x + .5, T + ph); ctx.stroke(); }
    // hover: crosshair + values
    const tip = $("#tip");
    if (this.mouse != null && this.mouse >= L && this.mouse <= W - R) {
      const xv = x0 + (this.mouse - L) / pw * (x1 - x0);
      ctx.strokeStyle = "#ffffff40"; ctx.setLineDash([3, 3]); ctx.beginPath(); ctx.moveTo(this.mouse + .5, T); ctx.lineTo(this.mouse + .5, T + ph); ctx.stroke(); ctx.setLineDash([]);
      let near = null; for (const s of hist) if (!near || Math.abs(s.x - xv) < Math.abs(near.x - xv)) near = s;
      if (near && Math.abs(near.x - xv) > 5) near = null;
      const st = prof ? prof.findIndex(([a, b]) => xv >= a && xv < b) : -1;
      const lines = [`<b>${mmss(xv)}</b>`];
      if (st >= 0) { const s = player.w.steps[st], tw = prof[st][2]; lines.push(`${esc(s.name)}${tw != null ? ` · ${Math.round(tw)} W` : ""}`); }
      if (near) {
        lines.push(`Pedals ${fmt(near.pedals)} W · Trainer ${fmt(near.trainer)} W`);
        lines.push(`${fmt(near.cadence)} rpm · ${fmt(near.hr)} bpm`);
      }
      tip.innerHTML = lines.join("<br>"); tip.classList.remove("hidden");
      const tx = this.mouse + 14 + tip.offsetWidth > W ? this.mouse - 14 - tip.offsetWidth : this.mouse + 14;
      tip.style.left = tx + "px"; tip.style.top = (T + 6) + "px";
    }
  },
};

ui.init();
