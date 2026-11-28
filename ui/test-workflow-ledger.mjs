import assert from 'node:assert/strict';
import test from 'node:test';
import {workflowEvent} from './src/workflow-ledger.mjs';

test('workflow stages remain independent and record only backend receipt identifiers', () => {
  const registration = workflowEvent('project-register', {}, {alias:'demo', revision:'abc123'}, null);
  assert.equal(registration.stage, 'register');
  assert.equal(registration.status, 'completed');
  assert.equal(registration.detail, 'Repository alias metadata recorded; this did not index source files.');

  const context = workflowEvent('project-context', {task:'secret request text'}, {
    retrieval_status:'no_evidence', freshness:{verified_files:2, stale_count:1},
  }, null);
  assert.equal(context.status, 'stale_evidence_withheld');
  assert.match(context.detail, /1 stale files withheld/);
  assert.doesNotMatch(JSON.stringify(context), /secret request text/);

  const proposal = workflowEvent('knowledge', {operation:'source_memory_propose', args:{statement:'private text'}}, {
    proposal_id:'proposal-1', evidence_hash:'sha256:abc',
  }, null);
  assert.equal(proposal.status, 'completed');
  assert.equal(proposal.reference, 'proposal-1');
  assert.doesNotMatch(JSON.stringify(proposal), /private text/);
  assert.equal(workflowEvent('search', {}, {results:[]}, null).status, 'no_recall_results');
});

test('failed writes with uncertain transport outcomes remain unknown and do not invent receipts', () => {
  const event = workflowEvent('knowledge', {operation:'source_memory_review'}, null, new Error('socket closed'));
  assert.equal(event.status, 'unknown');
  assert.equal(event.reference, undefined);
  assert.match(event.detail, /do not retry automatically/);
  assert.equal(workflowEvent('project', {}, null, Object.assign(new Error(), {status:503})).status, 'failed');
});
