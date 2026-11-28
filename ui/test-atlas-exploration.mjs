import test from 'node:test';
import assert from 'node:assert/strict';
import { ATLAS_EXPLORATION_LIMITS, buildAtlasExploration, indexAtlas, selectAtlasView } from './src/atlas-exploration.mjs';

function largeHubGraph(memoryCount = 520) {
  const nodes = [{ id: 'entity:hub', type: 'entity', label: 'Common recorded tag' }];
  const edges = [];
  for (let i = 0; i < memoryCount; i++) {
    const memory = { id: `memory:${String(i).padStart(4, '0')}`, type: 'memory', memory_id: `m-${i}`, label: `Record ${i}` };
    nodes.push(memory);
    edges.push({ source: memory.id, target: 'entity:hub', relation: 'tagged_entity', basis: 'recorded' });
    if (i === 0) {
      for (let j = 0; j < 420; j++) {
        const entity = { id: `entity:unique-${j}`, type: 'entity', label: `Recorded entity ${j}` };
        nodes.push(entity);
        edges.push({ source: memory.id, target: entity.id, relation: 'tagged_entity', basis: 'recorded' });
      }
    }
  }
  nodes.push(
    { id: 'citation:0', type: 'citation', label: 'Stored provenance record', memory_id: 'm-0' },
    { id: 'repository:r', type: 'repository', label: 'owner/repo' },
    { id: 'document:d', type: 'document', label: 'README.md' },
    { id: 'source:s', type: 'source', label: 'Code source' },
  );
  edges.push(
    { source: 'memory:0000', target: 'citation:0', relation: 'stored_provenance_record', basis: 'recorded' },
    { source: 'repository:r', target: 'document:d', relation: 'contains', basis: 'recorded' },
    { source: 'source:s', target: 'document:d', relation: 'indexes', basis: 'recorded' },
  );
  return { nodes, edges, memories: memoryCount, complete: true, scope: { namespace: 'fixture', workspace: 'atlas' }, snapshot: 'fixture-snapshot' };
}

test('overview keeps links spread across memory records and reports exact budget/truncation', () => {
  const data = largeHubGraph();
  const before = structuredClone(data);
  const index = indexAtlas(data);
  const view = selectAtlasView(index, { mode: 'overview' });

  assert.equal(view.edges.length, ATLAS_EXPLORATION_LIMITS.overviewLinks);
  assert.equal(view.totalEdges, data.edges.length - 1); // citation provenance is hidden by default
  assert.equal(view.truncated, true);
  assert.equal(view.counts.visible, view.edges.length);
  const representedMemories = new Set(view.edges.map(edge => edge.source).filter(id => id.startsWith('memory:')));
  assert.equal(representedMemories.size, view.edges.length);
  assert([...representedMemories].some(id => Number(id.split(':')[1]) > 480), 'overview includes late collection records');
  assert(representedMemories.size > 180, 'a high-degree memory should not consume the overview edge budget');
  assert(view.edges.every(edge => JSON.stringify(actualEdge(data, edge)) === JSON.stringify(edge)));
  assert(!view.nodes.some(node => node.type === 'citation'));
  assert(!view.edges.some(edge => edge.relation === 'stored_provenance_record'));
  const all = selectAtlasView(index, { mode: 'all' });
  assert(all.nodes.some(node => node.type === 'repository'));
  assert(all.nodes.some(node => node.type === 'document'));
  assert(all.nodes.some(node => node.type === 'source'));
  assert.deepEqual(data, before, 'indexing and selection must not mutate the authorized graph');
});

function actualEdge(data, edge) {
  return data.edges.find(candidate => candidate.source === edge.source && candidate.target === edge.target && candidate.relation === edge.relation);
}

test('focused neighbor set is derived from all incident stored edges, even when displayed links are capped', () => {
  const data = largeHubGraph();
  const index = indexAtlas(data);
  const view = selectAtlasView(index, { focus: 'entity:hub', isolate: true });
  const memoryNeighbors = data.edges.filter(edge => edge.target === 'entity:hub').map(edge => edge.source);

  assert.equal(view.mode, 'focus');
  assert.equal(view.edges.length, ATLAS_EXPLORATION_LIMITS.focusLinks);
  assert.equal(view.totalEdges, memoryNeighbors.length);
  assert.equal(view.truncated, true);
  assert.equal(view.neighborIds.size, memoryNeighbors.length + 1);
  assert(view.neighborIds.has('entity:hub'));
  for (const id of memoryNeighbors) assert(view.neighborIds.has(id));
  assert.equal(view.visibleNodeIds.size, view.neighborIds.size);
  assert(view.edges.every(edge => memoryNeighbors.includes(edge.source) && edge.target === 'entity:hub'));
  assert(!view.neighborIds.has('citation:0'), 'hidden provenance is not included in focus neighbors');
});

test('citation toggle exposes only stored provenance edges; all mode preserves real node types', () => {
  const data = largeHubGraph(8);
  data.nodes.push(
    { id: 'entity:isolated', type: 'entity', label: 'Stored but unlinked entity' },
    { id: 'repository:isolated', type: 'repository', label: 'Unlinked repository point' },
  );
  const index = indexAtlas(data);
  const ordinary = selectAtlasView(index, { mode: 'all' });
  const withCitations = selectAtlasView(index, { mode: 'all', showCitations: true });

  assert.equal(ordinary.totalEdges, data.edges.length - 1);
  assert(!ordinary.nodes.some(node => node.type === 'citation'));
  assert(!ordinary.edges.some(edge => edge.target === 'citation:0'));
  assert.equal(withCitations.totalEdges, data.edges.length);
  assert(withCitations.nodes.some(node => node.type === 'citation'));
  assert(withCitations.edges.some(edge => edge.relation === 'stored_provenance_record'));
  for (const type of ['memory', 'entity', 'citation', 'repository', 'document', 'source']) {
    assert(withCitations.nodes.some(node => node.type === type), `preserve ${type} node type`);
  }
  const ordinaryAll = selectAtlasView(index, { mode: 'all' });
  assert(ordinaryAll.visibleNodeIds.has('entity:isolated'));
  assert(ordinaryAll.visibleNodeIds.has('repository:isolated'));
  assert(ordinaryAll.nodes.some(node => node.id === 'entity:isolated'));
  assert(ordinaryAll.nodes.some(node => node.id === 'repository:isolated'));
});

test('all mode preserves isolated points until isolate is enabled and retains all actual focused neighbors', () => {
  const data = largeHubGraph(10);
  data.nodes.push({ id: 'source:isolated', type: 'source', label: 'Unlinked authorized source' });
  const index = indexAtlas(data);
  const allView = selectAtlasView(index, { mode: 'all', focus: 'repository:r' });
  assert.equal(allView.mode, 'all');
  assert(allView.visibleNodeIds.has('source:isolated'));
  assert(allView.neighborIds.has('repository:r'));
  assert(allView.neighborIds.has('document:d'));
  assert.equal(allView.neighborIds.size, 2);

  const isolated = selectAtlasView(index, { mode: 'all', focus: 'repository:r', isolate: true });
  assert.equal(isolated.mode, 'all');
  assert.deepEqual([...isolated.visibleNodeIds].sort(), ['document:d', 'repository:r']);
  assert.deepEqual([...isolated.neighborIds].sort(), ['document:d', 'repository:r']);
  assert.deepEqual(isolated.nodes.map(node => node.id).sort(), ['document:d', 'repository:r']);
  assert(isolated.edges.some(edge => edge.source === 'repository:r' || edge.target === 'repository:r'));
  assert(isolated.edges.every(edge => actualEdge(data, edge)));
});

test('index summaries are immutable and report actual recorded entity connections', () => {
  const data = largeHubGraph(4);
  const index = indexAtlas(data);
  assert.equal(index.counts.memories, 4);
  assert.equal(index.counts.totalEdges, data.edges.length);
  assert.equal(index.counts.indexedEdges, data.edges.length);
  assert.equal(index.nodes.get('entity:hub').type, 'entity');
  assert.equal(index.adjacency.get('entity:hub').length, 4);
  assert.equal(index.topEntities[0].node.id, 'entity:hub');
  assert.equal(index.topEntities[0].count, 4);
  assert.throws(() => index.nodes.set('foreign', { id: 'foreign', type: 'memory' }), /read-only/);
  assert.throws(() => index.adjacency.get('entity:hub').push({ source: 'foreign', target: 'entity:hub' }), TypeError);
  const view = buildAtlasExploration(largeHubGraph(5), { mode: 'all' });
  assert.equal(view.mode, 'all');
  assert(view.edges.every(edge => edge.basis === 'recorded'));
});

test('index applies node/edge input caps and reports source totals without fabricating relationships', () => {
  const data = largeHubGraph(6);
  const index = indexAtlas(data, { nodes: 3, edges: 2 });
  const view = selectAtlasView(index, { mode: 'all' });
  assert.equal(index.counts.totalNodes, data.nodes.length);
  assert.equal(index.counts.totalEdges, data.edges.length);
  assert.equal(index.counts.indexedNodes, 3);
  assert.equal(index.counts.indexedEdges, 2);
  assert.equal(index.truncation.nodes, true);
  assert.equal(index.truncation.edges, true);
  assert.equal(view.totalEdges, 2);
  assert.equal(view.truncatedInputEdges, true);
  assert(view.edges.every(edge => data.edges.some(actual => actual.source === edge.source && actual.target === edge.target)));
});
