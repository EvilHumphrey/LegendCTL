import { Controller, DEVICE_FILTER, FIELDS, LIGHT_MODES, NOTHING, PADDLES, RATES, RUMBLE_MODES, SLOTS, TARGETS, TRAVEL, ZONES, changes, pickInterface, putBack, same } from './controller.js';
import { asFile, backup, fit, importFile, points, profiles } from './profiles.js';
import { createScene } from './scene.js';

const $ = id => document.getElementById(id);
const CHECKS = 20;
const ICONS = {
  sticks: '<circle cx="9" cy="9" r="7"/><circle cx="9" cy="9" r="3"/>',
  trig: '<path d="M3 14V8a5 5 0 0 1 5-5h7v5a6 6 0 0 1-6 6z"/>',
  btn: '<circle cx="9" cy="4" r="2"/><circle cx="14" cy="9" r="2"/><circle cx="9" cy="14" r="2"/><circle cx="4" cy="9" r="2"/>',
  rum: '<path d="M6 4v10M12 4v10M3 7v4M15 7v4M9 6v6"/>',
  light: '<circle cx="9" cy="9" r="3.2"/><path d="M9 1.5v2M9 14.5v2M1.5 9h2M14.5 9h2M3.7 3.7l1.4 1.4M12.9 12.9l1.4 1.4M3.7 14.3l1.4-1.4M12.9 5.1l1.4-1.4"/>',
  prof: '<path d="M4 2.5h10v13l-5-3.5-5 3.5z"/>',
  conn: '<path d="M9 16V9M6 9V5h6v4a3 3 0 0 1-6 0zM7.5 5V2M10.5 5V2"/>',
};
const PAGES = { sticks: 'Sticks', trig: 'Triggers', btn: 'Buttons', rum: 'Rumble', light: 'Lights', prof: 'Profiles', conn: 'Connection' };
const curveOf = (xs, ys) => xs.map((x, i) => ({ x, y: ys[i] }));
const X8 = [0, 14, 28, 42, 57, 71, 85, 100];
const PRESETS = {
  8: { Linear: curveOf(X8, X8), Smooth: curveOf(X8, [0, 7, 15, 25, 38, 54, 74, 100]), Balanced: curveOf(X8, [0, 10, 22, 38, 58, 74, 88, 100]), Aggressive: curveOf(X8, [0, 26, 46, 62, 75, 85, 93, 100]) },
  3: { Default: curveOf([0, 50, 100], [0, 50, 100]), Instant: curveOf([25, 26, 100], [25, 42, 100]), Balanced: curveOf([54, 86, 100], [54, 61, 100]), Delayed: curveOf([24, 86, 100], [24, 58, 100]) },
};
const EXTRA = { M1: 'Back, lower', M2: 'Back, lower', M3: 'Front, beside the sticks', M4: 'Front, beside the sticks', LM: 'Back, upper left', RM: 'Back, upper right', LK: 'Top edge, left', RK: 'Top edge, right' };

let pad = null, device = null, state = 'start', problem = '', page = 'sticks', side = 'right';
let settings = null; // What the controller last told us.
let draft = null; // The same, plus the edits on screen.
let busy = '', progress = '', notes = [], previous = null, checked = '', installer = null;
let renaming = null, undoable = null, allPoints = false; // On the Profiles page.

// The extra buttons can't be read back, so the page can only show what this
// browser last sent. That is a note for the person, never a value to restore.
const memory = {
  get() { try { return JSON.parse(localStorage.getItem('legendctl-extra-buttons')) ?? {}; } catch { return {}; } },
  // Leave a value empty to forget it. Forgetting takes no room, so it can't fail.
  set(v) {
    const all = Object.fromEntries(Object.entries({ ...memory.get(), ...v }).filter(([, t]) => t));
    try { localStorage.setItem('legendctl-extra-buttons', JSON.stringify(all)); return true; } catch { return false; }
  },
};
const withExtras = s => ({ ...structuredClone(s), ...Object.fromEntries(PADDLES.map(p => [`paddle.${p}`, null])) });
const lastSent = p => { const v = memory.get()[p]; return [...TARGETS, NOTHING].includes(v) ? `Last sent: ${v}` : 'Not set in LegendCTL'; };
const edited = () => draft ? changes(settings, draft) : [];

function label(key) {
  const [kind, which] = key.split('.'), s = which === 'left' ? 'Left' : 'Right';
  return { polling: 'Polling rate', vibration: 'Rumble', deadzones: 'Deadzones', step: 'Step size', paddle: which, button: `${which} button`,
    inversion: `${s} stick direction`, curve: `${s} stick curve`, trigger: `${s} trigger`, light: ZONES[which] }[kind];
}
const words = names => new Intl.ListFormat('en').format(names);
const list = keys => words(keys.map(label));
const brief = keys => keys.length > 5 ? `${keys.length} settings` : list(keys);

// Controls. Each names the setting it edits: data-k is the setting, data-p the part of it.
const row = (name, help, value) => `<div class="row"><div>${name}<div class="dim sm">${help}</div></div><div>${value}</div></div>`;
const unread = '<span class="dim">Couldn’t read this</span>';
const slider = (name, help, k, p, { min = 0, max = 100, unit = '%' } = {}) => row(name, help, draft[k] === null ? unread :
  `<div class="level"><input type="range" min="${min}" max="${max}" data-k="${k}" data-p="${p}" data-unit="${unit}" aria-label="${name}"><output></output></div>`);
const seg = (name, k, p, options) => `<div class="seg" role="group" aria-label="${name}">${options.map(o => `<button data-k="${k}" data-p="${p}" data-v="${o}">${o}</button>`).join('')}</div>`;
const select = (name, k, p, options) => `<select data-k="${k}" data-p="${p}" aria-label="${name}">${options.map(o => Array.isArray(o) ? `<option value="${o[0]}"${o[0] === '' ? ' hidden' : ''}>${o[1]}</option>` : `<option>${o}</option>`).join('')}</select>`;
const toggle = (name, help, k, p) => row(name, help, draft[k] === null ? unread : `<input type="checkbox" role="switch" data-k="${k}" data-p="${p}" aria-label="${name}">`);
const hex = c => '#' + c.map(v => v.toString(16).padStart(2, '0')).join('');
const lit = z => z && z.on && z.mode !== 'Off';

function curve() {
  const k = `curve.${side}`, points = draft[k];
  if (!points) return row('Curve', 'How speed builds as you push', unread);
  return `<div class="row tall"><div>Curve<div class="dim sm">How speed builds as you push. Drag a point, or pick a shape</div></div><div>
    <svg class="curve" viewBox="-8 -8 216 116" data-curve="${k}"><path d="M0 0V100H200" fill="none" stroke="var(--track)"/><path d="M0 100L200 0" stroke="var(--track)" stroke-dasharray="3 4"/>
    <polyline fill="none" stroke="var(--acc)" stroke-width="2.5" stroke-linejoin="round"/>${points.map((_, i) => `<circle r="5" data-i="${i}" tabindex="0" role="slider" aria-valuemin="0" aria-valuemax="100"/>`).join('')}</svg>
    <div class="seg" role="group" aria-label="Curve shape">${Object.keys(PRESETS[points.length]).map(n => `<button data-preset="${n}">${n}</button>`).join('')}</div></div></div>`;
}

const VIEWS = {
  sticks: () => slider('Center deadzone', 'Ignores tiny movements around the middle', 'deadzones', `${side}.center`) +
    slider('Outer deadzone', 'Reaches full speed before the edge', 'deadzones', `${side}.outer`) +
    slider('Step size', 'Lower is finer. Changes both sticks', 'step', '', { min: 1, max: 255, unit: '' }) + curve() +
    toggle('Flip left and right', '', `inversion.${side}`, 'x') + toggle('Flip up and down', '', `inversion.${side}`, 'y'),
  trig: () => row('Travel', 'Short activates sooner. Long uses the full pull', draft[`trigger.${side}`] ? seg('Travel', `trigger.${side}`, 'travel', TRAVEL.toReversed()) : unread) +
    slider('Starts at', 'How far you pull before anything happens', `trigger.${side}`, 'min') + slider('Full at', 'How far you pull to reach the maximum', `trigger.${side}`, 'max'),
  btn: () => '<h2>Buttons</h2><div class="keys">' + SLOTS.map(b => {
    const k = `button.${b}`, v = draft[k];
    return `<div>${b}${v === null ? unread : select(b, k, '', [['', 'Something else'], ...TARGETS])}</div>`;
  }).join('') + `</div>${SLOTS.some(b => settings[`button.${b}`]?.other) ? '<p class="dim sm">“Something else” was set outside LegendCTL. If you change it, LegendCTL can’t put it back.</p>' : ''}
    <h2>Extra buttons</h2><p class="dim sm">The controller doesn’t report what these are set to. “Last sent” is what this browser last sent, to this or any other controller.</p>
    <div class="keys wide">` + PADDLES.map(p => `<div><span>${p}<span class="dim sm"> ${EXTRA[p]}</span></span>${select(p, `paddle.${p}`, '', [['', lastSent(p)], ...TARGETS, NOTHING])}</div>`).join('') + '</div>',
  rum: () => slider('Left grip', 'Low, heavy rumble', 'vibration', 'leftGrip') + slider('Right grip', 'Light, fast rumble', 'vibration', 'rightGrip') +
    slider('Left trigger', 'Rumble in the trigger', 'vibration', 'leftTrigger') + slider('Right trigger', 'Rumble in the trigger', 'vibration', 'rightTrigger') +
    row('Trigger rumble type', '', draft.vibration ? select('Trigger rumble type', 'vibration', 'mode', RUMBLE_MODES) : unread),
  light: () => ZONES.map((name, i) => {
    const k = `light.${i}`;
    if (!draft[k]) return row(name, '', unread);
    return row(name, '', `<div class="pair"><input type="color" data-k="${k}" data-p="color" aria-label="${name} color">${select(`${name} effect`, k, 'effect', LIGHT_MODES)}</div>`) +
      slider(`${name} brightness`, '', k, 'brightness', { max: 255, unit: 'byte' });
  }).join(''),
  prof: () => {
    const saved = profiles.all(), old = points.all();
    return `<form class="row" data-form="save"><div>Save as a profile<div class="dim sm">Keeps everything on screen, with changes you haven’t applied yet. Extra buttons you haven’t changed are kept as last sent from here</div></div>
      <div class="pair"><input class="text" name="name" maxlength="64" placeholder="Name" aria-label="Profile name" autocomplete="off"><button class="btn">Save</button></div></form>` +
      saved.map(p => `<form class="row" data-form="rename" data-id="${esc(p.id)}">${p.id === renaming ? `<div><input class="text" name="name" maxlength="64" value="${esc(p.name)}" aria-label="New name" autocomplete="off"></div><div><button class="btn">Rename</button></div>` :
        `<div>${esc(p.name)}<div class="dim sm">Saved ${when(p.last_modified_at)}</div></div><div class="pair"><button type="button" class="btn" data-do="load" data-id="${esc(p.id)}" aria-label="Load ${esc(p.name)}">Load</button>
        <select data-more="${esc(p.id)}" aria-label="More for ${esc(p.name)}"><option value="" hidden>More</option><option value="rename">Rename</option><option value="replace">Replace with what’s on screen</option><option value="save">Save as a file</option><option value="remove">Delete</option></select></div>`}</form>`).join('') +
      (undoable ? row(esc(undoable.what), '', '<button class="btn" data-do="restore">Bring it back</button>') : '') +
      `<h2>Restore points</h2><p class="dim sm">Saved in this browser before each change. They leave out extra buttons, and buttons set to something else, because LegendCTL can’t put those back.</p>` +
      (old.length ? old.slice(0, allPoints ? old.length : 5).map(p => row(esc(p.name), when(p.created_at), `<button class="btn" data-do="point" data-id="${esc(p.id)}" aria-label="Load the settings from ${when(p.created_at)}">Load</button>`)).join('') : row('None yet', '', '')) +
      (old.length > 5 && !allPoints ? row('', '', `<button class="btn" data-do="points">Show all ${old.length}</button>`) : '') +
      '<h2>Files</h2>' + row('Import', 'A backup, or profiles and restore points from the PC app. Its profiles are in %APPDATA%\\ZDUltimateLegend\\wrapper_profiles', '<button class="btn" data-do="import">Choose files</button>') +
      row('Back up', 'Puts all your profiles and restore points in one file. Clearing Chrome’s site data deletes the ones kept here', '<button class="btn" data-do="backup">Save backup</button>');
  },
  conn: () => row('Polling rate', 'How often the controller reports to your PC. 8000 Hz needs firmware 1.18 or newer', draft.polling ? select('Polling rate', 'polling', 'usb', RATES.map(r => [r, `${r} Hz`])) : unread) +
    row('Firmware', '', settings.info?.firmware ?? unread) +
    row('Reliability check', checked || `Reads everything ${CHECKS} times and compares the answers`, `<button class="btn" data-do="check">${busy === 'check' ? 'Checking' : 'Run check'}</button>`) +
    row('Results', 'Copies your settings and the check as text', '<button class="btn" data-do="copy">Copy results</button>') +
    (installer ? row('Install', 'Opens LegendCTL in its own window', '<button class="btn" data-do="install">Install</button>') : '') +
    `<p class="dim sm about">${ABOUT}</p>`,
};

// Text that came from a person or a file, made safe to put in the page.
const esc = s => s.replace(/[&<>"]/g, c => `&#${c.charCodeAt(0)};`);
const when = iso => new Date(iso).toLocaleString('en', { dateStyle: 'medium', timeStyle: 'short' });

const ABOUT = 'LegendCTL is an independent, open-source project, not affiliated with or endorsed by ZD Gaming. Your settings and profiles stay in this browser. <a href="https://github.com/EvilHumphrey/LegendCTL" target="_blank" rel="noopener noreferrer">Source code</a>';
const CONNECT = '<button class="btn go" data-do="connect">Connect controller</button>';
const MESSAGES = {
  start: () => ['Connect your controller', `<p>Plug it in with a USB cable, and unplug any other ZD controller. Close the ZD app and the LegendCTL PC app first, so only one app is talking to the controller.</p>${CONNECT}<p class="dim sm">This web version is new. It needs firmware 1.18 or newer. ${ABOUT}</p>`],
  unsupported: () => ['Open this in Chrome or Edge', '<p>This browser can’t talk to controllers over USB.</p>'],
  reading: () => ['Reading your settings', '<div class="bar"><i id="progress"></i></div>'],
  silent: () => ['Your controller didn’t answer', `<p>Close the ZD app and the LegendCTL PC app, unplug the controller, plug it back in and connect again. If it still doesn’t answer, its firmware is probably older than 1.18, which can’t share settings over USB.</p>${CONNECT}`],
  unplugged: () => ['Controller unplugged', `<p>Plug it back in and your settings will load again.</p>${CONNECT}`],
  failed: () => ['Lost touch with the controller', `<p>Another app may be using it. Close the ZD app and the LegendCTL PC app, unplug the controller, plug it back in and connect again.</p><p class="dim sm" id="why"></p>${CONNECT}`],
};

let scene = null;
function render(focus = false) {
  const ready = state === 'ready';
  for (const b of $('nav').querySelectorAll('button')) {
    b.disabled = !ready;
    if (ready && b.dataset.page === page) b.setAttribute('aria-current', 'page'); else b.removeAttribute('aria-current');
  }
  const [title, body] = ready ? [PAGES[page], VIEWS[page]()] : MESSAGES[state]();
  $('title').textContent = title;
  $('page').innerHTML = ready ? body : `<div class="intro">${body}</div>`;
  if ($('why')) $('why').textContent = problem;
  $('side').hidden = !(ready && (page === 'sticks' || page === 'trig'));
  for (const b of $('side').children) b.setAttribute('aria-pressed', b.dataset.side === side);
  scene?.look(ready && page !== 'prof' ? (page === 'sticks' ? side : page) : 'home');
  sync();
  if (focus) $('title').focus();
}

const at = (o, path) => path ? path.split('.').reduce((v, p) => v[p], o) : o;

// Brings every control, the 3D controller and the footer in line with `draft`.
function sync() {
  const ready = state === 'ready';
  if (ready) for (const el of $('page').querySelectorAll('[data-k]')) {
    const { k, p, v, unit } = el.dataset, z = draft[k];
    const value = p === 'effect' ? (lit(z) ? z.mode : 'Off') : at(z, p);
    if (v) el.setAttribute('aria-pressed', String(value) === v);
    else if (el.type === 'checkbox') el.checked = value;
    else if (el.type === 'color') el.value = hex(value);
    else el.value = value?.other || value === null ? '' : value;
    if (el.type === 'range') {
      el.style.setProperty('--v', `${(value - el.min) / (el.max - el.min) * 100}%`);
      el.nextElementSibling.textContent = unit === 'byte' ? `${Math.round(value / 2.55)}%` : value + unit;
    }
  }
  const graph = ready && $('page').querySelector('[data-curve]');
  if (graph) {
    const points = draft[graph.dataset.curve];
    graph.querySelector('polyline').setAttribute('points', (points.length === 3 ? [{ x: 0, y: 0 }, ...points] : points).map(q => `${q.x * 2},${100 - q.y}`).join(' '));
    points.forEach((q, i) => {
      const c = graph.querySelector(`[data-i="${i}"]`);
      c.setAttribute('cx', q.x * 2); c.setAttribute('cy', 100 - q.y);
      c.setAttribute('aria-valuenow', q.y); c.setAttribute('aria-label', `At ${q.x}% push`);
    });
    for (const b of $('page').querySelectorAll('[data-preset]')) b.setAttribute('aria-pressed', same(PRESETS[points.length][b.dataset.preset], points));
  }
  if (ready) {
    const strip = z => lit(z) ? hex(z.color) : '#9a9da4';
    scene?.paint(strip(draft['light.1']), strip(draft['light.2']));
  }
  const n = edited().length, working = !!busy;
  $('page').inert = busy === 'apply' || busy === 'check';
  $('note').replaceChildren(...(busy === 'apply' ? [progress] : n && !notes.length ? [`${n} ${n === 1 ? 'change' : 'changes'} not applied yet.`] :
    notes.length ? notes : [ready ? 'This is what your controller has now.' : 'Nothing changes on your controller until you press Apply.']).map(t => Object.assign(document.createElement('div'), { textContent: t })));
  $('again').hidden = !ready || !!n || busy === 'apply';
  $('back').hidden = !ready || !!n || !previous || busy === 'apply';
  $('undo').hidden = $('apply').hidden = !ready || !(n || busy === 'apply');
  for (const id of ['again', 'back', 'undo', 'apply']) $(id).disabled = working;
  $('apply').textContent = busy === 'apply' ? 'Applying' : 'Apply';
}

function edit(k, p, value) {
  if (busy) return;
  notes = [];
  const z = draft[k];
  if (p === 'effect') { z.mode = value; if (value !== 'Off') z.on = true; }
  else if (!p) draft[k] = value;
  else {
    const path = p.split('.'), last = path.pop();
    path.reduce((o, q) => o[q], z)[last] = value;
    if (k.startsWith('trigger')) { if (p === 'min') z.max = Math.max(z.max, value); if (p === 'max') z.min = Math.min(z.min, value); }
  }
  sync();
}
function movePoint(k, i, y) {
  const q = draft[k];
  edit(k, `${i}.y`, Math.round(Math.max(i ? q[i - 1].y : 0, Math.min(i < q.length - 1 ? q[i + 1].y : 100, y))));
}

function show(next, why = '') { state = next; problem = why; render(true); }
// Only one tab at a time may talk to the controller. By the time it's this tab's
// turn the controller may be gone, so check that `d` is still the one in use.
const alone = (d, job) => navigator.locks.request('legendctl-controller', () => {
  if (device !== d) throw new Error('The controller was unplugged.');
  if (stuck.get()) throw new Error('The controller stopped accepting messages. Unplug it and plug it back in.');
  return job();
});
// A controller that stopped accepting messages stays off limits, in every tab and
// after a reload, until it's plugged in again.
const stuck = {
  get() {
    // Always there and always one character, so marking it can't fail for lack of room.
    try { if (localStorage.getItem('legendctl-stuck') === null) localStorage.setItem('legendctl-stuck', '0'); return localStorage.getItem('legendctl-stuck') !== '0'; }
    catch { throw new Error('This browser is blocking site data, which LegendCTL needs to talk to your controller safely. Allow it for this page, then reload.'); }
  },
  set(on) { try { localStorage.setItem('legendctl-stuck', on ? '1' : '0'); } catch {} },
};
const onlyOne = async d => {
  const found = (await navigator.hid.getDevices()).filter(x => pickInterface([x]));
  return device === d && found.length === 1 && found[0] === d;
};

async function load(d, keep = []) {
  if (busy) return;
  busy = 'read';
  previous = null;
  device = d;
  settings = draft = null;
  checked = '';
  notes = keep;
  show('reading');
  const p = new Controller(d, stuck.set);
  try {
    const s = await alone(d, async () => {
      pad?.retire();
      pad = p;
      await p.open();
      return p.readAll(v => { if ($('progress')) $('progress').style.width = `${v * 100}%`; });
    });
    if (device !== d) return;
    busy = '';
    if (s) { settings = withExtras(s); draft = structuredClone(settings); }
    show(s ? 'ready' : 'silent');
    if (!s) await p.close();
  } catch (e) {
    if (device === d) { busy = ''; device = null; show('failed', e.message); }
    p.retire();
    await p.close().catch(() => {});
  } finally { busy = ''; if (state === 'ready') sync(); replaced(); }
}

// Only allowed controllers show up here. With two plugged in, the person picks one.
async function known() {
  const found = (await navigator.hid.getDevices()).filter(d => pickInterface([d]));
  // What happened before it was unplugged isn't about whatever is plugged in now.
  if (found.length === 1 && !device && !busy) load(found[0], notes.length ? ['Before the controller was unplugged:', ...notes] : []);
}

// A controller plugged in while the page was still busy with the last one.
const replaced = () => { if (state === 'unplugged') known(); };

async function connect() {
  if (busy) return;
  let devices;
  try { devices = await navigator.hid.requestDevice({ filters: [DEVICE_FILTER] }); } catch (e) { return show('failed', e.message); }
  if (!devices.length) return; // The person closed the picker.
  const d = pickInterface(devices);
  if (d) await load(d); else show('failed', 'The browser found the controller but not its settings connection.');
}

function describe({ results }) {
  const by = status => Object.keys(results).filter(k => results[k].status === status);
  const saved = by('saved'), sent = by('sent'), different = by('different'), unsure = by('unsure'), unsent = by('unsent');
  return [
    saved.length && `Saved and read back from the controller: ${list(saved)}.`,
    sent.length && `Sent: ${list(sent)}. Try ${sent.length === 1 ? 'it' : 'them'} out, because the controller can’t confirm extra buttons.`,
    different.length && `Didn’t save: ${list(different)}. The controller still reports something else.`,
    unsure.length && `Couldn’t confirm: ${list(unsure)}. ${unsure.length === 1 ? 'It' : 'They'} may or may not have saved.`,
    unsent.length && `Not sent: ${list(unsent)}.`,
  ].filter(Boolean);
}

async function apply() {
  await applyEdits();
  replaced();
}

// `to` as far as it can still be asked for, given what the controller has now.
function again(key, from, to, now) {
  if (now?.other && !same(from, now)) return now; // Set outside LegendCTL meanwhile, which couldn't put it back.
  if (Array.isArray(to) && to.length !== now?.length) return now; // A different kind of curve.
  const v = putBack(to, from, now);
  try { FIELDS.get(key).write(v); return v; } catch { return now; }
}

// Puts an edit back on top of newer settings, or says that it's gone.
function keepEdit(k, from, to) {
  draft[k] = again(k, from, to, settings[k]);
  if (same(draft[k], settings[k]) && !same(to, settings[k])) notes.push(`Your change to ${label(k)} doesn’t fit what the controller has now, so it’s gone.`);
}

async function applyEdits() {
  if (busy || !edited().length) return;
  const d = device, p = pad, from = settings, to = structuredClone(draft), keys = changes(from, to);
  const extra = keys.filter(k => k.startsWith('paddle')).map(k => k.split('.')[1]);
  busy = 'apply';
  previous = null;
  notes = [];
  progress = 'Checking your controller';
  sync();
  let r, remembered;
  try {
    r = await alone(d, async () => {
      const one = await onlyOne(d);
      if (device !== d) throw new Error('The controller was unplugged.');
      if (!one) return null;
      // Read again for the restore point: other settings may have changed since the page did.
      const fresh = await p.readAll();
      if (!fresh) throw new Error('The controller didn’t answer.');
      // It has to include everything about to change.
      const gap = keys.find(k => FIELDS.get(k).read && !same(fresh[k], from[k]));
      if (gap) return { stopped: fresh[gap] === null ? 'unreadable' : 'moved', key: gap, results: {} };
      points.add(`Before changing ${brief(keys)}`, fresh);
      const sentBefore = memory.get();
      memory.set(Object.fromEntries(extra.map(m => [m, null]))); // Until we know how it went.
      let done;
      try {
        return done = await p.apply(from, to, (n, of) => { progress = `Applying ${Math.min(n + 1, of)} of ${of}`; sync(); }, () => onlyOne(d));
      } finally {
        // Stay silent about an extra button if its new setting may or may not have arrived.
        remembered = memory.set(Object.fromEntries(extra.map(m => {
          const status = done?.results[`paddle.${m}`]?.status ?? 'unsent';
          return [m, status === 'sent' ? to[`paddle.${m}`] : status === 'unsent' ? sentBefore[m] : null];
        })));
      }
    });
  } catch (e) {
    // Controller.apply() only throws if it sent nothing.
    busy = '';
    notes = [e.name === 'QuotaExceededError' ? 'There’s no room left to save a restore point, so nothing was sent. Back up your profiles, then delete some.' : 'Nothing was sent.'];
    if (device === d && e.name !== 'QuotaExceededError') { device = null; settings = draft = null; show('failed', e.message); } else sync();
    return;
  }
  busy = '';
  if (!r) {
    notes = ['Two controllers are plugged in. Unplug one, then apply again. Nothing was sent.'];
    return sync();
  }

  if (r.key && !Object.keys(r.results).length) {
    const why = r.stopped === 'moved' ? `${label(r.key)} changed on the controller since this page read it` : `Couldn’t read ${label(r.key).toLowerCase()} first`;
    if (device === d) await load(d, [`${why}, so nothing was sent.`]);
    return;
  }
  notes = describe(r);
  if (!remembered) notes.push('This browser has no room left to remember what was sent to the extra buttons.');
  if (r.key) notes.push(r.stopped === 'moved' ? `Stopped because ${label(r.key)} changed on the controller at the same time.` : `Stopped because ${label(r.key)} couldn’t be read.`);
  if (r.stopped === 'crowded') notes.push('Stopped because another controller was plugged in. Unplug one, then apply again.');
  if (device !== d) return sync(); // Unplugged meanwhile: that message is already on screen, now with the outcome.
  if (!r.settings) { device = null; settings = draft = null; return show('failed', 'The controller stopped answering partway.'); }
  settings = withExtras(r.settings);
  checked = ''; // That was about the settings before this.
  // Keep whatever didn't stick as an unapplied change, so Apply tries it again.
  draft = structuredClone(settings);
  for (const k of keys) if (['different', 'unsent'].includes(r.results[k].status) && (settings[k] !== null || k.startsWith('paddle'))) keepEdit(k, from[k], to[k]);
  const undoable = keys.filter(k => r.results[k].status === 'saved' && !from[k].other);
  previous = undoable.length ? { from, to, keys: undoable } : null;
  render();
}

// Puts saved settings on the page. Like any other edit, nothing changes until Apply.
function loadSaved(p) {
  const { values, left, kept } = fit(p.snapshot, settings);
  draft = { ...structuredClone(settings), ...values };
  notes = [edited().length ? `Loaded “${p.name}”. Press Apply to change ${brief(edited())}.` :
    left.length || kept.length ? `Nothing in “${p.name}” to change here.` : `Everything in “${p.name}” is the same as what your controller has now.`];
  if (kept.length) notes.push(`Left alone: ${list(kept)}. ${kept.length === 1 ? 'It was' : 'They were'} set outside LegendCTL, which couldn’t put ${kept.length === 1 ? 'it' : 'them'} back.`);
  if (left.length) notes.push(`Left alone: ${list(left)}. This controller keeps ${left.length === 1 ? 'it' : 'them'} differently, or it couldn’t be read.`);
}
// What a new profile keeps: the page, plus what was last sent to the extra buttons.
const onScreen = () => {
  const sent = memory.get();
  return { ...draft, ...Object.fromEntries(PADDLES.map(p => [`paddle.${p}`, draft[`paddle.${p}`] ?? ([...TARGETS, NOTHING].includes(sent[p]) ? sent[p] : null)])) };
};
function download(name, data) {
  const a = Object.assign(document.createElement('a'), { href: URL.createObjectURL(new Blob([JSON.stringify(data, null, 2)], { type: 'application/json' })), download: name });
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 60000);
}
const fileName = s => s.replace(/[^\p{L}\p{N} _-]/gu, '').trim() || 'profile';

// Everything the Profiles page does to what's saved. None of it touches the controller.
function keep(what, id, name) {
  if (busy) return;
  undoable = null;
  notes = [];
  renaming = null;
  try {
    const p = what === 'add' ? null : (what === 'point' ? points : profiles).get(id);
    if (what === 'add') notes = [`Saved “${profiles.add(name, onScreen())}”.`];
    else if (what === 'load') loadSaved(p);
    else if (what === 'point') loadSaved({ ...p, name: when(p.created_at) });
    else if (what === 'ask') renaming = id;
    else if (what === 'rename') profiles.rename(id, name);
    else if (what === 'save') download(`${fileName(p.name)}.json`, asFile(p));
    else if (what === 'replace') undoable = { what: `Replaced “${p.name}”`, p, after: profiles.replace(id, onScreen()) };
    else if (what === 'remove') { profiles.remove(id); undoable = { what: `Deleted “${p.name}”`, p }; }
  } catch (e) { notes = [e.name === 'QuotaExceededError' ? 'This browser has no room left for that. Back up your profiles, then delete some.' : `That didn’t work. ${e.message}`]; }
  render();
  $('page').querySelector('[data-form=rename] input')?.select();
}

function chooseFiles() {
  const input = Object.assign(document.createElement('input'), { type: 'file', accept: '.json,application/json', multiple: true });
  input.addEventListener('change', () => importFiles([...input.files]));
  input.click();
}
async function importFiles(files) {
  const added = [], problems = [];
  let fine = 0, old = 0, tooOld = 0;
  for (const f of files) try { const r = await importFile(f); added.push(...r.added); old += r.points; tooOld += r.tooOld; fine++; } catch (e) { problems.push(`Couldn’t import ${f.name}. ${e.name === 'QuotaExceededError' ? 'This browser has no room left.' : e.message}`); }
  undoable = null;
  const got = [...(added.length > 5 ? [`${added.length} profiles`] : added), ...(old ? [`${old} restore ${old === 1 ? 'point' : 'points'}`] : [])];
  notes = [got.length ? `Imported ${words(got)}.` : fine && !tooOld ? 'You already have everything in there.' : '',
    tooOld && `Left out ${tooOld} restore ${tooOld === 1 ? 'point' : 'points'} older than the ones kept here.`, ...problems].filter(Boolean);
  if (state === 'ready' && !busy) render();
}

// Shows newer values from the controller, keeping any edits on top of them.
function refresh(newer) {
  const old = settings, mine = draft, next = { ...old, ...newer };
  if (same(old, next)) return;
  // An old-style curve next to a new-style one was never real.
  if (next['curve.left']?.length + next['curve.right']?.length === 11) for (const k of ['curve.left', 'curve.right']) if (next[k].length === 3) next[k] = null;
  settings = next;
  draft = structuredClone(next);
  previous = null;
  notes = ['Your controller’s settings had changed, so this page now shows the new ones.'];
  for (const k of changes(old, mine)) keepEdit(k, old[k], mine[k]);
  if (edited().length) notes.push('Your other edits are still here, but not applied yet.');
}

async function check() {
  if (busy) return;
  busy = 'check';
  sync();
  const d = device, p = pad, latest = {};
  // One full read as text, or null if any part of it is missing.
  const read = async () => {
    const seen = {};
    try { await alone(d, () => p.readAll(undefined, seen)); } finally { for (const k in seen) if (seen[k] !== null) latest[k] = seen[k]; }
    return Object.values(seen).every(v => v !== null) ? JSON.stringify(seen) : null;
  };
  const first = await read().catch(() => null), started = performance.now();
  let matched = 0, n = 0;
  p.stats = { sent: 0, missed: 0, retried: 0, slowest: 0 };
  try {
    for (; n < CHECKS; n++) {
      if (device !== d) return;
      checked = `Reading ${n + 1} of ${CHECKS}`;
      if (page === 'conn' && state === 'ready') render();
      const s = await read();
      if (s && s === first) matched++;
    }
    const { sent, missed, slowest } = p.stats;
    checked = `${matched} of ${CHECKS} reads were complete and matched. ${missed} of ${sent} questions went unanswered. Slowest answer ${Math.round(slowest)} ms. Each full read took ${((performance.now() - started) / CHECKS / 1000).toFixed(2)} s.`;
  } catch (e) {
    if (device === d) checked = `Stopped after ${n} reads. ${e.message}`;
  } finally {
    busy = '';
    if (device === d && settings) refresh(latest); // Don't go on showing something older than what was just read.
    if (state === 'ready') render();
    replaced();
  }
}

async function copy(button) {
  const text = JSON.stringify({ settings, check: checked || 'not run', stats: pad.stats, browser: navigator.userAgent }, null, 1);
  try { await navigator.clipboard.writeText(text); button.textContent = 'Copied'; } catch { button.textContent = 'Couldn’t copy'; }
}

$('nav').insertAdjacentHTML('beforeend', Object.entries(PAGES).map(([k, n]) => `<button data-page="${k}"><svg viewBox="0 0 18 18" aria-hidden="true">${ICONS[k]}</svg>${n}</button>`).join(''));
$('nav').addEventListener('click', e => { const b = e.target.closest('button'); if (b) { page = b.dataset.page; renaming = null; undoable = null; render(); } });
$('side').addEventListener('click', e => { if (e.target.dataset.side) { side = e.target.dataset.side; render(); } });
$('again').addEventListener('click', () => { if (device) load(device); });
$('undo').addEventListener('click', () => { if (busy) return; draft = structuredClone(settings); notes = []; sync(); });
// Only undoes what the last Apply changed, and only on the page. Apply sends it.
$('back').addEventListener('click', () => {
  if (busy || !previous) return;
  for (const k of previous.keys) draft[k] = putBack(previous.from[k], previous.to[k], draft[k]);
  previous = null;
  notes = [];
  sync();
});
$('apply').addEventListener('click', apply);
$('page').addEventListener('input', e => {
  const { k, p } = e.target.dataset, v = e.target.value;
  if (!k) return;
  edit(k, p, e.target.type === 'checkbox' ? e.target.checked : e.target.type === 'color' ? [1, 3, 5].map(i => parseInt(v.slice(i, i + 2), 16)) :
    e.target.type === 'range' || p === 'usb' ? Number(v) : v);
});
$('page').addEventListener('click', e => {
  const b = e.target.closest('button');
  if (!b) return;
  const { id } = b.dataset;
  if (b.dataset.do) ({ load: () => keep('load', id), point: () => keep('point', id), points: () => { allPoints = true; render(); }, restore: () => { const { p, after } = undoable; undoable = null; try { profiles.restore(p, after); } catch { notes = ['This browser has no room left for that.']; } render(); },
    import: chooseFiles, backup: () => download(`LegendCTL backup ${new Date().toISOString().slice(0, 10)}.json`, backup()), connect, check, copy: () => copy(b), install: () => installer.prompt() })[b.dataset.do]();
  else if (b.dataset.preset) { const k = `curve.${side}`; edit(k, '', structuredClone(PRESETS[draft[k].length][b.dataset.preset])); }
  else if (b.dataset.k) edit(b.dataset.k, b.dataset.p, b.dataset.v);
});
$('page').addEventListener('change', e => {
  const id = e.target.dataset.more, what = e.target.value;
  if (id !== undefined) keep(what === 'rename' ? 'ask' : what, id);
});
$('page').addEventListener('submit', e => {
  e.preventDefault();
  const f = e.target;
  keep(f.dataset.form === 'save' ? 'add' : 'rename', f.dataset.id, f.elements.name.value);
});
$('page').addEventListener('keydown', e => { if (e.key === 'Escape' && renaming) { renaming = null; render(); } });
// Curve points move up and down, by dragging or with the arrow keys.
$('page').addEventListener('pointerdown', e => {
  const graph = e.target.closest('[data-curve]');
  if (!graph || busy) return;
  const box = graph.getBoundingClientRect(), k = graph.dataset.curve;
  const x = (e.clientX - box.left) / box.width * 216 - 8;
  const i = draft[k].reduce((best, q, n) => Math.abs(q.x * 2 - x) < Math.abs(draft[k][best].x * 2 - x) ? n : best, 0);
  const move = ev => movePoint(k, i, 100 - ((ev.clientY - box.top) / box.height * 116 - 8));
  graph.setPointerCapture(e.pointerId);
  graph.onpointermove = move;
  graph.onpointerup = graph.onpointercancel = () => { graph.onpointermove = null; };
  move(e);
});
$('page').addEventListener('keydown', e => {
  const by = { ArrowUp: 1, ArrowRight: 1, ArrowDown: -1, ArrowLeft: -1, PageUp: 10, PageDown: -10 }[e.key], i = e.target.dataset?.i;
  if (!by || i === undefined) return;
  e.preventDefault();
  const k = `curve.${side}`;
  movePoint(k, +i, draft[k][i].y + by);
});
// Another tab saved something. Don't redraw under someone who is typing a name.
addEventListener('storage', e => {
  if (e.key === 'legendctl-saved' && state === 'ready' && page === 'prof' && !busy && ![...$('page').querySelectorAll('.text')].some(t => t.value)) render();
});
addEventListener('beforeunload', e => { if (busy === 'apply') e.preventDefault(); });
addEventListener('beforeinstallprompt', e => { e.preventDefault(); installer = e; if (state === 'ready' && page === 'conn') render(); });
addEventListener('appinstalled', () => { installer = null; if (state === 'ready') render(); });

// Moves the drawn sticks with the real ones. Skipped if more than one gamepad is on.
const sticks = () => {
  const pads = navigator.getGamepads().filter(p => p?.mapping === 'standard');
  return state === 'ready' && pads.length === 1 ? pads[0].axes.slice(0, 4) : [0, 0, 0, 0];
};
scene = createScene($('pad'), sticks);
if (!scene) $('pad').hidden = true;

if (!navigator.hid) show('unsupported');
else {
  render();
  navigator.hid.addEventListener('disconnect', e => {
    if (e.device !== device) return;
    pad?.drop();
    device = settings = draft = previous = null;
    notes = [];
    show('unplugged');
  });
  navigator.hid.addEventListener('connect', async e => {
    // If this is the only controller now, the stuck one has been unplugged.
    const found = (await navigator.hid.getDevices()).filter(x => pickInterface([x]));
    if (found.length === 1 && found[0] === e.device) stuck.set(false);
    known();
  });
  known();
}
navigator.serviceWorker?.register('sw.js').catch(() => {});
