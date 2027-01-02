// Talks to a ZD Ultimate Legend over WebHID.
//
// #send() is the only place that sends anything. It refuses every message that
// isn't one of the READS or WRITES below, so nothing here can reset or calibrate
// the controller.

export const VERSION = 10; // The same as in app.js, which explains it.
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
// After a change the controller ignores messages for a moment: on one with firmware 1.24, 9 of 10 questions
// sent 100 ms after one got no answer, and none of 50 sent after 130 ms or more.
const SETTLE = 150;

const CATEGORY = Object.freeze({
  info: 0x01, button: 0x02, paddle: 0x05, curve3: 0x06, inversion: 0x07, swap: 0x08, deadzones: 0x09, triggers: 0x0a, motion: 0x0b,
  vibration: 0x0c, step: 0x0d, turbo: 0x0e, sleep: 0x0f, lighting: 0x10, polling: 0x11, loop: 0x12, curve8: 0x86,
});
const READS = Object.freeze(Object.keys(CATEGORY));
// Writing `info` switches the controller to another of its profiles.
const WRITES = Object.freeze(['info', 'button', 'paddle', 'loop', 'curve3', 'inversion', 'deadzones', 'triggers', 'vibration', 'step', 'lighting', 'polling', 'curve8']);
const ALLOWED = new Set([...READS.map(n => READ << 8 | CATEGORY[n]), ...WRITES.map(n => WRITE << 8 | CATEGORY[n])]);

export const PROFILES = 4; // Kept on the controller itself.
export const SLOTS = ['Up', 'Right', 'Down', 'Left', 'A', 'B', 'X', 'Y', 'LB', 'RB', 'Back', 'Start', 'LS', 'RS', 'LT', 'RT']; // from 1
export const TARGETS = ['LT', 'RT', 'Up', 'Right', 'Down', 'Left', 'A', 'B', 'X', 'Y', 'LB', 'RB', 'Back', 'Start', 'LS', 'RS']; // from 0x09
export const PADDLES = ['M1', 'M2', 'M3', 'M4', 'LM', 'RM', 'LK', 'RK'];
export const ZONES = ['Home light', 'Left light', 'Right light'];
export const RATES = [250, 500, 1000, 2000, 4000, 8000];
export const LIGHT_MODES = ['Off', 'Always on', 'Breath', 'Fade', 'Flow'];
export const RUMBLE_MODES = ['Native', 'Stereo resonance', 'Trigger vibration'];
export const TRAVEL = ['Long', 'Short'];
export const NOTHING = 'Nothing';
export const FRONT = { 'Change lights': 0x28, 'Switch screenshot': 0x29 }; // What M3 and M4 do from the factory.
const PRESS = 10;
const MAX_STEPS = 32;
const SIDES = ['left', 'right'];

const percents = (...v) => v.every(n => n <= 100);
const pairs = (r, from, count) => Array.from({ length: count }, (_, i) => ({ x: r[from + i * 2], y: r[from + i * 2 + 1] }));

// Each decoder takes the 64-byte reply (report ID already removed) and returns
// null when the bytes don't make sense, so the page can say so instead of guessing.
export const decode = {
  info: r => {
    const minor = r[8] * 10 + r[9];
    return { firmware: `${r[7]}.${String(minor).padStart(2, "0")}`, profile: r[5] < PROFILES ? r[5] : null };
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
  button: r => mapping(r[7], r[8], r[9]),
  // One step of what an extra button does. `cycle` is the time until the next step, or until it starts over.
  paddle: r => r[13] <= 1 ? { step: { key: r[8], hold: r[9] << 8 | r[10], cycle: r[11] << 8 | r[12], keyboard: !!r[13] }, last: !!r[14] } : null,
  loop: r => r[7] <= 1 && r[8] <= 1 ? { click: !!r[7], loop: !!r[8] } : null,
  // These are only shown. They're set in the ZD app.
  turbo: r => ['Off', 'Semi-automatic', 'Automatic'][r[7]] ?? null,
  swap: r => ['Off', 'Left stick and D-pad', 'Right stick and D-pad', 'Left and right stick'][r[6]] ?? null,
  motion: r => ['Off', 'Moves the left stick', 'Moves the right stick'][r[6]] ?? null,
  sleep: r => ['', 'After 15 minutes', 'After 60 minutes', 'Never'][r[6]] || null,
};

// What a button does, from its three stored numbers. Saved profiles go through this too, so each
// mapping only has one form. Null for a kind we don't know, because we couldn't put that back.
export const mapping = (kind, second, first) => ![1, 2, 3].includes(kind) ? null : kind === 1 && second === 0 && TARGETS[first - 0x09] || { other: [kind, second, first] };

// USB keyboard codes, for buttons that type.
const KEYS = new Map([...'ABCDEFGHIJKLMNOPQRSTUVWXYZ1234567890'].map((c, i) => [4 + i, c]));
for (const [from, names] of [[0x28, 'Enter Esc Backspace Tab Space - = [ ] \\ # ; \' ` , . / Caps F1 F2 F3 F4 F5 F6 F7 F8 F9 F10 F11 F12 Print Scroll Pause Insert Home PgUp Delete End PgDn Right Left Down Up NumLock Num/ Num* Num- Num+ NumEnter Num1 Num2 Num3 Num4 Num5 Num6 Num7 Num8 Num9 Num0 Num.'],
  [0x65, 'Menu'], [0xe0, 'Ctrl Shift Alt Win RightCtrl RightShift RightAlt RightWin']]) names.split(' ').forEach((n, i) => KEYS.set(from + i, n));
const MOVES = ['', ...['Left', 'Right'].flatMap(s => ['left', 'right', 'up', 'down'].map(m => `${s} stick ${m}`))];
const front = code => Object.keys(FRONT).find(n => FRONT[n] === code);
const keyName = (code, keyboard) => (keyboard ? KEYS.has(code) && `${KEYS.get(code)} key` : TARGETS[code - 0x09] ?? front(code) ?? MOVES[code]) || `button code ${code}`;

// What an extra button is set to, if it's one plain controller button: its name, and the two times stored with
// it. They do nothing outside a macro (tried on firmware 1.24): it's pressed for as long as the extra button is
// held. Returns null for anything else, like a macro.
export function plain({ steps, click, loop }) {
  if (!steps.length) return { target: NOTHING, hold: 0, gap: 0 };
  const [s] = steps, target = TARGETS[s.key - 0x09] ?? front(s.key);
  return steps.length === 1 && !s.keyboard && !click && !loop && target && s.cycle >= s.hold ? { target, hold: s.hold, gap: s.cycle - s.hold } : null;
}
export const bind = ({ target: t, hold = PRESS, gap = 0 }) => ({ steps: t === NOTHING ? [] : [{ key: FRONT[t] ?? target(t), hold, cycle: hold + gap, keyboard: false }], click: false, loop: false });

// A button that does something this page can't set, in words.
export function describe(v) {
  if (v.other) {
    const [kind, second, first] = v.other, names = [second, first].filter(Boolean).map(c => keyName(c, kind === 2));
    return kind === 3 ? 'A macro' : [1, 2].includes(kind) ? names.join(' + ') || NOTHING : 'Something else';
  }
  const steps = v.steps.map((s, i) => {
    const wait = s.cycle - s.hold, last = i === v.steps.length - 1;
    return `${keyName(s.key, s.keyboard)} for ${s.hold} ms` + (last ? '' : wait > 0 ? `, wait ${wait} ms` : wait < 0 ? `, and after ${s.cycle} ms also` : '') ;
  });
  // With `click` it plays only while the button is held (tried on firmware 1.24).
  const plays = v.loop ? v.click ? ' It repeats while you hold the button.' : ' One press starts repeating it, and the next one stops it.' :
    v.click ? ' It plays only while you hold the button.' : v.steps.length > 1 ? ' One press plays all of it.' : '';
  return `${v.steps.length > 1 ? 'Macro: ' : ''}${steps.join(', ')}.${plays}`;
}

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

function frame(verb, name, body = [], profile = 0) {
  const f = new Uint8Array(FRAME);
  f.set([0x10, 0x55, 0xaa, verb, CATEGORY[name], profile]);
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
// Writing the first step clears the steps after it, so they have to go in order.
function paddleFrames({ steps, click, loop }, i) {
  if (!Array.isArray(steps) || steps.length > MAX_STEPS) throw new RangeError(`A macro can have up to ${MAX_STEPS} steps.`);
  const [s] = steps, mode = frame(WRITE, 'loop', [i, flag(click, 'How it starts'), flag(loop, 'Repeating')]);
  if (!s) return [frame(WRITE, 'paddle', { 1: i, 2: 0, 8: 2, 41: i }), mode];
  const time = v => { int(v, 0, 65535, 'A time'); return [v >> 8, v & 255]; };
  const all = steps.map((s, n) => [flag(s.keyboard, 'A keyboard key') , i, n, int(s.key, 1, 255, 'A button code'), ...time(s.hold), ...time(s.cycle)]);
  // One step goes out the way the PC app sends it, and more than one the way ZD's web app does.
  if (all.length === 1) return [frame(WRITE, 'paddle', { ...all[0], 41: i, 42: s.key, 50: s.hold & 255 }), frame(WRITE, 'paddle', { 1: i, 2: 1, 38: 1, 41: i }), mode];
  return [...all.map((b, n) => frame(WRITE, 'paddle', [...b, n === all.length - 1 ? 1 : 0, 2])), mode];
}
function buttonFrame(v, i) {
  const [kind, second, first] = v?.other ?? [1, 0, target(v)];
  return [frame(WRITE, 'button', [i + 1, int(kind, 1, 3, 'A kind of button'), int(second, 0, 255, 'A button code'), int(first, 0, 255, 'A button code'), 0])];
}

// In the order the PC app sends them, which has been tested on real controllers.
export const FIELDS = new Map([
  ['polling', { read: () => ({ name: 'polling' }), write: v => [frame(WRITE, 'polling', [choice(RATES, v.usb, 'Polling rate') + 1, ...[0, 1].map(n => int(v.wireless[n], 0, 255, 'A wireless rate'))])] }],
  // `whole`: one thing, so parts of an old and a new one never mix. `several`: takes more than one
  // message, so a failed try can leave it half done.
  ...PADDLES.map((p, i) => [`paddle.${p}`, { whole: true, several: true, read: () => ({ name: 'paddle', selector: i }), write: v => paddleFrames(v, i) }]),
  ['vibration', { read: () => ({ name: 'vibration' }), write: v => [frame(WRITE, 'vibration', [
    ...[v.leftGrip, v.rightGrip, v.leftTrigger, v.rightTrigger].map(n => percent(n, 'Rumble')), choice(RUMBLE_MODES, v.mode, 'Rumble type')])] }],
  ['deadzones', { read: () => ({ name: 'deadzones' }), write: v => [frame(WRITE, 'deadzones',
    [v.left.center, v.right.center, v.left.outer, v.right.outer].map(n => percent(n, 'Deadzone')))] }],
  ...SIDES.map((side, i) => [`inversion.${side}`, { read: joint('inversion', side), write: v => [frame(WRITE, 'inversion', [i, flag(v.x, 'Inversion'), flag(v.y, 'Inversion')])] }]),
  ...SIDES.map((side, i) => [`curve.${side}`, { whole: true, read: v => v.length === 8 ? { name: 'curve8', selector: i } : joint('curve3', side)(), write: v => curveFrame(v, i) }]),
  ...SIDES.map((side, i) => [`trigger.${side}`, { read: joint('triggers', side), write: v => triggerFrame(v, i) }]),
  ...SLOTS.map((name, i) => [`button.${name}`, { whole: true, read: () => ({ name: 'button', selector: i + 1 }), write: v => buttonFrame(v, i) }]),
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
// Whether `now` is what one try at a change can leave behind, if it started from `from` and sent
// `tried` of its `total` messages.
const undisturbed = (key, from, to, now, tried, total) => {
  const { whole, several } = FIELDS.get(key);
  if (!whole) return everyPart(from, to, now, (f, t, n) => n === f || n === t);
  return same(now, from) || same(now, to) || !!several && halfDone(from, to, now, tried, tried === total);
};
// An extra button after only some of its messages arrived: no more of the new steps than were sent, and
// it starts and repeats the old way, or the new way if that message (the last) was sent too. Anything
// else was set by someone else.
const halfDone = (from, to, now, tried, all) => now.steps.length > 0 && now.steps.length <= tried && same(now.steps, to.steps.slice(0, now.steps.length)) &&
  [from, ...(all ? [to] : [])].some(v => now.click === v.click && now.loop === v.loop);
// `now`, with just the parts that went from `from` to `to` put back.
export const putBackField = (key, from, to, now) => FIELDS.get(key).whole ? (same(from, to) ? now : from) : putBack(from, to, now);
// Half of a color is another color, and it takes both `on` and `mode` to turn a light effect on.
const TOGETHER = { color: ['color'], on: ['on', 'mode'], mode: ['on', 'mode'] };
export function putBack(from, to, now) {
  if ([from, to, now].some(v => v === null || typeof v !== 'object')) return from !== to ? from : now;
  const out = Array.isArray(now) ? [] : {};
  for (const k of Object.keys(now)) out[k] = !TOGETHER[k] ? putBack(from[k], to[k], now[k]) : TOGETHER[k].every(p => same(from[p], to[p])) ? now[k] : from[k];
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
      message[5] >= PROFILES || !ALLOWED.has(message[3] << 8 | message[4])) throw new Error('Refused to send an unknown message.');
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
  #ask(name, selector, timeout, profile, part) {
    return this.#next(async () => {
      const id = `${name}/${selector}/${profile}/${part}`, { owed } = this.#link, stale = owed.get(id) ?? 0;
      const answers = [];
      let wake;
      const onReport = ({ reportId, data }) => {
        const r = new Uint8Array(data.buffer, data.byteOffset, data.byteLength);
        if (reportId !== 0 || r.length < FRAME) return;
        if (r[0] !== 0x30 || r[1] !== 0x55 || r[2] !== 0xaa || r[3] !== 0xd0 || r[4] !== CATEGORY[name]) return;
        if (name !== 'info' && r[5] !== profile) return; // That one says which profile is in use instead.
        if (selector !== null && r[6] !== selector || name === 'paddle' && r[7] !== part) return;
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
            await this.#send(frame(READ, name, [selector ?? 0, part], profile));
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

  async #read(name, selector = null, { attempts = ATTEMPTS, timeout = TIMEOUT, profile = 0, part = 0 } = {}) {
    for (let i = 0; i < attempts; i++) {
      if (i) { this.stats.retried++; await wait(RETRY_DELAY); }
      const r = await this.#ask(name, selector, timeout, profile, part);
      const value = r && decode[name](r);
      if (value !== null) return value;
    }
    return null;
  }

  async #look(key, like, profile) {
    const { name, selector = null, pick = v => v } = FIELDS.get(key).read(like);
    if (name === 'curve3' && this.#link.curve8) return null; // Read before we knew it has 8-point curves.
    const v = await (name === 'paddle' ? this.#readPaddle(selector, { profile }) : this.#read(name, selector, { profile }));
    return v === null ? null : pick(v);
  }

  async #readPaddle(i, options) {
    const steps = [];
    let whole = false;
    for (let part = 0; part < MAX_STEPS; part++) {
      const r = await this.#read('paddle', i, { ...options, part });
      if (!r) return null;
      if (whole = !r.step.key) break;
      steps.push(r.step);
      if (whole = r.last) break;
    }
    if (!whole) return null; // More steps than we can keep. Putting back a part would lose the rest.
    const mode = await this.#read('loop', i, options);
    return mode && { steps, ...(steps.length ? mode : { click: false, loop: false }) };
  }

  // Which of its profiles the controller is using, or null if it doesn't say.
  async inUse() { return (await this.#read('info', null, { attempts: 2 }))?.profile ?? null; }

  // Switches the controller to another profile. True once it says it has.
  async use(profile) {
    const message = frame(WRITE, 'info', [], int(profile, 0, PROFILES - 1, 'A profile'));
    await wait(SETTLE);
    await this.#next(() => this.#send(message));
    for (let i = 0; i < ATTEMPTS; i++) {
      await wait(SETTLE);
      if (await this.inUse() === profile) return true;
    }
    return false;
  }

  // The few settings that tell one profile from another at a glance.
  async glance(profile) {
    const s = {};
    for (const k of ['step', 'deadzones', 'polling']) s[k] = await this.#read(k, null, { attempts: 2, profile });
    return s;
  }

  // Everything the page shows about one profile. Returns null if the controller answers nothing.
  // `s` fills up along the way, so what was read isn't lost if the rest fails.
  async readAll(progress = () => {}, s = {}, profile = 0) {
    s.profile = profile; // Stays with the settings, so they can't end up in another profile.
    const total = 17 + PADDLES.length + 2 * SLOTS.length, on = { profile };
    let done = 0;
    const step = async p => { const v = await p; progress(++done / total); return v; };
    const sides = (key, v) => SIDES.forEach(side => { s[`${key}.${side}`] = v?.[side] ?? null; });
    s.polling = await step(this.#read('polling', null, on));
    s.step = await step(this.#read('step', null, s.polling === null ? { ...on, attempts: 1 } : on));
    s.deadzones = await step(this.#read('deadzones', null, s.step === null ? { ...on, attempts: 1 } : on));
    if (s.polling === null && s.step === null && s.deadzones === null) return null;
    s.info = await step(this.#read('info', null, { attempts: 1 }));
    sides('inversion', await step(this.#read('inversion', null, on)));
    sides('trigger', await step(this.#read('triggers', null, on)));
    s.vibration = await step(this.#read('vibration', null, on));
    const left = await step(this.#read('curve8', 0, { ...on, attempts: 2, timeout: PROBE_TIMEOUT }));
    if (left) this.#link.curve8 = true;
    if (this.#link.curve8) s['curve.left'] = left;
    const right = await step(this.#link.curve8 ? this.#read('curve8', 1, on) : null);
    // Firmware with 8-point curves can miss an answer. That doesn't make it firmware without them.
    const old = await step(this.#link.curve8 ? null : this.#read('curve3', null, on));
    sides('curve', this.#link.curve8 ? { left, right } : old);
    for (let z = 0; z < ZONES.length; z++) s[`light.${z}`] = await step(this.#read('lighting', z, on));
    for (const [i, name] of SLOTS.entries()) s[`button.${name}`] = await step(this.#read('button', i + 1, on));
    // Older firmware may not answer about these, so until one does, ask about the rest only once.
    const once = { ...on, attempts: 1, timeout: PROBE_TIMEOUT };
    for (const [i, name] of PADDLES.entries()) s[`paddle.${name}`] = await step(this.#readPaddle(i, !i || PADDLES.slice(0, i).some(p => s[`paddle.${p}`]) ? on : once));
    // What the ZD app can set and this page only shows.
    for (const name of ['swap', 'motion', 'sleep']) s[name] = await step(this.#read(name, null, once));
    s.turbo = {};
    for (const [i, name] of SLOTS.entries()) s.turbo[name] = await step(s.turbo.Up === null ? null : this.#read('turbo', i + 1, once));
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
  //   different read back, but with another value
  //   unsure    sent, but it couldn't be confirmed
  //   unsent    never sent
  async apply(from, to, progress = () => {}, alone = async () => true) {
    const tell = (...a) => { try { progress(...a); } catch { /* Drawing trouble must not affect the controller. */ } };
    const keys = changes(from, to), results = {}, { profile } = from;
    if (!(int(profile, 0, PROFILES - 1, 'A profile') === to.profile)) throw new Error('Those settings are from another profile.');
    const messages = new Map(keys.map(k => [k, FIELDS.get(k).write(to[k]).map(m => { m[5] = profile; return m; })]));
    for (const k of keys) {
      const now = await this.#look(k, to[k], profile);
      if (now === null || !same(now, from[k])) return { stopped: now === null ? 'unreadable' : 'moved', key: k, results, settings: null };
    }

    let stopped = null, key;
    for (const [i, k] of keys.entries()) {
      tell(i, keys.length);
      results[k] = { status: 'unsent' };
      if (stopped) continue;
      const mine = messages.get(k);
      let start = from[k], tried = 0;
      try {
        for (let attempt = 0; attempt < ATTEMPTS; attempt++) {
          // Look again right before sending: something may have changed since the last look.
          const before = await this.#look(k, to[k], profile);
          if (attempt && before !== null && same(before, to[k])) { results[k] = { status: 'saved' }; break; }
          if (before === null || !(attempt ? undisturbed(k, start, to[k], before, tried, mine.length) : same(before, from[k]))) {
            stopped = before === null ? 'unreadable' : 'moved';
            key = k;
            break;
          }
          [start, tried] = [before, 0];
          try {
            for (const [n, m] of mine.entries()) {
              await wait(SETTLE);
              if (!await alone()) { stopped = 'crowded'; break; }
              this.#mustBeUsable();
              results[k] = { status: 'unsure' };
              tried = n + 1;
              await this.#next(() => this.#send(m));
            }
          } catch (e) {
            // The browser reported a failed send. It may have arrived anyway, so look before trying again.
            if (!this.usable) throw e;
          }
          await wait(SETTLE);
          if (stopped) break;
          const now = await this.#look(k, to[k], profile);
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
    if (stopped !== 'lost') try { settings = await this.readAll(undefined, seen, profile); } catch { stopped = 'lost'; }
    for (const k of keys) {
      const { status } = results[k], now = seen[k];
      if (status === 'unsent' || now === undefined) continue;
      const match = now !== null && same(now, to[k]);
      // Two looks that disagree prove nothing, so only call it saved if none said otherwise.
      results[k] = { status: now === null || (match && status === 'different') ? 'unsure' : match ? 'saved' : 'different' };
    }
    return { stopped, key, results, settings };
  }
}
