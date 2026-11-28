import test from 'node:test';
import assert from 'node:assert/strict';
const load = () => import('./graph.mjs');

test('seeded fixture has typed unique nodes and only explicit fixture edges', async () => {
  const {fixture} = await load();
  const graph = fixture();
  assert.equal(graph.mode, 'synthetic-fixture');
  assert.deepEqual(new Set(graph.nodes.map(n => n.type)), new Set(['memory', 'entity', 'citation', 'bsc']));
  const ids = new Set(graph.nodes.map(n => n.id));
  assert.equal(ids.size, graph.nodes.length);
  for (const edge of graph.edges) {
    assert.ok(ids.has(edge.source) && ids.has(edge.target));
    assert.equal(edge.evidence, 'authored-fixture');
  }
  assert.deepEqual(fixture(), graph);
});

test('force layout is deterministic finite bounded and does not mutate evidence', async () => {
  const {fixture, layout} = await load();
  const graph = fixture();
  const before = JSON.stringify(graph);
  const first = layout(graph, 29);
  assert.deepEqual(layout(graph, 29), first);
  assert.notDeepEqual(layout(graph, 30), first);
  assert.equal(JSON.stringify(graph), before);
  assert.equal(first.length, graph.nodes.length);
  for (const n of first) {
    assert.ok(Number.isFinite(n.x) && Number.isFinite(n.y));
    assert.ok(n.x >= 40 && n.x <= 960 && n.y >= 40 && n.y <= 660);
  }
});
