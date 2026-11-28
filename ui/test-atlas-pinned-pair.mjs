import test from 'node:test';
import assert from 'node:assert/strict';
import { pinnedMemoryPair, reconcilePinnedMemoryPair } from './src/atlas-exploration-controls.mjs';

const nodes = [
  { id: 'opaque:a', type: 'memory', memory_id: 'a' },
  { id: 'opaque:b', type: 'memory', memory_id: 'b' },
  { id: 'opaque:entity', type: 'entity', entity_id: 'e' },
];

test('pins two distinct exact memory nodes in the current authorized scope', () => {
  const pair = pinnedMemoryPair('opaque:a', 'opaque:b', nodes, '["ns","ws"]');
  assert.deepEqual(pair, { scopeKey: '["ns","ws"]', leftId: 'opaque:a', rightId: 'opaque:b' });
  assert.equal(Object.isFrozen(pair), true);
  assert.equal(pinnedMemoryPair('opaque:a', 'opaque:entity', nodes, 'scope'), null);
  assert.equal(pinnedMemoryPair('opaque:a', 'opaque:a', nodes, 'scope'), null);
  assert.equal(pinnedMemoryPair('missing', 'opaque:b', nodes, 'scope'), null);
  assert.equal(pinnedMemoryPair('opaque:a', 'opaque:b', nodes, ''), null);
});

test('keeps exact pair across focus changes but clears on scope or member changes', () => {
  const pair = pinnedMemoryPair('opaque:a', 'opaque:b', nodes, 'scope-a');
  assert.deepEqual(reconcilePinnedMemoryPair(pair, nodes, 'scope-a'), pair);
  assert.equal(reconcilePinnedMemoryPair(pair, nodes, 'scope-b'), null);
  assert.equal(reconcilePinnedMemoryPair(pair, nodes.filter(node => node.id !== 'opaque:b'), 'scope-a'), null);
  assert.equal(reconcilePinnedMemoryPair(null, nodes, 'scope-a'), null);
});
