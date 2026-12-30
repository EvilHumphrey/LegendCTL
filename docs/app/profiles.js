// Profiles and restore points. Both are kept in this browser, in the PC app's own
// profile format, so files can move between the two. Nothing here talks to the
// controller: loading one only gives the page values to show.
import { FIELDS, LIGHT_MODES, NOTHING, PADDLES, RATES, RUMBLE_MODES, SLOTS, TARGETS, TRAVEL, ZONES } from './controller.js';

const SIDES = ['left', 'right'];
const MAX_POINTS = 30;
const MAX_FILE = 2e7; // More than a browser keeps for one site, so any backup fits.
const each = (list, f) => Object.fromEntries(list.map(f).filter(Boolean));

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
    back_paddle_bindings: each(PADDLES, p => { const t = s[`paddle.${p}`]; return t && [p, { target: t === NOTHING ? null : t.toUpperCase() }]; }),
    step_size: s.step ?? null,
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
  for (const m of PADDLES) put(`paddle.${m}`, extra[m], v => v.target === null ? NOTHING : TARGETS.find(t => t.toUpperCase() === v.target));
  put('step', p.step_size, v => v);
  if (!Object.keys(s).length) throw new Error('No settings in it.');
  return s;
}

// What a saved profile would set on the controller whose settings are `now`.
// `left` lists what can't be used there, and `kept` the buttons it leaves alone
// because they do something LegendCTL couldn't put back.
export function fit(snapshot, now) {
  const values = {}, left = [], kept = [];
  for (const [k, v] of Object.entries(fromSnapshot(snapshot))) {
    if (k.startsWith('paddle')) values[k] = v;
    else if (now[k]?.other) kept.push(k);
    else if (!now[k] || (k.startsWith('curve') && now[k].length !== v.length)) left.push(k);
    else values[k] = k === 'polling' ? { usb: v.usb, wireless: now[k].wireless } : v; // Wireless rates aren't part of a profile.
  }
  return { values, left, kept };
}

const cleanName = v => typeof v === 'string' ? v.toWellFormed().replace(/[\p{Cc}\u202a-\u202e\u2066-\u2069]/gu, '').trim().slice(0, 64) : '';
const time = v => typeof v === 'string' && !Number.isNaN(Date.parse(v)) ? new Date(v).toISOString() : new Date().toISOString();
// Rebuilt from the parts we know, so nothing else in a file is ever kept.
const tidy = p => p.schema_version !== 1 ? wrong() : ({ schema_version: 1, name: cleanName(p.name) || 'Imported profile', description: cleanName(p.description), created_at: time(p.created_at),
  last_modified_at: time(p.last_modified_at ?? p.created_at), snapshot: toSnapshot(fromSnapshot(p.snapshot)) });
const make = (name, settings, description = '') => tidy({ schema_version: 1, name, description, snapshot: toSnapshot(settings) });

const base = name => name.replace(/ \(\d+\)$/, '').toLowerCase(); // Without the number `unique` adds.
const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);
const withId = p => ({ ...p, id: crypto.randomUUID() });
const noId = ({ id, ...p }) => p;
// The controller can't report its extra buttons, so a restore point never has any.
const asPoint = p => ({ ...p, snapshot: { ...p.snapshot, back_paddle_bindings: {} } });
function unique(name, list) {
  const taken = new Set(list.map(p => p.name.toLowerCase()));
  for (let n = 1; ; n++) {
    const end = n > 1 ? ` (${n})` : '', want = name.slice(0, 64 - end.length) + end;
    if (!taken.has(want.toLowerCase())) return want;
  }
}

// Everything is one record, so a change is saved completely or not at all.
function load() {
  const at = key => { try { return JSON.parse(localStorage.getItem(key)); } catch { return null; } };
  const now = at('legendctl-saved') ?? at('saved');
  if (Array.isArray(now?.profiles) && Array.isArray(now.points)) return now;
  // The first test versions used other names, and kept these apart and without ids.
  const old = key => (at(key) ?? []).map((p, i) => ({ ...p, id: `old-${i}` }));
  return { profiles: old('profiles'), points: old('restore-points') };
}
function save(all) {
  localStorage.setItem('legendctl-saved', JSON.stringify(all)); // Throws when the browser is out of room.
  for (const key of ['saved', 'profiles', 'restore-points']) localStorage.removeItem(key);
  navigator.storage?.persist?.().catch(() => {}); // Asks Chrome not to clear it when space runs low.
}
// Another tab may have changed the list, so records go by id, never by position.
const find = (list, id) => { const i = list.findIndex(p => p.id === id); if (i < 0) throw new Error('It was deleted in another tab.'); return i; };

export const profiles = {
  all: () => load().profiles,
  get: id => { const list = load().profiles; return list[find(list, id)]; },
  add(name, settings) {
    const all = load(), p = withId(make(unique(cleanName(name) || 'My profile', all.profiles), settings));
    all.profiles.unshift(p);
    save(all);
    return p.name;
  },
  rename(id, name) {
    const all = load(), p = all.profiles[find(all.profiles, id)];
    if (cleanName(name)) p.name = unique(cleanName(name), all.profiles.filter(q => q !== p));
    save(all);
  },
  replace(id, settings) {
    const all = load(), i = find(all.profiles, id), p = all.profiles[i];
    all.profiles[i] = { ...make(p.name, settings, p.description), created_at: p.created_at, id };
    save(all);
    return all.profiles[i];
  },
  remove(id) {
    const all = load();
    all.profiles.splice(find(all.profiles, id), 1);
    save(all);
  },
  // Undoes one replace or remove, and nothing that happened since. `after` is what the
  // replace left. If that has changed again, the old one comes back next to it.
  restore(p, after) {
    const all = load(), i = all.profiles.findIndex(q => q.id === p.id);
    if (i >= 0 && same(all.profiles[i], after)) all.profiles[i] = p;
    else all.profiles.unshift({ ...(i < 0 ? p : withId(p)), name: unique(p.name, all.profiles) });
    save(all);
  },
};

export const points = {
  all: () => load().points,
  get: id => { const list = load().points; return asPoint(list[find(list, id)]); },
  // Called right before a change is sent. The newest ones are kept.
  add(name, settings) {
    const all = load(), p = withId(asPoint(make(name, settings)));
    if (all.points[0] && same(all.points[0].snapshot, p.snapshot)) return;
    all.points = [p, ...all.points].slice(0, MAX_POINTS);
    save(all);
  },
};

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
  const alone = j?.kind === 'zd_restore_point';
  if (j?.kind === 'legendctl_backup' && j.schema_version === 1 && Array.isArray(j.profiles) && Array.isArray(j.restore_points)) [found, old] = [j.profiles, j.restore_points];
  else if (alone && [1, 2].includes(j.schema_version) && j.snapshot) found = [{ schema_version: 1, name: j.title, created_at: j.created_at, snapshot: j.snapshot }];
  else if (j?.schema_version === 1 && j.kind === undefined && j.snapshot) found = [j];
  else throw new Error('It isn’t a LegendCTL file.');
  try {
    [found, old] = [found, old].map(l => l.map(tidy));
    if (alone) found = found.map(asPoint);
    old = old.map(asPoint);
    for (const p of [...found, ...old]) fromSnapshot(p.snapshot); // Something has to be left.
  } catch { throw new Error('It has settings this controller doesn’t have.'); }

  const all = load(), added = [], is = new Set(all.points.map(p => p.id));
  // Skip what's already here, perhaps under a numbered name. Each one here accounts for
  // one in the file, so twins in a backup both come back.
  const here = [...all.profiles];
  for (const alike of [(p, q) => p.name === q.name, (p, q) => base(p.name) === base(q.name)]) found = found.filter(p => {
    const i = here.findIndex(q => alike(p, q) && same(p.snapshot, q.snapshot));
    if (i >= 0) here.splice(i, 1);
    return i < 0;
  });
  for (const p of found) {
    p.name = unique(p.name, all.profiles);
    all.profiles.push(withId(p));
    added.push(p.name);
  }
  const fresh = old.filter(p => !all.points.some(q => q.created_at === p.created_at && same(q.snapshot, p.snapshot)));
  all.points = [...all.points, ...fresh.map(withId)].sort((a, b) => b.created_at.localeCompare(a.created_at)).slice(0, MAX_POINTS);
  const count = all.points.filter(p => !is.has(p.id)).length;
  if (added.length || count) save(all);
  return { added, points: count, tooOld: fresh.length - count };
}
