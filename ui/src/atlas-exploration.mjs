/**
 * Presentation-only atlas indexing. All relationships returned here are edges
 * already present in the authorized graph supplied by the caller.
 */
export const ATLAS_EXPLORATION_LIMITS = Object.freeze({
  nodes: 20000,
  edges: 60000,
  overviewLinks: 192,
  focusLinks: 100,
  topEntities: 12,
});

const privateIndexes = new WeakMap();
const CITATION_TYPE = 'citation';
const isCitationNode = node => node?.type === CITATION_TYPE;
const isCitationEdge = edge => edge.relation === 'stored_provenance_record';

class ReadonlySet extends Set {
  constructor(values) {
    super();
    for (const value of values) Set.prototype.add.call(this, value);
    Object.freeze(this);
  }
  add() { throw new TypeError('This set is read-only'); }
  delete() { throw new TypeError('This set is read-only'); }
  clear() { throw new TypeError('This set is read-only'); }
}

class ReadonlyMap extends Map {
  constructor(entries) {
    super();
    for (const [key, value] of entries) Map.prototype.set.call(this, key, value);
    Object.freeze(this);
  }
  set() { throw new TypeError('This map is read-only'); }
  delete() { throw new TypeError('This map is read-only'); }
  clear() { throw new TypeError('This map is read-only'); }
}

function freezeArray(items) {
  return Object.freeze(items);
}

function nodeLabel(node) {
  return typeof node.label === 'string' ? node.label : '';
}

function memoryGroupKey(edge, nodeById) {
  const source = nodeById.get(edge.source);
  const target = nodeById.get(edge.target);
  if (source?.type === 'memory') return source.id;
  if (target?.type === 'memory') return target.id;
  return source?.id || target?.id || `edge:${edge.index}`;
}

function balancedSelection(groups, budget) {
  if (budget <= 0 || !groups.length) return [];
  groups = groups.filter(group => group.length);
  if (groups.length > budget) {
    // Cover the full collection rather than only its first memory groups.
    return Array.from({length: budget}, (_, i) => groups[Math.floor(i * groups.length / budget)][0]);
  }
  const selected = [];
  let offset = 0;
  while (selected.length < budget) {
    let advanced = false;
    for (const group of groups) {
      const edge = group[offset];
      if (!edge) continue;
      selected.push(edge);
      advanced = true;
      if (selected.length >= budget) break;
    }
    if (!advanced) break;
    offset++;
  }
  return selected;
}

function allowedEdge(edge, showCitations) {
  return showCitations || !edge.citationRelated;
}

/** Build a reusable O(N+E) read-only index for one authorized atlas snapshot. */
export function indexAtlas(data, limits = ATLAS_EXPLORATION_LIMITS) {
  const sourceNodes = Array.isArray(data?.nodes) ? data.nodes : [];
  const sourceEdges = Array.isArray(data?.edges) ? data.edges : [];
  const maxNodes = Number.isSafeInteger(limits.nodes) && limits.nodes >= 0 ? limits.nodes : ATLAS_EXPLORATION_LIMITS.nodes;
  const maxEdges = Number.isSafeInteger(limits.edges) && limits.edges >= 0 ? limits.edges : ATLAS_EXPLORATION_LIMITS.edges;

  const nodes = [];
  const nodeById = new Map();
  const sourceNodeCounts = Object.create(null);
  for (const source of sourceNodes) {
    if (typeof source?.type === 'string') sourceNodeCounts[source.type] = (sourceNodeCounts[source.type] || 0) + 1;
  }
  for (const source of sourceNodes.slice(0, maxNodes)) {
    if (!source || typeof source.id !== 'string' || !source.id || typeof source.type !== 'string' || nodeById.has(source.id)) continue;
    const node = Object.freeze({ ...source });
    nodes.push(node);
    nodeById.set(node.id, node);
  }

  const edges = [];
  const adjacency = new Map(nodes.map(node => [node.id, []]));
  const grouped = new Map();
  let rejectedEdges = 0;
  for (let index = 0; index < Math.min(sourceEdges.length, maxEdges); index++) {
    const source = sourceEdges[index];
    if (typeof source?.source !== 'string' || typeof source?.target !== 'string' || !nodeById.has(source.source) || !nodeById.has(source.target)) {
      rejectedEdges++;
      continue;
    }
    const record = Object.freeze({ ...source });
    const edge = Object.freeze({
      record,
      index,
      source: record.source,
      target: record.target,
      citationRelated: isCitationEdge(record) || isCitationNode(nodeById.get(record.source)) || isCitationNode(nodeById.get(record.target)),
    });
    edges.push(edge);
    adjacency.get(edge.source).push(edge);
    if (edge.target !== edge.source) adjacency.get(edge.target).push(edge);
    const key = memoryGroupKey(edge, nodeById);
    if (!grouped.has(key)) grouped.set(key, []);
    grouped.get(key).push(edge);
  }

  const overviewGroups = [...grouped.values()];
  const generalConnectionCounts = [];
  for (const node of nodes) {
    // Provenance is available when explicitly displayed, but its presence and
    // degree are omitted from default exploration metadata.
    const count = (adjacency.get(node.id) || []).filter(edge => !edge.citationRelated).length;
    generalConnectionCounts.push(Object.freeze({ nodeId: node.id, type: node.type, label: nodeLabel(node), count }));
  }
  const topEntities = generalConnectionCounts
    .filter(row => row.type === 'entity' && row.count > 0)
    .sort((left, right) => right.count - left.count || left.label.localeCompare(right.label) || left.nodeId.localeCompare(right.nodeId))
    .slice(0, ATLAS_EXPLORATION_LIMITS.topEntities);

  const totalTypeCounts = Object.freeze({ ...sourceNodeCounts });
  const counts = Object.freeze({
    totalNodes: sourceNodes.length,
    indexedNodes: nodes.length,
    totalEdges: sourceEdges.length,
    indexedEdges: edges.length,
    rejectedEdges,
    memories: sourceNodeCounts.memory || 0,
    entities: sourceNodeCounts.entity || 0,
    citations: sourceNodeCounts.citation || 0,
    nodesByType: totalTypeCounts,
  });
  const truncation = Object.freeze({
    nodes: sourceNodes.length > maxNodes,
    edges: sourceEdges.length > maxEdges,
    invalidEdges: rejectedEdges > 0,
  });
  const index = Object.freeze({
    nodes: new ReadonlyMap(nodes.map(node => [node.id, node])),
    edges: freezeArray(edges.map(edge => edge.record)),
    adjacency: new ReadonlyMap([...adjacency].map(([id, list]) => [id, freezeArray(list.map(edge => edge.record))])),
    counts,
    truncation,
    connectionCounts: freezeArray(generalConnectionCounts),
    topEntities: freezeArray(topEntities.map(row => Object.freeze({ node: nodeById.get(row.nodeId), count: row.count }))),
    snapshot: data?.snapshot ?? null,
    sampledAt: data?.sampled_at ?? null,
    scope: data?.scope ? Object.freeze({ ...data.scope }) : null,
    complete: data?.complete === true,
  });
  privateIndexes.set(index, {
    nodes: freezeArray(nodes),
    nodeById,
    edges: freezeArray(edges),
    adjacency,
    memoryNodeIds: freezeArray(nodes.filter(node => node.type === 'memory').map(node => node.id)),
    overviewGroups: freezeArray(overviewGroups.map(freezeArray)),
  });
  return index;
}

function resolveFocus(indexed, focus) {
  if (typeof focus === 'string') return indexed.nodeById.get(focus) || null;
  if (focus && typeof focus.id === 'string') return indexed.nodeById.get(focus.id) || null;
  return null;
}

function focusSelection(indexed, focusNode, showCitations, budget) {
  const incident = indexed.adjacency.get(focusNode.id) || [];
  const groups = new Map();
  for (const edge of incident) {
    if (!allowedEdge(edge, showCitations)) continue;
    const neighborId = edge.source === focusNode.id ? edge.target : edge.source;
    const neighbor = indexed.nodeById.get(neighborId);
    const memoryId = focusNode.type === 'memory' ? focusNode.id : neighbor?.type === 'memory' ? neighbor.id : neighborId;
    if (!groups.has(memoryId)) groups.set(memoryId, []);
    groups.get(memoryId).push(edge);
  }
  return balancedSelection([...groups.values()], budget);
}

function buildViewNodes(indexed, selectedEdges, { mode, focusNode, isolate, showCitations }) {
  const ids = new Set();
  if (mode === 'all' && !(isolate && focusNode)) {
    for (const node of indexed.nodes) if (showCitations || !isCitationNode(node)) ids.add(node.id);
  } else if (isolate && focusNode) {
    ids.add(focusNode.id);
  } else {
    for (const node of indexed.nodes) {
      if (node.type === 'memory' || (showCitations && isCitationNode(node))) ids.add(node.id);
    }
  }
  for (const edge of selectedEdges) {
    ids.add(edge.source);
    ids.add(edge.target);
  }
  if (!showCitations) {
    for (const node of indexed.nodes) if (isCitationNode(node)) ids.delete(node.id);
  }
  return ids;
}

/** Select a bounded presentation of indexed data; no relationship is inferred. */
export function selectAtlasView(index, options = {}) {
  const indexed = privateIndexes.get(index);
  if (!indexed) throw new TypeError('Expected an index created by indexAtlas');
  const mode = options.mode === 'all' || options.mode === 'full' ? 'all' : options.mode === 'focus' ? 'focus' : 'overview';
  const showCitations = options.showCitations === true;
  const isolate = options.isolate === true;
  const requestedBudget = Number.isSafeInteger(options.edgeBudget) && options.edgeBudget >= 0 ? options.edgeBudget : undefined;
  const focusNode = resolveFocus(indexed, options.focus);
  let selectedEdges;
  let eligibleCount;
  let budget;
  let activeMode = mode;

  if (mode === 'all') {
    const eligible = indexed.edges.filter(edge => allowedEdge(edge, showCitations));
    eligibleCount = eligible.length;
    budget = Math.min(requestedBudget ?? ATLAS_EXPLORATION_LIMITS.edges, ATLAS_EXPLORATION_LIMITS.edges);
    selectedEdges = eligible.slice(0, budget);
  } else if (focusNode && (mode === 'focus' || options.focus !== undefined && options.focus !== null)) {
    activeMode = 'focus';
    const allIncident = (indexed.adjacency.get(focusNode.id) || []).filter(edge => allowedEdge(edge, showCitations));
    eligibleCount = allIncident.length;
    budget = Math.min(requestedBudget ?? ATLAS_EXPLORATION_LIMITS.focusLinks, ATLAS_EXPLORATION_LIMITS.focusLinks);
    selectedEdges = focusSelection(indexed, focusNode, showCitations, budget);
  } else {
    activeMode = 'overview';
    const groups = indexed.overviewGroups.map(group => showCitations ? group : group.filter(edge => !edge.citationRelated));
    eligibleCount = groups.reduce((sum, group) => sum + group.length, 0);
    budget = Math.min(requestedBudget ?? ATLAS_EXPLORATION_LIMITS.overviewLinks, ATLAS_EXPLORATION_LIMITS.edges);
    selectedEdges = balancedSelection(groups, budget);
  }

  const focusedNeighborIds = new Set();
  if (focusNode) {
    focusedNeighborIds.add(focusNode.id);
    for (const edge of indexed.adjacency.get(focusNode.id) || []) {
      if (!showCitations && edge.citationRelated) continue;
      focusedNeighborIds.add(edge.source === focusNode.id ? edge.target : edge.source);
    }
  }
  const visibleNodeIds = buildViewNodes(indexed, selectedEdges, { mode: activeMode, focusNode, isolate, showCitations });
  if (focusNode && isolate) {
    visibleNodeIds.clear();
    for (const id of focusedNeighborIds) visibleNodeIds.add(id);
  }
  if (!showCitations) {
    for (const id of [...visibleNodeIds]) if (indexed.nodeById.get(id)?.type === CITATION_TYPE) visibleNodeIds.delete(id);
  }
  const viewNodes = [];
  for (const id of visibleNodeIds) {
    const node = indexed.nodeById.get(id);
    if (node) viewNodes.push(node);
  }
  const visibleEdges = [...selectedEdges].sort((left, right) => left.index - right.index).map(edge => edge.record);
  return Object.freeze({
    mode: activeMode,
    focusNodeId: focusNode?.id ?? null,
    nodes: freezeArray(viewNodes),
    edges: freezeArray(visibleEdges),
    visibleNodeIds: new ReadonlySet(visibleNodeIds),
    neighborIds: new ReadonlySet(focusedNeighborIds),
    focusedNeighborIds: new ReadonlySet(focusedNeighborIds),
    totalEdges: eligibleCount,
    counts: Object.freeze({ total: eligibleCount, visible: visibleEdges.length }),
    truncated: visibleEdges.length < eligibleCount,
    truncatedNodes: index.truncation.nodes,
    truncatedInputEdges: index.truncation.edges,
    citationsVisible: showCitations,
  });
}

/** One-call API for consumers that do not retain an index between views. */
export function buildAtlasExploration(data, options = {}) {
  return selectAtlasView(indexAtlas(data), options);
}
