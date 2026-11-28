export const VIEW_BOOKMARK_LIMIT = 8;
export const VIEW_BOOKMARK_NAME_LIMIT = 40;

const FILTERS = Object.freeze({
  sphereView: new Set(['bsc', 'stored']),
  colorMode: new Set(['spectrum', 'category']),
  atlasPalette: new Set(['default', 'blue-orange']),
  connectionMode: new Set(['overview', 'all']),
  depthSlice: new Set(['whole', 'near', 'far']),
  flat: 'boolean',
  showCitations: 'boolean',
  depthFade: 'boolean',
  auras: 'boolean',
  showStoredConnections: 'boolean',
  showRecallResults: 'boolean',
  showLiveActivity: 'boolean',
});

let currentScope = null;
let bookmarks = [];

export function clearViewBookmarks() {
  currentScope = null;
  bookmarks = [];
}

if (typeof window !== 'undefined') window.addEventListener('palimpsest:session-ended', clearViewBookmarks);

export function viewBookmarksForScope(scopeKey) {
  if (typeof scopeKey !== 'string' || !scopeKey) return [];
  if (currentScope !== scopeKey) {
    currentScope = scopeKey;
    bookmarks = [];
  }
  return bookmarks.map(bookmark => ({ ...bookmark, camera: { ...bookmark.camera }, filters: { ...bookmark.filters } }));
}

export function setViewBookmarksForScope(scopeKey, next) {
  if (typeof scopeKey !== 'string' || !scopeKey || currentScope !== scopeKey || !Array.isArray(next)) return false;
  bookmarks = next.slice(0, VIEW_BOOKMARK_LIMIT).map(bookmark => ({
    id: bookmark.id,
    name: String(bookmark.name).slice(0, VIEW_BOOKMARK_NAME_LIMIT),
    camera: { ...bookmark.camera },
    filters: { ...bookmark.filters },
  }));
  return true;
}

function validCamera(camera) {
  if (!camera || typeof camera !== 'object' || Array.isArray(camera)) return false;
  const bounds = { yaw: [-Math.PI * 8, Math.PI * 8], pitch: [-Math.PI / 2, Math.PI / 2], zoom: [0.2, 6], panX: [-2000, 2000], panY: [-2000, 2000] };
  return Object.entries(bounds).every(([key, [min, max]]) => Number.isFinite(camera[key]) && camera[key] >= min && camera[key] <= max);
}

export function createViewBookmark(name, view, existing = []) {
  const base = String(name ?? '').trim().replace(/\s+/g, ' ').slice(0, VIEW_BOOKMARK_NAME_LIMIT);
  if (!base) return { ok: false, reason: 'Enter a name for this view.' };
  const rawCamera = view?.camera;
  if (!rawCamera || !Number.isFinite(rawCamera.yaw)) return { ok: false, reason: 'Camera values are outside the supported range.' };
  const yaw = rawCamera.yaw >= -Math.PI && rawCamera.yaw <= Math.PI ? rawCamera.yaw : ((rawCamera.yaw + Math.PI) % (2 * Math.PI) + 2 * Math.PI) % (2 * Math.PI) - Math.PI;
  const camera = { ...rawCamera, yaw };
  if (!validCamera(camera)) return { ok: false, reason: 'Camera values are outside the supported range.' };
  const filters = {};
  for (const [key, allowed] of Object.entries(FILTERS)) {
    const value = view?.filters?.[key];
    if (allowed instanceof Set ? allowed.has(value) : typeof value === allowed) filters[key] = value;
  }
  const names = new Set(existing.map(item => String(item.name).toLowerCase()));
  let finalName = base;
  let suffix = 2;
  while (names.has(finalName.toLowerCase())) {
    const ending = ` (${suffix++})`;
    finalName = `${base.slice(0, VIEW_BOOKMARK_NAME_LIMIT - ending.length).trimEnd()}${ending}`;
  }
  return { ok: true, bookmark: { id: globalThis.crypto?.randomUUID?.() || `view-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`, name: finalName, camera: { yaw: camera.yaw, pitch: camera.pitch, zoom: camera.zoom, panX: camera.panX, panY: camera.panY }, filters } };
}

export function validateViewBookmark(bookmark) {
  const unavailable = [];
  if (!bookmark || !validCamera(bookmark.camera)) return { ok: false, unavailable: ['camera'] };
  const filters = {};
  for (const [key, allowed] of Object.entries(FILTERS)) {
    if (!Object.hasOwn(bookmark.filters || {}, key)) continue;
    const value = bookmark.filters[key];
    if (allowed instanceof Set ? allowed.has(value) : typeof value === allowed) filters[key] = value;
    else unavailable.push(key);
  }
  for (const key of Object.keys(bookmark.filters || {})) if (!Object.hasOwn(FILTERS, key)) unavailable.push(key);
  return { ok: true, camera: { ...bookmark.camera }, filters, unavailable: [...new Set(unavailable)] };
}

export function uniqueViewBookmarkName(name, id, existing) {
  const base = String(name ?? '').trim().replace(/\s+/g, ' ').slice(0, VIEW_BOOKMARK_NAME_LIMIT);
  if (!base) return { ok: false, reason: 'Enter a name for this view.' };
  const names = new Set(existing.filter(item => item.id !== id).map(item => String(item.name).toLowerCase()));
  let finalName = base;
  let suffix = 2;
  while (names.has(finalName.toLowerCase())) {
    const ending = ` (${suffix++})`;
    finalName = `${base.slice(0, VIEW_BOOKMARK_NAME_LIMIT - ending.length).trimEnd()}${ending}`;
  }
  return { ok: true, name: finalName };
}
