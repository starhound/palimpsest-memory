export const MAX_RECALL_HISTORY = 3;
export const MAX_RECALL_COMPARISON = 3;

export function retainRecallSnapshot(history, snapshot, limit = MAX_RECALL_HISTORY) {
  if (!snapshot || typeof snapshot.query !== 'string' || !Array.isArray(snapshot.results)) return Object.freeze([...(history || [])]);
  const rows = snapshot.results.slice(0, 20).map(row => Object.freeze({ ...row }));
  const next = [...(history || []).filter(item => item.id !== snapshot.id), Object.freeze({ ...snapshot, results: Object.freeze(rows) })];
  return Object.freeze(next.slice(-limit));
}

export function toggleRecallComparison(selectedIds, resultId) {
  const selected = Array.isArray(selectedIds) ? selectedIds : [];
  if (selected.includes(resultId)) return Object.freeze(selected.filter(id => id !== resultId));
  if (selected.length >= MAX_RECALL_COMPARISON) return Object.freeze(selected.slice());
  return Object.freeze([...selected, resultId]);
}

export function recallComparisonRows(results, selectedIds) {
  const selected = new Set(selectedIds || []);
  return Object.freeze((results || []).filter(row => selected.has(row.id)).slice(0, MAX_RECALL_COMPARISON));
}

export function compareRecallSnapshots(left, right) {
  const leftRanks = new Map((left?.results || []).map((row, index) => [row.id, index + 1]));
  const rightRanks = new Map((right?.results || []).map((row, index) => [row.id, index + 1]));
  const sharedIds = [...leftRanks.keys()].filter(id => rightRanks.has(id)).sort();
  const rankChanges = sharedIds.map(id => Object.freeze({ id, leftRank: leftRanks.get(id), rightRank: rightRanks.get(id), movement: leftRanks.get(id) - rightRanks.get(id) }));
  return Object.freeze({
    sharedIds: Object.freeze(sharedIds),
    sharedCount: sharedIds.length,
    leftOnlyCount: leftRanks.size - sharedIds.length,
    rightOnlyCount: rightRanks.size - sharedIds.length,
    rankChanges: Object.freeze(rankChanges),
  });
}
