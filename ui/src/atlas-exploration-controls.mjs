const ID_ORDER = (left, right) => left < right ? -1 : left > right ? 1 : 0;
const labelOrder = (left, right) => String(left?.label || '').localeCompare(String(right?.label || '')) || ID_ORDER(left?.id || '', right?.id || '');
const nodeOrder = (left, right) => String(left?.type || '').localeCompare(String(right?.type || '')) || labelOrder(left, right);
const KNOWN_DIRECTED_RELATIONS = new Set(['stored_provenance_record', 'tagged_entity', 'source_contains', 'source_support']);
export function isDirectedStoredEdge(edge) {
  return !!edge && edge.basis === 'recorded' && typeof edge.source === 'string' && edge.source.length > 0 &&
    typeof edge.target === 'string' && edge.target.length > 0 && edge.source !== edge.target &&
    KNOWN_DIRECTED_RELATIONS.has(edge.relation);
}
export const CAMERA_PRESETS = Object.freeze({
  home: Object.freeze({ yaw: 0.3, pitch: -0.2, zoom: 1, panX: 0, panY: 0 }),
  front: Object.freeze({ yaw: 0, pitch: 0, zoom: 1, panX: 0, panY: 0 }),
  side: Object.freeze({ yaw: Math.PI / 2, pitch: 0, zoom: 1, panX: 0, panY: 0 }),
  top: Object.freeze({ yaw: 0, pitch: Math.PI / 2, zoom: 1, panX: 0, panY: 0 }),
});

export function appendSelectionTrail(trail, selectedId, limit = 20) {
  const ids = Array.isArray(trail?.ids) ? trail.ids.slice() : [];
  const cursor = Number.isSafeInteger(trail?.cursor) ? trail.cursor : -1;
  if (selectedId == null || selectedId === '') return Object.freeze({ ids: Object.freeze([]), cursor: -1 });
  if (!Number.isSafeInteger(limit) || limit < 1) throw new RangeError('Selection trail limit must be positive.');
  if (ids[cursor] === selectedId) return Object.freeze({ ids: Object.freeze(ids), cursor });
  const prior = ids.lastIndexOf(selectedId);
  if (prior >= 0) return Object.freeze({ ids: Object.freeze(ids), cursor: prior });
  const next = ids.slice(0, cursor + 1);
  next.push(selectedId);
  while (next.length > limit) next.shift();
  return Object.freeze({ ids: Object.freeze(next), cursor: next.length - 1 });
}

export function moveSelectionTrail(trail, offset) {
  const ids = Array.isArray(trail?.ids) ? trail.ids : [];
  const cursor = Number.isSafeInteger(trail?.cursor) ? trail.cursor : -1;
  const nextCursor = cursor + offset;
  if (!Number.isSafeInteger(offset) || !ids.length || nextCursor < 0 || nextCursor >= ids.length) {
    return Object.freeze({ trail, selectedId: null, moved: false });
  }
  return Object.freeze({ trail: Object.freeze({ ids, cursor: nextCursor }), selectedId: ids[nextCursor], moved: true });
}

export function reconcileSelectionTrail(trail, validIds) {
  const valid = validIds instanceof Set ? validIds : new Set(validIds || []);
  const prior = Array.isArray(trail?.ids) ? trail.ids : [];
  const selectedId = prior[Number.isSafeInteger(trail?.cursor) ? trail.cursor : -1];
  const ids = prior.filter(id => valid.has(id));
  const cursor = selectedId && valid.has(selectedId) ? ids.indexOf(selectedId) : Math.max(-1, ids.length - 1);
  return Object.freeze({ ids: Object.freeze(ids), cursor });
}

export function exactMemoryNode(nodes, memoryId) {
  if (typeof memoryId !== 'string' || !memoryId) return null;
  return (Array.isArray(nodes) ? nodes : []).find(node => node?.type === 'memory' && node.memory_id === memoryId) || null;
}

/** Keep a temporary exact memory pair only while both IDs remain in the same authorized scope. */
export function pinnedMemoryPair(leftId, rightId, nodes, scopeKey) {
  if (typeof scopeKey !== 'string' || !scopeKey || typeof leftId !== 'string' || !leftId || typeof rightId !== 'string' || !rightId || leftId === rightId) return null;
  const memoryIds = new Set((nodes || []).filter(node => node?.type === 'memory' && typeof node.id === 'string' && typeof node.memory_id === 'string' && node.memory_id).map(node => node.id));
  if (!memoryIds.has(leftId) || !memoryIds.has(rightId)) return null;
  return Object.freeze({ scopeKey, leftId, rightId });
}

export function reconcilePinnedMemoryPair(pair, nodes, scopeKey) {
  if (!pair || pair.scopeKey !== scopeKey) return null;
  return pinnedMemoryPair(pair.leftId, pair.rightId, nodes, scopeKey);
}

export function placementForNode(node, representationState, statusByMemoryId = new Map()) {
  if (!node || node.type !== 'memory') {
    return Object.freeze({ kind: 'organizational', label: 'Organizational position', status: null });
  }
  if (representationState?.space?.representations?.has(node.id)) {
    return Object.freeze({ kind: 'projected', label: 'Exact BSC projection', status: 'encoded' });
  }
  const status = statusByMemoryId.get(node.memory_id);
  if (['source_limit', 'empty', 'batch_limit', 'unavailable'].includes(status)) {
    return Object.freeze({ kind: 'unavailable', label: 'Stored organizational position', status });
  }
  if (representationState?.status === 'error') {
    return Object.freeze({ kind: 'unknown', label: 'Stored position · BSC status unavailable', status: null });
  }
  return Object.freeze({ kind: 'unknown', label: 'Stored position · BSC status not reported', status: null });
}

export function unavailableRepresentationRows(memoryNodes, statusByMemoryId) {
  const grouped = new Map();
  for (const node of memoryNodes || []) {
    const status = statusByMemoryId?.get(node.memory_id);
    if (!['source_limit', 'empty', 'batch_limit', 'unavailable'].includes(status)) continue;
    if (!grouped.has(status)) grouped.set(status, []);
    grouped.get(status).push(node);
  }
  for (const rows of grouped.values()) rows.sort(nodeOrder);
  return grouped;
}

export function paginateStatusRows(rows, page, pageSize = 20) {
  const all = Array.isArray(rows) ? rows : [];
  if (!Number.isSafeInteger(pageSize) || pageSize < 1 || pageSize > 100) throw new RangeError('Status page size must be between 1 and 100.');
  const pageCount = Math.max(1, Math.ceil(all.length / pageSize));
  const currentPage = Math.max(0, Math.min(pageCount - 1, Number.isSafeInteger(page) ? page : 0));
  return Object.freeze({ rows: Object.freeze(all.slice(currentPage * pageSize, (currentPage + 1) * pageSize)), page: currentPage, pageCount, total: all.length });
}

function edgeAllowed(edge, nodes, showCitations) {
  if (showCitations) return true;
  return nodes.get(edge.source)?.type !== 'citation' && nodes.get(edge.target)?.type !== 'citation' && edge.relation !== 'stored_provenance_record';
}

export function edgeDirection(edge, selectedId) {
  if (!edge || typeof edge.source !== 'string' || typeof edge.target !== 'string' || !KNOWN_DIRECTED_RELATIONS.has(edge.relation)) return 'direction not reported';
  if (edge.source === selectedId && edge.target !== selectedId) return 'outgoing';
  if (edge.target === selectedId && edge.source !== selectedId) return 'incoming';
  return 'direction not reported';
}

export function recordedNeighborhood(index, selectedId, showCitations = false) {
  const nodes = index?.nodes;
  const adjacency = index?.adjacency;
  if (!nodes || !adjacency || !nodes.has(selectedId)) return Object.freeze({ links: 0, relations: Object.freeze([]), neighbors: Object.freeze([]) });
  const neighbors = new Map();
  const relations = new Map();
  let links = 0;
  for (const edge of adjacency.get(selectedId) || []) {
    if (!edgeAllowed(edge, nodes, showCitations)) continue;
    const otherId = edge.source === selectedId ? edge.target : edge.source;
    const other = nodes.get(otherId);
    if (!other) continue;
    const relation = String(edge.relation || 'stored connection');
    links++;
    relations.set(relation, (relations.get(relation) || 0) + 1);
    if (!neighbors.has(otherId)) neighbors.set(otherId, { node: other, relations: new Set(), edges: [] });
    const row = neighbors.get(otherId);
    row.relations.add(relation);
    row.edges.push(Object.freeze({
      source: edge.source,
      target: edge.target,
      relation,
      direction: edgeDirection(edge, selectedId),
      id: typeof edge.id === 'string' ? edge.id : typeof edge.edge_id === 'string' ? edge.edge_id : null,
      basis: typeof edge.basis === 'string' ? edge.basis : null,
    }));
  }
  return Object.freeze({
    links,
    relations: Object.freeze([...relations].sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]))),
    neighbors: Object.freeze([...neighbors.values()].map(row => Object.freeze({
      node: row.node,
      relations: Object.freeze([...row.relations].sort()),
      edges: Object.freeze(row.edges),
    })).sort((a, b) => nodeOrder(a.node, b.node))),
  });
}

export function filterNeighborhood(neighbors, selectedRelations) {
  const selected = selectedRelations instanceof Set ? selectedRelations : new Set(selectedRelations || []);
  if (!selected.size) return Object.freeze({ rows: Object.freeze([...neighbors]), links: neighbors.reduce((sum, row) => sum + (row.edges?.length || 0), 0) });
  const rows = [];
  let links = 0;
  for (const row of neighbors) {
    const edges = (row.edges || []).filter(edge => selected.has(edge.relation));
    if (!edges.length) continue;
    links += edges.length;
    rows.push(Object.freeze({ ...row, edges: Object.freeze(edges), relations: Object.freeze([...new Set(edges.map(edge => edge.relation))].sort()) }));
  }
  return Object.freeze({ rows: Object.freeze(rows), links });
}

export function sortNeighborhood(neighbors, mode = 'label', index = null) {
  const rows = [...neighbors];
  const degree = id => index?.adjacency?.get(id)?.length || 0;
  const relationCount = row => new Set(row.edges?.map(edge => edge.relation) || row.relations || []).size;
  const metricCompare = (a, b, metric) => metric(b) - metric(a) || nodeOrder(a.node, b.node);
  if (mode === 'type') rows.sort((a, b) => nodeOrder(a.node, b.node));
  else if (mode === 'relation-types') rows.sort((a, b) => metricCompare(a, b, relationCount));
  else if (mode === 'degree') rows.sort((a, b) => metricCompare(a, b, row => degree(row.node.id)));
  else rows.sort((a, b) => String(a.node.label || '').localeCompare(String(b.node.label || '')) || String(a.node.type || '').localeCompare(String(b.node.type || '')) || ID_ORDER(a.node.id, b.node.id));
  return Object.freeze(rows);
}

export function enumerateTwoHopPaths(index, startId, { showCitations = false, limit = 100, selectedRelations, targetId: destinationId } = {}) {
  const nodes = index?.nodes;
  const adjacency = index?.adjacency;
  if (!nodes || !adjacency || !nodes.has(startId) || destinationId != null && !nodes.has(destinationId)) return Object.freeze({ paths: Object.freeze([]), total: 0, omitted: 0 });
  if (!Number.isSafeInteger(limit) || limit < 0 || limit > 100) throw new RangeError('Two-hop path limit must be between zero and 100.');
  const firstEdges = (adjacency.get(startId) || []).filter(edge => edgeAllowed(edge, nodes, showCitations));
  const selected = selectedRelations instanceof Set ? selectedRelations : new Set(selectedRelations || []);
  const accepts = edge => !selected.size || selected.has(edge.relation);
  const secondByMiddle = new Map();
  const paths = [];
  let total = 0;
  for (const first of firstEdges) {
    const middleId = first.source === startId ? first.target : first.source;
    if (middleId === startId || !nodes.has(middleId)) continue;
    if (!secondByMiddle.has(middleId)) {
      secondByMiddle.set(middleId, (adjacency.get(middleId) || []).filter(edge => edgeAllowed(edge, nodes, showCitations) && accepts(edge)).filter(edge => {
        const targetId = edge.source === middleId ? edge.target : edge.source;
        return targetId !== startId && targetId !== middleId && nodes.has(targetId) && (destinationId == null || targetId === destinationId);
      }));
    }
    const secondEdges = secondByMiddle.get(middleId);
    if (!accepts(first)) continue;
    total += secondEdges.length;
    if (paths.length >= limit) continue;
    for (const second of secondEdges) {
      const targetId = second.source === middleId ? second.target : second.source;
      if (paths.length >= limit) break;
      paths.push(Object.freeze({
        nodeIds: Object.freeze([startId, middleId, targetId]),
        edges: Object.freeze([first, second]),
        relations: Object.freeze([String(first.relation || 'stored connection'), String(second.relation || 'stored connection')]),
      }));
    }
  }
  return Object.freeze({ paths: Object.freeze(paths), total, omitted: Math.max(0, total - paths.length) });
}

export function enumerateRecordedEndpointPaths(index, startId, endId, { showCitations = false, limit = 100, selectedRelations } = {}) {
  const nodes = index?.nodes;
  const adjacency = index?.adjacency;
  if (!nodes || !adjacency || !nodes.has(startId) || !nodes.has(endId) || startId === endId) {
    return Object.freeze({ paths: Object.freeze([]), total: 0, omitted: 0, direct: 0, twoHop: 0 });
  }
  if (!Number.isSafeInteger(limit) || limit < 0 || limit > 100) throw new RangeError('Recorded path limit must be between zero and 100.');
  const selected = selectedRelations instanceof Set ? selectedRelations : new Set(selectedRelations || []);
  const accepts = edge => !selected.size || selected.has(edge.relation);
  const direct = [];
  for (const edge of adjacency.get(startId) || []) {
    if (!edgeAllowed(edge, nodes, showCitations) || !accepts(edge)) continue;
    const otherId = edge.source === startId ? edge.target : edge.source;
    if (otherId !== endId) continue;
    direct.push(Object.freeze({ nodeIds: Object.freeze([startId, endId]), edges: Object.freeze([edge]), relations: Object.freeze([String(edge.relation || 'stored connection')]) }));
  }
  const twoHop = enumerateTwoHopPaths(index, startId, { showCitations, limit, selectedRelations: selected, targetId: endId });
  const total = direct.length + twoHop.total;
  const paths = [...direct.slice(0, limit), ...twoHop.paths.slice(0, Math.max(0, limit - direct.length))];
  return Object.freeze({ paths: Object.freeze(paths), total, omitted: Math.max(0, total - paths.length), direct: direct.length, twoHop: twoHop.total });
}

export function graphStructure(index, { complete = false, showCitations = true } = {}) {
  const nodes = index?.nodes;
  const adjacency = index?.adjacency;
  if (!nodes || !adjacency) return Object.freeze({ complete: false, nodeCount: 0, edgeCount: 0, isolatedIds: Object.freeze([]), components: Object.freeze([]) });
  const included = [...nodes.values()].filter(node => showCitations || node.type !== 'citation');
  const allowedIds = new Set(included.map(node => node.id));
  const visited = new Set();
  const components = [];
  let edgeCount = 0;
  const degree = new Map(included.map(node => [node.id, 0]));
  for (const id of allowedIds) {
    for (const edge of adjacency.get(id) || []) {
      if (!edgeAllowed(edge, nodes, showCitations) || !allowedIds.has(edge.source) || !allowedIds.has(edge.target)) continue;
      if (edge.source === id) degree.set(id, degree.get(id) + 1);
      if (edge.target !== edge.source && edge.target === id) degree.set(id, degree.get(id) + 1);
    }
  }
  // Count each stored edge once, even if both endpoints are in this graph.
  for (const edge of index.edges || []) if (edgeAllowed(edge, nodes, showCitations) && allowedIds.has(edge.source) && allowedIds.has(edge.target)) edgeCount++;
  for (const node of included) {
    if (visited.has(node.id)) continue;
    const queue = [node.id];
    visited.add(node.id);
    const memberIds = [];
    for (let offset = 0; offset < queue.length; offset++) {
      const id = queue[offset];
      memberIds.push(id);
      for (const edge of adjacency.get(id) || []) {
        if (!edgeAllowed(edge, nodes, showCitations)) continue;
        const other = edge.source === id ? edge.target : edge.source;
        if (!allowedIds.has(other) || visited.has(other)) continue;
        visited.add(other);
        queue.push(other);
      }
    }
    components.push(Object.freeze({ memberIds: Object.freeze(memberIds.sort(ID_ORDER)), size: memberIds.length }));
  }
  components.sort((a, b) => a.size - b.size || ID_ORDER(a.memberIds[0] || '', b.memberIds[0] || ''));
  const isolatedIds = included.filter(node => degree.get(node.id) === 0).map(node => node.id).sort(ID_ORDER);
  const full = complete === true && index.complete === true && !index.truncation?.nodes && !index.truncation?.edges && !index.truncation?.invalidEdges;
  return Object.freeze({
    complete: full,
    nodeCount: included.length,
    edgeCount,
    isolatedIds: Object.freeze(isolatedIds),
    components: Object.freeze(components),
    smallComponentIds: Object.freeze(full ? components.filter(component => component.size > 1 && component.size <= 5).flatMap(component => component.memberIds) : []),
  });
}

export function activeVisualFilters({ lensGroup, lensFilterOnly, depthSlice, isolate, componentFilter, renderSample, selectedRelations }) {
  const filters = [];
  if (lensFilterOnly && lensGroup) filters.push(Object.freeze({ key: 'lens', label: `Metadata group: ${lensGroup.label}` }));
  if (depthSlice && depthSlice !== 'whole') filters.push(Object.freeze({ key: 'depth', label: `Depth: ${depthSlice === 'near' ? 'near half' : 'far half'}` }));
  if (isolate) filters.push(Object.freeze({ key: 'isolate', label: 'Selected neighborhood only' }));
  if (selectedRelations?.size) filters.push(Object.freeze({ key: 'relations', label: `Relationship union: ${[...selectedRelations].sort().join(', ')}` }));
  if (componentFilter && componentFilter !== 'all') filters.push(Object.freeze({ key: 'component', label: componentFilter === 'isolated' ? 'Isolated points' : 'Small components (2–5 points)' }));
  if (Number.isSafeInteger(renderSample) && renderSample > 0) filters.push(Object.freeze({ key: 'sample', label: `Render sample ${renderSample + 1}` }));
  return Object.freeze(filters);
}

const FILTER_RECIPE_RELATIONS = new Set(['stored_provenance_record', 'tagged_entity', 'source_contains', 'source_support']);
const FILTER_RECIPE_OMITTED = new Set(['selection', 'metadata_group', 'unknown_relationships']);
const FILTER_RECIPE_DEPTH = new Set(['whole', 'near', 'far']);
const FILTER_RECIPE_COMPONENT = new Set(['all', 'isolated', 'small']);
const FILTER_RECIPE_MAX_SAMPLE = 1_000_000;

/** Serialize only stable, allowlisted view filters. Selection, labels and scope are never read. */
export function serializeAtlasFilterRecipe({ depthSlice = 'whole', componentFilter = 'all', selectedRelations = new Set(), renderSample = 0, isolate = false, lensFilterOnly = false } = {}) {
  if (!FILTER_RECIPE_DEPTH.has(depthSlice)) throw new TypeError('Invalid filter recipe depth.');
  if (!FILTER_RECIPE_COMPONENT.has(componentFilter)) throw new TypeError('Invalid filter recipe component.');
  if (!Number.isSafeInteger(renderSample) || renderSample < 0 || renderSample > FILTER_RECIPE_MAX_SAMPLE) throw new TypeError('Invalid filter recipe render sample.');
  const relations = [...(selectedRelations instanceof Set ? selectedRelations : new Set(selectedRelations || []))];
  const unknownRelations = relations.some(relation => !FILTER_RECIPE_RELATIONS.has(relation));
  const safeRelations = unknownRelations ? [] : [...new Set(relations)].sort();
  const omitted = [];
  if (isolate) omitted.push('selection');
  if (lensFilterOnly) omitted.push('metadata_group');
  if (unknownRelations) omitted.push('unknown_relationships');
  const lines = [
    'filters:v1',
    `component=${componentFilter}`,
    `depth=${depthSlice}`,
    `relations=${safeRelations.length ? safeRelations.join(',') : '-'}`,
    `sample=${renderSample}`,
    `omitted=${omitted.length ? omitted.join(',') : '-'}`,
  ];
  return Object.freeze({ text: lines.join('\n'), omitted: Object.freeze(omitted), filters: Object.freeze({ component: componentFilter, depth: depthSlice, relations: Object.freeze(safeRelations), sample: renderSample }) });
}

/** Parse the exact canonical grammar. Invalid or extended input is rejected before state changes. */
export function parseAtlasFilterRecipe(value) {
  if (typeof value !== 'string' || value.length > 600) return Object.freeze({ ok: false, error: 'Recipe must be text no longer than 600 characters.' });
  const lines = value.split(/\r?\n/);
  if (lines.length !== 6 || lines[0] !== 'filters:v1') return Object.freeze({ ok: false, error: 'Use the six-line filters:v1 recipe format.' });
  const expected = ['component', 'depth', 'relations', 'sample', 'omitted'];
  const fields = Object.create(null);
  for (let index = 0; index < expected.length; index++) {
    const prefix = `${expected[index]}=`;
    if (!lines[index + 1].startsWith(prefix)) return Object.freeze({ ok: false, error: 'Recipe keys must appear once in canonical order.' });
    fields[expected[index]] = lines[index + 1].slice(prefix.length);
  }
  if (!FILTER_RECIPE_COMPONENT.has(fields.component) || !FILTER_RECIPE_DEPTH.has(fields.depth)) return Object.freeze({ ok: false, error: 'Recipe contains an unsupported component or depth value.' });
  const sampleText = fields.sample;
  if (!/^(0|[1-9]\d{0,6})$/.test(sampleText) || Number(sampleText) > FILTER_RECIPE_MAX_SAMPLE) return Object.freeze({ ok: false, error: 'Recipe sample must be a bounded nonnegative integer.' });
  const relations = fields.relations === '-' ? [] : fields.relations.split(',');
  if (relations.some(relation => !FILTER_RECIPE_RELATIONS.has(relation)) || new Set(relations).size !== relations.length || relations.join(',') !== [...relations].sort().join(',')) return Object.freeze({ ok: false, error: 'Recipe relationships must be unique, sorted allowlisted values.' });
  const omitted = fields.omitted === '-' ? [] : fields.omitted.split(',');
  const omittedOrder = ['selection', 'metadata_group', 'unknown_relationships'];
  if (omitted.some(item => !FILTER_RECIPE_OMITTED.has(item)) || new Set(omitted).size !== omitted.length || omitted.join(',') !== omittedOrder.filter(item => omitted.includes(item)).join(',')) return Object.freeze({ ok: false, error: 'Recipe omitted-state markers are invalid.' });
  return Object.freeze({ ok: true, filters: Object.freeze({ component: fields.component, depth: fields.depth, relations: Object.freeze(relations), sample: Number(sampleText) }), omitted: Object.freeze(omitted), error: null });
}

export function filterAtlasViewEdges(view, selectedRelations) {
  const selected = selectedRelations instanceof Set ? selectedRelations : new Set(selectedRelations || []);
  if (!view || !selected.size) return view;
  const edges = view.edges.filter(edge => selected.has(edge.relation));
  return Object.freeze({ ...view, edges: Object.freeze(edges), truncated: edges.length < view.totalEdges });
}
