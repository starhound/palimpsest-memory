import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { contextHelpKeys, contextHelpTopic, resolveContextHelp } from './src/context-help.mjs';

const localUiGuide = readFileSync(new URL('../docs/site/local-ui.md', import.meta.url), 'utf8');
const headingSlugs = new Set([...localUiGuide.matchAll(/^#{1,6}\s+(.+)$/gm)].map(([, heading]) => heading.toLowerCase().replace(/[^a-z0-9\s-]/g, '').trim().replace(/\s+/g, '-')));

test('context help accepts only stable topic keys with documented in-product sections', () => {
  assert.deepEqual(contextHelpKeys(), ['admin-access', 'settings-version-conflict', 'project-unavailable']);
  for (const key of contextHelpKeys()) {
    const topic = contextHelpTopic(key);
    const resolved = resolveContextHelp(key);
    assert.match(topic.sectionId, /^help-[a-z-]+$/);
    assert.match(topic.documentPath, /^local-ui\.md#[-a-z]+$/);
    assert.match(resolved.publicGuide, /^https:\/\/github\.com\/starhound\/palimpsest-memory\/blob\/main\/docs\/site\/local-ui\.md#[-a-z]+$/);
    assert(headingSlugs.has(topic.documentPath.split('#')[1]), 'public documentation anchor exists in the shipped guide');
    assert.equal(resolved.usedFallback, false);
    assert.equal(topic.steps.length, 3);
  }
  assert.equal(contextHelpTopic('record:private-id'), null);
  const versionFallback = resolveContextHelp('record:private-id');
  assert.equal(versionFallback.title, 'Workspace help');
  assert.equal(versionFallback.publicGuide, 'https://github.com/starhound/palimpsest-memory/blob/main/docs/site/local-ui.md#find-your-way-around');
  assert.equal(versionFallback.usedFallback, true);
});

test('unsupported documentation anchors use the nearest known section or the safe guide root', () => {
  const fallback = resolveContextHelp('settings-version-conflict', new Set(['local-ui.md#optional-administration-and-effective-settings']));
  assert.equal(fallback.publicGuide, 'https://github.com/starhound/palimpsest-memory/blob/main/docs/site/local-ui.md#optional-administration-and-effective-settings');
  assert.equal(fallback.usedFallback, true);
  const rootFallback = resolveContextHelp('project-unavailable', new Set());
  assert.equal(rootFallback.publicGuide, 'https://github.com/starhound/palimpsest-memory/blob/main/docs/site/local-ui.md');
  assert.equal(rootFallback.usedFallback, true);
});
