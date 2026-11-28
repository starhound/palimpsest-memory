import test from 'node:test';
import assert from 'node:assert/strict';
import { nodeRadius, paintNodeSurface } from './src/atlas-node-surface.mjs';

test('node radii preserve projected depth and keep type silhouettes distinct', () => {
  const memory = { type: 'memory' };
  assert(nodeRadius(memory, 0.4) < nodeRadius(memory, 0.8));
  assert(nodeRadius(memory, 0.8) < nodeRadius(memory, 1.2));
  assert.equal(nodeRadius(memory, 0.8), 2 * nodeRadius(memory, 0.4));
  assert(nodeRadius(memory, 1, { active: true }) > nodeRadius(memory, 1));
  assert.notEqual(nodeRadius(memory, 1), nodeRadius({ type: 'entity' }, 1));
  assert.equal(nodeRadius(memory, Number.NaN), nodeRadius(memory, 1));
});

test('legacy and unreviewed nodes draw outlines without a surface fill', () => {
  const calls = [];
  const ctx = {
    save() {}, restore() {}, beginPath() {}, arc() {}, stroke() { calls.push('stroke'); },
    fill() { calls.push('fill'); }, createRadialGradient() { calls.push('gradient'); },
    moveTo() {}, lineTo() {}, closePath() {},
  };
  const visual = { hue: 200, saturation: 60, lightness: 60, alpha: 1 };
  for (const node of [
    { provenance: 'legacy' },
    { provenance: 'unreviewed' },
    { state: 'unreviewed' },
  ]) {
    calls.length = 0;
    paintNodeSurface(ctx, { x: 10, y: 10, radius: 5, node: { type: 'memory', ...node }, visual });
    assert.deepEqual(calls, ['stroke']);
  }
});
