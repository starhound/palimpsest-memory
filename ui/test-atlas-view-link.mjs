import test from 'node:test';
import assert from 'node:assert/strict';
import { createAtlasViewLink, decodeAtlasViewState, encodeAtlasViewState, normalizeAtlasViewState, parseAtlasViewLocation } from './src/atlas-view-link.mjs';
import { routeView } from './src/workspace-navigation.mjs';

const state = {
  camera: { yaw: 1.2, pitch: -0.25, zoom: 1.8, panX: 15, panY: -24 },
  filters: { sphereView: 'bsc', colorMode: 'category', atlasPalette: 'blue-orange', connectionMode: 'all', depthSlice: 'near', flat: false, showCitations: true, depthFade: true, auras: false, showStoredConnections: true, showRecallResults: false, showLiveActivity: true },
};

test('share state round-trips exact bounded camera and visual filter values', () => {
  const token = encodeAtlasViewState(state);
  assert.deepEqual(decodeAtlasViewState(token).state, state);
  const link = createAtlasViewLink('https://example.test/workspace?secret=scope-id#/review', state);
  const url = new URL(link);
  assert.match(url.hash, /^#\/atlas\?view=v1\./);
  assert.equal(url.search, '');
  assert.deepEqual(parseAtlasViewLocation(link), { status: 'valid', state, error: null });
  assert(!link.includes('secret') && !link.includes('scope-id'));
});

test('IDs, content, scope, unknown filters, invalid types and out-of-range cameras are rejected', () => {
  assert.equal(normalizeAtlasViewState({ ...state, selectedId: 'memory-id' }).ok, false);
  assert.equal(normalizeAtlasViewState({ ...state, content: 'private text' }).ok, false);
  assert.equal(normalizeAtlasViewState({ ...state, scope: { workspace: 'private' } }).ok, false);
  assert.equal(normalizeAtlasViewState({ ...state, filters: { ...state.filters, unknown: 'value' } }).ok, false);
  assert.equal(normalizeAtlasViewState({ ...state, camera: { ...state.camera, zoom: 99 } }).ok, false);
  assert.equal(normalizeAtlasViewState({ ...state, camera: { ...state.camera, yaw: NaN } }).ok, false);
  assert.throws(() => encodeAtlasViewState({ ...state, selectedId: 'memory-id' }), /unsupported fields/i);
});

test('malformed, oversized and unknown URL parameters are refused without a partial state', () => {
  assert.equal(decodeAtlasViewState('v1.%%%').ok, false);
  assert.equal(decodeAtlasViewState(`v1.${'a'.repeat(1300)}`).ok, false);
  assert.equal(parseAtlasViewLocation('https://example.test/#/atlas?view=bad').status, 'invalid');
  assert.equal(parseAtlasViewLocation('https://example.test/#/atlas?view=x&scope=workspace').status, 'invalid');
  assert.equal(parseAtlasViewLocation('https://example.test/?scope=workspace#/atlas?view=x').status, 'invalid');
  assert.equal(routeView('#/atlas?view=v1.token'), 'Brain map');
  assert.equal(routeView('#/atlas?view=bad'), 'Brain map', 'malformed view payload reaches the atlas refusal state');
  for (const hash of ['#/atlas?token=abc', '#/atlas?view=a&view=b', '#/atlas?view=a&scope=workspace', '#/atlas?view=a?view=b', '#/search?q=private']) assert.equal(routeView(hash), null, hash);
  assert.equal(parseAtlasViewLocation('https://example.test/').status, 'absent');
});
