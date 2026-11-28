const LABELS = Object.freeze({
  candidate_approve: 'Candidate approval',
  candidate_reject: 'Candidate rejection',
  source_approve: 'Source proposal approval',
  source_reject: 'Source proposal rejection',
  duplicate_dismiss: 'Duplicate group dismissal',
});

function record(value) {
  return value && typeof value === 'object' && !Array.isArray(value) ? value : {};
}

function returnedString(value) {
  return typeof value === 'string' && value.length > 0 ? value : null;
}

function firstString(...values) {
  for (const value of values) {
    const result = returnedString(value);
    if (result !== null) return result;
  }
  return null;
}

export function makeReviewDecisionReceipt(kind, response) {
  const result = record(response);
  const event = record(result.review_event);
  const isDuplicate = kind === 'duplicate_dismiss';
  const isSourceProposal = kind === 'source_approve' || kind === 'source_reject';
  const itemKind = isDuplicate ? 'Duplicate group ID' : isSourceProposal ? 'Source proposal ID' : 'Candidate ID';
  const itemId = isDuplicate ? result.group_id : isSourceProposal ? result.proposal_id : result.id;
  const receiptId = isDuplicate
    ? firstString(result.receipt_id, result.decision_id, result.id)
    : firstString(event.id, result.receipt_id, result.decision_id);
  // Use only fields whose backend contract represents the decision itself.
  // Candidate.created_at is proposal creation time; it must never be labeled
  // as the time a reviewer acted.
  const recordedAt = kind === 'candidate_approve'
    ? returnedString(event.created_at)
    : kind === 'candidate_reject'
      ? returnedString(result.updated_at)
      : isDuplicate
        ? returnedString(result.created_at)
        : returnedString(result.reviewed_at);
  const outcome = firstString(result.status, result.state)
    ?? (result.dismissed === true ? 'dismissed' : null);

  return Object.freeze({
    actionLabel: LABELS[kind] || 'Review decision',
    itemKind,
    itemId: returnedString(itemId),
    outcome,
    receiptId,
    recordedAt,
  });
}
