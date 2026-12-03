/**
 * Application state: bootstrap payload, global date range, user preferences.
 * Only non-sensitive UI preferences are persisted to localStorage (never tokens).
 */
import { addDays, parseDate, isoDate } from './format.js';

const PREFS_KEY = 'cp.prefs';
const listeners = new Map();

export const store = {
  boot: null,
  range: { preset: '14d', start: null, end: null },
  granularity: 'day',
  project: 'all',
  model: null,
  locale: 'en',
  sidebarCollapsed: false,
  lastUpdated: null,
  availableMonths: null,
};

export function on(event, fn) {
  if (!listeners.has(event)) listeners.set(event, new Set());
  listeners.get(event).add(fn);
  return () => listeners.get(event).delete(fn);
}

export function emit(event, payload) {
  const set = listeners.get(event);
  if (set) for (const fn of [...set]) {
    try { fn(payload); } catch (e) { /* listener errors must not break the app */ }
  }
}

function readPrefs() {
  try {
    const raw = localStorage.getItem(PREFS_KEY);
    return raw ? JSON.parse(raw) : {};
  } catch (e) {
    return {};
  }
}

export function savePrefs() {
  try {
    const prefs = {
      preset: store.range.preset,
      start: store.range.preset === 'custom' ? store.range.start : null,
      end: store.range.preset === 'custom' ? store.range.end : null,
      granularity: store.granularity,
      project: store.project,
      model: store.model,
      locale: store.locale,
      sidebarCollapsed: store.sidebarCollapsed,
    };
    localStorage.setItem(PREFS_KEY, JSON.stringify(prefs));
  } catch (e) { /* storage unavailable: preferences stay in memory */ }
}

export const PRESETS = ['today', '7d', '14d', '30d', '90d', 'mtd', 'prev_month'];
export const PRESET_LABELS = {
  today: 'Today',
  '7d': 'Last 7 days',
  '14d': 'Last 14 days',
  '30d': 'Last 30 days',
  '90d': 'Last 90 days',
  mtd: 'Month to date',
  prev_month: 'Previous month',
  custom: 'Custom range',
};
export const MAX_RANGE_DAYS = 400;

export function isValidCustomRange(start, end) {
  const s = parseDate(start);
  const e = parseDate(end);
  if (!s || !e || start > end) return false;
  return (e - s) / 86400000 <= MAX_RANGE_DAYS - 1;
}

export function today() {
  return (store.boot && store.boot.workspace && store.boot.workspace.today) || isoDate(new Date());
}

export function computeRange(preset, anchor = today()) {
  switch (preset) {
    case 'today': return { start: anchor, end: anchor };
    case '7d': return { start: addDays(anchor, -6), end: anchor };
    case '14d': return { start: addDays(anchor, -13), end: anchor };
    case '30d': return { start: addDays(anchor, -29), end: anchor };
    case '90d': return { start: addDays(anchor, -89), end: anchor };
    case 'mtd': return { start: `${anchor.slice(0, 8)}01`, end: anchor };
    case 'prev_month': {
      const first = parseDate(`${anchor.slice(0, 8)}01`);
      first.setUTCDate(0); // last day of previous month
      const end = isoDate(first);
      return { start: `${end.slice(0, 8)}01`, end };
    }
    default: return null;
  }
}

/** Last `count` calendar months (YYYY-MM, newest first) anchored to workspace today(). */
export function recentMonths(count = 6, anchor = today()) {
  const base = parseDate(anchor) || new Date();
  let y = base.getUTCFullYear();
  let m = base.getUTCMonth() + 1;
  const out = [];
  for (let i = 0; i < count; i += 1) {
    out.push(`${y}-${String(m).padStart(2, '0')}`);
    m -= 1;
    if (m === 0) { m = 12; y -= 1; }
  }
  return out;
}

const YM_RE = /^\d{4}-(0[1-9]|1[0-2])$/;

/** Stores accumulated YYYY-MM lists returned by GET /api/v1/system/available-months and notifies listeners. */
export function setAvailableMonths(payload) {
  if (!payload || typeof payload !== 'object') return;
  const clean = (arr) => (Array.isArray(arr) ? arr.filter((m) => typeof m === 'string' && YM_RE.test(m)) : []);
  store.availableMonths = {
    all: clean(payload.all),
    models: clean(payload.models),
    users: clean(payload.users),
    antigravity: clean(payload.antigravity),
  };
  emit('availableMonths', store.availableMonths);
}

/**
 * Accumulated YYYY-MM months (newest first) for `scope` ('all' | 'models' | 'users' | 'antigravity').
 * Never invents empty historical months; falls back only to the current calendar month while loading.
 */
export function availableMonthsFor(scope = 'all', anchor = today()) {
  const cur = String(anchor || isoDate(new Date())).slice(0, 7);
  const map = store.availableMonths;
  const raw = map && Array.isArray(map[scope]) && map[scope].length
    ? map[scope]
    : (map && Array.isArray(map.all) && map.all.length ? map.all : null);
  if (!raw || !raw.length) return YM_RE.test(cur) ? [cur] : [];
  const valid = [...new Set(raw.filter((m) => YM_RE.test(m) && (!YM_RE.test(cur) || m <= cur)))].sort().reverse();
  return valid.length ? valid : (YM_RE.test(cur) ? [cur] : []);
}

/** Calendar date range { start, end } for YYYY-MM (clamped to `anchor` for the current month). */
export function monthRange(ym, anchor = today()) {
  if (typeof ym !== 'string' || !/^\d{4}-\d{2}$/.test(ym)) return null;
  const [y, m] = ym.split('-').map(Number);
  if (m < 1 || m > 12) return null;
  const start = `${ym}-01`;
  const last = isoDate(new Date(Date.UTC(y, m, 0)));
  const end = anchor && start <= anchor && anchor < last ? anchor : last;
  return { start, end };
}

export function initState(boot) {
  store.boot = boot;
  const prefs = readPrefs();
  const defaultDays = (boot.workspace && boot.workspace.defaultRangeDays) || 14;
  const defaultPreset = [7, 14, 30, 90].includes(defaultDays) ? `${defaultDays}d` : '14d';
  store.locale = prefs.locale || (boot.branding && boot.branding.defaultLocale) || 'en';
  store.granularity = prefs.granularity === 'week' ? 'week' : 'day';
  store.sidebarCollapsed = Boolean(prefs.sidebarCollapsed);
  const wsProjects = (boot.workspace && Array.isArray(boot.workspace.projects) && boot.workspace.projects) || [];
  store.project = prefs.project && prefs.project !== 'all' && wsProjects.includes(prefs.project) ? prefs.project : 'all';
  const allowed = (boot.aiEngine && boot.aiEngine.models) || [];
  store.model = prefs.model && allowed.includes(prefs.model) ? prefs.model : (boot.aiEngine && boot.aiEngine.defaultModel) || null;

  if (prefs.preset === 'custom' && isValidCustomRange(prefs.start, prefs.end)) {
    store.range = { preset: 'custom', start: prefs.start, end: prefs.end };
  } else {
    const preset = PRESETS.includes(prefs.preset) ? prefs.preset : defaultPreset;
    store.range = { preset, ...computeRange(preset) };
  }
}

export function syncRangeToToday() {
  if (store.range.preset && store.range.preset !== 'custom' && PRESETS.includes(store.range.preset)) {
    store.range = { preset: store.range.preset, ...computeRange(store.range.preset) };
  }
}

export function setRange(preset, start, end) {
  if (preset === 'custom') {
    if (!isValidCustomRange(start, end)) return;
    store.range = { preset: 'custom', start, end };
  } else {
    const key = PRESETS.includes(preset) ? preset : '14d';
    store.range = { preset: key, ...computeRange(key) };
  }
  savePrefs();
  emit('range', store.range);
}

export function setGranularity(g) {
  store.granularity = g === 'week' ? 'week' : 'day';
  savePrefs();
  emit('range', store.range);
}

export function setProject(project) {
  store.project = project || 'all';
  savePrefs();
  emit('project', store.project);
  emit('range', store.range);
}

export function setModel(model) {
  store.model = model;
  savePrefs();
  emit('model', model);
}

export function rangeParams(extra = {}) {
  const base = { start: store.range.start, end: store.range.end, granularity: store.granularity };
  if (store.project && store.project !== 'all') base.project = store.project;
  return { ...base, ...extra };
}

export function isModuleEnabled(id) {
  const mods = (store.boot && store.boot.modules) || [];
  const m = mods.find((x) => x.id === id);
  return m ? Boolean(m.enabled) : false;
}

export function session() {
  return (store.boot && store.boot.session) || { role: 'viewer', canWrite: false };
}

export function isAdmin() {
  const s = session();
  return s.role === 'admin' && s.canWrite !== false;
}

export function currency() {
  return store.currency || 'USD';
}
