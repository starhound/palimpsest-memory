const TYPE_ORDER = new Map([
  ['memory', 0],
  ['entity', 1],
  ['source', 2],
  ['repository', 3],
  ['document', 4],
  ['citation', 5],
]);

const compareText = (left, right) => left < right ? -1 : left > right ? 1 : 0;

/**
 * Return each exact rendered point once, in locale-independent type/label/ID
 * order. The browser hit list is already bounded to the points actually drawn.
 */
export function orderedOverlapCandidates(hits) {
  if (!Array.isArray(hits)) return [];
  const candidates = new Map();
  for (const hit of hits) {
    if (!hit || typeof hit.id !== 'string' || !hit.id || candidates.has(hit.id)) continue;
    const type = String(hit.type || 'record').toLowerCase();
    const label = String(hit.label || hit.category || hit.provenance || hit.id);
    candidates.set(hit.id, { id: hit.id, type, label });
  }
  return [...candidates.values()].sort((left, right) => {
    const leftRank = TYPE_ORDER.get(left.type) ?? TYPE_ORDER.size;
    const rightRank = TYPE_ORDER.get(right.type) ?? TYPE_ORDER.size;
    return leftRank - rightRank ||
      compareText(left.type, right.type) ||
      compareText(left.label, right.label) ||
      compareText(left.id, right.id);
  });
}

export function overlapLabelIsAmbiguous(candidate, candidates) {
  return candidates.filter(item => item.type === candidate.type && item.label === candidate.label).length > 1;
}
