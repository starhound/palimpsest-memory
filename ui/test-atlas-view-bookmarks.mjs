import test from 'node:test';
import assert from 'node:assert/strict';
import { clearViewBookmarks, createViewBookmark, setViewBookmarksForScope, uniqueViewBookmarkName, validateViewBookmark, viewBookmarksForScope, VIEW_BOOKMARK_LIMIT, VIEW_BOOKMARK_NAME_LIMIT } from './src/atlas-view-bookmarks.mjs';

const camera = { yaw: 0.56, pitch: -0.31, zoom: 1.2, panX: 24, panY: -12 };
const view = { camera, filters: { sphereView: 'bsc', depthSlice: 'near', showStoredConnections: true, showLiveActivity: false, memoryId: 'must-not-save', lensMembership: ['private-id'], provider: 'not-an-allowlisted-filter' } };

test('bookmarks save only allowlisted camera and visual filters with bounded deterministic names', () => {
  const first = createViewBookmark('  April   review angle  ', view);
  assert.equal(first.ok, true);
  assert.equal(first.bookmark.name, 'April review angle');
  assert.deepEqual(first.bookmark.camera, camera);
  assert.deepEqual(first.bookmark.filters, { sphereView: 'bsc', depthSlice: 'near', showStoredConnections: true, showLiveActivity: false });
  const duplicate = createViewBookmark('april review angle', view, [first.bookmark]);
  assert.equal(duplicate.bookmark.name, 'april review angle (2)');
  assert.equal(createViewBookmark('   ', view).ok, false);
  assert.equal(createViewBookmark('x', { ...view, camera: { ...camera, zoom: 99 } }).ok, false);
  assert.equal(createViewBookmark('x'.repeat(80), view).bookmark.name.length, VIEW_BOOKMARK_NAME_LIMIT);
  assert(Math.abs(createViewBookmark('rotated', { ...view, camera: { ...camera, yaw: camera.yaw + Math.PI * 200 } }).bookmark.camera.yaw - camera.yaw) < 1e-10, 'unbounded turns normalize to an equivalent bounded orientation');
  assert.equal(VIEW_BOOKMARK_LIMIT, 8);
});

test('restore validates camera and filter enum values and reports unsupported saved filters', () => {
  const checked = validateViewBookmark({ id: 'a', name: 'test', camera, filters: { depthSlice: 'moon', showLiveActivity: 'yes', records: ['x'] } });
  assert.equal(checked.ok, true);
  assert.deepEqual(checked.filters, {});
  assert.deepEqual(checked.unavailable.sort(), ['depthSlice', 'records', 'showLiveActivity']);
  assert.deepEqual(validateViewBookmark({ camera: { ...camera, yaw: Infinity }, filters: {} }), { ok: false, unavailable: ['camera'] });
});

test('session memory is bounded, isolated to one current scope, and cleared on logout/reset', () => {
  clearViewBookmarks();
  const first = createViewBookmark('April', view).bookmark;
  assert.equal(viewBookmarksForScope('scope-a').length, 0);
  assert.equal(setViewBookmarksForScope('scope-a', [first]), true);
  assert.equal(viewBookmarksForScope('scope-a')[0].name, 'April');
  assert.equal(viewBookmarksForScope('scope-b').length, 0, 'scope change clears prior in-memory bookmarks');
  assert.equal(setViewBookmarksForScope('scope-a', [first]), false, 'old scope cannot repopulate the new current scope');
  assert.equal(uniqueViewBookmarkName('April', 'other', [first]).name, 'April (2)');
  clearViewBookmarks();
  assert.equal(viewBookmarksForScope('scope-b').length, 0, 'logout clears session memory');
});


test('the session-ended event clears the module memory used by logout', async () => {
  const previous = globalThis.window;
  const target = new EventTarget();
  globalThis.window = target;
  try {
    const session = await import('./src/atlas-view-bookmarks.mjs?session-event-test');
    session.clearViewBookmarks();
    session.viewBookmarksForScope('session-event-scope');
    assert.equal(session.setViewBookmarksForScope('session-event-scope', [createViewBookmark('Saved', view).bookmark]), true);
    target.dispatchEvent(new Event('palimpsest:session-ended'));
    assert.deepEqual(session.viewBookmarksForScope('session-event-scope'), []);
  } finally {
    if (previous === undefined) delete globalThis.window; else globalThis.window = previous;
  }
});
