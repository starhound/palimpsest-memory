import test from 'node:test';
import assert from 'node:assert/strict';
import {classifySourceSearch} from './src/knowledge-search-state.mjs';

const oneSource = overrides => [{source_id: 'visible-source', state: 'active', documents: 1, ...overrides}];

test('source search distinguishes never indexed, in progress and indexed with no matching evidence', () => {
  assert.deepEqual(classifySourceSearch({state: 'succeeded', results: [], selectedSourceId: 'visible-source', sources: oneSource({generation: 0, documents: 0})}), {kind: 'never_indexed'});
  assert.deepEqual(classifySourceSearch({state: 'succeeded', results: [], selectedSourceId: 'visible-source', sources: oneSource({generation: 3, documents: 0})}), {kind: 'no_active_documents'});
  assert.deepEqual(classifySourceSearch({state: 'succeeded', results: [], selectedSourceId: 'visible-source', sources: oneSource({freshness: {state: 'running'}, documents: 0})}), {kind: 'indexing'});
  assert.deepEqual(classifySourceSearch({state: 'succeeded', results: [], selectedSourceId: 'visible-source', sources: oneSource()}), {kind: 'no_matching_evidence'});
});

test('authorization refusal is separate and never consults foreign inventory for an empty-state label', () => {
  assert.deepEqual(classifySourceSearch({state: 'denied', sources: oneSource()}), {kind: 'authorization_denied'});
  assert.deepEqual(classifySourceSearch({state: 'succeeded', results: [], selectedSourceId: 'not-returned', sources: oneSource()}), {kind: 'scope_unavailable'});
  assert.deepEqual(classifySourceSearch({state: 'succeeded', results: [], sources: [], indexInitialized: false}), {kind: 'never_indexed'});
  assert.deepEqual(classifySourceSearch({state: 'succeeded', results: [], sources: []}), {kind: 'scope_unavailable'});
});

test('pending and transient failures remain distinct from completed no-match searches', () => {
  assert.deepEqual(classifySourceSearch({state: 'pending', results: [], sources: oneSource()}), {kind: 'pending'});
  assert.deepEqual(classifySourceSearch({state: 'failed', results: [], sources: oneSource()}), {kind: 'failed'});
  assert.deepEqual(classifySourceSearch({state: 'succeeded', results: [{chunk_id: 'authorized'}], sources: oneSource()}), {kind: 'results'});
});
