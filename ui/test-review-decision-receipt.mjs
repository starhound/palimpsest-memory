import test from 'node:test';
import assert from 'node:assert/strict';
import { makeReviewDecisionReceipt } from './src/review-decision-receipt.mjs';

test('candidate approval receipt uses the returned review event fields', () => {
  const receipt = makeReviewDecisionReceipt('candidate_approve', {
    id: 'candidate-17', status: 'approved',
    review_event: { id: 'review-event-9', created_at: '2026-11-07T12:34:56Z' },
  });
  assert.deepEqual(receipt, {
    actionLabel: 'Candidate approval', itemKind: 'Candidate ID', itemId: 'candidate-17',
    outcome: 'approved', receiptId: 'review-event-9', recordedAt: '2026-11-07T12:34:56Z',
  });
});

test('candidate rejection shows the returned candidate time and unavailable receipt id', () => {
  const receipt = makeReviewDecisionReceipt('candidate_reject', {
    id: 'candidate-18', status: 'rejected', updated_at: '2026-11-07T12:35:00Z',
  });
  assert.equal(receipt.itemId, 'candidate-18');
  assert.equal(receipt.outcome, 'rejected');
  assert.equal(receipt.recordedAt, '2026-11-07T12:35:00Z');
  assert.equal(receipt.receiptId, null);
});


test('partial candidate rejection response leaves its missing timestamp and receipt id unavailable', () => {
  const receipt = makeReviewDecisionReceipt('candidate_reject', {
    id: 'candidate-19', status: 'rejected', created_at: 'proposal-created-at',
  });
  assert.deepEqual(receipt, {
    actionLabel: 'Candidate rejection', itemKind: 'Candidate ID', itemId: 'candidate-19',
    outcome: 'rejected', receiptId: null, recordedAt: null,
  });
});

test('candidate approval never substitutes proposal timestamps for a missing review-event time', () => {
  const receipt = makeReviewDecisionReceipt('candidate_approve', {
    id: 'candidate-21', status: 'approved', created_at: 'proposal-created-at',
    updated_at: 'candidate-row-updated-at', review_event: { id: 'review-event-10' },
  });
  assert.equal(receipt.itemId, 'candidate-21');
  assert.equal(receipt.receiptId, 'review-event-10');
  assert.equal(receipt.recordedAt, null);
});

test('duplicate dismissal binds the returned receipt to its exact group', () => {
  const receipt = makeReviewDecisionReceipt('duplicate_dismiss', {
    id: 'dismissal-3', group_id: 'group-44', dismissed: true,
    created_at: '2026-11-07T12:36:00Z', candidate_mutation: false,
  });
  assert.deepEqual(receipt, {
    actionLabel: 'Duplicate group dismissal', itemKind: 'Duplicate group ID', itemId: 'group-44',
    outcome: 'dismissed', receiptId: 'dismissal-3', recordedAt: '2026-11-07T12:36:00Z',
  });
});


test('partial duplicate dismissal response does not invent its receipt or timestamp', () => {
  const receipt = makeReviewDecisionReceipt('duplicate_dismiss', { group_id: 'group-45' });
  assert.deepEqual(receipt, {
    actionLabel: 'Duplicate group dismissal', itemKind: 'Duplicate group ID', itemId: 'group-45',
    outcome: null, receiptId: null, recordedAt: null,
  });
});

test('source proposal approve and reject never synthesize unavailable time or receipt ids', () => {
  const approved = makeReviewDecisionReceipt('source_approve', {
    proposal_id: 'proposal-2', state: 'approved', memory_id: 'memory-99', created_at: 'proposal-created-at',
  });
  assert.deepEqual(approved, {
    actionLabel: 'Source proposal approval', itemKind: 'Source proposal ID', itemId: 'proposal-2',
    outcome: 'approved', receiptId: null, recordedAt: null,
  });
  const rejected = makeReviewDecisionReceipt('source_reject', {
    proposal_id: 'proposal-3', state: 'rejected',
  });
  assert.deepEqual(rejected, {
    actionLabel: 'Source proposal rejection', itemKind: 'Source proposal ID', itemId: 'proposal-3',
    outcome: 'rejected', receiptId: null, recordedAt: null,
  });
});

test('partial and malformed responses render only returned fields', () => {
  const partial = makeReviewDecisionReceipt('candidate_approve', { id: 'candidate-20' });
  assert.deepEqual(partial, {
    actionLabel: 'Candidate approval', itemKind: 'Candidate ID', itemId: 'candidate-20',
    outcome: null, receiptId: null, recordedAt: null,
  });
  const malformed = makeReviewDecisionReceipt('unknown', null);
  assert.deepEqual(malformed, {
    actionLabel: 'Review decision', itemKind: 'Candidate ID', itemId: null,
    outcome: null, receiptId: null, recordedAt: null,
  });
});

test('receipt item identifiers are taken from the corresponding returned response field', () => {
  assert.equal(makeReviewDecisionReceipt('candidate_reject', {
    id: 'returned-candidate-id', status: 'rejected',
  }).itemId, 'returned-candidate-id');
  assert.equal(makeReviewDecisionReceipt('source_reject', {
    proposal_id: 'returned-proposal-id', state: 'rejected',
  }).itemId, 'returned-proposal-id');
  assert.equal(makeReviewDecisionReceipt('duplicate_dismiss', {
    group_id: 'returned-group-id', dismissed: true,
  }).itemId, 'returned-group-id');
  assert.equal(makeReviewDecisionReceipt('candidate_reject', {
    id: 21, status: 'rejected',
  }).itemId, null, 'backend operation IDs are contractually strings');
});
