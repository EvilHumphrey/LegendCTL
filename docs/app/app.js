import { createScene } from './scene.js';
// The last version didn't have these files. If one didn't arrive, this page still has to say so itself: what's in
// index.html can be from that version too.
const [usb, saved] = await Promise.all([import('./usb.js'), import('./saved.js')].map(f => f.catch(() => ({}))));
const { Controller, DEVICE_FILTER, FIELDS, FRONT, LIGHT_MODES, NOTHING, PADDLES, PROFILES, RATES, RUMBLE_MODES, SLOTS, TARGETS, TRAVEL, ZONES, bind, changes, describe, pickInterface, plain, putBackField, same } = usb;
const { MAX_POINTS, asFile, backup, fit, importFile, points, profiles, webOnlyNames } = saved;

// When the internet drops out during an update, the files can be from two versions, which may not agree
// about what's safe. The page doesn't start then. Change it together with the others and CACHE in sw.js.
const VERSION = 10, whole = [usb, saved].every(f => f.VERSION === VERSION);
const $ = id => document.getElementById(id);
const ICONS = {
  sticks: '<circle cx="9" cy="9" r="7"/><circle cx="9" cy="9" r="3"/>',
  trig: '<path d="M3 14V8a5 5 0 0 1 5-5h7v5a6 6 0 0 1-6 6z"/>',
  btn: '<circle cx="9" cy="4" r="2"/><circle cx="14" cy="9" r="2"/><circle cx="9" cy="14" r="2"/><circle cx="4" cy="9" r="2"/>',
  rum: '<path d="M6 4v10M12 4v10M3 7v4M15 7v4M9 6v6"/>',
  light: '<circle cx="9" cy="9" r="3.2"/><path d="M9 1.5v2M9 14.5v2M1.5 9h2M14.5 9h2M3.7 3.7l1.4 1.4M12.9 12.9l1.4 1.4M3.7 14.3l1.4-1.4M12.9 5.1l1.4-1.4"/>',
  prof: '<path d="M4 2.5h10v13l-5-3.5-5 3.5z"/>',
  conn: '<path d="M9 16V9M6 9V5h6v4a3 3 0 0 1-6 0zM7.5 5V2M10.5 5V2"/>',
};
const PAGES = { prof: 'Profiles', sticks: 'Sticks', trig: 'Triggers', btn: 'Buttons', rum: 'Rumble', light: 'Lights', conn: 'Connection' };
const curveOf = (xs, ys) => xs.map((x, i) => ({ x, y: ys[i] }));
const X8 = [0, 14, 28, 42, 57, 71, 85, 100];
const PRESETS = {
  8: { Linear: curveOf(X8, X8), Smooth: curveOf(X8, [0, 7, 15, 25, 38, 54, 74, 100]), Balanced: curveOf(X8, [0, 10, 22, 38, 58, 74, 88, 100]), Aggressive: curveOf(X8, [0, 26, 46, 62, 75, 85, 93, 100]) },
  3: { Default: curveOf([0, 50, 100], [0, 50, 100]), Instant: curveOf([25, 26, 100], [25, 42, 100]), Balanced: curveOf([54, 86, 100], [54, 61, 100]), Delayed: curveOf([24, 86, 100], [24, 58, 100]) },
};
const EXTRA = { M1: 'Back, lower', M2: 'Back, lower', M3: 'Front, beside the sticks', M4: 'Front, beside the sticks', LM: 'Back, upper left', RM: 'Back, upper right', LK: 'Top edge, left', RK: 'Top edge, right' };

let pad = null, device = null, state = 'start', problem = '', page = 'prof', side = 'right';
let editing = null, inUse = null, cards = []; // Profiles on the controller, counted from 0.
let opening = null; // The one being read, to be edited next.
let parked = {}; // Edits waiting in the other profiles: { settings, draft } for each.
let aside = []; // Edits that made room for others or outlived a connection, and can come back: { profile, settings, draft, before, at }.
let settings = null; // What the controller last told us.
let draft = null; // The same, plus the edits on screen.
let stale = []; // Settings that couldn't be read last time. Their old value stays in `settings`, or an edit to them would be lost.
let loaded = null; // What was loaded last, if nothing was edited since: { from, p, draft }.
let saving = 0; // How many things are being saved in this browser.
let busy = '', progress = '', notes = [], late = [], switched = '', previous = null, installer = null;
let untold = false; // Whether edits were set aside that the page didn't mention since it reconnected.
let outdated = false; // Whether the page has to be drawn again once it isn't busy.
let chosen = null; // A controller picked while the page was still busy with another one, and what to say then: { d, keep }.
let renaming = null, undoable = null, allPoints = false; // On the Profiles page.

// The list of changes, and the button that opens it. index.html can still be the last version's, which didn't have them.
const see = Object.assign(document.createElement('button'), { id: 'see', className: 'btn', textContent: 'See changes', hidden: true });
const sheet = Object.assign(document.createElement('dialog'), { id: 'changes', innerHTML: `<h2 id="listed"></h2><p class="dim sm">Nothing is sent until you press Apply.</p>
  <div tabindex="0" role="group" aria-labelledby="listed"><table><thead class="dim sm"><tr><th scope="col">Setting</th><th scope="col">Now</th><th scope="col">After Apply</th></tr></thead><tbody></tbody></table></div><button class="btn" autofocus>Close</button>` });
sheet.setAttribute('aria-labelledby', 'listed');
$('undo').before(see);
document.body.append(sheet);

const nth = p => `Profile ${p + 1}`;
const edited = () => draft ? changes(settings, draft) : [];
const waiting = () => Object.keys(parked).map(p => nth(+p));
// Sets this profile's edits aside, for when the page comes back to it.
function park() {
  cards = shown();
  if (edited().length) parked[editing] = { settings, draft };
}
// The controller is gone or can't be used. Nothing tells whether the next one is the same, so edits
// only go back when the person asks for them.
function lose() {
  park();
  for (const a of aside) if (!a.before.includes(GONE)) a.before.push(GONE);
  for (const [p, e] of Object.entries(parked)) { setAside(changes(e.settings, e.draft), e, GONE, +p); untold = true; }
  parked = {};
  device = settings = draft = previous = opening = null;
  stale = [];
}
const whatsAside = () => `Set aside on the Profiles page: changes to ${words([...new Set(aside.map(a => a.profile))].sort().map(nth))}.`;
const GONE = 'the controller was disconnected';
// The controller didn't answer, so all of this is from before.
const NOTHING_READ = { step: null, deadzones: null, polling: null };
function missed() {
  cards = cards.map(() => NOTHING_READ);
  stale = [...FIELDS.keys()].filter(k => settings[k] !== null);
  settings = { ...settings, info: null, swap: null, motion: null, sleep: null, turbo: Object.fromEntries(SLOTS.map(b => [b, null])) };
  inUse = previous = null;
}
const glance = ({ step, deadzones, polling }) => ({ step, deadzones, polling });
// What the cards say about each of the controller's profiles.
const shown = () => cards.map((c, i) => i === editing && settings ? glance(fresh()) : c);
// What the controller said last time, and nothing older.
const fresh = () => ({ ...settings, ...Object.fromEntries(stale.map(k => [k, null])) });
function reset() {
  settings = fresh(); stale = []; draft = structuredClone(settings); loaded = null;
  if (previous?.keys.some(k => settings[k] === null)) previous = null; // Putting it back would look like it was read.
}
// Keeps the edits to `keys` for later, and says so.
function setAside(keys, e, before, profile = editing) {
  aside.unshift({ profile, settings: e.settings, draft: { ...e.settings, ...Object.fromEntries(keys.map(k => [k, e.draft[k]])) }, before: [before], at: new Date().toISOString() });
  return `Your ${keys.length > 1 ? 'changes' : 'change'} to ${brief(keys)} ${keys.length > 1 ? 'are' : 'is'} set aside. You can bring ${keys.length > 1 ? 'them' : 'it'} back on the Profiles page.`;
}

function label(key) {
  const [kind, which] = key.split('.'), s = which === 'left' ? 'Left' : 'Right';
  return { polling: 'Polling rate', vibration: 'Rumble', deadzones: 'Deadzones', step: 'Step size', paddle: which, button: `${which} button`,
    inversion: `${s} stick direction`, curve: `${s} stick curve`, trigger: `${s} trigger`, light: ZONES[which] }[kind];
}
// What a setting is set to, in words.
function says(key, v) {
  return { polling: () => `${v.usb} Hz`, step: () => `${v}`, inversion: () => words([v.x && 'left and right flipped', v.y && 'up and down flipped'].filter(Boolean)) || 'not flipped',
    vibration: () => `grips ${v.leftGrip}% and ${v.rightGrip}%, triggers ${v.leftTrigger}% and ${v.rightTrigger}%, ${v.mode}`,
    deadzones: () => words(['left', 'right'].map(s => `${s} ${v[s].center}% center, ${v[s].outer}% outer`)),
    curve: () => v.map(q => `${q.y}%`).join(' '), trigger: () => `${v.min}% to ${v.max}%, ${v.travel}`, button: () => v.other ? describe(v) : v,
    paddle: () => plain(v)?.target ?? describe(v), light: () => `${lit(v) ? v.mode : 'Off'}, ${hex(v.color)}, ${Math.round(v.brightness / 2.55)}%` }[key.split('.')[0]]();
}
// The same for a list of edits. It stops after five, like `brief`.
const described = (keys, d) => [...keys.slice(0, 5).map(k => `${label(k)}: ${says(k, d[k])}`), keys.length > 5 && `And ${keys.length - 5} more`].filter(Boolean).join('. ');
// The parts of a setting: what each is called, what it's set to, and that again more exactly.
function parts(key, v) {
  const on = b => b ? 'On' : 'Off', all = o => Object.entries(o).map(([name, text]) => [name, text, text]);
  return { deadzones: () => all({ 'left center': `${v.left.center}%`, 'left outer': `${v.left.outer}%`, 'right center': `${v.right.center}%`, 'right outer': `${v.right.outer}%` }),
    vibration: () => all({ 'left grip': `${v.leftGrip}%`, 'right grip': `${v.rightGrip}%`, 'left trigger': `${v.leftTrigger}%`, 'right trigger': `${v.rightTrigger}%`, 'trigger rumble type': v.mode }),
    inversion: () => all({ 'flip left and right': on(v.x), 'flip up and down': on(v.y) }),
    trigger: () => all({ travel: v.travel, 'starts at': `${v.min}%`, 'full at': `${v.max}%` }),
    light: () => [['effect', lit(v) ? v.mode : 'Off', `${on(v.on)}, ${v.mode}`], ['color', hex(v.color), hex(v.color)], ['brightness', `${Math.round(v.brightness / 2.55)}%`, `${v.brightness} of 255`]],
    curve: () => [['', Object.keys(PRESETS[v.length] ?? {}).find(n => same(PRESETS[v.length][n], v)) ?? says(key, v), v.map(q => `${q.x}/${q.y}`).join(' ')]],
    paddle: () => { const b = plain(v); return [['', says(key, v), b ? `${b.target}, held ${b.hold} ms, then ${b.gap} ms` : says(key, v)]]; } }[key.split('.')[0]]?.() ?? all({ '': says(key, v) });
}
// What Apply would change: the name, what it was and what it becomes. Of a setting with parts, only the parts that change.
function differences(key) {
  const was = fresh()[key], now = draft[key];
  if (was === null) return [[label(key), 'Couldn’t read this', says(key, now)]];
  const before = parts(key, was);
  return parts(key, now).map(([name, text, exact], i) => [[label(key), name].filter(Boolean).join(', '), ...before[i].slice(1), text, exact])
    .filter(([, , a, , b]) => a !== b).map(([name, a, a2, b, b2]) => a === b ? [name, a2, b2] : [name, a, b]);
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
    const k = `button.${b}`, v = draft[k], turbo = settings.turbo[b];
    return `<div><span>${b}${turbo && turbo !== 'Off' ? `<span class="dim sm"> ${turbo} turbo</span>` : ''}<span class="dim sm says" data-says="${k}"></span></span>${v === null ? unread : select(b, k, '', [['', 'Other'], ...TARGETS])}</div>`;
  }).join('') + `</div>
    <h2>Extra buttons</h2><p class="dim sm">Each one presses a controller button for as long as you hold it.</p>` +
    PADDLES.map(p => {
      const k = `paddle.${p}`, name = `<span>${p}<span class="dim sm"> ${EXTRA[p]}</span></span>`;
      if (draft[k] === null) return `<div class="extra">${name}${unread}</div>`;
      return `<div class="extra">${name}${select(p, k, 'target', [['', 'Set in the ZD app'], ...TARGETS, ...(p === 'M3' || p === 'M4' ? Object.keys(FRONT) : []), NOTHING])}<div class="dim sm says" data-says="${k}"></div></div>`;
    }).join('') + '<p class="dim sm about">Macros, keyboard keys and turbo are set in the ZD app. LegendCTL shows them, and keeps macros and keys in saved profiles and restore points, but not turbo.' + (Object.values(settings.turbo).includes(null) ? ' It couldn’t read some of the turbo settings.' : '') + '</p>',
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
    return `<h2>On the controller</h2><div class="cards">${Array.from({ length: PROFILES }, (_, i) => `<button class="card" data-do="edit" data-id="${i}"><span class="tag sm"></span><b>${nth(i)}</b>${'<span class="dim sm"></span>'.repeat(3)}</button>`).join('')}</div>
      <div class="using"><span id="using"></span><button class="btn go" data-do="use"></button></div>
      ${aside.some(a => a.profile === editing) ? '<h2>Changes set aside</h2>' : ''}${aside.map((a, i) => a.profile !== editing ? '' : row(esc(described(changes(a.settings, a.draft), a.draft)), `From before ${esc(words(a.before))}, ${when(a.at, 'medium')}`,
        `<div class="pair"><button class="btn" data-do="bring" data-id="${i}">Bring back</button><button class="btn" data-do="forget" data-id="${i}">Delete</button></div>`)).join('')}
      <h2>Saved in this browser</h2><form class="row" data-form="save"><div>Save ${nth(editing)} here<div class="dim sm">Keeps everything you can change here, macros and keyboard keys, with changes you haven’t applied yet</div></div>
      <div class="pair"><input class="text" name="name" maxlength="64" placeholder="Name" aria-label="Profile name" autocomplete="off"><button class="btn">Save</button></div></form>` +
      saved.map(p => `<form class="row" data-form="rename" data-id="${esc(p.id)}">${p.id === renaming ? `<div><input class="text" name="name" maxlength="64" value="${esc(p.name)}" aria-label="New name" autocomplete="off"></div><div><button class="btn">Rename</button></div>` :
        `<div>${esc(p.name)}<div class="dim sm">Saved ${when(p.last_modified_at)}</div></div><div class="pair"><button type="button" class="btn" data-do="load" data-id="${esc(p.id)}" aria-label="Load ${esc(p.name)} into ${nth(editing)}">Load into ${nth(editing)}</button>
        <details><summary class="btn" aria-label="More for ${esc(p.name)}">More</summary><div>${Object.entries(MORE).map(([what, text]) => `<button type="button" data-more="${what}" data-id="${esc(p.id)}">${text}</button>`).join('')}</div></details></div>`}</form>`).join('') +
      (undoable ? row(esc(undoable.what), '', '<button class="btn" data-do="restore">Bring it back</button>') : '') +
      `<h2>Restore points</h2><p class="dim sm">Saved in this browser before each change. The name says which profile it was. Loading one puts it into ${nth(editing)}. LegendCTL keeps ${MAX_POINTS}: the first one for each profile, and the newest.</p>` +
      (old.length ? old.slice(0, allPoints ? old.length : 5).map(p => row(esc(p.name), when(p.created_at) + (/^Profile \d,/.test(p.name) ? gaps(p) : '. From an older version of this page, so it’s Profile 1 without the extra buttons'), `<button class="btn" data-do="point" data-id="${esc(p.id)}" aria-label="Load the settings from ${when(p.created_at)}">Load</button>`)).join('') : row('None yet', '', '')) +
      (old.length > 5 && !allPoints ? row('', '', `<button class="btn" data-do="points">Show all ${old.length}</button>`) : '') +
      '<h2>Files</h2>' + row('Import', 'A backup, or profiles and restore points from the PC app. Its profiles are in %APPDATA%\\ZDUltimateLegend\\wrapper_profiles', '<button class="btn" data-do="import">Choose files</button>') +
      row('Back up', 'Puts all your profiles and restore points in one file. Clearing Chrome’s site data deletes the ones kept here', '<button class="btn" data-do="backup">Save backup</button>');
  },
  conn: () => row('Polling rate', 'How often the controller reports to your PC. 8000 Hz needs firmware 1.18 or newer', draft.polling ? select('Polling rate', 'polling', 'usb', RATES.map(r => [r, `${r} Hz`])) : unread) +
    row('Firmware', '', settings.info?.firmware ?? unread) +
    '<h2>Set in the ZD app</h2><p class="dim sm">LegendCTL shows these but can’t change them.</p>' +
    row('Motion controls', '', settings.motion ?? unread) + row('Swapped controls', '', settings.swap ?? unread) + row('Goes to sleep', 'When you’re not using it', settings.sleep ?? unread) +
    '<h2>Help</h2>' +
    row('Details for a bug report', 'Copies these settings and your browser’s version as text', '<button class="btn" data-do="copy">Copy details</button>') +
    (installer ? row('Install', 'Opens LegendCTL in its own window', '<button class="btn" data-do="install">Install</button>') : '') +
    `<p class="dim sm about">${ABOUT}</p>`,
};

// Text that came from a person or a file, made safe to put in the page.
const esc = s => s.replace(/[&<>"]/g, c => `&#${c.charCodeAt(0)};`);
const when = (iso, timeStyle = 'short') => new Date(iso).toLocaleString('en', { dateStyle: 'medium', timeStyle });

// What a restore point is missing.
const gaps = p => { const keys = points.missing(p); return keys.length ? `. Without ${list(keys)}, which couldn’t be read` : ''; };

const ABOUT = 'LegendCTL is an independent, open-source project, not affiliated with or endorsed by ZD Gaming. Your settings and profiles stay in this browser. <a href="https://github.com/EvilHumphrey/LegendCTL" target="_blank" rel="noopener noreferrer">Source code</a>';
const CONNECT = '<button class="btn go" data-do="connect">Connect controller</button>';
const MORE = { rename: 'Rename', replace: 'Replace with what’s on screen', save: 'Save as a file', remove: 'Delete' };
// Without a controller the Profiles page can't open, but what's saved here can still be taken along.
function stored() {
  const n = [[profiles.all().length, 'profile'], [points.all().length, 'restore point']].filter(([n]) => n).map(([n, what]) => `${n} ${what}${n === 1 ? '' : 's'}`);
  return n.length ? `<div class="pair"><button class="btn" data-do="backup">Save backup</button><span class="dim sm">${words(n)} saved in this browser</span></div>` : '';
}
const MESSAGES = {
  start: () => ['Connect your controller', `<p>Plug it in with a USB cable, and unplug any other ZD controller. Close the ZD app and the LegendCTL PC app first, so only one app is talking to the controller.</p>${CONNECT}<p class="dim sm">This web version is new. It needs firmware 1.18 or newer. ${ABOUT}</p>`],
  mixed: () => ['Only part of an update arrived', '<p>Check your internet connection, then reload this page. Nothing was sent to your controller.</p>'],
  unsupported: () => ['Open this in Chrome or Edge', '<p>This browser can’t talk to controllers over USB.</p>'],
  reading: () => ['Reading your settings', '<div class="bar"><i id="progress"></i></div>'],
  silent: () => ['Your controller didn’t answer', `<p>Close the ZD app and the LegendCTL PC app, unplug the controller, plug it back in and connect again. If it still doesn’t answer, its firmware is probably older than 1.18, which can’t share settings over USB.</p>${CONNECT}`],
  unplugged: () => ['Controller unplugged', `<p>Plug it back in and your settings will load again.</p>${CONNECT}`],
  failed: () => ['Lost touch with the controller', `<p>Another app may be using it. Close the ZD app and the LegendCTL PC app, unplug the controller, plug it back in and connect again.</p><p class="dim sm" id="why"></p>${CONNECT}`],
};

let scene = null;
// Draws the page around the profile cards. They stay, or a click or the keyboard's place on one would be lost.
function fill(html) {
  const t = document.createElement('template'), old = $('page').querySelector('.cards');
  t.innerHTML = html;
  const parts = [...t.content.childNodes], i = parts.findIndex(n => n.matches?.('.cards'));
  if (!old || i < 0) return $('page').replaceChildren(...parts);
  for (const n of [...$('page').childNodes]) if (n !== old) n.remove();
  old.before(...parts.slice(0, i));
  old.after(...parts.slice(i + 1));
}

function render(focus = false) {
  outdated = false;
  const ready = state === 'ready';
  for (const b of $('nav').querySelectorAll('button')) {
    b.disabled = !ready;
    if (ready && b.dataset.page === page) b.setAttribute('aria-current', 'page'); else b.removeAttribute('aria-current');
  }
  const [title, body] = ready ? [PAGES[page], VIEWS[page]()] : MESSAGES[state]();
  $('title').textContent = title;
  fill(ready ? body : `<div class="intro">${body}${['reading', 'mixed'].includes(state) ? '' : `<div id="kept">${stored()}</div>`}</div>`);
  if ($('why')) $('why').textContent = problem;
  $('side').hidden = !(ready && (page === 'sticks' || page === 'trig'));
  $('which').hidden = !ready || page === 'prof';
  for (const b of $('side').children) b.setAttribute('aria-pressed', b.dataset.side === side);
  scene?.look(ready && page !== 'prof' ? (page === 'sticks' ? side : page) : 'home');
  sync();
  if (focus) $('title').focus();
}

const at = (o, path) => path && o?.steps ? plain(o)?.[path] ?? '' : path ? path.split('.').reduce((v, p) => v[p], o) : o;

// Brings every control, the 3D controller and the footer in line with `draft`.
function sync() {
  const ready = state === 'ready';
  if (ready && outdated && !busy) return render();
  if (ready) for (const el of $('page').querySelectorAll('[data-k]')) {
    const { k, p, v, unit } = el.dataset, z = draft[k];
    const value = p === 'effect' ? (lit(z) ? z.mode : 'Off') : at(z, p);
    if (v) el.setAttribute('aria-pressed', String(value) === v);
    else if (el.type === 'checkbox') el.checked = value;
    else if (el.type === 'color') el.value = hex(value);
    else el.value = value?.other || value === null ? '' : value;
    if (el.type === 'range') {
      el.style.setProperty('--v', `${(value - el.min) / (el.max - el.min) * 100}%`);
      const text = unit === 'byte' ? `${Math.round(value / 2.55)}%` : value + unit;
      el.nextElementSibling.textContent = text;
      el.setAttribute('aria-valuetext', text);
    }
  }
  if (ready) for (const el of $('page').querySelectorAll('[data-says]')) { const v = draft[el.dataset.says]; el.textContent = v?.other || v?.steps && !plain(v) ? describe(v) : ''; }
  if (ready) profilesOnController();
  // One thing at a time, for what's saved here.
  for (const b of $('page').querySelectorAll('[data-form] button, [data-more], [data-do=load], [data-do=point], [data-do=restore], [data-do=import]')) b.disabled = !!saving;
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
    const strip = z => lit(z) ? hex(z.color) : null;
    scene?.paint(strip(draft['light.1']), strip(draft['light.2']));
  }
  // What came of saving something shows once the page isn't busy, or reading another profile would wipe it. So would Apply, also after unplugging.
  if ((!busy || busy !== 'apply' && ['unplugged', 'failed'].includes(state)) && late.length) { notes = [...notes, ...late]; late = []; }
  const n = edited().length, working = !!busy, said = ready || !notes.length || !untold ? notes : [...notes, whatsAside()];
  // Nothing can be edited meanwhile, so don't let it look like it.
  $('page').inert = ready && working && opening === null;
  // While another profile is being read, everything but the cards is still about the last one.
  for (const el of $('page').children) el.inert = ready && opening !== null && !el.matches('.cards');
  $('note').replaceChildren(...(busy === 'apply' ? [progress] : opening !== null ? [`Reading ${nth(opening)}`] : n && !notes.length ? [`${n} ${n === 1 ? 'change' : 'changes'} not applied yet.`] :
    said.length ? said : [ready ? `This is what ${nth(editing)} had when last read.` : 'Your settings only change when you press Apply.', waiting().length ? `Not applied yet: your changes to ${words(waiting())}.` : '',
      aside.length ? whatsAside() : ''].filter(Boolean)).map(t => Object.assign(document.createElement('div'), { textContent: t })));
  $('again').hidden = !ready || (!!n && !Object.values(fresh()).includes(null)) || busy === 'apply';
  $('back').hidden = !ready || !!n || !previous || busy === 'apply';
  $('undo').hidden = $('apply').hidden = !ready || !(n || busy === 'apply');
  see.hidden = !ready || !n || busy === 'apply';
  if (sheet.open) { if (see.hidden || working) sheet.close(); else listChanges(); }
  for (const id of ['again', 'back', 'see', 'undo', 'apply']) $(id).disabled = working;
  $('apply').textContent = busy === 'apply' ? 'Applying' : 'Apply';
}

function listChanges() {
  sheet.querySelector('h2').textContent = `Changes to ${nth(editing)}`;
  sheet.querySelector('tbody').innerHTML = edited().flatMap(differences).map(([name, was, now]) => `<tr><th scope="row">${esc(name)}</th><td class="dim">${esc(was)}</td><td>${esc(now)}</td></tr>`).join('');
}

// The cards, and which profile is being edited or used.
function profilesOnController() {
  const which = $('which');
  which.innerHTML = Array.from({ length: PROFILES }, (_, i) => `<option value="${i}">${nth(i)}${i === inUse ? ' (in use)' : ''}</option>`).join('');
  which.value = opening ?? editing;
  which.disabled = !!busy && opening === null;
  for (const b of $('page').querySelectorAll('.card')) {
    const i = +b.dataset.id, { step, deadzones: d, polling } = i === editing ? fresh() : cards[i] ?? {}, [tag, , ...lines] = b.children;
    b.setAttribute('aria-pressed', i === (opening ?? editing));
    b.setAttribute('aria-busy', i === opening);
    const mine = i === editing ? edited().length : parked[i];
    tag.textContent = i === inUse ? `In use now${mine ? ', edited' : ''}` : mine ? 'Edited' : '';
    tag.classList.toggle('on', i === inUse);
    const zone = z => `${z.center}% and ${z.outer}%`;
    [step ? `Step size ${step}` : 'Couldn’t read this', d ? `Deadzones ${zone(d.left)}${same(d.left, d.right) ? '' : ` left, ${zone(d.right)} right`}` : '', polling ? `${polling.usb} Hz` : ''].forEach((t, n) => { lines[n].textContent = t; });
  }
  const use = $('page').querySelector('[data-do=use]');
  if (!use) return;
  $('using').textContent = `You’re editing ${nth(editing)}${inUse === null ? '. The controller didn’t say which one it’s using.' : inUse === editing ? ', the one in use.' : `. The controller is using ${nth(inUse)}.`}`;
  if (inUse !== editing) $('using').textContent += ` “Use ${nth(editing)}” switches it right away.`;
  use.textContent = `Use ${nth(editing)}`;
  use.style.visibility = inUse === editing ? 'hidden' : 'visible';
  use.disabled = !!busy;
}

function edit(k, p, value) {
  if (busy) return sync();
  notes = [];
  loaded = null;
  const z = draft[k];
  if (FIELDS.get(k).several) {
    // The button it has comes with the times it has, so picking that one again isn't a change.
    draft[k] = settings[k] && plain(settings[k])?.target === value ? structuredClone(settings[k]) : bind({ target: value });
    return sync();
  }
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

// Reads the controller. `which` is the profile to show, or nothing for the one in use.
async function load(d, keep = [], which = null) {
  if (busy) return;
  busy = 'read';
  previous = null;
  if (d === device) park(); else lose();
  device = d;
  settings = draft = null;
  stale = [];
  notes = keep;
  show('reading');
  const p = new Controller(d, stuck.set);
  try {
    const s = await alone(d, async () => {
      pad?.retire();
      pad = p;
      await p.open();
      const used = await p.inUse(), shown = which ?? used ?? 0;
      const all = await p.readAll(v => { if ($('progress')) $('progress').style.width = `${v * 100}%`; }, {}, shown), others = [];
      if (all) for (let i = 0; i < PROFILES; i++) others[i] = i === shown ? null : await p.glance(i);
      // It may have switched since it was asked.
      if (device === d) [inUse, editing] = [all ? all.info?.profile ?? null : used, shown];
      if (device === d && all) cards = others.with(shown, glance(all));
      return all;
    });
    if (device !== d) return;
    busy = '';
    if (s) open(s);
    if (s && edited().length && !notes.includes(KEPT)) notes.push(KEPT);
    if (s && untold) { notes.push(whatsAside()); untold = false; }
    show(s ? 'ready' : 'silent');
    if (!s) await p.close();
  } catch (e) {
    if (device === d) { busy = ''; lose(); show('failed', e.message); }
    p.retire();
    await p.close().catch(() => {});
  } finally { busy = ''; sync(); replaced(); }
}

// Shows the profile that was just read, with the edits that were waiting for it.
function open(s) {
  const kept = parked[editing];
  delete parked[editing];
  [settings, draft, stale, loaded] = [s, structuredClone(s), [], null];
  if (!kept) return;
  ({ settings, draft } = kept);
  refresh(s);
}

// Only allowed controllers show up here. With two plugged in, the person picks one.
async function known() {
  const found = (await navigator.hid.getDevices()).filter(d => pickInterface([d]));
  if (found.length === 1 && !device && !busy) load(found[0], before());
}
// What happened before it was unplugged isn't about whatever is plugged in now.
const before = () => notes.length ? ['Before the controller was unplugged:', ...notes] : [];

// A controller plugged in while the page was still busy with the last one.
function replaced() {
  const { d, keep } = chosen ?? {};
  chosen = null;
  // The one that was picked goes before one that connected by itself.
  if (d && d !== device) load(d, device ? keep : before()); else if (state === 'unplugged') known();
}

async function connect() {
  let devices;
  try { devices = await navigator.hid.requestDevice({ filters: [DEVICE_FILTER] }); } catch (e) { return show('failed', e.message); }
  if (!devices.length) return; // The person closed the picker.
  const d = pickInterface(devices);
  if (!d) return show('failed', 'The browser found the controller but not its settings connection.');
  if (!busy) return load(d, state === 'unplugged' ? before() : []);
  chosen = { d, keep: [...notes] };
  if (!device) show('reading');
}

// Shows another of the controller's profiles, for editing. The controller keeps using the same one.
async function choose(p) {
  if (opening !== null) { opening = p; return sync(); } // Still reading. The last one picked is the one to open.
  if (busy || p === editing) return sync();
  opening = p;
  let q, next;
  await quietly(async pad => {
    const heard = [];
    do { q = opening; if (q !== editing) heard.push([q, await pad.readAll(undefined, {}, q)]); } while (q !== opening);
    return () => {
      [next, opening] = [opening, null];
      // The ones that were only picked for a moment count too.
      for (const [i, s] of heard) if (s) { cards = cards.with(i, glance(s)); inUse = s.info?.profile ?? null; } else { missed(); notes = [`Couldn’t read ${nth(i)}.`]; }
      const s = heard.at(-1)?.[1];
      if (q === editing || !s) return;
      park();
      [editing, previous] = [q, null];
      open(s);
    };
  });
  opening = null;
  sync();
  if (next !== undefined && next !== q) choose(next); // Picked just as the reading ended.
}

// Switches the controller itself to the profile on screen.
async function use() {
  const p = editing;
  await quietly(async (pad, d) => {
    if (!await onlyOne(d)) return () => { notes = ['Two controllers are plugged in. Unplug one, then try again. Nothing was sent.']; };
    const done = await pad.use(p), now = done ? p : await pad.inUse();
    return () => {
      inUse = now;
      switched = now === p ? `The controller is using ${nth(p)} now.` : now === null ? `Couldn’t confirm that the controller switched to ${nth(p)}.` : `The controller didn’t switch. It’s using ${nth(now)}.`;
      notes = [switched];
    };
  });
}

// Talks to the controller without leaving the page. `job` returns what to show afterwards.
async function quietly(job, note = []) {
  if (busy) return;
  busy = 'read';
  notes = note;
  sync();
  const d = device, p = pad;
  try {
    const done = await alone(d, () => job(p, d));
    busy = '';
    if (device === d) { notes = []; done(); render(); }
  } catch (e) {
    busy = '';
    if (device === d) { lose(); show('failed', e.message); }
  }
  sync();
  replaced();
}

// The button on the controller can switch profiles too, so keep an eye on it while that's on screen.
async function follow() {
  if (state !== 'ready' || busy || page !== 'prof' || document.hidden) return;
  const d = device, p = pad;
  const now = await alone(d, () => busy ? undefined : p.inUse()).catch(() => null);
  if (now === undefined || device !== d || busy || state !== 'ready' || now === inUse) return;
  inUse = now;
  notes = notes.filter(n => n !== switched); // It said which one was in use before.
  sync();
}

function outcome({ results }) {
  const by = status => Object.keys(results).filter(k => results[k].status === status);
  const saved = by('saved'), different = by('different'), unsure = by('unsure'), unsent = by('unsent');
  return [
    saved.length && `Saved in ${nth(editing)} and read back from the controller: ${list(saved)}.`,
    different.length && `Didn’t save: ${list(different)}. The controller still reports something else.`,
    unsure.length && `Couldn’t confirm: ${list(unsure)}. ${unsure.length === 1 ? 'It' : 'They'} may or may not have saved.`,
    unsent.length && `Not sent: ${list(unsent)}.`,
  ].filter(Boolean);
}

async function apply() {
  await applyEdits();
  replaced();
}

// `to` as far as it can still be asked for, given what the controller has now, or nothing if it can't be.
function again(key, from, to, now) {
  if (now === null || Array.isArray(to) && to.length !== now.length) return; // Unread, or a different kind of curve.
  const v = putBackField(key, to, from, now);
  try { FIELDS.get(key).write(v); return v; } catch {}
}

// Puts an edit back on top of newer settings, or says that it's gone.
function keepEdit(k, from, to) {
  const v = again(k, from, to, settings[k]);
  draft[k] = structuredClone(v ?? settings[k]); // Its own copy, so the next edit doesn't change `settings` too.
  if (v === undefined) notes.push(`Your change to ${label(k)} doesn’t fit what the controller has now, so it’s gone.`);
}

async function applyEdits() {
  if (busy || !edited().length) return;
  const d = device, p = pad, from = settings, to = structuredClone(draft), keys = changes(from, to);
  busy = 'apply';
  previous = null;
  notes = [];
  progress = 'Checking your controller';
  sync();
  let r, seen = null, without = [];
  try {
    r = await alone(d, async () => {
      const one = await onlyOne(d);
      if (device !== d) throw new Error('The controller was unplugged.');
      if (!one) return null;
      // Read again for the restore point: other settings may have changed since the page did.
      const fresh = await p.readAll(undefined, {}, from.profile);
      if (!fresh) throw new Error('The controller didn’t answer.');
      // It has to include everything about to change.
      const gap = keys.find(k => !same(fresh[k], from[k]));
      if (gap) return { stopped: fresh[gap] === null ? 'unreadable' : 'moved', key: gap, results: {}, settings: fresh };
      seen = fresh;
      without = [...FIELDS.keys()].filter(k => fresh[k] === null);
      await points.add(`${nth(from.profile)}, before changing ${brief(keys)}`, fresh);
      if (device !== d) throw new Error('The controller was unplugged.');
      const done = await p.apply(from, to, (n, of) => { progress = `Applying ${Math.min(n + 1, of)} of ${of}`; sync(); }, () => onlyOne(d));
      return done.key && !Object.keys(done.results).length ? { ...done, settings: await p.readAll(undefined, {}, from.profile) } : done;
    });
  } catch (e) {
    // Controller.apply() only throws if it sent nothing.
    busy = '';
    notes = [e.name === 'QuotaExceededError' ? 'There’s no room left to save a restore point, so nothing was sent. Back up your profiles, then delete some.' : 'Nothing was sent.'];
    if (device !== d) return sync();
    if (e.name !== 'QuotaExceededError') { lose(); return show('failed', e.message); }
    refresh(seen);
    return render();
  }
  busy = '';
  if (!r) {
    notes = ['Two controllers are plugged in. Unplug one, then apply again. Nothing was sent.'];
    return sync();
  }

  if (r.key && !Object.keys(r.results).length) {
    const why = r.stopped === 'moved' ? `${label(r.key)} changed on the controller since this page read it` : `Couldn’t read ${label(r.key).toLowerCase()} first`;
    notes = [`${why}, so nothing was sent.`];
    if (device === d) if (r.settings) refresh(r.settings); else missed();
    return device === d ? render() : sync();
  }
  notes = outcome(r);
  if (without.length) notes.push(`The restore point doesn’t have ${list(without)}, because ${without.length > 1 ? 'they' : 'it'} couldn’t be read.`);
  if (r.key) notes.push(r.stopped === 'moved' ? `Stopped because ${label(r.key)} changed on the controller at the same time.` : `Stopped because ${label(r.key)} couldn’t be read.`);
  if (r.stopped === 'crowded') notes.push('Stopped because another controller was plugged in. Unplug one, then apply again.');
  if (device !== d) return sync(); // Unplugged meanwhile: that message is already on screen, now with the outcome.
  if (!r.settings) { lose(); return show('failed', 'The controller stopped answering partway.'); }
  settings = r.settings;
  inUse = settings.info?.profile ?? null;
  loaded = null;
  // Keep whatever isn't known to have stuck as an unapplied change, so Apply tries it again. Not on the page
  // if it can't be read now: the controller may have the old value or the new one, so nothing tells what's a change.
  const left = keys.filter(k => r.results[k].status !== 'saved'), unknown = left.filter(k => settings[k] === null);
  stale = [];
  draft = structuredClone(settings);
  for (const k of left) if (settings[k] !== null) keepEdit(k, from[k], to[k]);
  if (unknown.length) notes.push(setAside(unknown, { settings: from, draft: to }, 'the controller stopped answering'));
  const undoable = keys.filter(k => r.results[k].status === 'saved');
  previous = undoable.length ? { from, to, keys: undoable } : null;
  render();
}

// Puts other edits on the page with `put`, and sets aside the ones that were there. It reads the
// controller first, so what the page says about the differences is true now.
const instead = (put, before, failed) => quietly(async pad => {
  const s = await pad.readAll(undefined, {}, editing);
  return () => {
    if (!s) { missed(); notes = [`Couldn’t read ${nth(editing)}, so ${failed}.`]; return; }
    const was = loadedStill() ? null : { settings, draft };
    refresh(s);
    reset();
    notes = [];
    put();
    const lost = was ? changes(was.settings, was.draft).filter(k => !same(draft[k], was.draft[k])) : [];
    if (lost.length) notes.push(setAside(lost, was, before));
  };
}, [`Checking ${nth(editing)} first.`]);

function bringBack(a) {
  if (busy) return;
  undoable = null;
  instead(() => {
    aside = aside.filter(b => b !== a);
    const keys = changes(a.settings, a.draft), rest = keys.filter(k => again(k, a.settings[k], a.draft[k], settings[k]) === undefined);
    for (const k of keys) if (!rest.includes(k)) keepEdit(k, a.settings[k], a.draft[k]);
    const there = keys.filter(k => !rest.includes(k) && !edited().includes(k));
    if (edited().length) notes.unshift('Your changes are back, but not applied yet.');
    if (there.length) notes.push(there.length === keys.length ? 'The controller already has those changes.' : `The controller already has your ${there.length > 1 ? 'changes' : 'change'} to ${list(there)}.`);
    if (!rest.length) return;
    aside.unshift({ ...a, draft: { ...a.settings, ...Object.fromEntries(rest.map(k => [k, a.draft[k]])) } });
    notes.push(`Still set aside: ${list(rest)}. ${rest.length > 1 ? 'They' : 'It'} couldn’t be read, or your change doesn’t fit what the controller has now.`);
  }, 'you brought others back', 'nothing was brought back');
}

// Puts saved settings on the page. Like any other edit, nothing changes until Apply.
function loadSaved(from, id) {
  undoable = renaming = null;
  let saved;
  try { saved = from.get(id); } catch (e) { notes = [`That didn’t work. ${e.message}`]; return render(); }
  const p = from === points ? { ...saved, name: when(saved.created_at) } : saved;
  instead(() => { putOnPage(p); loaded = { from, p: saved, draft: structuredClone(draft) }; }, `you loaded “${p.name}”`, `“${p.name}” wasn’t loaded`);
}
// Whether the page only has what was loaded, and that can just be loaded again.
const loadedStill = () => !!loaded && same(draft, loaded.draft) && loaded.from.all().some(q => same(q, loaded.p));
function putOnPage(p) {
  const { values, left } = fit(p.snapshot, settings);
  draft = { ...structuredClone(settings), ...values };
  notes = [edited().length ? `Loaded “${p.name}”. Press Apply to change ${brief(edited())} in ${nth(editing)}.` :
    left.length ? `Nothing in “${p.name}” to change here.` : `Everything in “${p.name}” is the same as what ${nth(editing)} has now.`];
  const odd = profiles.renamed(p).filter(m => edited().includes(`paddle.${m}`));
  if (odd.length) notes.push(`“${p.name}” may be from before some button names were fixed, so ${words(odd)} may do something else than when you saved it. Check ${odd.length === 1 ? 'it' : 'them'} on the Buttons page before you apply.`);
  if (left.length) notes.push(`Left alone: ${list(left)}. This controller keeps ${left.length === 1 ? 'it' : 'them'} differently, or it couldn’t be read.`);
}
function download(name, data) {
  const a = Object.assign(document.createElement('a'), { href: URL.createObjectURL(new Blob([JSON.stringify(data, null, 2)], { type: 'application/json' })), download: name });
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 60000);
}
const fileName = s => s.replace(/[^\p{L}\p{N} _-]/gu, '').trim() || 'profile';

// Everything the Profiles page does to what's saved. None of it touches the controller.
async function keep(what, id, name) {
  if (busy || saving) return;
  if (what === 'load') return loadSaved(profiles, id);
  if (what === 'point') return loadSaved(points, id);
  const undo = undoable, from = nth(editing);
  // Something that was only read before counts as unread: part of it may have changed since.
  const now = { ...draft, ...Object.fromEntries(stale.map(k => [k, null])) }, unread = [...FIELDS.keys()].filter(k => now[k] === null);
  let said = [];
  undoable = renaming = null;
  notes = [];
  saving++;
  sync();
  try {
    if (what === 'add') said = [`Saved “${await profiles.add(name, now)}”.`, unread.length ? `${list(unread)} couldn’t be read, so ${unread.length > 1 ? 'they aren’t' : 'it isn’t'} in it.` : ''].filter(Boolean);
    else if (what === 'ask') renaming = profiles.get(id).id;
    else if (what === 'rename') await profiles.rename(id, name);
    else if (what === 'save') {
      const p = profiles.get(id), [only, newer] = webOnlyNames(p);
      download(`${fileName(p.name)}.json`, asFile(p));
      if (only.length) said.push(`The PC app can’t use ${words(only)} from this file, so it leaves ${only.length === 1 ? 'that one' : 'those'} out. This page can.`);
      if (newer.length) said.push(`PC app 2.6.8 and older can’t use ${words(newer)} from this file. Newer versions can.`);
    } else if (what === 'replace') {
      const { was, now: after, lost } = await profiles.replace(id, now);
      if (lost) said = [`“${was.name}” wasn’t replaced, because it has settings that couldn’t be read from ${from}: ${list(lost)}. Press Read again and try once more, or save a new one.`];
      else undoable = { what: `Replaced “${was.name}”`, p: was, after };
    } else if (what === 'remove') {
      const was = await profiles.remove(id);
      undoable = { what: `Deleted “${was.name}”`, p: was };
    } else if (what === 'restore') await profiles.restore(undo.p, undo.after);
  } catch (e) {
    said = [e.name === 'QuotaExceededError' ? 'This browser has no room left for that. Back up your profiles, then delete some.' : `That didn’t work. ${e.message}`];
    if (what === 'restore') undoable = undo; // So it can be tried again.
  } finally { saving--; }
  if (undoable && !said.length && page !== 'prof') said = [`${undoable.what}. You can bring it back on the Profiles page.`];
  told(said);
  $('page').querySelector('[data-form=rename] input')?.select();
}

// Shows what came of saving something, also if the controller was unplugged meanwhile.
function told(said) {
  late.push(...said);
  outdated = true;
  if (state === 'ready' && !busy) return render();
  if ($('kept')) $('kept').innerHTML = stored();
  sync();
}

function chooseFiles() {
  const input = Object.assign(document.createElement('input'), { type: 'file', accept: '.json,application/json', multiple: true });
  input.addEventListener('change', () => importFiles([...input.files]));
  input.click();
}
async function importFiles(files) {
  if (!busy) notes = [];
  const added = [], problems = [];
  let fine = 0, old = 0, tooOld = 0;
  saving++;
  sync();
  for (const f of files) try { const r = await importFile(f); added.push(...r.added); old += r.points; tooOld += r.tooOld; fine++; } catch (e) { problems.push(`Couldn’t import ${f.name}. ${e.name === 'QuotaExceededError' ? 'This browser has no room left.' : e.message}`); }
  saving--;
  const got = [...(added.length > 5 ? [`${added.length} profiles`] : added), ...(old ? [`${old} restore ${old === 1 ? 'point' : 'points'}`] : [])];
  told([got.length ? `Imported ${words(got)}.` : fine && !tooOld ? 'You already have everything in there.' : '',
    tooOld && `Left out ${tooOld} restore ${tooOld === 1 ? 'point' : 'points'} older than the ones kept here.`, ...problems].filter(Boolean));
}

// Shows newer values from the controller, keeping any edits on top of them.
const KEPT = 'Your changes are still here, but not applied yet.';
function refresh(newer) {
  const old = settings, mine = draft, next = { ...old, ...newer }, missed = changes(old, mine).filter(k => next[k] === null);
  for (const k of missed) next[k] = old[k]; // Without a value to edit, the edit would be lost.
  stale = missed;
  if (missed.length) notes.push(`Couldn’t read ${list(missed)} just now.`);
  inUse = newer.info?.profile ?? null;
  // Which profile is in use isn't one of its settings, and a turbo that couldn't be read hasn't changed.
  const differs = (a, b) => a !== null && b !== null && !same(a, b);
  const changed = Object.keys(next).some(k => !['info', 'turbo'].includes(k) && differs(next[k], old[k])) || SLOTS.some(b => differs(next.turbo[b], old.turbo[b]));
  if (!changed && [...FIELDS.keys()].every(k => same(next[k], old[k]))) { settings = next; return; }
  // An old-style curve next to a new-style one was never real.
  if (next['curve.left']?.length + next['curve.right']?.length === 11) for (const k of ['curve.left', 'curve.right']) if (next[k].length === 3) next[k] = null;
  settings = next;
  draft = structuredClone(next);
  previous = null;
  if (changed) notes.push('Your controller’s settings had changed, so this page now shows the new ones.');
  for (const k of changes(old, mine)) keepEdit(k, old[k], mine[k]);
  if (edited().length) notes.push(KEPT);
}

async function copy(button) {
  // Which profile is in use can have changed since the settings were read.
  const now = fresh(), text = JSON.stringify({ settings: { ...now, info: now.info && { ...now.info, profile: inUse } }, not_read_last_time: stale, stats: pad.stats, browser: navigator.userAgent }, null, 1);
  try { await navigator.clipboard.writeText(text); button.textContent = 'Copied'; } catch { button.textContent = 'Couldn’t copy'; }
}

$('nav').insertAdjacentHTML('beforeend', Object.entries(PAGES).map(([k, n]) => `<button data-page="${k}"><svg viewBox="0 0 18 18" aria-hidden="true">${ICONS[k]}</svg>${n}</button>`).join(''));
$('nav').addEventListener('click', e => { const b = e.target.closest('button'); if (b) { page = b.dataset.page; renaming = null; render(); } });
$('side').addEventListener('click', e => { if (e.target.dataset.side) { side = e.target.dataset.side; render(); } });
$('again').addEventListener('click', () => { if (device) load(device, [], editing); });
$('which').addEventListener('change', e => choose(+e.target.value));
setInterval(follow, 2000);
see.addEventListener('click', () => { listChanges(); sheet.showModal(); });
sheet.lastElementChild.addEventListener('click', () => sheet.close());
$('undo').addEventListener('click', () => { if (busy) return; reset(); notes = []; render(); });
// Only undoes what the last Apply changed, and only on the page. Apply sends it.
$('back').addEventListener('click', () => {
  if (busy || !previous) return;
  for (const k of previous.keys) draft[k] = putBackField(k, previous.from[k], previous.to[k], draft[k]);
  previous = loaded = null;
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
  if (b.dataset.do) ({ edit: () => choose(+id), use, load: () => keep('load', id), point: () => keep('point', id), points: () => { allPoints = true; render(); }, restore: () => keep('restore'),
    bring: () => bringBack(aside[+id]), forget: () => { if (busy) return; aside.splice(+id, 1); notes = []; render(); },
    import: chooseFiles, backup: () => download(`LegendCTL backup ${new Date().toISOString().slice(0, 10)}.json`, backup()), connect, copy: () => copy(b), install: () => installer.prompt() })[b.dataset.do]();
  else if (b.dataset.preset) { const k = `curve.${side}`; edit(k, '', structuredClone(PRESETS[draft[k].length][b.dataset.preset])); }
  else if (b.dataset.more) keep(b.dataset.more === 'rename' ? 'ask' : b.dataset.more, id);
  else if (b.dataset.k) edit(b.dataset.k, b.dataset.p, b.dataset.v);
});
// An open menu closes when something else is clicked or focused, or with Escape.
const closeMenu = (but = null) => { for (const m of $('page').querySelectorAll('details[open]')) if (!m.contains(but)) m.open = false; };
addEventListener('pointerdown', e => closeMenu(e.target));
addEventListener('focusin', e => closeMenu(e.target));
$('page').addEventListener('toggle', e => { if (e.target.open) e.target.lastElementChild.scrollIntoView({ block: 'nearest' }); }, true);
$('page').addEventListener('keydown', e => { const m = e.key === 'Escape' && e.target.closest('details[open]'); if (m) { m.open = false; m.firstElementChild.focus(); } });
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
addEventListener('beforeunload', e => { if (busy === 'apply' || saving || edited().length || waiting().length || aside.length) e.preventDefault(); });
addEventListener('beforeinstallprompt', e => { e.preventDefault(); installer = e; if (state === 'ready' && page === 'conn') render(); });
addEventListener('appinstalled', () => { installer = null; if (state === 'ready') render(); });

// Moves the drawn sticks with the real ones. Skipped if more than one gamepad is on.
const sticks = () => {
  const pads = navigator.getGamepads().filter(p => p?.mapping === 'standard');
  return state === 'ready' && pads.length === 1 ? pads[0].axes.slice(0, 4) : [0, 0, 0, 0];
};
scene = createScene($('pad'), sticks);
if (!scene) $('pad').hidden = true;

if (!whole) show('mixed');
else if (!navigator.hid) show('unsupported');
else {
  render();
  navigator.hid.addEventListener('disconnect', e => {
    if (e.device === chosen?.d) { chosen = null; if (!device) show('unplugged'); }
    if (e.device !== device) return;
    pad?.drop();
    lose();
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
