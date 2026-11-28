import { WORKSPACE_VIEWS } from './workspace-navigation.mjs';

export const PINNED_DESTINATIONS_STORAGE_KEY = 'palimpsest:pinned-destinations:v1';
export const MAX_PINNED_DESTINATIONS = 6;
const ALLOWED_SLUGS = new Set(WORKSPACE_VIEWS.map(([, slug]) => slug));

export function normalizePinnedDestinations(value) {
  if (!Array.isArray(value)) return [];
  const result = [];
  for (const item of value) {
    if (typeof item !== 'string' || !ALLOWED_SLUGS.has(item) || result.includes(item)) continue;
    result.push(item);
    if (result.length === MAX_PINNED_DESTINATIONS) break;
  }
  return result;
}

export function readPinnedDestinations(storage) {
  try {
    const target = storage ?? globalThis.sessionStorage;
    const encoded = target?.getItem(PINNED_DESTINATIONS_STORAGE_KEY);
    return encoded ? normalizePinnedDestinations(JSON.parse(encoded)) : [];
  } catch {
    return [];
  }
}

export function writePinnedDestinations(value, storage) {
  const pins = normalizePinnedDestinations(value);
  try {
    const target = storage ?? globalThis.sessionStorage;
    if (pins.length) target?.setItem(PINNED_DESTINATIONS_STORAGE_KEY, JSON.stringify(pins));
    else target?.removeItem(PINNED_DESTINATIONS_STORAGE_KEY);
  } catch {
    // The in-memory view still works when browser storage is unavailable.
  }
  return pins;
}

export function pinDestination(value, slug) {
  const pins = normalizePinnedDestinations(value);
  if (!ALLOWED_SLUGS.has(slug) || pins.includes(slug) || pins.length >= MAX_PINNED_DESTINATIONS) return pins;
  return [...pins, slug];
}

export function unpinDestination(value, slug) {
  return normalizePinnedDestinations(value).filter(item => item !== slug);
}

export function movePinnedDestination(value, slug, direction) {
  const pins = normalizePinnedDestinations(value);
  const index = pins.indexOf(slug);
  if (index < 0 || ![-1, 1].includes(direction)) return pins;
  const destination = index + direction;
  if (destination < 0 || destination >= pins.length) return pins;
  const next = [...pins];
  [next[index], next[destination]] = [next[destination], next[index]];
  return next;
}

export function clearPinnedDestinations(storage) {
  try {
    const target = storage ?? globalThis.sessionStorage;
    target?.removeItem(PINNED_DESTINATIONS_STORAGE_KEY);
  } catch {
    // Sign-out still clears the in-memory preference.
  }
}
