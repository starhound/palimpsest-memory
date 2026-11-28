const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const SHA256 = /^[0-9a-f]{64}$/i;
const CITATION_FIELDS = ['source_id', 'document_id', 'chunk_id', 'revision_id', 'content_hash'];

export function isCitationTarget(value) {
  return Boolean(value &&
    UUID.test(value.source_id) &&
    UUID.test(value.document_id) &&
    UUID.test(value.chunk_id) &&
    UUID.test(value.revision_id) &&
    SHA256.test(value.content_hash));
}

export function citationTargetFromPassage(item) {
  const citation = item?.citation && typeof item.citation === 'object' ? item.citation : {};
  const target = {
    source_id: item?.source_id || citation.source_id,
    document_id: item?.document_id || citation.document_id,
    chunk_id: item?.chunk_id || item?.passage_id,
    revision_id: item?.revision_id || citation.revision_id,
    content_hash: item?.content_hash || citation.content_hash,
  };
  return isCitationTarget(target) ? target : null;
}

export function citationFragment(target) {
  if (!isCitationTarget(target)) return null;
  const query = new URLSearchParams();
  for (const field of CITATION_FIELDS) query.set(field, target[field]);
  return `#/integrations/citation?${query.toString()}`;
}

export function parseCitationFragment(fragment) {
  if (typeof fragment !== 'string' || !fragment.startsWith('#/integrations/citation?')) return null;
  const query = new URLSearchParams(fragment.slice('#/integrations/citation?'.length));
  if ([...query.keys()].some(key => !CITATION_FIELDS.includes(key)) ||
      CITATION_FIELDS.some(key => query.getAll(key).length !== 1)) return null;
  const target = Object.fromEntries(CITATION_FIELDS.map(key => [key, query.get(key)]));
  return isCitationTarget(target) ? target : null;
}

export function exactPassageMatch(document, target) {
  if (!isCitationTarget(target) || !document ||
      document.source_id !== target.source_id || document.document_id !== target.document_id) {
    return {state: 'unavailable', chunk: null};
  }
  if (document.revision_id !== target.revision_id) return {state: 'superseded', chunk: null};
  const chunk = Array.isArray(document.chunks)
    ? document.chunks.find(row => row.chunk_id === target.chunk_id)
    : null;
  if (!chunk || chunk.revision_id !== target.revision_id || chunk.content_hash !== target.content_hash) {
    return {state: 'unavailable', chunk: null};
  }
  return {state: 'exact', chunk};
}

export function passageAnchorId(chunkId) {
  if (typeof chunkId !== 'string' || !chunkId || chunkId.length > 128 || /[\u0000-\u001f\u007f]/.test(chunkId)) return null;
  return `indexed-passage-${encodeURIComponent(chunkId)}`;
}

export function reportedLocation(citation = {}) {
  if (Number.isSafeInteger(citation.page) && citation.page > 0) return `Page ${citation.page}`;
  const start = citation.line_start ?? citation.line;
  const end = citation.line_end ?? start;
  if (Number.isSafeInteger(start) && start > 0 && Number.isSafeInteger(end) && end >= start) {
    return start === end ? `Line ${start}` : `Lines ${start}–${end}`;
  }
  if (Number.isSafeInteger(citation.paragraph) && citation.paragraph > 0) return `Paragraph ${citation.paragraph}`;
  return null;
}
