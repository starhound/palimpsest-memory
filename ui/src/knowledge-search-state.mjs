const INDEXING_STATES = new Set(['running', 'indexing', 'pending', 'in_progress']);
const UNAVAILABLE_STATES = new Set(['access_lost', 'disconnected', 'revoked', 'reauth_required']);

export function classifySourceSearch({state, results = [], sources = [], selectedSourceId = '', refreshPending = false, indexInitialized = null}) {
  if (state === 'denied') return {kind: 'authorization_denied'};
  if (state === 'pending' || refreshPending) return {kind: 'pending'};
  if (state === 'failed') return {kind: 'failed'};
  if (state !== 'succeeded') return {kind: 'idle'};
  if (results.length) return {kind: 'results'};

  const visible = selectedSourceId
    ? sources.filter(source => String(source.source_id ?? source.id ?? '') === selectedSourceId)
    : sources;
  if (visible.some(source => UNAVAILABLE_STATES.has(source.state) || UNAVAILABLE_STATES.has(source.freshness?.state))) {
    return {kind: 'source_unavailable'};
  }
  if (visible.some(source => INDEXING_STATES.has(source.freshness?.state))) return {kind: 'indexing'};
  if (visible.length && visible.every(source => Number.isSafeInteger(source.documents) && source.documents === 0)) {
    const neverIndexed=visible.every(source=>source.generation===0&&source.freshness?.last_success==null&&!source.indexed_revision&&!source.indexed_commit);
    return {kind: neverIndexed?'never_indexed':'no_active_documents'};
  }
  if (visible.some(source => Number.isSafeInteger(source.documents) && source.documents > 0)) {
    return {kind: 'no_matching_evidence'};
  }
  return !visible.length&&indexInitialized===false?{kind:'never_indexed'}:{kind: 'scope_unavailable'};
}
