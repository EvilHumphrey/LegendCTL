// Talks to a ZD Ultimate Legend over WebHID.
//
// #send() is the only place that sends anything. It refuses every message that
// isn't one of the READS or WRITES below, so nothing here can reset, calibrate
// or switch profiles on the controller.

export const DEVICE_FILTER = Object.freeze({ vendorId: 0x413d, productId: 0x2104, usagePage: 0xff7a });
const FRAME = 64;
const READ = 0x50;
const WRITE = 0x51;
const TIMEOUT = 1000;
const PROBE_TIMEOUT = 500;
const SEND_TIMEOUT = 2000;
const SEND_SLOW = 250;
const ATTEMPTS = 3;
const RETRY_DELAY = 20;
// The controller can drop a setting that arrives too soon after another one.
const SETTLE = 100;

const CATEGORY = Object.freeze({
  info: 0x01, button: 0x02, paddle: 0x05, curve3: 0x06, inversion: 0x07, deadzones: 0x09, triggers: 0x0a,
  vibration: 0x0c, step: 0x0d, lighting: 0x10, polling: 0x11, curve8: 0x86,
});
const READS = Object.freeze(['info', 'button', 'curve3', 'inversion', 'deadzones', 'triggers', 'vibration', 'step', 'lighting', 'polling', 'curve8']);
const WRITES = Object.freeze(['button', 'paddle', 'curve3', 'inversion', 'deadzones', 'triggers', 'vibration', 'step', 'lighting', 'polling', 'curve8']);
const ALLOWED = new Set([...READS.map(n => READ << 8 | CATEGORY[n]), ...WRITES.map(n => WRITE << 8 | CATEGORY[n])]);

export const SLOTS = ['Up', 'Right', 'Down', 'Left', 'A', 'B', 'X', 'Y', 'LB', 'RB', 'LT', 'RT', 'Back', 'Start', 'LS', 'RS'];
export const TARGETS = ['LS', 'RS', 'Up', 'Right', 'Down', 'Left', 'A', 'B', 'X', 'Y', 'LB', 'RB', 'LT', 'RT', 'Back', 'Start']; // from 0x09
export const PADDLES = ['M1', 'M2', 'M3', 'M4', 'LM', 'RM', 'LK', 'RK'];
export const ZONES = ['Home light', 'Left light', 'Right light'];
export const RATES = [250, 500, 1000, 2000, 4000, 8000];
export const LIGHT_MODES = ['Off', 'Always on', 'Breath', 'Fade', 'Flow'];
export const RUMBLE_MODES = ['Native', 'Stereo resonance', 'Trigger vibration'];
export const TRAVEL = ['Long', 'Short'];
export const NOTHING = 'Nothing';
const SIDES = ['left', 'right'];

const percents = (...v) => v.every(n => n <= 100);
const pairs = (r, from, count) => Array.from({ length: count }, (_, i) => ({ x: r[from + i * 2], y: r[from + i * 2 + 1] }));

// Each decoder takes the 64-byte reply (report ID already removed) and returns
// null when the bytes don't make sense, so the page can say so instead of guessing.
export const decode = {
  info: r => {
    const minor = r[8] * 10 + r[9];
    return { firmware: `${r[7]}.${String(minor).padStart(2, "0")}` };
  },
  // The wireless rates ride along so that changing the USB rate leaves them alone.
  polling: r => RATES[r[6] - 1] ? { usb: RATES[r[6] - 1], wireless: [r[7], r[8]] } : null,
  step: r => r[6] || null,
  deadzones: r => percents(r[6], r[7], r[8], r[9])
    ? { left: { center: r[6], outer: r[8] }, right: { center: r[7], outer: r[9] } } : null,
  curve8: r => {
    const p = pairs(r, 7, 8);
    return p.every((q, i) => percents(q.x, q.y) && (!i || (q.x >= p[i - 1].x && q.y >= p[i - 1].y))) ? p : null;
  },
  curve3: r => {
    const left = pairs(r, 6, 3), right = pairs(r, 12, 3);
    return [...left, ...right].every(q => percents(q.x, q.y)) ? { left, right } : null;
  },
  inversion: r => [6, 7, 8, 9].every(i => r[i] <= 1)
    ? { left: { x: !!r[6], y: !!r[7] }, right: { x: !!r[8], y: !!r[9] } } : null,
  triggers: r => percents(r[6], r[7], r[8], r[9]) && r[6] <= r[9] && r[7] <= r[8] && r[10] <= 1 && r[11] <= 1
    ? { left: { min: r[6], max: r[9], travel: TRAVEL[r[10]] }, right: { min: r[7], max: r[8], travel: TRAVEL[r[11]] } } : null,
  vibration: r => percents(r[6], r[7], r[8], r[9]) && r[10] < RUMBLE_MODES.length
    ? { leftGrip: r[6], rightGrip: r[7], leftTrigger: r[8], rightTrigger: r[9], mode: RUMBLE_MODES[r[10]] } : null,
  lighting: r => r[8] < LIGHT_MODES.length
    ? { on: !!r[7], mode: LIGHT_MODES[r[8]], brightness: r[9], color: [r[10], r[11], r[12]] } : null,
  // Anything but one plain controller button is kept as it is, so it's never mistaken for one.
  button: r => r[7] === 1 && r[8] === 0 ? TARGETS[r[9] - 0x09] ?? null : { other: [r[7], r[8], r[9]] },
};

// Bytes in an input or output report, or 0 if the browser doesn't say.
const reportBytes = report => (report?.items ?? []).reduce((n, i) => n + i.reportSize * i.reportCount, 0) / 8;

export function pickInterface(devices) {
  return devices.find(d => d.vendorId === DEVICE_FILTER.vendorId && d.productId === DEVICE_FILTER.productId &&
    d.collections.some(c => c.usagePage === DEVICE_FILTER.usagePage &&
      c.outputReports?.some(r => r.reportId === 0 && reportBytes(r) === FRAME))) ?? null;
}

const int = (v, lo, hi, what) => {
  if (!Number.isInteger(v) || v < lo || v > hi) throw new RangeError(`${what} must be a whole number from ${lo} to ${hi}.`);
  return v;
};
const percent = (v, what) => int(v, 0, 100, what);
const flag = (v, what) => { if (typeof v !== 'boolean') throw new TypeError(`${what} must be on or off.`); return v ? 1 : 0; };
const choice = (list, v, what) => { const i = list.indexOf(v); if (i < 0) throw new RangeError(`${what} can’t be ${v}.`); return i; };
const target = v => 0x09 + choice(TARGETS, v, 'A button');

function frame(verb, name, body = []) {
  const f = new Uint8Array(FRAME);
  f.set([0x10, 0x55, 0xaa, verb, CATEGORY[name], 0]);
  for (const [i, v] of Object.entries(body)) f[6 + +i] = v; // Body positions that aren't given stay zero.
  return f;
}

// One entry per message the controller understands. `read` says how to look the
// value up again, `write` turns a checked value into the messages that set it.
const joint = (name, side) => () => ({ name, pick: v => v[side] });
function curveFrame(points, i) {
  if (points.length !== 8 && points.length !== 3) throw new RangeError('A curve needs 8 or 3 points.');
  for (const [n, p] of points.entries()) { // entries() doesn't skip missing points.
    if (!p) throw new RangeError('A curve point is missing.');
    percent(p.x, 'A curve point'); percent(p.y, 'A curve point');
    if (points.length === 8 && n && (p.x < points[n - 1].x || p.y < points[n - 1].y)) throw new RangeError('A curve can’t go backwards.');
  }
  return [frame(WRITE, points.length === 8 ? 'curve8' : 'curve3', [i, ...points.flatMap(p => [p.x, p.y])])];
}
function triggerFrame(t, i) {
  percent(t.min, 'Trigger start'); percent(t.max, 'Trigger end');
  if (t.min > t.max) throw new RangeError('A trigger can’t start after it ends.');
  return [frame(WRITE, 'triggers', [i, t.min, t.max, choice(TRAVEL, t.travel, 'Trigger travel')])];
}
function paddleFrames(v, i) {
  if (v === NOTHING) return [frame(WRITE, 'paddle', { 1: i, 2: 0, 8: 2, 41: i })];
  const t = target(v);
  return [frame(WRITE, 'paddle', { 1: i, 2: 0, 3: t, 5: 10, 7: 10, 41: i, 42: t, 50: 10 }), frame(WRITE, 'paddle', { 1: i, 2: 1, 38: 1, 41: i })];
}

// In the order the PC app sends them, which has been tested on real controllers.
export const FIELDS = new Map([
  ['polling', { read: () => ({ name: 'polling' }), write: v => [frame(WRITE, 'polling', [choice(RATES, v.usb, 'Polling rate') + 1, ...[0, 1].map(n => int(v.wireless[n], 0, 255, 'A wireless rate'))])] }],
  ...PADDLES.map((p, i) => [`paddle.${p}`, { write: v => paddleFrames(v, i) }]),
  ['vibration', { read: () => ({ name: 'vibration' }), write: v => [frame(WRITE, 'vibration', [
    ...[v.leftGrip, v.rightGrip, v.leftTrigger, v.rightTrigger].map(n => percent(n, 'Rumble')), choice(RUMBLE_MODES, v.mode, 'Rumble type')])] }],
  ['deadzones', { read: () => ({ name: 'deadzones' }), write: v => [frame(WRITE, 'deadzones',
    [v.left.center, v.right.center, v.left.outer, v.right.outer].map(n => percent(n, 'Deadzone')))] }],
  ...SIDES.map((side, i) => [`inversion.${side}`, { read: joint('inversion', side), write: v => [frame(WRITE, 'inversion', [i, flag(v.x, 'Inversion'), flag(v.y, 'Inversion')])] }]),
  ...SIDES.map((side, i) => [`curve.${side}`, { read: v => v.length === 8 ? { name: 'curve8', selector: i } : joint('curve3', side)(), write: v => curveFrame(v, i) }]),
  ...SIDES.map((side, i) => [`trigger.${side}`, { read: joint('triggers', side), write: v => triggerFrame(v, i) }]),
  ...SLOTS.map((name, i) => [`button.${name}`, { read: () => ({ name: 'button', selector: i + 1 }), write: v => [frame(WRITE, 'button', [i + 1, 1, 0, target(v), 0])] }]),
  ...ZONES.map((_, i) => [`light.${i}`, { read: () => ({ name: 'lighting', selector: i }), write: v => [frame(WRITE, 'lighting',
    [i, flag(v.on, 'A light'), choice(LIGHT_MODES, v.mode, 'Light effect'), int(v.brightness, 0, 255, 'Brightness'), ...[0, 1, 2].map(n => int(v.color[n], 0, 255, 'Color'))])] }]),
  // The controller expects the step size twice.
  ['step', { read: () => ({ name: 'step' }), write: v => [frame(WRITE, 'step', { 0: int(v, 1, 255, 'Step size'), 23: v })] }],
]);

export const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);
export const changes = (from, to) => [...FIELDS.keys()].filter(k => to[k] !== undefined && to[k] !== null && !same(from[k], to[k]));

// Calls check(a, b, c) on every matching number, word or switch inside three same-shaped values.
function everyPart(a, b, c, check) {
  if (a === null || typeof a !== 'object') return check(a, b, c);
  const keys = Object.keys(a);
  return [b, c].every(o => o !== null && typeof o === 'object' && Object.keys(o).length === keys.length && keys.every(k => k in o)) &&
    keys.every(k => everyPart(a[k], b[k], c[k], check));
}
// True if `now` only differs from `from` in the parts `to` meant to change.
const undisturbed = (from, to, now) => everyPart(from, to, now, (f, t, n) => n === f || n === t);
// `now`, with just the parts that went from `from` to `to` put back.
export function putBack(from, to, now) {
  if ([from, to, now].some(v => v === null || typeof v !== 'object')) return from !== to ? from : now;
  const out = Array.isArray(now) ? [] : {};
  for (const k of Object.keys(now)) out[k] = putBack(from[k], to[k], now[k]);
  return out;
}

const wait = ms => new Promise(r => setTimeout(r, ms));
const GONE = 'The controller stopped accepting messages. Unplug it and plug it back in.';

// What we know about each physical connection, however many Controllers use it.
// A connection that was lost stays lost: only plugging in again makes a new one.
const links = new WeakMap();
const linkOf = device => { if (!links.has(device)) links.set(device, { lost: false, curve8: false, owed: new Map() }); return links.get(device); };

export class Controller {
  #device;
  #link;
  #queue = Promise.resolve();
  #retired = false;
  #onStuck;
  stats = { sent: 0, missed: 0, retried: 0, slowest: 0 };

  // `onStuck(true)` is called when a message is taking too long to go out, well before
  // giving up on it, and `onStuck(false)` if it goes out after all.
  constructor(device, onStuck = () => {}) { this.#device = device; this.#link = linkOf(device); this.#onStuck = onStuck; }

  async open() {
    if (this.#link.lost) throw new Error(GONE);
    if (!this.#device.opened) await this.#device.open();
  }
  async close() { if (this.#device.opened) await this.#device.close(); }
  // Unplugged or stuck: nothing is sent over this connection again.
  drop() { this.#link.lost = true; }
  // Replaced by a newer Controller for the same connection.
  retire() { this.#retired = true; }
  get usable() { return !this.#link.lost && !this.#retired && this.#device.opened; }
  #mustBeUsable() { if (!this.usable) throw new Error(GONE); }

  async #send(message) {
    if (message.length !== FRAME || message[0] !== 0x10 || message[1] !== 0x55 || message[2] !== 0xaa ||
      message[5] !== 0 || !ALLOWED.has(message[3] << 8 | message[4])) throw new Error('Refused to send an unknown message.');
    this.#mustBeUsable();
    let timer, isSlow = false;
    const slow = setTimeout(() => { isSlow = true; this.#onStuck(true); }, SEND_SLOW);
    const late = new Promise((_, no) => { timer = setTimeout(() => { this.drop(); no(new Error(GONE)); }, SEND_TIMEOUT); });
    try { await Promise.race([this.#device.sendReport(0, message), late]); } finally {
      clearTimeout(timer);
      clearTimeout(slow);
      if (isSlow && !this.#link.lost) this.#onStuck(false);
    }
    this.#mustBeUsable();
  }

  // One message at a time: the controller has a single reply channel.
  #next(job) {
    const run = this.#queue.then(job);
    this.#queue = run.catch(() => {});
    return run;
  }

  // Asks once and returns the answer, or null if none came in time.
  //
  // Answers don't say which question they belong to. If earlier copies of this
  // question went unanswered, their answers may still turn up, late and in any
  // order. So with n of those about, a value needs n + 1 answers that agree.
  #ask(name, selector, timeout) {
    return this.#next(async () => {
      const id = `${name}/${selector}`, { owed } = this.#link, stale = owed.get(id) ?? 0;
      const answers = [];
      let wake;
      const onReport = ({ reportId, data }) => {
        const r = new Uint8Array(data.buffer, data.byteOffset, data.byteLength);
        if (reportId !== 0 || r.length < FRAME) return;
        if (r[0] !== 0x30 || r[1] !== 0x55 || r[2] !== 0xaa || r[3] !== 0xd0 || r[4] !== CATEGORY[name]) return;
        if (selector !== null && r[6] !== selector) return;
        owed.set(id, Math.max(0, owed.get(id) - 1));
        answers.push(r.slice());
        wake?.(true);
      };
      this.#device.addEventListener('inputreport', onReport);
      try {
        for (let asked = 0; asked < 2 * stale + 2; asked++) {
          const started = performance.now();
          let timer;
          const reply = new Promise(r => { wake = r; });
          this.stats.sent++;
          owed.set(id, (owed.get(id) ?? 0) + 1);
          try {
            await this.#send(frame(READ, name, [selector ?? 0]));
            timer = setTimeout(wake, timeout, false);
            const answered = await reply;
            this.#mustBeUsable();
            if (!answered) { this.stats.missed++; return null; }
            this.stats.slowest = Math.max(this.stats.slowest, performance.now() - started);
            const read = answers.map(r => JSON.stringify(decode[name](r)));
            const agreed = read.findIndex(v => read.filter(w => w === v).length > stale);
            if (agreed >= 0) return answers[agreed];
          } finally { clearTimeout(timer); }
        }
        return null;
      } finally { this.#device.removeEventListener('inputreport', onReport); }
    });
  }

  async #read(name, selector = null, { attempts = ATTEMPTS, timeout = TIMEOUT } = {}) {
    for (let i = 0; i < attempts; i++) {
      if (i) { this.stats.retried++; await wait(RETRY_DELAY); }
      const r = await this.#ask(name, selector, timeout);
      const value = r && decode[name](r);
      if (value !== null) return value;
    }
    return null;
  }

  async #look(key, like) {
    const { name, selector = null, pick = v => v } = FIELDS.get(key).read(like);
    if (name === 'curve3' && this.#link.curve8) return null; // Read before we knew it has 8-point curves.
    const v = await this.#read(name, selector);
    return v === null ? null : pick(v);
  }

  // Everything the page shows. Returns null if the controller answers nothing.
  // `s` fills up along the way, so what was read isn't lost if the rest fails.
  async readAll(progress = () => {}, s = {}) {
    const total = 14 + SLOTS.length;
    let done = 0;
    const step = async p => { const v = await p; progress(++done / total); return v; };
    const sides = (key, v) => SIDES.forEach(side => { s[`${key}.${side}`] = v?.[side] ?? null; });
    s.polling = await step(this.#read('polling'));
    s.step = await step(this.#read('step', null, s.polling === null ? { attempts: 1 } : undefined));
    s.deadzones = await step(this.#read('deadzones', null, s.step === null ? { attempts: 1 } : undefined));
    if (s.polling === null && s.step === null && s.deadzones === null) return null;
    s.info = await step(this.#read('info', null, { attempts: 1 }));
    sides('inversion', await step(this.#read('inversion')));
    sides('trigger', await step(this.#read('triggers')));
    s.vibration = await step(this.#read('vibration'));
    const left = await step(this.#read('curve8', 0, { attempts: 2, timeout: PROBE_TIMEOUT }));
    if (left) this.#link.curve8 = true;
    if (this.#link.curve8) s['curve.left'] = left;
    const right = await step(this.#link.curve8 ? this.#read('curve8', 1) : null);
    // Firmware with 8-point curves can miss an answer. That doesn't make it firmware without them.
    const old = await step(this.#link.curve8 ? null : this.#read('curve3'));
    sides('curve', this.#link.curve8 ? { left, right } : old);
    for (let z = 0; z < ZONES.length; z++) s[`light.${z}`] = await step(this.#read('lighting', z));
    for (const [i, name] of SLOTS.entries()) s[`button.${name}`] = await step(this.#read('button', i + 1));
    progress(1);
    return s;
  }

  // Changes the settings that differ between `from` (what the page last read)
  // and `to`. Throws, or returns with no results, only if nothing was sent.
  //
  // A setting is only sent while it still has its `from` value. If any part that
  // wasn't being changed turns out different, everything after it is left alone.
  //
  // `alone` is asked right before every change, and must say whether this is the
  // only controller plugged in.
  //
  // Returns { stopped, key, results, settings }. Each result is one of:
  //   saved     read back from the controller with the new value
  //   sent      sent, and the controller has no way to report it back
  //   different read back, but with another value
  //   unsure    sent, but it couldn't be confirmed
  //   unsent    never sent
  async apply(from, to, progress = () => {}, alone = async () => true) {
    const tell = (...a) => { try { progress(...a); } catch { /* Drawing trouble must not affect the controller. */ } };
    const keys = changes(from, to), results = {};
    const messages = new Map(keys.map(k => [k, FIELDS.get(k).write(to[k])]));
    const readable = k => !!FIELDS.get(k).read;
    for (const k of keys.filter(readable)) {
      const now = await this.#look(k, to[k]);
      if (now === null || !same(now, from[k])) return { stopped: now === null ? 'unreadable' : 'moved', key: k, results, settings: null };
    }

    let stopped = null, key;
    for (const [i, k] of keys.entries()) {
      tell(i, keys.length);
      results[k] = { status: 'unsent' };
      if (stopped) continue;
      try {
        for (let attempt = 0; attempt < ATTEMPTS; attempt++) {
          if (readable(k)) {
            // Look again right before sending: something may have changed since the last look.
            const now = await this.#look(k, to[k]);
            if (attempt && now !== null && same(now, to[k])) { results[k] = { status: 'saved' }; break; }
            if (now === null || !(attempt ? undisturbed(from[k], to[k], now) : same(now, from[k]))) {
              stopped = now === null ? 'unreadable' : 'moved';
              key = k;
              break;
            }
          }
          await wait(SETTLE);
          let sent = true;
          try {
            for (const m of messages.get(k)) {
              if (!await alone()) { stopped = 'crowded'; break; }
              this.#mustBeUsable();
              results[k] = { status: 'unsure' };
              await this.#next(() => this.#send(m));
            }
          } catch (e) {
            // The browser reported a failed send. It may have arrived anyway, so look before trying again.
            if (!this.usable) throw e;
            sent = false;
          }
          await wait(SETTLE);
          if (stopped) break;
          if (!readable(k)) {
            if (sent) { results[k] = { status: 'sent' }; break; }
            continue;
          }
          const now = await this.#look(k, to[k]);
          if (now === null) break;
          results[k] = { status: same(now, to[k]) ? 'saved' : 'different' };
          if (results[k].status === 'saved') break;
        }
      } catch { stopped = 'lost'; }
    }
    tell(keys.length, keys.length);

    // One last look at everything, in case a later change disturbed an earlier one.
    let settings = null;
    const seen = {};
    if (stopped !== 'lost') try { settings = await this.readAll(undefined, seen); } catch { stopped = 'lost'; }
    for (const k of keys.filter(readable)) {
      const { status } = results[k], now = seen[k];
      if (status === 'unsent' || now === undefined) continue;
      const match = now !== null && same(now, to[k]);
      // Two looks that disagree prove nothing, so only call it saved if none said otherwise.
      results[k] = { status: now === null || (match && status === 'different') ? 'unsure' : match ? 'saved' : 'different' };
    }
    return { stopped, key, results, settings };
  }
}
