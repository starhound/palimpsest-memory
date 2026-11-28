/**
 * Bundle only explicitly recorded edges with the exact same ordered endpoints.
 * This is a drawing convenience; each source record remains in `edges`.
 */
export function groupParallelRecordedEdges(edges) {
  const groups = new Map();
  const directedRelations = new Set(['stored_provenance_record', 'tagged_entity', 'source_contains', 'source_support']);
  for (const edge of Array.isArray(edges) ? edges : []) {
    const canGroup = edge?.basis === 'recorded' && typeof edge.source === 'string' && typeof edge.target === 'string';
    const direction = typeof edge?.direction === 'string' ? edge.direction : 'not reported';
    const directionKey = typeof edge?.direction === 'string'
      ? edge.direction
      : directedRelations.has(edge?.relation) ? 'source-to-target' : `unknown:${String(edge?.relation || 'untyped')}`;
    const key = canGroup ? JSON.stringify([edge.source, edge.target, directionKey, 'recorded']) : `single:${groups.size}`;
    let group = groups.get(key);
    if (!group) {
      group = { source: edge?.source ?? null, target: edge?.target ?? null, direction, basis: edge?.basis ?? null, edges: [] };
      groups.set(key, group);
    }
    group.edges.push(edge);
  }
  return Object.freeze([...groups.values()].map(group => Object.freeze({
    source: group.source,
    target: group.target,
    direction: group.direction,
    basis: group.basis,
    edges: Object.freeze(group.edges.slice()),
    count: group.edges.length,
    grouped: group.edges.length > 1 && group.basis === 'recorded',
  })));
}

/** Return undirected endpoint pairs only when both ordered orientations exist. */
export function opposingRecordedEndpointPairs(edges) {
  const orientations = new Set();
  for (const edge of Array.isArray(edges) ? edges : []) {
    if (edge?.basis === 'recorded' && typeof edge.source === 'string' && typeof edge.target === 'string' && edge.source !== edge.target) {
      orientations.add(JSON.stringify([edge.source, edge.target]));
    }
  }
  const pairs = new Set();
  for (const orientation of orientations) {
    const [source, target] = JSON.parse(orientation);
    if (orientations.has(JSON.stringify([target, source]))) pairs.add(JSON.stringify([source, target].sort()));
  }
  return pairs;
}

export function edgeRecordIdentity(edge) {
  const id = typeof edge?.id === 'string' && edge.id ? edge.id : typeof edge?.edge_id === 'string' && edge.edge_id ? edge.edge_id : null;
  return Object.freeze({ id, basis: typeof edge?.basis === 'string' && edge.basis ? edge.basis : 'not reported' });
}
