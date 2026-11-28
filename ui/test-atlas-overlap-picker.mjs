import test from 'node:test';
import assert from 'node:assert/strict';
import { orderedOverlapCandidates, overlapLabelIsAmbiguous } from './src/atlas-overlap-picker.mjs';

test('overlap candidates are deduplicated and ordered by canonical type, visible label, and exact ID', () => {
  const hits = [
    { id: 'src-b', type: 'source', label: 'Review' },
    { id: 'mem-z', type: 'memory', label: 'Same title' },
    { id: 'ent-a', type: 'entity', label: 'example-host' },
    { id: 'mem-a', type: 'memory', label: 'Same title' },
    { id: 'mem-z', type: 'memory', label: 'Same title' },
    { id: 'mem-c', type: 'memory', label: 'Alpha' },
  ];
  const ordered = orderedOverlapCandidates(hits);
  assert.deepEqual(ordered.map(({ id }) => id), ['mem-c', 'mem-a', 'mem-z', 'ent-a', 'src-b']);
  assert.equal(overlapLabelIsAmbiguous(ordered[1], ordered), true);
  assert.equal(overlapLabelIsAmbiguous(ordered[0], ordered), false);
});

test('overlap ordering uses code-unit comparisons rather than machine locale', () => {
  const hits = [
    { id: 'z', type: 'memory', label: 'b' },
    { id: 'a', type: 'memory', label: 'A' },
    { id: 'c', type: 'memory', label: 'a' },
  ];
  assert.deepEqual(orderedOverlapCandidates(hits).map(({ id }) => id), ['a', 'c', 'z']);
});

test('invalid and empty candidate identities are ignored', () => {
  assert.deepEqual(orderedOverlapCandidates(null), []);
  assert.deepEqual(orderedOverlapCandidates([{ id: '', type: 'memory' }, null, { type: 'entity', label: 'example-host' }]), []);
});
