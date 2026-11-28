const STAGE = {
  register: { label: 'Register', tab: 'Integrations' },
  index: { label: 'Index', tab: 'Integrations' },
  context: { label: 'Context', tab: 'Projects' },
  propose: { label: 'Propose', tab: 'Integrations' },
  review: { label: 'Review', tab: 'Review inbox' },
  recall: { label: 'Recall', tab: 'Search' },
};

const text = value => typeof value === 'string' && value ? value : undefined;
const scalar = value => typeof value === 'string' || typeof value === 'number' ? String(value) : undefined;

function entry(stage, status, operation, result, error) {
  const ref = result?.review_event?.id || result?.receipt_id || result?.proposal_id || result?.memory_id
    || result?.candidate_id || result?.source_id || result?.job_id || result?.id || result?.alias || result?.project;
  const evidence = result?.review_event?.statement_sha256 || result?.evidence_hash || result?.content_hash || result?.revision
    || result?.indexed_revision || result?.head_revision;
  let detail = status === 'failed' ? 'Request failed; inspect the page for details.'
    : status === 'unknown' ? 'Outcome unknown. Reconcile the request before any retry.'
      : status;
  if (operation === 'project-register') detail = 'Repository alias metadata recorded; this did not index source files.';
  else if (operation === 'project') detail = result?.freshness?.revision_stale ? 'Indexed snapshot is stale.' : 'Existing indexed snapshot inspected; no reindex occurred.';
  else if (operation === 'project-context') {
    const retrieval = text(result?.retrieval_status) || 'not reported';
    const stale = Number(result?.freshness?.stale_count) || 0;
    detail = stale
      ? `${retrieval}; ${stale} stale files withheld; ${result?.freshness?.verified_files ?? 'unknown'} files checked.`
      : `${retrieval}; ${result?.freshness?.verified_files ?? 'unknown'} files checked.`;
  } else if (operation === 'source_search') detail = `${Array.isArray(result?.results) ? result.results.length : 0} source passages returned.`;
  else if (operation === 'source_register') detail = 'Source registered; indexing remains a separate step.';
  else if (operation === 'source_upload' || operation === 'source_refresh') detail = result?.partial === true ? 'Index operation returned a partial result.' : 'Index operation receipt returned.';
  else if (operation === 'source_memory_propose') detail = 'Proposal submitted for explicit review; no memory was promoted.';
  else if (operation === 'source_memory_review' || operation === 'candidate_review_approve') detail = 'Review decision recorded by the backend.';
  else if (operation === 'candidate_reject') detail = 'Rejection recorded; no memory was promoted.';
  else if (operation === 'search') detail = `${Array.isArray(result?.results) ? result.results.length : 0} eligible memories returned.`;
  if (status === 'failed' || status === 'unknown') detail = error;
  return {
    stage,
    label: STAGE[stage].label,
    tab: STAGE[stage].tab,
    status,
    operation,
    reference: scalar(ref),
    evidence: scalar(evidence),
    detail,
    at: new Date().toISOString(),
  };
}

export function workflowEvent(path, body, result, error) {
  const operation = body?.operation || path;
  let stage;
  if (path === 'project-register' || operation === 'source_register') stage = 'register';
  else if (path === 'project' || operation === 'source_upload' || operation === 'source_refresh') stage = 'index';
  else if (path === 'project-context' || operation === 'source_search') stage = 'context';
  else if (operation === 'source_memory_propose') stage = 'propose';
  else if (operation === 'source_memory_review' || operation === 'candidate_review_approve' || operation === 'candidate_reject') stage = 'review';
  else if (path === 'search') stage = 'recall';
  if (!stage) return null;
  const mutation = ['project-register', 'source_register', 'source_upload', 'source_refresh', 'source_memory_propose', 'source_memory_review', 'candidate_review_approve', 'candidate_reject'].includes(operation);
  if (error) {
    const status = mutation && (!error.status || error.status >= 500) ? 'unknown' : 'failed';
    return entry(stage, status, operation, null, status === 'unknown' ? 'Outcome unknown; do not retry automatically.' : 'Request failed; inspect the page for details.');
  }
  let status = 'completed';
  if (path === 'project-context') {
    if ((Number(result?.freshness?.stale_count) || 0) > 0) status = 'stale_evidence_withheld';
    else if (result?.retrieval_status !== 'supported') status = 'no_fresh_evidence';
  } else if (operation === 'source_search' && !(result?.results || []).length) status = 'no_matching_evidence';
  else if (path === 'search' && !(result?.results || []).length) status = 'no_recall_results';
  else if ((operation === 'source_upload' || operation === 'source_refresh') && result?.partial === true) status = 'partial';
  return entry(stage, status, operation, result, null);
}

export const workflowStages = Object.keys(STAGE).map(key => ({ key, ...STAGE[key] }));
