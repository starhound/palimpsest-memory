import test from 'node:test';
import assert from 'node:assert/strict';
import { WORKSPACE_VIEWS } from './src/workspace-navigation.mjs';
import {
  clearPinnedDestinations, MAX_PINNED_DESTINATIONS, movePinnedDestination,
  normalizePinnedDestinations, pinDestination, readPinnedDestinations,
  unpinDestination, writePinnedDestinations, PINNED_DESTINATIONS_STORAGE_KEY,
} from './src/pinned-destinations.mjs';

function storageMock(seed = {}) {
  const values = new Map(Object.entries(seed));
  return {
    values,
    getItem(key) { return values.get(key) ?? null; },
    setItem(key, value) { values.set(key, String(value)); },
    removeItem(key) { values.delete(key); },
  };
}

test('pins retain only unique allowlisted slugs and the configured cap', () => {
  const allSlugs = WORKSPACE_VIEWS.map(([, slug]) => slug);
  assert.deepEqual(normalizePinnedDestinations(['library', 'query', 'library', 'record:secret', ...allSlugs]), ['library', ...allSlugs.filter(slug => slug !== 'library').slice(0, MAX_PINNED_DESTINATIONS - 1)]);
  assert.deepEqual(pinDestination(['library'], 'record:secret'), ['library']);
  assert.deepEqual(pinDestination(Array.from({ length: MAX_PINNED_DESTINATIONS }, (_, i) => allSlugs[i]), allSlugs[MAX_PINNED_DESTINATIONS]), allSlugs.slice(0, MAX_PINNED_DESTINATIONS));
});

test('order operations move only the selected slug and unpinning preserves others', () => {
  const pins = ['overview', 'library', 'search'];
  assert.deepEqual(movePinnedDestination(pins, 'library', -1), ['library', 'overview', 'search']);
  assert.deepEqual(movePinnedDestination(pins, 'overview', -1), pins);
  assert.deepEqual(movePinnedDestination(pins, 'search', 1), pins);
  assert.deepEqual(movePinnedDestination(pins, 'library', 0), pins);
  assert.deepEqual(unpinDestination(pins, 'overview'), ['library', 'search']);
});

test('session storage read/write sanitizes data and clear removes only the pin key', () => {
  const storage = storageMock({ [PINNED_DESTINATIONS_STORAGE_KEY]: JSON.stringify(['overview', 'query', 'library', 'search']) });
  assert.deepEqual(readPinnedDestinations(storage), ['overview', 'library', 'search']);
  const written = writePinnedDestinations(['review', 'record:secret', 'review'], storage);
  assert.deepEqual(written, ['review']);
  assert.equal(storage.values.get(PINNED_DESTINATIONS_STORAGE_KEY), '["review"]');
  storage.values.set('palimpsest-view', '#/library');
  clearPinnedDestinations(storage);
  assert.equal(storage.values.has(PINNED_DESTINATIONS_STORAGE_KEY), false);
  assert.equal(storage.values.get('palimpsest-view'), '#/library');
});

test('malformed or unavailable storage fails closed without throwing', () => {
  assert.deepEqual(readPinnedDestinations(storageMock({ [PINNED_DESTINATIONS_STORAGE_KEY]: '{bad' })), []);
  const throwing = { getItem() { throw new Error('blocked'); }, setItem() { throw new Error('blocked'); }, removeItem() { throw new Error('blocked'); } };
  assert.deepEqual(readPinnedDestinations(throwing), []);
  assert.deepEqual(writePinnedDestinations(['atlas'], throwing), ['atlas']);
  assert.doesNotThrow(() => clearPinnedDestinations(throwing));
});
