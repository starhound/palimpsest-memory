import test from 'node:test';
import assert from 'node:assert/strict';
import { ATLAS_EXPORT_LIMITS, createAtlasExportPlan, exportPlanSummary } from './src/atlas-export-preview.mjs';

const point = (id, type = 'memory', label = 'private record text') => ({ id, type, label, content: label, x: 1, y: 2, z: 3 });

test('export preview builds synthetic labels and only keeps recorded edges among drawn points', () => {
  const nodes = [point('m-1', 'memory', 'SECRET body'), point('e-1', 'entity', 'Private entity'), point('hidden', 'memory')];
  const edges = [
    { source: 'm-1', target: 'e-1', basis: 'recorded', relation: 'tagged_entity' },
    { source: 'm-1', target: 'e-1', basis: 'projection', relation: 'near' },
    { source: 'm-1', target: 'hidden', basis: 'recorded' },
    { source: 'm-1', target: 'e-1', basis: 'recorded', relation: 'tagged_entity' },
  ];
  const plan = createAtlasExportPlan(nodes.slice(0, 2), edges, { namespace: 'fixture', workspace: 'atlas-bsc' });
  assert.deepEqual(plan.points.map(row => row.label), ['Entity 1', 'Memory 1']);
  assert.deepEqual(plan.edges, [{ source: 'm-1', target: 'e-1' }]);
  assert.equal(plan.scope, 'fixture / atlas-bsc');
  assert(!JSON.stringify(exportPlanSummary(plan)).match(/m-1|e-1|SECRET|Private entity|content/));
  assert.equal(plan.omittedPoints, 0);
});

test('export point, stored edge, and pixel dimensions are hard bounded', () => {
  const nodes = Array.from({ length: 100 }, (_, index) => point(`node-${index}`));
  const edges = [];
  for (let left = 0; left < 40; left++) for (let right = left + 1; right < 40; right++) edges.push({ source: `node-${left}`, target: `node-${right}`, basis: 'recorded' });
  const plan = createAtlasExportPlan(nodes, edges, null);
  assert.equal(plan.points.length, ATLAS_EXPORT_LIMITS.points);
  assert.equal(plan.edges.length, ATLAS_EXPORT_LIMITS.edges);
  assert.equal(plan.omittedPoints, 60);
  assert.equal(plan.width * plan.height, 1_080_000);
  assert.equal(ATLAS_EXPORT_LIMITS.bytes, 2 * 1024 * 1024);
  assert.equal(plan.scope, 'Current authorized scope');
});
