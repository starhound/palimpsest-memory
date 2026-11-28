const FILTER_ENUMS = Object.freeze({
  sphereView: ['bsc', 'stored'],
  colorMode: ['spectrum', 'category'],
  atlasPalette: ['default', 'blue-orange'],
  connectionMode: ['overview', 'all'],
  depthSlice: ['whole', 'near', 'far'],
});
const BOOLEAN_FILTERS = Object.freeze(['flat', 'showCitations', 'depthFade', 'auras', 'showStoredConnections', 'showRecallResults', 'showLiveActivity']);
const CAMERA_KEYS = Object.freeze(['yaw', 'pitch', 'zoom', 'panX', 'panY']);
const FILTER_KEYS = Object.freeze([...Object.keys(FILTER_ENUMS), ...BOOLEAN_FILTERS]);
const CAMERA_BOUNDS = Object.freeze({ yaw: [-Math.PI * 8, Math.PI * 8], pitch: [-Math.PI / 2, Math.PI / 2], zoom: [0.2, 6], panX: [-2000, 2000], panY: [-2000, 2000] });
const MAX_TOKEN_LENGTH = 1200;

function exactKeys(value, keys) {
  return value && typeof value === 'object' && !Array.isArray(value) && Object.keys(value).length === keys.length && Object.keys(value).every(key => keys.includes(key));
}

export function normalizeAtlasViewState(value) {
  if (!value || typeof value !== 'object' || Array.isArray(value) || !exactKeys(value, ['camera', 'filters'])) return { ok: false, error: 'View state contains unsupported fields.' };
  if (!exactKeys(value.camera, CAMERA_KEYS) || !exactKeys(value.filters, FILTER_KEYS)) return { ok: false, error: 'Camera or filter fields are incomplete or unsupported.' };
  for (const [key, [min, max]] of Object.entries(CAMERA_BOUNDS)) {
    const number = value.camera[key];
    if (typeof number !== 'number' || !Number.isFinite(number) || number < min || number > max) return { ok: false, error: `Camera ${key} is outside its supported range.` };
  }
  for (const [key, options] of Object.entries(FILTER_ENUMS)) if (!options.includes(value.filters[key])) return { ok: false, error: `Filter ${key} is unsupported.` };
  for (const key of BOOLEAN_FILTERS) if (typeof value.filters[key] !== 'boolean') return { ok: false, error: `Filter ${key} must be boolean.` };
  return { ok: true, state: Object.freeze({ camera: Object.freeze(Object.fromEntries(CAMERA_KEYS.map(key => [key, value.camera[key]]))), filters: Object.freeze(Object.fromEntries(FILTER_KEYS.map(key => [key, value.filters[key]]))) }), error: null };
}

function encodeBase64Url(text) {
  const bytes = new TextEncoder().encode(text);
  let binary = '';
  for (const byte of bytes) binary += String.fromCharCode(byte);
  return btoa(binary).replaceAll('+', '-').replaceAll('/', '_').replace(/=+$/, '');
}

function decodeBase64Url(token) {
  const padded = token.replaceAll('-', '+').replaceAll('_', '/') + '='.repeat((4 - token.length % 4) % 4);
  const binary = atob(padded);
  const bytes = Uint8Array.from(binary, char => char.charCodeAt(0));
  return new TextDecoder('utf-8', { fatal: true }).decode(bytes);
}

export function encodeAtlasViewState(state) {
  const normalized = normalizeAtlasViewState(state);
  if (!normalized.ok) throw new TypeError(normalized.error);
  const token = `v1.${encodeBase64Url(JSON.stringify(normalized.state))}`;
  if (token.length > MAX_TOKEN_LENGTH) throw new RangeError('Encoded view state exceeds its size limit.');
  return token;
}

export function decodeAtlasViewState(token) {
  if (typeof token !== 'string' || token.length > MAX_TOKEN_LENGTH || !/^v1\.[A-Za-z0-9_-]+$/.test(token)) return { ok: false, error: 'View link is malformed or too large.' };
  try {
    const parsed = JSON.parse(decodeBase64Url(token.slice(3)));
    return normalizeAtlasViewState(parsed);
  } catch (error) {
    return { ok: false, error: error instanceof TypeError ? error.message : 'View link could not be decoded.' };
  }
}

export function createAtlasViewLink(href, state) {
  const token = encodeAtlasViewState(state);
  const url = new URL(href);
  url.search = '';
  url.hash = `#/atlas?view=${encodeURIComponent(token)}`;
  return url.toString();
}

export function parseAtlasViewLocation(href) {
  let url;
  try { url = new URL(href); } catch { return { status: 'invalid', error: 'Current address is unavailable.' }; }
  const match = /^#\/atlas(?:\?(.+))?$/.exec(url.hash);
  if (!match) return { status: 'absent', state: null, error: null };
  if (url.search) return { status: 'invalid', error: 'View link includes unsupported URL parameters.' };
  if (!match[1]) return { status: 'absent', state: null, error: null };
  const entries = [...new URLSearchParams(match[1]).entries()];
  if (entries.length !== 1 || entries[0][0] !== 'view') return { status: 'invalid', error: 'View link includes unsupported URL parameters.' };
  const decoded = decodeAtlasViewState(entries[0][1]);
  return decoded.ok ? { status: 'valid', state: decoded.state, error: null } : { status: 'invalid', error: decoded.error };
}
