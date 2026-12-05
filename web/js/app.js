// App shell: login, ride list, ride view. All user data is inserted with textContent, never HTML
// (ride names come from GPX files).
import { api, ApiError, columns, upload } from './api.js';
import { initI18n, setLocale, locale, locales, onLocaleChange, t } from './i18n.js';
import * as fmt from './format.js';
import { RideMap, SPEED_STOPS, USUAL_STOPS } from './map.js';
import { ProfileChart } from './chart.js';
import { initSettings } from './settings.js';
import { NEGATIVE_TAGS, POSITIVE_TAGS, markKind, tagsFor } from './feelings.js';
import { $, el, errorText, icon, iconButton, iconLink, rideTitle, TIMESTAMP_NAME, toast } from './ui.js';

const state = {
  rides: [],
  bikes: [],
  bikeFilter: 'all', // 'all' | 'none' | bike id as string
  ride: null, // detail of the selected ride
  points: null,
  editing: false,
  compareId: null,
  map: null,
  chart: null,
  config: null,
  details: initialDetails(), // full stats (true) or the essentials only
  eleInfo: false, // elevation-source note shown
  feelingOpen: false, // reason chips shown in the compact view right after picking a feeling
  markMode: false, // waiting for a drag/tap on the profile
  draft: null, // mark being created or edited: {id|null, start_t, end_t, tags, note}
  roads: null, // ridden segments (/api/roads) while "My roads" is on
  roadMarks: null, // marks of every ride placed on those roads (id -> mark)
  places: null, // junction costs (/api/places) while "My roads" is on
  usual: null, // the selected ride against the usual speed per segment (/api/rides/{id}/usual)
  usualOn: initialUsual(), // map colours the ride by "vs usual" instead of speed
  now: null, // time of day and road state where you ride, now (/api/conditions)
  eta: null, // the selected ride's route predicted (/api/rides/{id}/eta)
  backtest: null, // how well the ETA model did on past rides (/api/eta/backtest)
  route: { on: false, points: [null, null], res: null, busy: false, fitted: false }, // route planner
};

// --- "vs usual": this ride against the typical speed of each road segment ---------------------------

function initialUsual() {
  try { return localStorage.getItem('stezhka.usual') === '1'; } catch { return false; }
}

function hasUsual() {
  return Boolean(state.usual?.passes.length);
}

/** Show the toggle when there is something to compare, and draw the comparison when it is on. */
function applyUsual() {
  const btn = $('usual-toggle');
  btn.hidden = !hasUsual();
  btn.setAttribute('aria-pressed', String(state.usualOn));
  state.map.showUsual(state.usualOn && hasUsual() ? state.usual.passes : null);
  renderLegend();
}

function setUsual(on) {
  state.usualOn = on;
  try { localStorage.setItem('stezhka.usual', on ? '1' : '0'); } catch { /* not essential */ }
  applyUsual();
}

function gapText(s) {
  const a = Math.abs(s);
  return a < 60 ? t('usual.seconds', { count: Math.round(a) }) : fmt.duration(a);
}

/** "42 s faster than usual on 3.1 km", or null when nothing was compared. */
function usualText() {
  const u = state.usual;
  if (!hasUsual()) return null;
  const dist = fmt.distance(u.compared_m);
  if (Math.abs(u.delta_s) < 1) return t('usual.same', { dist });
  const base = u.delta_s < 0 ? t('usual.faster', { time: gapText(u.delta_s), dist }) : t('usual.slower', { time: gapText(u.delta_s), dist });
  // icy or wet days are slower everywhere: say how much of the gap the road explains
  if (u.road_s != null && Math.abs(u.road_s) >= 5 && u.road_state && u.road_state !== 'dry') {
    return `${base} · ${t('usual.road_explains', { road: t(`road_state.${u.road_state}`), time: gapText(u.road_s) })}`;
  }
  return base;
}

function usualPopup(p, lngLat) {
  const delta = Number(p.delta);
  state.map.popup(lngLat, el('div', { class: 'road-popup' },
    el('strong', {}, fmt.speed(Number(p.speed))),
    el('div', {}, t('usual.usually', { speed: fmt.speed(Number(p.usual)), count: Number(p.samples) })),
    Math.abs(delta) >= 0.5
      ? el('div', { class: delta < 0 ? 'usual-gain' : 'usual-loss' }, delta < 0 ? t('usual.gained', { time: gapText(delta) }) : t('usual.lost', { time: gapText(delta) }))
      : null));
}

// --- "My roads": ridden segments with typical speed -----------------------------------------------

function roadLabel(s) {
  const name = locale() === 'uk' ? s.name : (s.name_en || s.name);
  if (name) return name;
  const kind = s.subclass && ROAD_KINDS.includes(s.subclass) ? s.subclass : s.class;
  return ROAD_KINDS.includes(kind) ? t(`road_class.${kind}`) : t('road_class.other');
}

const ROAD_KINDS = ['motorway', 'trunk', 'primary', 'secondary', 'tertiary', 'minor', 'service', 'track', 'path',
  'footway', 'cycleway', 'pedestrian'];

async function setRoads(on) {
  const btn = $('roads-toggle');
  btn.setAttribute('aria-pressed', String(on));
  try { localStorage.setItem('stezhka.roads', on ? '1' : '0'); } catch { /* not essential */ }
  if (!on) {
    state.roads = null;
    state.roadMarks = null;
    state.places = null;
    state.map.showRoads(null);
    state.map.showRoadMarks(null);
    state.map.showPlaces(null);
    return;
  }
  await loadRoads(false);
}

/** (Re)load "My roads"; `quiet` after an edit elsewhere: no toasts, no zooming. */
async function loadRoads(quiet) {
  let res;
  let pl;
  try {
    [res, pl] = await Promise.all([api('roads'), api('places').catch(() => ({ places: [] })), loadNow()]);
  } catch (ex) {
    if (!quiet) toast(errorText(ex), 'error');
    return;
  }
  if ($('roads-toggle').getAttribute('aria-pressed') !== 'true') return; // switched off meanwhile
  if (!quiet && !res.available) toast(t('roads.no_basemap'));
  else if (!quiet && !res.segments.length) toast(res.pending ? t('roads.pending') : t('roads.none'));
  state.roads = new Map(res.segments.map((s) => [s.id, s]));
  state.roadMarks = new Map(res.marks.map((m) => [m.id, m]));
  state.map.showRoads(res.segments);
  state.map.showRoadMarks(res.marks, freezingNow());
  state.places = pl.places;
  state.map.showPlaces(pl.places);
  if (!quiet && !state.ride) state.map.fitRoads(res.segments);
}

/** A place where rides stop: what it is, how often you stop there, and the time it costs per pass. */
function placePopup(i, lngLat) {
  const p = state.places?.[i];
  if (!p) return;
  const what = p.reason ? t(`stop_reason.${p.reason}`) : t('places.unexplained');
  const labels = Object.entries(p.user_reasons || {}).map(([k, n]) => `${t(`user_reason.${k}`)}${n > 1 ? ` ×${n}` : ''}`);
  state.map.popup(lngLat, el('div', { class: 'road-popup' },
    el('strong', {}, what),
    el('div', {}, t('places.stopped', { count: p.stops, visits: p.visits })),
    p.wait_s != null ? el('div', {}, t('places.wait', { time: gapText(p.wait_s) })) : null,
    p.cost_s != null ? el('div', {}, t('places.cost', { time: gapText(p.cost_s) })) : null,
    p.slowdowns ? el('div', {}, t('places.slowdowns', { count: p.slowdowns })) : null,
    labels.length ? el('div', { class: 'muted' }, t('places.your_reasons', { list: labels.join(', ') })) : null));
}

/** Time of day and road state now; quietly nothing when the server has no weather. */
async function loadNow() {
  if (state.now && Date.now() - state.now.loaded < 15 * 60_000) return state.now;
  try {
    state.now = { ...(await api('conditions')), loaded: Date.now() };
  } catch { state.now = null; }
  return state.now;
}

function freezingNow() {
  return Boolean(state.now?.weather?.freezing);
}

function markSummary(m) {
  return m.tags.length ? m.tags.map((tg) => t(`tag.${tg}`)).join(', ') : t('marks.no_tags');
}

/** Marks under a tap on "My roads": what, the note, which ride (tap to open it). */
function roadMarksPopup(ids, lngLat) {
  const list = ids.map((id) => state.roadMarks?.get(id)).filter(Boolean)
    .sort((a, b) => b.ride_started_at - a.ride_started_at);
  if (!list.length) return;
  state.map.popup(lngLat, el('div', { class: 'road-popup' }, ...list.map((m) => el('div', { class: `road-mark ${markKind(m.tags, freezingNow())}` },
    el('strong', {}, markSummary(m)),
    freezingNow() && markKind(m.tags, true) === 'ice' ? el('div', { class: 'ice-note' }, t('roads.ice_now')) : null,
    m.note ? el('div', {}, m.note) : null,
    el('a', { href: `#ride=${m.ride_id}`, class: 'muted' }, fmt.rideDate(m.ride_started_at))))));
}

function roadPopup(id, lngLat) {
  const s = state.roads?.get(id);
  if (!s) return;
  const line = (text) => el('div', {}, text);
  state.map.popup(lngLat, el('div', { class: 'road-popup' },
    el('strong', {}, roadLabel(s)),
    line(t('roads.rides', { count: s.rides })),
    s.speed_mps != null ? line(t('roads.typical', { speed: fmt.speed(s.speed_mps) })) : line(t('roads.no_speed')),
    s.best_mps != null && s.passes > 1 ? line(t('roads.best', { speed: fmt.speed(s.best_mps) })) : null,
    s.spread_mps ? el('div', { class: 'muted' }, t('roads.spread', {
      from: fmt.speed(s.spread_mps[0]), to: fmt.speed(s.spread_mps[1]), count: s.samples,
    })) : null,
    ...roadSplits(s),
    ...roadWhy(s),
    line(t('roads.last', { when: fmt.date(s.last_t) })),
    roadMarkCounts(id),
    el('div', { class: 'muted' }, fmt.distance(s.length_m), s.surface ? ` · ${s.surface === 'unpaved' ? t('roads.unpaved') : t('roads.paved')}` : ''),
    limitPicker(s)));
}

const LIMITS = [5, 10, 15, 20, 25];

/** Why this street is slow (or fast) for you: against roads like it, busy times, stops, your limit. */
function roadWhy(s) {
  const w = s.why;
  if (!w) return [];
  const pct = (f) => Math.round(Math.abs(f - 1) * 100);
  const out = [];
  if (w.slower != null && w.slower >= 1.15) out.push(t('why.slower', { pct: pct(w.slower) }));
  else if (w.slower != null && w.slower <= 0.87) out.push(t('why.faster', { pct: pct(1 / w.slower) }));
  if (w.busy.length) {
    out.push(t('why.busy', {
      list: w.busy.slice(0, 3).map((b) => `${t(`day.${b.day}`)} ${t(`period.${b.period}`).toLowerCase()} +${pct(b.factor)} %`).join(', '),
    }));
  }
  if (w.stop_s != null) out.push(t('why.stops', { time: gapText(w.stop_s) }));
  return out.map((text) => el('div', { class: 'why' }, text));
}

/** Your own speed limit here (a footbridge at walking pace): routes and ETAs keep to it. */
function limitPicker(s) {
  const cur = s.why?.limit_kmh ?? null;
  const values = [...new Set([...LIMITS, ...(cur ? [cur] : [])])].sort((a, b) => a - b);
  const select = el('select', { class: 'limit-select', 'aria-label': t('limit.label') },
    el('option', { value: '' }, t('limit.none')),
    ...values.map((v) => el('option', { value: String(v) }, fmt.speed(v / 3.6))));
  select.value = cur ? String(cur) : '';
  select.addEventListener('change', async () => {
    const kmh = select.value ? Number(select.value) : null;
    try {
      await api(`roads/${encodeURIComponent(s.id)}/limit`, { method: 'PUT', json: { kmh } });
      toast(kmh ? t('limit.saved', { speed: fmt.speed(kmh / 3.6) }) : t('limit.removed'));
      await loadRoads(true);
      if (state.route.on && state.route.res) planRoute();
    } catch (ex) {
      toast(errorText(ex), 'error');
    }
  });
  return el('label', { class: 'limit-row' }, `${t('limit.label')} `, select);
}

const PERIODS = ['morning', 'day', 'evening', 'night'];

/** Typical speed by road state (dry / wet / icy), time of day and bike, where at least two groups have data. */
function roadSplits(s) {
  const by = s.by || {};
  const kmh = (v) => String(Math.round(fmt.kmh(v[0])));
  const rows = [];
  if (by.wet) {
    rows.push(['dry', 'wet', 'icy'].filter((k) => by.wet[k])
      .map((k) => `${t(`road_state.${k}`)} ${kmh(by.wet[k])}`).join(' · '));
  }
  if (by.time) rows.push(PERIODS.filter((k) => by.time[k]).map((k) => `${t(`period.${k}`)} ${kmh(by.time[k])}`).join(' · '));
  if (by.bike) {
    rows.push(Object.entries(by.bike).map(([id, v]) => `${state.bikes.find((b) => String(b.id) === id)?.name ?? '?'} ${kmh(v)}`).join(' · '));
  }
  return rows.map((r) => el('div', { class: 'road-split' }, `${r} ${t('roads.kmh')}`));
}

/** "2 marks: puddles ×2, traffic" for a segment, or nothing. */
function roadMarkCounts(segmentId) {
  const on = [...(state.roadMarks?.values() || [])].filter((m) => m.segments.includes(segmentId));
  if (!on.length) return null;
  const counts = new Map();
  for (const m of on) for (const tg of m.tags.length ? m.tags : ['']) counts.set(tg, (counts.get(tg) || 0) + 1);
  const parts = [...counts].map(([tg, n]) => `${tg ? t(`tag.${tg}`) : t('marks.no_tags')}${n > 1 ? ` ×${n}` : ''}`);
  const kind = on.some((m) => markKind(m.tags) === 'bad') ? 'bad' : on.some((m) => markKind(m.tags) === 'good') ? 'good' : 'note';
  return el('div', { class: `road-mark ${kind}` }, t('roads.marks', { count: on.length }), ': ', parts.join(', '));
}

const FEELING_EMOJI = { 1: '👍', 0: '😐', '-1': '👎' };

const NARROW = matchMedia('(max-width: 760px)');

// Phones start with the essentials so the map gets the screen; the choice is remembered per browser.
function initialDetails() {
  try {
    const saved = localStorage.getItem('stezhka.details');
    if (saved === '1' || saved === '0') return saved === '1';
  } catch { /* storage blocked: use the default */ }
  return !matchMedia('(max-width: 760px)').matches;
}

function setDetails(open) {
  state.details = open;
  try { localStorage.setItem('stezhka.details', open ? '1' : '0'); } catch { /* not essential */ }
  renderStats();
}

// --- rides drawer (phones) ----------------------------------------------------------------------

function setDrawer(open) {
  document.body.classList.toggle('drawer-open', open && NARROW.matches);
  $('drawer-backdrop').hidden = !(open && NARROW.matches);
}

// --- login --------------------------------------------------------------------------------------

function showLogin(passwordSet) {
  $('app').hidden = true;
  $('login').hidden = false;
  $('login-nopw').hidden = passwordSet;
  $('pw').focus();
}

async function onLogin(e) {
  e.preventDefault();
  const err = $('login-error');
  err.textContent = '';
  const btn = e.submitter;
  if (btn) btn.disabled = true;
  try {
    await api('login', { method: 'POST', json: { password: $('pw').value } });
    $('pw').value = '';
    await startApp();
  } catch (ex) {
    err.textContent = errorText(ex);
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function onLogout() {
  $('settings').close();
  try { await api('logout', { method: 'POST' }); } catch { /* session is gone either way */ }
  location.hash = '';
  showLogin(true);
}

// --- ride list ----------------------------------------------------------------------------------

function visibleRides() {
  const f = state.bikeFilter;
  if (f === 'all') return state.rides;
  if (f === 'none') return state.rides.filter((r) => r.bike_id == null);
  return state.rides.filter((r) => String(r.bike_id) === f);
}

function renderBikeFilter() {
  const sel = $('bike-filter');
  sel.replaceChildren(
    el('option', { value: 'all' }, t('rides.filter_all')),
    ...state.bikes.map((b) => el('option', { value: String(b.id) }, b.name)),
    el('option', { value: 'none' }, t('rides.filter_none')),
  );
  if (![...sel.options].some((o) => o.value === state.bikeFilter)) state.bikeFilter = 'all';
  sel.value = state.bikeFilter;
  sel.hidden = state.bikes.length === 0;
}

// --- totals -------------------------------------------------------------------------------------

const DAY = 86400;
const startOfDay = (d) => new Date(d.getFullYear(), d.getMonth(), d.getDate());

function sumRides(rides) {
  return {
    count: rides.length,
    distance: rides.reduce((a, r) => a + r.distance_m, 0),
    moving: rides.reduce((a, r) => a + r.moving_s, 0),
  };
}

function totalCell(label, s) {
  return el('div', { class: 'total' },
    el('span', { class: 'stat-label' }, label),
    el('span', { class: 'total-km' }, fmt.distance(s.distance)),
    el('span', { class: 'muted' }, fmt.duration(s.moving), ' · ', t('totals.rides', { count: s.count })));
}

// Linked recordings of one trip are one ride here: the list holds main rides only.
function renderTotals() {
  const rides = visibleRides();
  const box = $('totals');
  box.hidden = rides.length === 0;
  if (!rides.length) return;
  const today = startOfDay(new Date());
  const week = new Date(today); week.setDate(today.getDate() - ((today.getDay() + 6) % 7)); // Monday
  const month = new Date(today.getFullYear(), today.getMonth(), 1);
  const since = (d) => rides.filter((r) => r.started_at >= d.getTime() / 1000);

  const days = 14;
  const first = new Date(today); first.setDate(today.getDate() - (days - 1));
  const perDay = Array.from({ length: days }, () => 0);
  for (const r of since(first)) {
    const i = Math.round((startOfDay(new Date(r.started_at * 1000)) - first) / (DAY * 1000));
    if (i >= 0 && i < days) perDay[i] += r.distance_m;
  }
  const max = Math.max(...perDay, 1);
  const bars = el('div', { class: 'day-bars', role: 'img', 'aria-label': t('totals.last_days', { count: days }) },
    ...perDay.map((m, i) => {
      const d = new Date(first); d.setDate(first.getDate() + i);
      const bar = el('span', { class: m ? 'bar' : 'bar empty', title: `${fmt.date(d.getTime() / 1000)}: ${fmt.distance(m)}` });
      bar.style.height = `${m ? Math.max(8, (m / max) * 100) : 4}%`;
      if (d.getDay() === 1) bar.classList.add('monday');
      return bar;
    }));
  box.replaceChildren(
    el('div', { class: 'totals-row' },
      totalCell(t('totals.week'), sumRides(since(week))),
      totalCell(t('totals.month'), sumRides(since(month))),
      totalCell(t('totals.all'), sumRides(rides))),
    el('div', { class: 'day-bars-label muted' }, t('totals.last_days', { count: days })),
    bars);
}

function renderRideList() {
  renderTotals();
  const list = $('ride-list');
  list.replaceChildren();
  const rides = visibleRides();
  $('ride-count').textContent = t('rides.count', { count: rides.length });
  $('no-rides').hidden = state.rides.length > 0;
  for (const r of rides) {
    const selected = state.ride?.id === r.id;
    const meta = [fmt.distance(r.distance_m), fmt.duration(r.moving_s), fmt.speed(r.avg_moving_mps)].join(' · ');
    list.append(el('li', {},
      el('a', { href: `#ride=${r.id}`, class: 'ride-item', 'aria-current': selected ? 'true' : 'false' },
        el('span', { class: 'ride-date' }, fmt.rideDate(r.started_at)),
        el('span', { class: 'ride-name' }, rideTitle(r), r.feeling != null ? ` ${FEELING_EMOJI[r.feeling]}` : ''),
        el('span', { class: 'ride-meta' }, meta),
        r.bike_name ? el('span', { class: 'ride-bike' }, r.bike_name) : null,
        // recording app(s), as named in the files; a trip recorded by two phones lists both
        r.creator ? el('span', { class: 'ride-source' }, r.other_creators ? `${r.creator} + ${r.other_creators}` : r.creator) : null,
      )));
  }
}

async function loadRides() {
  state.rides = (await api('rides')).rides;
  renderRideList();
}

async function loadBikes() {
  state.bikes = (await api('bikes')).bikes;
  renderBikeFilter();
}

// --- ride view ----------------------------------------------------------------------------------

function stat(label, value, extraClass = '', labelExtra = null) {
  return el('div', { class: `stat ${extraClass}` },
    el('span', { class: 'stat-label' }, label, labelExtra),
    el('span', { class: 'stat-value' }, value));
}

function titleRow(r) {
  const more = iconButton('chevron', state.details ? t('stats.less') : t('stats.more'),
    () => setDetails(!state.details), state.details ? 'flip' : '');
  more.setAttribute('aria-expanded', String(state.details));
  return el('div', { class: 'ride-head' },
    el('h2', { class: 'ride-title' }, rideTitle(r),
      el('span', { class: 'muted' }, ' · ', fmt.rideDate(r.started_at)),
      r.bike_name ? el('span', { class: 'ride-bike' }, ' · ', r.bike_name) : null),
    el('div', { class: 'ride-actions' },
      iconLink('download', t('actions.download_gpx'), `api/rides/${r.id}/gpx`, { download: '' }),
      iconButton('edit', t('actions.edit'), () => { state.editing = true; state.details = true; renderStats(); }),
      iconButton('trash', t('actions.delete'), onDelete, 'danger'),
      more),
  );
}

function elevationInfoButton() {
  const b = el('button', {
    type: 'button', class: 'info-btn', 'aria-label': t('stats.elevation_info'), title: t('stats.elevation_info'),
    'aria-expanded': String(state.eleInfo), onclick: () => { state.eleInfo = !state.eleInfo; renderStats(); },
  }, icon('info'));
  return b;
}

function editForm(r) {
  const bikeSel = el('select', { id: 'edit-bike' },
    el('option', { value: '' }, t('edit.no_bike')),
    ...state.bikes.map((b) => el('option', { value: String(b.id) }, b.name)));
  bikeSel.value = r.bike_id == null ? '' : String(r.bike_id);
  return el('form', { class: 'edit-form', onsubmit: onSaveEdit },
    el('label', {}, el('span', {}, t('edit.name')),
      el('input', { id: 'edit-name', maxlength: '200', value: r.name && !TIMESTAMP_NAME.test(r.name) ? r.name : '', placeholder: t('rides.untitled') })),
    el('label', {}, el('span', {}, t('edit.bike')), bikeSel),
    el('label', { class: 'wide' }, el('span', {}, t('edit.notes')),
      el('textarea', { id: 'edit-notes', rows: '2', maxlength: '10000', value: r.notes || '' })),
    el('div', { class: 'edit-actions' },
      el('button', { type: 'submit', class: 'btn primary small' }, t('actions.save')),
      el('button', { type: 'button', class: 'btn small', onclick: () => { state.editing = false; renderStats(); } }, t('actions.cancel'))),
  );
}

async function onSaveEdit(e) {
  e.preventDefault();
  const bike = $('edit-bike').value;
  try {
    const updated = await api(`rides/${state.ride.id}`, {
      method: 'PATCH',
      json: { name: $('edit-name').value.trim() || null, notes: $('edit-notes').value.trim() || null, bike_id: bike ? Number(bike) : null },
    });
    state.ride = { ...state.ride, ...updated };
    state.editing = false;
    await loadRides();
    renderStats();
  } catch (ex) {
    toast(errorText(ex), 'error');
  }
}

// No "are you sure?": the ride goes to the trash, the toast offers Undo, and Settings lists
// recently deleted rides for TRASH_DAYS (server side) before they are erased.
async function onDelete() {
  const id = state.ride.id;
  try {
    await api(`rides/${id}`, { method: 'DELETE' });
  } catch (ex) {
    toast(errorText(ex), 'error');
    return;
  }
  state.ride = null;
  state.compareId = null;
  await loadRides();
  location.hash = visibleRides()[0] ? `ride=${visibleRides()[0].id}` : '';
  toast(t('rides.deleted'), 'info', { action: { label: t('actions.undo'), run: () => restoreRide(id) }, ms: 8000 });
}

async function restoreRide(id) {
  try {
    await api(`trash/${id}/restore`, { method: 'POST' });
  } catch (ex) {
    toast(errorText(ex), 'error');
    return;
  }
  await loadRides();
  location.hash = `ride=${id}`;
}

/** Ride picker for comparing: the trip's other recordings, then other rides closest in time first. */
function compareSelect(r, id, noneLabel) {
  const others = state.rides.filter((o) => o.id !== r.id)
    .sort((a, b) => Math.abs(a.started_at - r.started_at) - Math.abs(b.started_at - r.started_at));
  const option = (o) => el('option', { value: String(o.id) },
    `${fmt.rideDate(o.started_at)} · ${fmt.distance(o.distance_m)}${o.creator ? ` · ${o.creator}` : ''}`);
  const sel = el('select', { id, onchange: (e) => setCompare(e.target.value ? Number(e.target.value) : null) },
    el('option', { value: '' }, noneLabel),
    r.recordings.length ? el('optgroup', { label: t('compare.recordings') }, ...r.recordings.map(option)) : null,
    el('optgroup', { label: t('compare.rides') }, ...others.map(option)));
  sel.value = state.compareId ? String(state.compareId) : '';
  return sel;
}

/** The compare chip on the map: pick, look, pick the next, without opening the stats. */
function renderCompareChip() {
  const box = $('compare-chip');
  const r = state.ride;
  box.hidden = !r;
  if (!r) return box.replaceChildren();
  box.classList.toggle('on', Boolean(state.compareId));
  box.replaceChildren(el('span', { class: 'compare-swatch', 'aria-hidden': 'true' }),
    compareSelect(r, 'compare-chip-select', t('compare.chip')));
}

function compareRow(r) {
  const sel = compareSelect(r, 'compare', t('compare.none'));
  const other = findRide(state.compareId);
  return el('div', { class: 'compare-row' },
    el('label', {}, el('span', { class: 'compare-swatch', 'aria-hidden': 'true' }), t('compare.label'), ' ', sel),
    other ? el('span', { class: 'muted' }, t('compare.summary', {
      distance: fmt.distance(other.distance_m), time: fmt.duration(other.moving_s), speed: fmt.speed(other.avg_moving_mps),
    })) : null);
}

// --- how it felt: feeling, reasons, marks ---------------------------------------------------------

function chip(tag, on, onclick) {
  return el('button', { type: 'button', class: `chip${on ? ' on' : ''}`, 'aria-pressed': String(on), onclick }, t(`tag.${tag}`));
}

async function patchRide(fields) {
  try {
    const updated = await api(`rides/${state.ride.id}`, { method: 'PATCH', json: fields });
    state.ride = { ...state.ride, ...updated };
    const listed = state.rides.find((o) => o.id === state.ride.id);
    if (listed) Object.assign(listed, { feeling: updated.feeling, feeling_tags: updated.feeling_tags });
  } catch (ex) {
    toast(errorText(ex), 'error');
  }
}

// Tapping the chosen feeling again clears it: "not rated" is different from "it was OK".
async function setFeeling(value) {
  const tags = value == null ? [] : state.ride.feeling_tags.filter((tg) => tagsFor(value).includes(tg));
  await patchRide(value == null ? { feeling: null } : { feeling: value, feeling_tags: tags });
  state.feelingOpen = value != null;
  renderRideList();
  renderStats();
}

async function toggleFeelingTag(tag) {
  const tags = state.ride.feeling_tags.includes(tag)
    ? state.ride.feeling_tags.filter((x) => x !== tag) : [...state.ride.feeling_tags, tag];
  await patchRide({ feeling_tags: tags });
  renderStats();
}

function feelingRow(r, full) {
  const btn = (value, label) => el('button', {
    type: 'button', class: `btn small feel${r.feeling === value ? ' active' : ''}`, 'aria-pressed': String(r.feeling === value),
    title: label, 'aria-label': label, onclick: () => setFeeling(r.feeling === value ? null : value),
  }, FEELING_EMOJI[value]);
  const markBtn = state.markMode
    ? el('button', { type: 'button', class: 'btn small', onclick: cancelMarking }, t('actions.cancel'))
    : el('button', { type: 'button', class: 'btn small', onclick: startMarking, disabled: state.draft != null }, `+ ${t('marks.add')}`);
  return [
    el('div', { class: 'feeling-row' },
      el('span', { class: 'muted' }, t('feeling.question')),
      btn(1, t('feeling.like')), btn(0, t('feeling.neutral')), btn(-1, t('feeling.dislike')),
      el('span', { class: 'spacer' }), markBtn),
    r.feeling != null && (full || state.feelingOpen)
      ? el('div', { class: 'chips feeling-chips' }, ...tagsFor(r.feeling).map((tg) => chip(tg, r.feeling_tags.includes(tg), () => toggleFeelingTag(tg))))
      : null,
    state.markMode ? el('p', { class: 'note mark-hint' }, t('marks.hint')) : null,
  ];
}

function idxAtTime(time) {
  const ts = state.points.t;
  let lo = 0, hi = ts.length - 1;
  while (lo < hi) {
    const mid = (lo + hi) >> 1;
    if (ts[mid] < time) lo = mid + 1; else hi = mid;
  }
  return lo;
}

function markRange(m) {
  return { i0: idxAtTime(m.start_t), i1: idxAtTime(m.end_t) };
}

function markWhere(m) {
  const { i0, i1 } = markRange(m);
  const d = state.points.dist;
  return i1 - i0 < 1 ? t('marks.spot', { at: fmt.distance(d[i0]) }) : t('marks.range', { from: fmt.distance(d[i0]), to: fmt.distance(d[i1]) });
}

/** Push the ride's marks (and the one being edited) to the map and the profile. */
function updateMarks() {
  if (!state.points || !state.ride) return;
  const saved = state.ride.marks.filter((m) => m.id !== state.draft?.id)
    .map((m) => ({ ...markRange(m), kind: markKind(m.tags, state.ride?.weather?.road_state === 'icy'), tags: m.tags, note: m.note }));
  const draft = state.draft ? { ...markRange(state.draft), kind: 'draft' } : null;
  state.chart.setMarks(saved);
  if (!state.markMode) state.chart.setSelection(draft ? { a: draft.i0, b: draft.i1 } : null);
  state.map.showMarks(draft ? [...saved, draft] : saved);
}

function startMarking() {
  state.markMode = true;
  state.draft = null;
  renderStats();
  state.chart.startSelect((i0, i1) => {
    state.markMode = false;
    state.draft = { id: null, start_t: state.points.t[i0], end_t: state.points.t[i1], tags: [], note: '' };
    renderStats();
    updateMarks();
  });
}

function cancelMarking() {
  state.markMode = false;
  state.draft = null;
  state.chart.setSelection(null);
  renderStats();
  updateMarks();
}

async function refreshRide() {
  try {
    state.ride = await api(`rides/${state.ride.id}`);
  } catch (ex) {
    toast(errorText(ex), 'error');
  }
  state.draft = null;
  renderStats();
  updateMarks();
}

async function saveMark(e) {
  e.preventDefault();
  const d = state.draft;
  const body = { tags: d.tags, note: d.note.trim() || null };
  try {
    if (d.id) await api(`marks/${d.id}`, { method: 'PATCH', json: body });
    else await api(`rides/${state.ride.id}/marks`, { method: 'POST', json: { start_t: d.start_t, end_t: d.end_t, ...body } });
  } catch (ex) {
    toast(errorText(ex), 'error');
    return;
  }
  await refreshRide();
  if (state.roads) loadRoads(true);
}

async function deleteMark(m) {
  try {
    await api(`marks/${m.id}`, { method: 'DELETE' });
  } catch (ex) {
    toast(errorText(ex), 'error');
    return;
  }
  const rideId = state.ride.id;
  await refreshRide();
  if (state.roads) loadRoads(true);
  toast(t('marks.deleted'), 'info', { ms: 8000, action: { label: t('actions.undo'), run: async () => {
    await api(`rides/${rideId}/marks`, { method: 'POST', json: { start_t: m.start_t, end_t: m.end_t, tags: m.tags, note: m.note } });
    if (state.ride?.id === rideId) await refreshRide();
    if (state.roads) loadRoads(true);
  } } });
}

function focusMark(m) {
  const { i0, i1 } = markRange(m);
  const mid = Math.round((i0 + i1) / 2);
  state.map.setPinned(mid);
  state.chart.setPinned(mid);
  state.map.panToPoint(mid);
}

function markEditor() {
  const d = state.draft;
  const toggle = (tg) => () => {
    d.tags = d.tags.includes(tg) ? d.tags.filter((x) => x !== tg) : [...d.tags, tg];
    renderStats();
  };
  return el('form', { class: 'mark-editor', onsubmit: saveMark },
    el('strong', {}, markWhere(d)),
    el('div', { class: 'chips' }, ...NEGATIVE_TAGS.map((tg) => chip(tg, d.tags.includes(tg), toggle(tg)))),
    el('div', { class: 'chips' }, ...POSITIVE_TAGS.map((tg) => chip(tg, d.tags.includes(tg), toggle(tg)))),
    el('textarea', { rows: '2', maxlength: '2000', placeholder: t('marks.note'), 'aria-label': t('marks.note'), value: d.note,
      oninput: (e) => { d.note = e.target.value; } }),
    el('div', { class: 'edit-actions' },
      el('button', { type: 'submit', class: 'btn primary small' }, t('actions.save')),
      el('button', { type: 'button', class: 'btn small', onclick: cancelMarking }, t('actions.cancel'))));
}

function marksList(r) {
  if (!r.marks.length) return null;
  return el('ul', { class: 'mark-list' }, ...r.marks.map((m) => el('li', { class: `mark-item ${markKind(m.tags, r.weather?.road_state === 'icy')}` },
    el('button', { type: 'button', class: 'mark-where', onclick: () => focusMark(m) }, markWhere(m)),
    el('span', { class: 'mark-text' },
      m.tags.length ? el('span', {}, m.tags.map((tg) => t(`tag.${tg}`)).join(', ')) : null,
      m.note ? el('span', { class: 'muted' }, m.tags.length ? ' · ' : '', m.note) : null),
    el('span', { class: 'row-actions' },
      iconButton('edit', t('actions.edit'), () => {
        state.draft = { id: m.id, start_t: m.start_t, end_t: m.end_t, tags: [...m.tags], note: m.note || '' };
        renderStats();
        updateMarks();
      }),
      iconButton('trash', t('actions.delete'), () => deleteMark(m), 'danger')))));
}

function findRide(id) {
  return state.rides.find((o) => o.id === id) ?? state.ride?.recordings.find((o) => o.id === id);
}

// The trip's other recordings (a second phone): compare in one tap; pick which one is main, or
// split one off when it was not the same trip after all.
function recordingsRow(r) {
  if (!r.recordings.length) return null;
  return el('div', { class: 'recordings' }, ...r.recordings.map((o) => {
    const on = state.compareId === o.id;
    const toggle = el('button', { type: 'button', class: `btn small${on ? ' active' : ''}`, 'aria-pressed': String(on),
      onclick: () => setCompare(on ? null : o.id) }, el('span', { class: 'compare-swatch', 'aria-hidden': 'true' }), t('recordings.compare'));
    return el('div', { class: 'recording' },
      el('span', {}, el('span', { class: 'muted' }, t('recordings.also'), ' '), el('strong', {}, o.creator || '?'),
        el('span', { class: 'muted' }, ' · ', fmt.distance(o.distance_m), ' · ', fmt.speed(o.avg_moving_mps))),
      el('span', { class: 'row-actions' },
        toggle,
        state.details ? el('button', { type: 'button', class: 'btn small', title: t('recordings.make_main_help'),
          onclick: () => makeMain(o.id) }, t('recordings.make_main')) : null,
        state.details ? el('button', { type: 'button', class: 'btn small', title: t('recordings.split_help'),
          onclick: () => splitRecording(o.id) }, t('recordings.split')) : null));
  }));
}

async function makeMain(id) {
  try {
    await api(`rides/${id}/main`, { method: 'POST' });
  } catch (ex) {
    toast(errorText(ex), 'error');
    return;
  }
  const old = state.ride.id;
  state.compareId = state.compareId === id ? old : state.compareId;
  await loadRides();
  location.hash = `ride=${id}`;
}

async function splitRecording(id) {
  try {
    await api(`rides/${id}/split`, { method: 'POST' });
  } catch (ex) {
    toast(errorText(ex), 'error');
    return;
  }
  toast(t('recordings.split_done'));
  await loadRides();
  await selectRide(state.ride.id);
}

async function setCompare(id) {
  state.compareId = id;
  renderStats();
  if (!id) return state.map.showCompare(null);
  try {
    state.map.showCompare(columns(await api(`rides/${id}/points`)));
  } catch (ex) {
    toast(errorText(ex), 'error');
  }
}

let shownRideId; // the ride the stats showed last time: a different one animates in

function renderStats() {
  const box = $('stats');
  renderCompareChip();
  const id = state.ride?.id ?? null;
  if (id !== shownRideId) {
    shownRideId = id;
    box.classList.remove('enter');
    void box.offsetWidth; // restart the animation
    box.classList.add('enter');
  }
  box.replaceChildren();
  const r = state.ride;
  if (state.route.on) {
    box.append(routePanel());
    return;
  }
  if (!r) {
    box.append(el('p', { class: 'muted' }, state.rides.length ? t('rides.select') : t('rides.empty')));
    const check = backtestBox();
    if (check) box.append(check);
    return;
  }
  const full = state.details || state.editing;
  const stops = r.stops.filter((s) => s.kind === 'stop');
  const stopTime = stops.reduce((a, s) => a + (s.end_t - s.start_t), 0);
  const slowdowns = r.stops.filter((s) => s.kind === 'slowdown');
  const grid = el('div', { class: 'stat-grid' },
    stat(t('stats.distance'), fmt.distance(r.distance_m), 'primary'),
    stat(t('stats.moving_time'), fmt.duration(r.moving_s), 'primary'),
    stat(t('stats.avg_speed'), fmt.speed(r.avg_moving_mps), 'primary'));
  if (full) {
    grid.append(
      stat(t('stats.max_speed'), fmt.speed(r.max_mps)),
      stat(t('stats.elapsed_time'), fmt.duration(r.elapsed_s)),
      stat(t('stats.climb'), `↑ ${fmt.elevation(r.ascent_m)}  ↓ ${fmt.elevation(r.descent_m)}`, '', elevationInfoButton()),
      stat(t('stats.stops'), t('stats.stop_summary', { count: stops.length, time: fmt.duration(stopTime) })),
      ...(slowdowns.length ? [stat(t('stats.slowdowns'), String(slowdowns.length))] : []),
      ...weatherStats(r));
    const why = reasonSummary([...stops, ...slowdowns]);
    if (why) grid.append(stat(t('stats.why_stopped'), why, 'wide'));
    const vs = usualText();
    if (vs) grid.append(stat(t('usual.title'), vs, 'wide'));
    const eta = etaText();
    if (eta) grid.append(stat(t('eta.title'), eta, 'wide'));
  }
  // Element.append() would turn null into the text "null", so drop the empty parts first
  box.append(...[
    state.editing ? editForm(r) : titleRow(r),
    full && !state.editing && r.notes ? el('p', { class: 'ride-notes' }, r.notes) : null,
    grid,
    ...(state.editing ? [] : feelingRow(r, full)),
    state.draft ? markEditor() : null,
    full && !state.draft ? marksList(r) : null,
    recordingsRow(r),
    full && state.eleInfo
      ? el('p', { class: 'note' }, r.ele_source === 'dem' ? t('stats.elevation_source_dem') : t('stats.elevation_source_gps'))
      : null,
    full && !r.weather ? el('p', { class: 'note' }, r.enrich_error ? t('weather.unavailable') : t('weather.pending')) : null,
    full ? compareRow(r) : null,
  ].filter((part) => part != null));
}

const STOP_REASONS = ['traffic_signals', 'level_crossing', 'crossing', 'stop_sign', 'barrier', 'junction', 'bus_stop'];
const USER_REASONS = ['pedestrians', 'car', 'cyclist', 'surface', 'puddle', 'ice', 'waiting', 'other'];

/** A stop's reason for summaries: the rider's own label first, then the map's. */
function reasonText(s) {
  if (s.user_reason) return t(`user_reason.${s.user_reason}`);
  return STOP_REASONS.includes(s.reason) ? t(`stop_reason.${s.reason}`) : t('stops.reason_unknown');
}

/** Popup for a stop, break, pause or slowdown; stops and slowdowns can be given the rider's reason. */
function stopPopup(i, lngLat) {
  const r = state.ride;
  const s = r?.stops[i];
  if (!s) return;
  const box = el('div', { class: 'road-popup stop-popup' });
  const render = () => {
    const pts = state.points;
    const head = s.kind === 'slowdown'
      ? t('stops.slowed', { from: fmt.speed(pts.speed[s.start_idx]), to: fmt.speed(pts.speed[s.end_idx]) })
      : fmt.duration(s.end_t - s.start_t);
    const parts = [
      el('strong', {}, t(`stop_kind.${s.kind}`)),
      el('div', {}, `${fmt.time(s.start_t)} · ${head}`),
    ];
    if (s.borrowed) parts.push(el('div', { class: 'muted' }, t('stops.borrowed')));
    if (s.kind === 'stop' || s.kind === 'slowdown') {
      parts.push(el('div', { class: 'muted' }, t('stops.map_reason', {
        reason: STOP_REASONS.includes(s.reason) ? t(`stop_reason.${s.reason}`) : t('stops.reason_unknown'),
      })));
      parts.push(el('div', {}, t('stops.your_reason')));
      parts.push(el('div', { class: 'chips' }, ...USER_REASONS.map((k) => el('button', {
        type: 'button', class: `chip${s.user_reason === k ? ' on' : ''}`, 'aria-pressed': String(s.user_reason === k),
        onclick: () => labelStop(s, s.user_reason === k ? null : k, render),
      }, t(`user_reason.${k}`)))));
    }
    box.replaceChildren(...parts);
  };
  render();
  state.map.popup(lngLat, box);
}

async function labelStop(s, reason, rerender) {
  const before = s.user_reason;
  s.user_reason = reason;
  rerender();
  try {
    await api(`rides/${state.ride.id}/stop-label`, { method: 'PUT', json: { t: (s.start_t + s.end_t) / 2, reason } });
  } catch (ex) {
    s.user_reason = before;
    rerender();
    toast(errorText(ex), 'error');
    return;
  }
  renderStats();
  if (state.roads) loadRoads(true); // the place's "your reasons"
}

/** "Traffic lights 3 · Junction 2 · Unknown 1" over stops and slowdowns, most common first. */
function reasonSummary(list) {
  if (!list.length) return null;
  const counts = new Map();
  const unknown = t('stops.reason_unknown');
  for (const s of list) {
    const k = reasonText(s);
    counts.set(k, (counts.get(k) || 0) + 1);
  }
  return [...counts].sort((a, b) => b[1] - a[1] || (a[0] === unknown) - (b[0] === unknown))
    .map(([k, n]) => `${k} ${n}`).join(' · ');
}

function windText(w) {
  const base = t('weather.wind', { speed: fmt.windSpeed(w.wind_speed_mps), dir: t(`weather.dir.${fmt.compass(w.wind_dir_deg)}`) });
  const h = w.headwind_mps;
  if (h == null) return base;
  if (h > 0.5) return `${base} · ${t('weather.headwind', { speed: fmt.windSpeed(h) })}`;
  if (h < -0.5) return `${base} · ${t('weather.tailwind', { speed: fmt.windSpeed(h) })}`;
  return `${base} · ${t('weather.crosswind')}`;
}

function weatherStats(r) {
  const w = r.weather;
  if (!w) return [];
  let road = w.road_state === 'icy' ? t('road_state.icy') : t(`weather.wetness.${w.wetness}`);
  if (w.precip_ride_mm >= 0.1) road += ` · ${t('weather.rain_during', { amount: fmt.precipitation(w.precip_ride_mm) })}`;
  return [
    stat(t('stats.temperature'), fmt.temperature(w.temperature_c)),
    stat(t('stats.road'), road),
    stat(t('stats.wind'), windText(w), 'wide'),
  ];
}

function renderLegend() {
  const box = $('legend');
  if (state.usualOn && hasUsual()) {
    const min = USUAL_STOPS[0][0];
    const max = USUAL_STOPS[USUAL_STOPS.length - 1][0];
    const bar = el('div', { class: 'legend-bar' });
    bar.style.background = `linear-gradient(to right, ${USUAL_STOPS.map(([v, c]) => `${c} ${((v - min) / (max - min)) * 100}%`).join(', ')})`;
    const ticks = el('div', { class: 'legend-ticks legend-ends' }, el('span', {}, t('usual.slower_short')), el('span', {}, t('usual.faster_short')));
    box.replaceChildren(el('div', { class: 'legend-title' }, t('usual.legend')), bar, ticks);
    return;
  }
  const min = SPEED_STOPS[0][0];
  const max = SPEED_STOPS[SPEED_STOPS.length - 1][0];
  const grad = SPEED_STOPS.map(([v, c]) => `${c} ${((v - min) / (max - min)) * 100}%`).join(', ');
  const bar = el('div', { class: 'legend-bar' });
  bar.style.background = `linear-gradient(to right, ${grad})`;
  const ticks = el('div', { class: 'legend-ticks' });
  for (const [v] of SPEED_STOPS) {
    const tick = el('span', {}, String(v));
    tick.style.left = `${((v - min) / (max - min)) * 100}%`;
    ticks.append(tick);
  }
  box.replaceChildren(el('div', { class: 'legend-title' }, t('legend.title')), bar, ticks);
}

let rideShownBefore = false; // the first ride on page load appears at once; later ones fly in

async function selectRide(id) {
  state.editing = false;
  state.feelingOpen = false;
  state.markMode = false;
  state.draft = null;
  if (state.compareId === id) state.compareId = null;
  state.map.hideRoadMarksOf(id || null);
  state.usual = null;
  state.eta = null;
  applyUsual();
  if (!id) {
    // nothing selected (the logo): an empty map, or all of "My roads" when that layer is on
    state.ride = null;
    state.points = null;
    state.compareId = null;
    state.map.clearRide();
    state.chart.clear();
    if (state.roads) state.map.fitRoads([...state.roads.values()]);
    renderRideList();
    renderStats();
    loadBacktest();
    return;
  }
  try {
    const [ride, pts, usual] = await Promise.all([
      api(`rides/${id}`), api(`rides/${id}/points`),
      api(`rides/${id}/usual`).catch(() => null), // optional: the ride still shows without it
    ]);
    state.ride = ride;
    state.points = columns(pts);
    state.usual = usual;
  } catch (ex) {
    toast(errorText(ex), 'error');
    if (ex instanceof ApiError && ex.status === 401) return showLogin(true);
    return;
  }
  renderRideList();
  renderStats();
  state.chart.setData(state.points);
  const chartWrap = document.querySelector('.chart-wrap');
  chartWrap.classList.remove('enter');
  void chartWrap.offsetWidth;
  chartWrap.classList.add('enter');
  await state.map.showRide(state.points, state.ride.stops, { animate: rideShownBefore });
  rideShownBefore = true;
  updateMarks();
  applyUsual();
  loadEta(id);
  if (state.compareId) await setCompare(state.compareId);
}

// --- Route planner: A -> B (-> C ...), fastest by your own time model --------------------------------

const LETTER = (i) => String.fromCharCode(65 + i);

function setRouteMode(on) {
  const rt = state.route;
  rt.on = on;
  $('route-toggle').setAttribute('aria-pressed', String(on));
  state.map.setRouteMode(on);
  if (!on) {
    state.map.setRouteMarkers([], () => {});
    state.map.showRoute(null);
  } else {
    drawRoutePoints();
    state.map.showRoute(rt.res);
    loadNow().then(() => renderStats());
    loadPrefs();
  }
  renderStats();
}

function drawRoutePoints() {
  state.map.setRouteMarkers(state.route.points, (i, ll) => { state.route.points[i] = ll; planRoute(); });
}

/** A tap on the map fills the first empty point; with all filled, taps do nothing (drag to move). */
function onRouteClick(ll) {
  const pts = state.route.points;
  const i = pts.indexOf(null);
  if (i < 0) return toast(t('route.all_set'));
  pts[i] = ll;
  drawRoutePoints();
  planRoute();
}

function addDestination() {
  if (state.route.points.length >= 10) return;
  state.route.points.push(null);
  renderStats();
}

function removeRoutePoint(i) {
  const pts = state.route.points;
  pts.splice(i, 1);
  while (pts.length < 2) pts.push(null);
  drawRoutePoints();
  planRoute();
}

function clearRoute() {
  Object.assign(state.route, { points: [null, null], res: null, fitted: false });
  drawRoutePoints();
  state.map.showRoute(null);
  renderStats();
}

function fromMyLocation() {
  if (!navigator.geolocation) return toast(t('route.no_location'), 'error');
  navigator.geolocation.getCurrentPosition(
    (pos) => { state.route.points[0] = [pos.coords.longitude, pos.coords.latitude]; drawRoutePoints(); planRoute(); },
    () => toast(t('route.no_location'), 'error'),
    { enableHighAccuracy: true, timeout: 15000 },
  );
}

/** Route through the points that are set, in order; a newer request wins over an older one. */
let routeSeq = 0;
async function planRoute() {
  const rt = state.route;
  const pts = rt.points.filter(Boolean);
  if (pts.length < 2) {
    rt.res = null;
    state.map.showRoute(null);
    renderStats();
    return;
  }
  const seq = ++routeSeq;
  rt.busy = true;
  renderStats();
  try {
    const res = await api('route', { method: 'POST', json: { points: pts } });
    if (seq !== routeSeq) return;
    rt.res = res;
    state.map.showRoute(rt.on ? res : null);
    if (!rt.fitted) {
      state.map.fitLine(res.legs.flatMap((leg) => mainOf(leg).line));
      rt.fitted = true;
    }
  } catch (ex) {
    if (seq !== routeSeq) return;
    rt.res = null;
    state.map.showRoute(null);
    toast(errorText(ex), 'error');
  } finally {
    if (seq === routeSeq) {
      rt.busy = false;
      renderStats();
    }
  }
}

/** The planned route as GPX: the fastest line as a track (OsmAnd: "Follow track"), the points as waypoints. */
function routeGpx(res) {
  const esc = (x) => String(x).replace(/[<&"]/g, (ch) => ({ '<': '&lt;', '&': '&amp;', '"': '&quot;' }[ch]));
  const line = res.legs.flatMap((leg, i) => (i ? mainOf(leg).line.slice(1) : mainOf(leg).line));
  const wpts = res.snapped.map(([lon, lat], i) => `  <wpt lat="${lat}" lon="${lon}"><name>${LETTER(i)}</name></wpt>`).join('\n');
  const trkpts = line.map(([lon, lat]) => `      <trkpt lat="${lat}" lon="${lon}"/>`).join('\n');
  const name = esc(`Stezhka ${res.snapped.map((_, i) => LETTER(i)).join('-')} ~${minutes((res.yours || res.fastest).s)}`);
  return `<?xml version="1.0" encoding="UTF-8"?>
<gpx version="1.1" creator="Stezhka" xmlns="http://www.topografix.com/GPX/1/1">
  <metadata><name>${name}</name></metadata>
${wpts}
  <trk><name>${name}</name><type>cycling</type>
    <trkseg>
${trkpts}
    </trkseg>
  </trk>
</gpx>
`;
}

function routeFile(res) {
  const stamp = new Date().toISOString().slice(0, 16).replace(/[-:T]/g, '');
  return new File([routeGpx(res)], `stezhka-route-${stamp}.gpx`, { type: 'application/gpx+xml' });
}

function downloadRoute(res) {
  const file = routeFile(res);
  const a = el('a', { href: URL.createObjectURL(file), download: file.name });
  document.body.append(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(a.href), 10_000);
}

/** Phone: the share sheet with the GPX file (pick OsmAnd, Organic Maps...); elsewhere: download it. */
async function shareRoute(res) {
  const file = routeFile(res);
  if (navigator.canShare?.({ files: [file] })) {
    try {
      await navigator.share({ files: [file], title: file.name });
      return;
    } catch (ex) {
      if (ex?.name === 'AbortError') return; // closed the share sheet
    }
  }
  downloadRoute(res);
}

/** The route to show and follow: your way (learned preferences) when there is one, else the fastest. */
function mainOf(leg) {
  return leg.yours || leg.fastest;
}

const PREF_KINDS = ['pedestrian', 'footway', 'passage', 'footbridge', 'unpaved', 'main_road', 'marked_bad'];

/** "Learned from 57 of your trips: you avoid main roads (+14 %), prefer footways (−39 %)…" */
function prefsText() {
  const p = state.route.prefs;
  if (!p?.trained_on) return p?.learning ? t('prefs.learning') : null;
  const strong = PREF_KINDS.filter((k) => p.factors[k] != null && Math.abs(p.factors[k] - 1) >= 0.1)
    .sort((a, b) => Math.abs(p.factors[b] - 1) - Math.abs(p.factors[a] - 1));
  const list = (ks) => ks.map((k) => `${t(`prefs.kind.${k}`)} (${p.factors[k] > 1 ? '+' : '−'}${Math.round(Math.abs(p.factors[k] - 1) * 100)} %)`).join(', ');
  const avoid = strong.filter((k) => p.factors[k] > 1);
  const prefer = strong.filter((k) => p.factors[k] < 1);
  const items = [avoid.length ? t('prefs.avoid', { list: list(avoid) }) : null,
    prefer.length ? t('prefs.prefer', { list: list(prefer) }) : null].filter(Boolean);
  return t('prefs.learned', { count: p.trained_on, streets: p.streets, list: items.join('; ') || t('prefs.nothing') });
}

async function loadPrefs() {
  try { state.route.prefs = await api('route/prefs'); } catch { state.route.prefs = null; }
  if (state.route.on) renderStats();
}

function routeSummary(v, label) {
  const range = v.band_s ? ` (${fmt.minuteRange(v.band_s[0], v.band_s[1])})` : '';
  return el('div', { class: 'route-sum' },
    el('strong', {}, `${label}: ~${minutes(v.s)}${range}`),
    el('span', { class: 'muted' }, ` · ${fmt.distance(v.dist_m)} · ${t('eta.known', { pct: Math.round(v.known * 100) })}`));
}

function routePanel() {
  const rt = state.route;
  const rows = rt.points.map((p, i) => el('li', { class: 'route-point' },
    el('span', { class: 'route-pin static' }, LETTER(i)),
    el('span', { class: p ? '' : 'muted' }, p ? t('route.point_set') : (i === rt.points.indexOf(null) ? t('route.tap_map') : t('route.empty'))),
    rt.points.length > 2 || p ? iconButton('x', t('route.remove'), () => removeRoutePoint(i)) : null));
  const res = rt.res;
  const parts = [
    el('h3', {}, t('route.title')),
    el('ol', { class: 'route-points' }, ...rows),
    el('div', { class: 'route-actions' },
      el('button', { class: 'btn small', type: 'button', onclick: fromMyLocation }, t('route.my_location')),
      el('button', { class: 'btn small', type: 'button', onclick: addDestination, disabled: rt.points.length >= 10 }, t('route.add')),
      el('button', { class: 'btn small ghost', type: 'button', onclick: clearRoute }, t('route.clear'))),
  ];
  if (rt.busy) parts.push(el('p', { class: 'muted' }, t('route.planning')));
  if (res) {
    const cond = condText(res.cond);
    if (res.yours) {
      parts.push(routeSummary(res.yours, t('route.yours')));
      const differs = res.legs.some((leg) => leg.fastest && Math.abs(leg.fastest.dist_m - leg.yours.dist_m) > 1);
      if (differs) {
        parts.push(el('div', { class: 'muted' }, t('route.fastest_alt', { dist: fmt.distance(res.fastest.dist_m), time: minutes(res.fastest.s) })));
      }
    } else {
      parts.push(routeSummary(res.fastest, t('route.fastest')));
    }
    if (res.legs.some((leg) => leg.shortest)) {
      parts.push(el('div', { class: 'muted' }, t('route.shortest', { dist: fmt.distance(res.shortest.dist_m), time: minutes(res.shortest.s) })));
    }
    if (res.legs.length > 1) {
      parts.push(el('div', { class: 'muted' }, res.legs.map((leg, i) => `${LETTER(i)}→${LETTER(i + 1)} ${minutes(mainOf(leg).s)}`).join(' · ')));
    }
    parts.push(el('div', { class: 'route-actions' },
      el('button', { class: 'btn small', type: 'button', onclick: () => shareRoute(res) }, t('route.open_in_app')),
      el('button', { class: 'btn small ghost', type: 'button', onclick: () => downloadRoute(res) }, t('route.gpx'))));
    if (cond) parts.push(el('div', { class: 'note' }, t('route.for_now', { cond })));
    const learned = prefsText();
    if (learned) parts.push(el('div', { class: 'note' }, learned));
    parts.push(el('div', { class: 'note' }, t('route.legend')));
  } else if (!rt.busy) {
    parts.push(el('p', { class: 'note' }, t('route.hint')));
  }
  return el('div', { class: 'route-panel' }, ...parts);
}

// --- ETA: this route today, and how well the model did on past rides ---------------------------------

/** Fetched after the ride is shown: the model is refitted on every other ride, a little slower. */
async function loadEta(id) {
  let eta;
  try {
    [eta] = await Promise.all([api(`rides/${id}/eta`), loadNow()]);
  } catch { return; }
  if (state.ride?.id !== id || !eta) return;
  state.eta = eta;
  renderStats();
}

const minutes = (s) => fmt.minutes(s);

function condText(c) {
  const parts = [];
  if (c?.road) parts.push(t(`road_state.${c.road}`));
  if (c?.period) parts.push(t(`period.${c.period}`));
  return parts.join(', ');
}

/** "Now (icy, evening): ~23 min (21-25) · as ridden ~22 min, took 24 min · 85 % of the way known". */
function etaText() {
  const e = state.eta;
  if (!e) return null;
  const range = (v) => (v.band_s ? ` (${fmt.minuteRange(v.band_s[0], v.band_s[1])})` : '');
  const parts = [];
  if (e.now) parts.push(t('eta.now', { cond: condText(e.now.cond), time: minutes(e.now.s) }) + range(e.now));
  parts.push(t('eta.as_ridden', { time: minutes(e.as_ridden.s), actual: minutes(e.actual_s) }));
  if (e.known < 0.95) parts.push(t('eta.known', { pct: Math.round(e.known * 100) }));
  return parts.join(' · ');
}

async function loadBacktest() {
  if (state.backtest || !state.rides.length) return;
  try {
    state.backtest = await api('eta/backtest');
  } catch { return; }
  if (!state.ride) renderStats();
}

/** The overview's model check: typical error against the naive "distance / average speed". */
function backtestBox() {
  const b = state.backtest;
  if (!b) return null;
  if (!b.count) return el('p', { class: 'note' }, t('eta.backtest_wait'));
  const pct = (x) => `${Math.round(x * 100)} %`;
  const icy = b.factors?.road?.icy;
  return el('div', { class: 'eta-check' },
    el('strong', {}, t('eta.backtest_title')),
    el('div', {}, t('eta.backtest_model', { err: pct(b.model.median_ape), within: pct(b.model.within_10pct), count: b.count })),
    el('div', { class: 'muted' }, t('eta.backtest_naive', { err: pct(b.naive.median_ape), within: pct(b.naive.within_10pct) })),
    icy ? el('div', {}, t('eta.icy_factor', { pct: pct(icy - 1) })) : null);
}

function rideIdFromHash() {
  const m = /ride=(\d+)/.exec(location.hash);
  return m ? Number(m[1]) : null;
}

// --- upload -------------------------------------------------------------------------------------

async function onUpload(e) {
  const files = [...e.target.files];
  e.target.value = '';
  let created = 0;
  let lastId = null;
  for (const [i, f] of files.entries()) {
    activity.upload = { i, n: files.length, frac: 0 };
    renderActivity();
    try {
      const res = await upload('rides', f, { 'X-Filename': encodeURIComponent(f.name) }, (frac) => {
        activity.upload = { i, n: files.length, frac };
        renderActivity();
      });
      if (res.created) { created++; lastId = res.id; } else toast(t('upload.duplicate', { name: f.name }));
    } catch (ex) {
      toast(t('upload.failed', { name: f.name, reason: errorText(ex) }), 'error');
    }
  }
  activity.upload = null;
  renderActivity();
  if (created) {
    toast(t('upload.done', { count: created }));
    await loadRides();
    location.hash = `ride=${lastId}`;
  }
  pollStatus(); // the server now matches, enriches and explains the new rides: show it
}

// --- what the server is still doing --------------------------------------------------------------
// After an upload (or a Syncthing import) the server matches rides to streets, fetches weather and
// slope, explains stops and relearns route choice, in the background. The chip in the top bar says
// which, and the views refresh once it is all done.

const activity = { upload: null, status: null, known: null, timer: 0, busy: false };
const BUSY_POLL_MS = 2500;
const IDLE_POLL_MS = 60_000;

function pending(st) {
  return !!st && (st.matching > 0 || st.enriching > 0 || st.explaining > 0 || st.learning);
}

function activityText() {
  const u = activity.upload;
  if (u) {
    const pct = Math.round(u.frac * 100);
    return u.n > 1 ? t('activity.uploading_files', { i: u.i + 1, n: u.n, pct }) : t('activity.uploading', { pct });
  }
  const st = activity.status;
  if (!st) return null;
  if (st.matching) return t('activity.matching', { count: st.matching });
  if (st.enriching) return t('activity.enriching', { count: st.enriching });
  if (st.explaining) return t('activity.explaining', { count: st.explaining });
  if (st.learning) return t('activity.learning');
  return null;
}

function renderActivity() {
  const chip = $('activity');
  const text = activityText();
  chip.hidden = !text;
  if (text) {
    chip.querySelector('.activity-text').textContent = text;
    chip.title = text;
    const u = activity.upload;
    chip.style.setProperty('--progress', u ? `${Math.round(((u.i + u.frac) / u.n) * 100)}%` : '0%');
    chip.classList.toggle('uploading', !!u);
  }
}

async function pollStatus() {
  clearTimeout(activity.timer);
  let st;
  try {
    st = await api('status');
  } catch {
    activity.timer = setTimeout(pollStatus, IDLE_POLL_MS);
    return;
  }
  const was = activity.busy;
  activity.status = st;
  activity.busy = pending(st);
  const known = activity.known;
  activity.known = { rides: st.rides, last_import: st.last_import };
  // rides that came in some other way (sync inbox, another tab): list them now
  if (known && !activity.upload && (st.rides !== known.rides || st.last_import !== known.last_import)) {
    const added = st.rides - known.rides;
    await loadRides().catch(() => {});
    if (added > 0) toast(t('upload.done', { count: added }));
  }
  renderActivity();
  if (was && !activity.busy) await afterBackgroundWork();
  if (!document.hidden) activity.timer = setTimeout(pollStatus, activity.busy ? BUSY_POLL_MS : IDLE_POLL_MS);
}

/** Everything the background work feeds: the ride list, the open ride, roads, ETA, learned preferences. */
async function afterBackgroundWork() {
  state.backtest = null;
  const jobs = [loadRides().catch(() => {})];
  if (state.roads) jobs.push(loadRoads(true));
  if (state.ride && !state.draft) jobs.push(refreshRide());
  if (state.route.on) jobs.push(loadPrefs());
  await Promise.all(jobs);
  if (state.ride && !state.draft) loadEta(state.ride.id);
}

// --- boot ---------------------------------------------------------------------------------------

function buildLanguagePicker() {
  const sel = $('lang');
  sel.replaceChildren(...locales().map((l) => el('option', { value: l.code }, l.name)));
  sel.value = locale();
  sel.addEventListener('change', () => setLocale(sel.value));
}

let appStarted = false;
async function startApp() {
  $('login').hidden = true;
  $('app').hidden = false;
  if (!appStarted) {
    appStarted = true;
    state.config = await api('config');
    state.map = new RideMap($('map'), state.config.basemap, state.config.attributions);
    $('map-note').hidden = state.config.basemap.mode !== 'none';
    state.chart = new ProfileChart($('chart'));
    state.chart.onHover((i) => state.map.setCursor(i));
    state.map.onHover((i) => state.chart.setCursor(i));
    state.chart.onSelect((i) => { state.map.setPinned(i); state.map.panToPoint(i); });
    // tapping the track pins that point too; the map is already looking at it, so no pan
    state.map.onSelect((i) => { state.map.setPinned(i); state.chart.setPinned(i); });
    state.map.onRoadClick(roadPopup);
    state.map.onRoadMarkClick(roadMarksPopup);
    state.map.onUsualClick(usualPopup);
    state.map.onStopClick(stopPopup);
    state.map.onPlaceClick(placePopup);
    $('usual-toggle').addEventListener('click', () => setUsual(!state.usualOn));
    $('route-toggle').addEventListener('click', () => setRouteMode(!state.route.on));
    state.map.onRouteClick(onRouteClick);
    $('roads-toggle').addEventListener('click', () => setRoads($('roads-toggle').getAttribute('aria-pressed') !== 'true'));
    try { if (localStorage.getItem('stezhka.roads') === '1') setRoads(true); } catch { /* storage blocked */ }
    renderLegend();
    window.addEventListener('hashchange', () => { setDrawer(false); selectRide(rideIdFromHash()); });
    $('drawer-open').addEventListener('click', () => setDrawer(true));
    // a phone tab woken up: catch up at once instead of waiting a minute
    document.addEventListener('visibilitychange', () => { if (!document.hidden) pollStatus(); });
    $('drawer-backdrop').addEventListener('click', () => setDrawer(false));
    $('ride-list').addEventListener('click', () => setDrawer(false)); // also when the open ride is tapped again
    document.addEventListener('keydown', (e) => { if (e.key === 'Escape') setDrawer(false); });
    NARROW.addEventListener('change', () => setDrawer(false));
    $('bike-filter').addEventListener('change', (e) => { state.bikeFilter = e.target.value; renderRideList(); });
    initSettings({
      bikesChanged: (bikes) => { state.bikes = bikes; renderBikeFilter(); renderRideList(); renderStats(); },
      rideRestored: (id) => restoreRide(id),
      // the main recording of some trips changed: their ids in the list did too
      recordingsChanged: async () => {
        await loadRides();
        if (state.ride && !state.rides.some((r) => r.id === state.ride.id)) {
          const moved = state.rides.find((r) => r.started_at === state.ride.started_at)
            ?? state.rides.find((r) => Math.abs(r.started_at - state.ride.started_at) < 600);
          location.hash = moved ? `ride=${moved.id}` : '';
        }
      },
    });
  }
  await Promise.all([loadRides(), loadBikes()]);
  pollStatus();
  const id = rideIdFromHash() ?? state.rides[0]?.id ?? null;
  if (id && rideIdFromHash() == null) history.replaceState(null, '', `#ride=${id}`);
  await selectRide(id);
}

async function boot() {
  for (const n of document.querySelectorAll('[data-icon]')) n.replaceWith(icon(n.dataset.icon));
  await initI18n();
  buildLanguagePicker();
  onLocaleChange(() => {
    $('lang').value = locale();
    if (!appStarted) return;
    renderBikeFilter();
    renderRideList();
    renderStats();
    renderLegend();
    state.chart.draw();
  });
  $('login-form').addEventListener('submit', onLogin);
  $('logout').addEventListener('click', onLogout);
  $('upload').addEventListener('change', onUpload);

  let session;
  try {
    session = await api('session');
  } catch (ex) {
    toast(errorText(ex), 'error');
    return;
  }
  for (const a of document.querySelectorAll('.source-url')) {
    a.href = session.source_url;
    a.title = `${session.source_url} · Stezhka ${session.version} · AGPL-3.0`;
  }
  if (session.authenticated) await startApp();
  else showLogin(session.password_set);
}

boot();
