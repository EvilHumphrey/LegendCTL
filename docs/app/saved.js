// Profiles and restore points. Both are kept in this browser, in the PC app's own
// profile format, so files can move between the two. Nothing here talks to the
// controller: loading one only gives the page values to show.
import { FIELDS, LIGHT_MODES, NOTHING, PADDLES, RATES, RUMBLE_MODES, SLOTS, TARGETS, TRAVEL, ZONES, bind, mapping, plain } from './usb.js';

export const VERSION = 10; // The same as in app.js, which explains it.
const SIDES = ['left', 'right'];
export const MAX_POINTS = 30;
const MAX_FILE = 2e7; // More than a browser keeps for one site, so any backup fits.
const each = (list, f) => Object.fromEntries(list.map(f).filter(Boolean));

// An extra button the way the PC app stores it, or undefined if that would lose something:
// its format only has one controller button, and it always sends the same press length.
function pcTarget(v) {
  const t = v && plain(v)?.target;
  return t === NOTHING ? null : TARGETS.includes(t) && same(v, bind({ target: t })) ? t.toUpperCase() : undefined;
}
// What the PC app's format has no room for. The PC app skips this part of a file.
function webOnly(s) {
  const buttons = each(SLOTS, (b, i) => { const v = s[`button.${b}`]; return v?.other && [i + 1, v.other]; });
  const extra = each(PADDLES, p => { const v = s[`paddle.${p}`]; return v && pcTarget(v) === undefined && [p, v]; });
  return Object.keys({ ...buttons, ...extra }).length ? { web_only: { buttons, extra_buttons: extra } } : {};
}

// The buttons in a saved profile that only this page can use, and the extra buttons
// that PC app versions up to 2.6.8 can't.
export const webOnlyNames = ({ snapshot: { web_only: w } }) => [w ? Object.keys(w.buttons).map(i => SLOTS[i - 1]) : [], w ? Object.keys(w.extra_buttons) : []];

// The page's settings in the PC app's format. Settings that weren't read are left empty.
export function toSnapshot(s) {
  const v = s.vibration, d = s.deadzones, points = (side, n) => s[`curve.${side}`]?.length === n ? s[`curve.${side}`].map(({ x, y }) => ({ x, y })) : null;
  return {
    polling_rate: s.polling ? RATES.indexOf(s.polling.usb) + 1 : null,
    vibration: v ? { left_grip_strength: v.leftGrip, right_grip_strength: v.rightGrip, left_trigger_motor_strength: v.leftTrigger,
      right_trigger_motor_strength: v.rightTrigger, mode: RUMBLE_MODES.indexOf(v.mode) } : null,
    deadzones: d ? { left_center: d.left.center, right_center: d.right.center, left_outer: d.left.outer, right_outer: d.right.outer } : null,
    ...each(SIDES, side => { const i = s[`inversion.${side}`]; return [`axis_inversion_${side}`, i ? { x_inverted: i.x, y_inverted: i.y } : null]; }),
    ...each(SIDES, side => [`sensitivity_${side}`, points(side, 3)]),
    ...each(SIDES, side => [`sensitivity_${side}_8point`, points(side, 8)]),
    ...each(SIDES, side => { const t = s[`trigger.${side}`]; return [`trigger_${side}`, t ? { range_min: t.min, range_max: t.max, mode: TRAVEL.indexOf(t.travel) } : null]; }),
    button_bindings: each(SLOTS, (b, i) => { const t = TARGETS.indexOf(s[`button.${b}`]); return t >= 0 && [i + 1, { target_kind: 1, target_low: 0, target_value: 9 + t }]; }),
    lighting_zones: each(ZONES, (_, i) => { const l = s[`light.${i}`]; return l && [i, { light_on: l.on, mode: LIGHT_MODES.indexOf(l.mode), brightness_byte: l.brightness, color: { r: l.color[0], g: l.color[1], b: l.color[2] } }]; }),
    motion_settings: null,
    back_paddle_bindings: each(PADDLES, p => { const t = s[`paddle.${p}`] ? pcTarget(s[`paddle.${p}`]) : undefined; return t !== undefined && [p, { target: t }]; }),
    step_size: s.step ?? null,
    ...webOnly(s),
  };
}

// The other way round. Only the names below are ever looked at, and every value has
// to be one the controller accepts, in the shape the PC app writes, or the whole
// thing is refused.
const wrong = () => { throw new TypeError('Not a setting.'); };
const nth = (list, v, first = 0) => Number.isInteger(v) && v - first in list ? list[v - first] : wrong();
const table = (v, names) => {
  if (v === null || v === undefined) return {};
  return typeof v === 'object' && !Array.isArray(v) && Object.keys(v).every(k => names.includes(k)) ? v : wrong();
};
const curveOf = n => v => Array.isArray(v) && v.length === n ? v.map(({ x, y }) => ({ x, y })) : wrong();
export function fromSnapshot(p) {
  if (p === null || typeof p !== 'object' || Array.isArray(p)) wrong();
  const s = {}, put = (key, from, make) => {
    if (from === null || from === undefined) return;
    const value = make(from);
    FIELDS.get(key).write(value); // Throws if the value isn't valid. Nothing is sent.
    s[key] = value;
  };
  put('polling', p.polling_rate, v => ({ usb: nth(RATES, v, 1), wireless: [0, 0] }));
  put('vibration', p.vibration, v => ({ leftGrip: v.left_grip_strength, rightGrip: v.right_grip_strength, leftTrigger: v.left_trigger_motor_strength,
    rightTrigger: v.right_trigger_motor_strength, mode: nth(RUMBLE_MODES, v.mode) }));
  put('deadzones', p.deadzones, v => ({ left: { center: v.left_center, outer: v.left_outer }, right: { center: v.right_center, outer: v.right_outer } }));
  for (const side of SIDES) {
    put(`inversion.${side}`, p[`axis_inversion_${side}`], v => ({ x: v.x_inverted, y: v.y_inverted }));
    put(`curve.${side}`, p[`sensitivity_${side}`], curveOf(3));
    put(`curve.${side}`, p[`sensitivity_${side}_8point`], curveOf(8)); // The one that counts, if both are there.
    put(`trigger.${side}`, p[`trigger_${side}`], v => ({ min: v.range_min, max: v.range_max, travel: nth(TRAVEL, v.mode) }));
  }
  const buttons = table(p.button_bindings, SLOTS.map((_, i) => `${i + 1}`)), lights = table(p.lighting_zones, ZONES.map((_, i) => `${i}`)), extra = table(p.back_paddle_bindings, PADDLES);
  for (const [i, b] of SLOTS.entries()) put(`button.${b}`, buttons[i + 1], v => v.target_kind === 1 && v.target_low === 0 ? nth(TARGETS, v.target_value, 9) : wrong());
  for (const i of ZONES.keys()) put(`light.${i}`, lights[i], v => ({ on: v.light_on, mode: nth(LIGHT_MODES, v.mode), brightness: v.brightness_byte, color: [v.color.r, v.color.g, v.color.b] }));
  for (const m of PADDLES) put(`paddle.${m}`, extra[m], v => bind({ target: v.target === null ? NOTHING : TARGETS.find(t => t.toUpperCase() === v.target) }));
  const own = table(p.web_only, ['buttons', 'extra_buttons']), others = table(own.buttons, SLOTS.map((_, i) => `${i + 1}`)), macros = table(own.extra_buttons, PADDLES);
  for (const [i, b] of SLOTS.entries()) put(`button.${b}`, others[i + 1], v => Array.isArray(v) && v.length === 3 && v.every(Number.isInteger) && !buttons[i + 1] ? mapping(...v) : wrong());
  for (const m of PADDLES) put(`paddle.${m}`, macros[m], v => extra[m] || !Array.isArray(v.steps) || [v.click, v.loop].some(f => typeof f !== 'boolean') ? wrong() : !v.steps.length ? bind({ target: NOTHING }) : ({ steps: v.steps.map(({ key, hold, cycle, keyboard }) => ({ key, hold, cycle, keyboard })), click: v.click, loop: v.loop }));
  put('step', p.step_size, v => v);
  if (!Object.keys(s).length) throw new Error('No settings in it.');
  return s;
}

// The extra buttons whose saved name may have meant another button when it was saved: these six had each
// other's names before. Those saved with today's names have `button_names: 2`, only where it matters, since the
// PC app says it doesn't know it. A button saved with its codes, in web_only, always means the same.
const renamed = p => p.button_names === 2 ? [] : PADDLES.filter(m => ['LT', 'RT', 'BACK', 'START', 'LS', 'RS'].includes(p.snapshot.back_paddle_bindings?.[m]?.target));

// What a saved profile would set on the controller whose settings are `now`.
// `left` lists what can't be used there.
export function fit(snapshot, now) {
  const values = {}, left = [];
  for (const [k, v] of Object.entries(fromSnapshot(snapshot))) {
    if (!now[k] || (k.startsWith('curve') && now[k].length !== v.length)) left.push(k);
    else values[k] = k === 'polling' ? { usb: v.usb, wireless: now[k].wireless } : v; // Wireless rates aren't part of a profile.
  }
  return { values, left };
}

const cleanName = v => typeof v === 'string' ? v.toWellFormed().replace(/[\p{Cc}\u202a-\u202e\u2066-\u2069]/gu, '').trim().slice(0, 64) : '';
const time = v => typeof v === 'string' && !Number.isNaN(Date.parse(v)) ? new Date(v).toISOString() : new Date().toISOString();
// Rebuilt from the parts we know, so nothing else in a file is ever kept.
const tidy = p => {
  if (p.schema_version !== 1) wrong();
  const snapshot = toSnapshot(fromSnapshot(p.snapshot)), sure = !renamed(p).length; // A code can become a name here.
  return { schema_version: 1, name: cleanName(p.name) || 'Imported profile', description: cleanName(p.description), created_at: time(p.created_at),
    last_modified_at: time(p.last_modified_at ?? p.created_at), snapshot, ...(sure && renamed({ snapshot }).length && { button_names: 2 }) };
};
const make = (name, settings, description = '') => tidy({ schema_version: 1, name, description, button_names: 2, snapshot: toSnapshot(settings) });

// Whether two names differ only by the numbers `unique` adds, which can cut a long name short.
function akin(a, b) {
  const end = /(?: \(\d+\))*$/, room = 64 - Math.max(a.match(end)[0].length, b.match(end)[0].length);
  const [x, y] = [a, b].map(n => n.replace(end, '').slice(0, room).trimEnd().toLowerCase());
  return x === y;
}
const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);
const sameSettings = (p, q) => same(p.snapshot, q.snapshot) && same(renamed(p), renamed(q));
const withId = p => ({ ...p, id: crypto.randomUUID() });
const noId = ({ id, ...p }) => p;
function unique(name, list) {
  const taken = new Set(list.map(p => p.name.toLowerCase()));
  for (let n = 1; ; n++) {
    const end = n > 1 ? ` (${n})` : '', want = name.slice(0, 64 - end.length) + end;
    if (!taken.has(want.toLowerCase())) return want;
  }
}

// Everything is one record, so a change is saved completely or not at all.
function load() {
  let all;
  try { all = JSON.parse(localStorage.getItem('legendctl-saved')); } catch {}
  return Array.isArray(all?.profiles) && Array.isArray(all.points) ? all : { profiles: [], points: [] };
}
function save(all) {
  localStorage.setItem('legendctl-saved', JSON.stringify(all)); // Throws when the browser is out of room.
  navigator.storage?.persist?.().catch(() => {}); // Asks Chrome not to clear it when space runs low.
}
// Runs `job`, which loads, changes and saves, while no other tab does. Otherwise the last one to save would
// drop what the others just saved. The next one waits a little longer, since a tab only sees what another
// one saved a moment later.
const change = job => new Promise((done, failed) => {
  navigator.locks.request('legendctl-saved', () => {
    try { done(job()); } catch (e) { return failed(e); }
    return new Promise(r => setTimeout(r, 50));
  }).catch(failed);
});
// Another tab may have changed the list, so records go by id, never by position.
const find = (list, id) => { const i = list.findIndex(p => p.id === id); if (i < 0) throw new Error('It was deleted in another tab.'); return i; };

export const profiles = {
  renamed,
  all: () => load().profiles,
  get: id => { const list = load().profiles; return list[find(list, id)]; },
  // `settings` can change while this waits its turn, so it's copied first. The same goes for `replace`.
  add(name, settings) {
    settings = structuredClone(settings);
    return change(() => {
      const all = load(), p = withId(make(unique(cleanName(name) || 'My profile', all.profiles), settings));
      all.profiles.unshift(p);
      save(all);
      return p.name;
    });
  },
  rename: (id, name) => change(() => {
    const all = load(), p = all.profiles[find(all.profiles, id)];
    if (cleanName(name)) p.name = unique(cleanName(name), all.profiles.filter(q => q !== p));
    save(all);
  }),
  // Returns what was there and what is there now. If it has settings that `settings` doesn't, those would be
  // lost, so it stays as it is, and `lost` names them.
  replace(id, settings) {
    settings = structuredClone(settings);
    return change(() => {
      const all = load(), i = find(all.profiles, id), was = all.profiles[i];
      const lost = Object.keys(fromSnapshot(was.snapshot)).filter(k => (settings[k] ?? null) === null);
      if (lost.length) return { was, lost };
      all.profiles[i] = { ...make(was.name, settings, was.description), created_at: was.created_at, id };
      save(all);
      return { was, now: all.profiles[i] };
    });
  },
  // Returns what it deleted.
  remove: id => change(() => {
    const all = load(), [was] = all.profiles.splice(find(all.profiles, id), 1);
    save(all);
    return was;
  }),
  // Undoes one replace or remove, and nothing that happened since. `after` is what the
  // replace left. If that has changed again, the old one comes back next to it.
  restore: (p, after) => change(() => {
    const all = load(), i = all.profiles.findIndex(q => q.id === p.id);
    if (i >= 0 && same(all.profiles[i], after)) all.profiles[i] = p;
    else all.profiles.unshift({ ...(i < 0 ? p : withId(p)), name: unique(p.name, all.profiles) });
    save(all);
  }),
};

// Which of the controller's profiles a restore point is from.
const which = p => p.name.match(/^Profile \d,/)?.[0];
// The newest ones are kept, and the first one from each profile: how it was before LegendCTL changed it.
function trim(list) {
  const first = new Set(new Map(list.map(p => [which(p), p])).values()); // The newest come first, so the last one wins.
  let room = MAX_POINTS - first.size;
  return list.filter(p => first.has(p) || room-- > 0);
}

export const points = {
  all: () => load().points,
  get: id => { const list = load().points; return list[find(list, id)]; },
  // Called right before a change is sent.
  add(name, settings) {
    const p = withId(make(name, settings));
    return change(() => addPoint(p));
  },
  // The settings that couldn't be read when it was made.
  missing(p) { const has = fromSnapshot(p.snapshot); return [...FIELDS.keys()].filter(k => !(k in has)); },
};
function addPoint(p) {
  const all = load();
  // Two of the controller's profiles can be the same, and each needs its own.
  if (all.points[0] && sameSettings(all.points[0], p) && which(all.points[0]) === which(p)) return;
  all.points = trim([p, ...all.points]);
  save(all);
}

export const asFile = p => noId(p);
export const backup = () => ({ kind: 'legendctl_backup', schema_version: 1, profiles: profiles.all().map(noId), restore_points: points.all().map(noId) });

// Adds what's in a file: a profile or a restore point from the PC app, or a backup
// from here. Returns the names of the profiles it added, the number of restore points it
// added, and how many it left out for being older than the ones kept.
export async function importFile(file) {
  if (file.size > MAX_FILE) throw new Error('It’s too big.');
  let j;
  try { j = JSON.parse(await file.text()); } catch { throw new Error('It isn’t a LegendCTL file.'); }
  let found = [], old = [];
  if (j?.kind === 'legendctl_backup' && j.schema_version === 1 && Array.isArray(j.profiles) && Array.isArray(j.restore_points)) [found, old] = [j.profiles, j.restore_points];
  else if (j?.kind === 'zd_restore_point' && [1, 2, 3].includes(j.schema_version) && j.snapshot) found = [{ schema_version: 1, name: j.title, created_at: j.created_at, button_names: j.button_names, snapshot: j.snapshot }]; // 3 is from Profile 2, 3 or 4.
  else if (j?.schema_version === 1 && j.kind === undefined && j.snapshot) found = [j];
  else throw new Error('It isn’t a LegendCTL file.');
  try {
    [found, old] = [found, old].map(l => l.map(tidy));
    for (const p of [...found, ...old]) fromSnapshot(p.snapshot); // Something has to be left.
  } catch { throw new Error('It has settings this controller doesn’t have.'); }

  return change(() => put(found, old));
}
function put(found, old) {
  const all = load(), added = [], is = new Set(all.points.map(p => p.id));
  // Skip what's already here, perhaps under a numbered name. Each one here accounts for
  // one in the file, so twins in a backup both come back.
  const here = [...all.profiles];
  for (const alike of [(p, q) => p.name === q.name, (p, q) => akin(p.name, q.name)]) found = found.filter(p => {
    const i = here.findIndex(q => alike(p, q) && sameSettings(p, q));
    if (i >= 0) here.splice(i, 1);
    return i < 0;
  });
  for (const p of found) {
    p.name = unique(p.name, all.profiles);
    all.profiles.push(withId(p));
    added.push(p.name);
  }
  const fresh = old.filter(p => !all.points.some(q => q.created_at === p.created_at && which(q) === which(p) && sameSettings(q, p)));
  all.points = trim([...all.points, ...fresh.map(withId)].sort((a, b) => b.created_at.localeCompare(a.created_at)));
  const count = all.points.filter(p => !is.has(p.id)).length;
  if (added.length || count) save(all);
  return { added, points: count, tooOld: fresh.length - count };
}
