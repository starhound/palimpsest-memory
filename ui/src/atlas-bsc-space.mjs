import{GRAPH_DATA_BUDGET}from'./graph-data-budget.mjs';
const DIMENSIONS = 8192;
const HEX_LENGTH = DIMENSIONS / 4;
const SHA256 = /^[a-f0-9]{64}$/;
const VECTOR_HEX = new RegExp(`^[a-f0-9]{${HEX_LENGTH}}$`);
const MAX_VECTORS = GRAPH_DATA_BUDGET.bscVectors;
const DISPLAY_RADIUS = 230;
const UNAVAILABLE_STATUSES = new Set(['source_limit', 'empty', 'batch_limit', 'unavailable']);
const BYTE_BITS = Uint8Array.from({ length: 256 }, (_, value) => {
  let count = 0;
  for (let bit = value; bit; bit &= bit - 1) count++;
  return count;
});
const privateSpaces = new WeakMap();
const compareIds = (left, right) => left < right ? -1 : left > right ? 1 : 0;

export const ATLAS_BSC_SPACE = Object.freeze({ dimensions: DIMENSIONS, maxVectors: MAX_VECTORS, maxVectorHexBytes:MAX_VECTORS*HEX_LENGTH, displayRadius: DISPLAY_RADIUS });

export function clampBscDifferencePage(page, differingBits, pageSize = 16) {
  if (!Number.isSafeInteger(differingBits) || differingBits <= 0 || !Number.isSafeInteger(pageSize) || pageSize < 1) return 0;
  const pageCount = Math.ceil(differingBits / pageSize);
  return Number.isSafeInteger(page) && page > 0 ? Math.min(page, pageCount - 1) : 0;
}

export function bscProjectionMetadata(space) {
  const count = value => Number.isSafeInteger(value) && value >= 0 ? value : null;
  return Object.freeze({
    method: typeof space?.method === 'string' && space.method.trim() ? space.method : null,
    dimensions: count(space?.dimensions),
    encodedCount: count(space?.encodedCount),
    omittedVectorCount: count(space?.projectionOmittedCount),
  });
}

function fail(message) {
  const error = new Error(message);
  error.name = 'BscSpaceValidationError';
  throw error;
}

function hexBytes(hex) {
  const bytes = new Uint8Array(hex.length / 2);
  for (let i = 0; i < bytes.length; i++) bytes[i] = Number.parseInt(hex.slice(i * 2, i * 2 + 2), 16);
  return bytes;
}

function hamming(a, b) {
  let bits = 0;
  for (let i = 0; i < a.length; i++) bits += BYTE_BITS[a[i] ^ b[i]];
  return bits;
}

// The engine serializes the 8,192-bit integer as zero-padded lowercase hex.
// Read positions from the first hex digit, most-significant bit first (0-based).
function differingBitPositions(a, b) {
  const positions = [];
  for (let byteIndex = 0; byteIndex < a.length; byteIndex++) {
    const xor = a[byteIndex] ^ b[byteIndex];
    for (let bitInByte = 0; bitInByte < 8; bitInByte++) {
      if (xor & (0x80 >> bitInByte)) positions.push(byteIndex * 8 + bitInByte);
    }
  }
  return positions;
}

function residualSquaredDistance(a, b, coordinates) {
  let distance = hamming(a.bytes, b.bytes) / DIMENSIONS;
  for (let axis = 0; axis < coordinates.length; axis++) {
    const delta = a.coordinates[axis] - b.coordinates[axis];
    distance -= delta * delta;
  }
  return Math.max(0, distance);
}

function farthestFrom(pivot, vectors, coordinates) {
  let best = null;
  let bestDistance = -1;
  for (const candidate of vectors) {
    const distance = residualSquaredDistance(pivot, candidate, coordinates);
    if (distance > bestDistance || (distance === bestDistance && compareIds(candidate.memoryId, best.memoryId) < 0)) {
      best = candidate;
      bestDistance = distance;
    }
  }
  return { vector: best, distance: bestDistance };
}

function fastMap(vectors) {
  const axes = Array.from({ length: 3 }, () => []);
  for (const vector of vectors) vector.coordinates = [];
  if (vectors.length < 2) return axes;

  for (let axis = 0; axis < 3; axis++) {
    // Two deterministic pivot sweeps approximate the residual-diameter pair
    // without materializing an N×N distance matrix.
    const seed = vectors[0];
    const first = farthestFrom(seed, vectors, axes.slice(0, axis)).vector;
    const second = farthestFrom(first, vectors, axes.slice(0, axis));
    const span = Math.sqrt(Math.max(0, second.distance));
    if (!(span > 0)) break;

    for (const vector of vectors) {
      const da = residualSquaredDistance(first, vector, axes.slice(0, axis));
      const db = residualSquaredDistance(second.vector, vector, axes.slice(0, axis));
      vector.coordinates[axis] = (da + span * span - db) / (2 * span);
    }
    axes[axis] = vectors.map(vector => vector.coordinates[axis] || 0);
  }
  return axes;
}

/**
 * Project exact, current 8,192-bit records into a bounded 3D FastMap layout.
 * The projection is presentation only. Similarity queries use exact Hamming
 * distance in bscNeighbors; this layout does not establish semantic closeness.
 */
export function buildBscSpace(graph, items) {
  if (!graph || !Array.isArray(graph.nodes) || !Array.isArray(items)) fail('A graph node list and representation list are required.');
  const nodeByMemoryId = new Map();
  for (const node of graph.nodes) {
    if (node?.type !== 'memory') continue;
    if (typeof node.memory_id !== 'string' || !node.memory_id || !SHA256.test(node.content_sha256 || '')) {
      fail('Every authoritative memory needs an ID and current SHA-256 binding.');
    }
    if (nodeByMemoryId.has(node.memory_id)) fail('Duplicate authoritative memory ID.');
    nodeByMemoryId.set(node.memory_id, node);
  }
  if (items.length > nodeByMemoryId.size) fail('Representation response contains more rows than authoritative memories.');

  const seen = new Set();
  const encoded = [];
  let reportedUnavailableCount = 0;
  for (const item of items) {
    if (!item || (item.status !== 'encoded' && !UNAVAILABLE_STATUSES.has(item.status))) fail('Unknown representation status.');
    if (typeof item.memory_id !== 'string' || !item.memory_id || seen.has(item.memory_id)) fail('Missing or duplicate representation memory ID.');
    const node = nodeByMemoryId.get(item.memory_id);
    if (!node) fail('Representation is outside the authoritative graph.');
    if (!SHA256.test(item.content_sha256 || '') || item.content_sha256 !== node.content_sha256) fail('Representation content hash is stale or does not match the graph.');
    seen.add(item.memory_id);
    if (item.status !== 'encoded') {
      if(Object.keys(item).some(key=>!['memory_id','content_sha256','status','vector_hex'].includes(key)))fail('Unavailable representation metadata is unsupported.');
      if (item.vector_hex !== undefined && item.vector_hex !== null) fail('Non-encoded representations cannot carry a vector.');
      reportedUnavailableCount++;
      continue;
    }
    if(Object.keys(item).some(key=>!['memory_id','content_sha256','status','vector_hex'].includes(key)))fail('Representation metadata is unsupported.');
    if (typeof item.vector_hex !== 'string' || !VECTOR_HEX.test(item.vector_hex)) fail('Representation must contain exactly 8,192 lowercase hexadecimal bits.');
    const candidate={ memoryId: item.memory_id, nodeId: node.id, contentSha256: item.content_sha256, status: item.status, vectorHex: item.vector_hex };
    // Keep only the lexically first bounded set while scanning. A large response
    // cannot first accumulate every vector and then slice it for projection.
    let low=0,high=encoded.length;
    while(low<high){const mid=(low+high)>>>1;if(compareIds(encoded[mid].memoryId,candidate.memoryId)<0)low=mid+1;else high=mid}
    if(low<MAX_VECTORS){encoded.splice(low,0,candidate);if(encoded.length>MAX_VECTORS)encoded.pop()}
  }
  const encodedCount=items.reduce((count,item)=>count+(item?.status==='encoded'?1:0),0);
  const vectors = encoded.map(vector => ({ ...vector, bytes: hexBytes(vector.vectorHex), coordinates: [] }));
  fastMap(vectors);

  const centroid = Array.from({ length: 3 }, (_, axis) => vectors.length
    ? vectors.reduce((sum, vector) => sum + (vector.coordinates[axis] || 0), 0) / vectors.length
    : 0);
  let maximumRadius = 0;
  for (const vector of vectors) maximumRadius = Math.max(maximumRadius, Math.hypot(...Array.from({ length: 3 }, (_, axis) => (vector.coordinates[axis] || 0) - centroid[axis])));
  const scale = maximumRadius > 0 ? DISPLAY_RADIUS / maximumRadius : 1;
  const positions = new Map();
  const representations = new Map();
  for (const vector of vectors) {
    const point = Object.freeze({
      x: ((vector.coordinates[0] || 0) - centroid[0]) * scale,
      y: ((vector.coordinates[1] || 0) - centroid[1]) * scale,
      z: ((vector.coordinates[2] || 0) - centroid[2]) * scale,
    });
    positions.set(vector.nodeId, point);
    representations.set(vector.nodeId, Object.freeze({
      memory_id: vector.memoryId,
      content_sha256: vector.contentSha256,
      status: vector.status,
      vector_hex: vector.vectorHex,
    }));
  }

  const byNodeId = new Map(vectors.map(vector => [vector.nodeId, vector]));
  const space = {
    positions,
    representations,
    encodedCount: vectors.length,
    encodedVectorHexBytes:vectors.reduce((sum,vector)=>sum+vector.vectorHex.length,0),
    unavailableCount: nodeByMemoryId.size - vectors.length,
    reportedUnavailableCount,
    projectionOmittedCount: Math.max(0, encodedCount - MAX_VECTORS),
    method: 'fastmap-3d-normalized-hamming-v1',
    dimensions: DIMENSIONS,
  };
  Object.freeze(space);
  privateSpaces.set(space, { vectors, byNodeId });
  return space;
}

/** Return exact Hamming neighbors, with deterministic ID tie-breaking. */
export function bscNeighbors(space, nodeId, limit = 8) {
  const internals = space && privateSpaces.get(space);
  if (!internals) fail('Invalid BSC space.');
  if (!Number.isSafeInteger(limit) || limit < 0 || limit > MAX_VECTORS) fail('Neighbor limit is outside supported bounds.');
  const source = internals.byNodeId.get(nodeId);
  if (!source || limit === 0) return [];
  return internals.vectors
    .filter(candidate => candidate.nodeId !== nodeId)
    .map(candidate => {
      const differingBits = hamming(source.bytes, candidate.bytes);
      return Object.freeze({ nodeId: candidate.nodeId, similarity: 1 - (2 * differingBits / DIMENSIONS), differingBits });
    })
    .sort((a, b) => b.similarity - a.similarity || compareIds(a.nodeId, b.nodeId))
    .slice(0, limit);
}

/** Exact distance bins over the retained client vector set, excluding selection. */
export function bscDistanceDistribution(space, nodeId) {
  const internals = space && privateSpaces.get(space);
  if (!internals) return Object.freeze({ status: 'unavailable', dimensions: DIMENSIONS, cap: MAX_VECTORS, comparedCount: 0, bins: Object.freeze([]) });
  const source = internals.byNodeId.get(nodeId);
  if (!source) return Object.freeze({ status: 'selected_unavailable', dimensions: DIMENSIONS, cap: MAX_VECTORS, comparedCount: 0, bins: Object.freeze([]) });
  const bins = Array.from({ length: 5 }, (_, index) => ({
    index,
    lower: index / 5,
    upper: (index + 1) / 5,
    label: `${(index / 5).toFixed(2)}–${((index + 1) / 5).toFixed(2)}`,
    members: [],
  }));
  for (const candidate of internals.vectors) {
    if (candidate.nodeId === nodeId) continue;
    const differingBits = hamming(source.bytes, candidate.bytes);
    const distance = differingBits / DIMENSIONS;
    const index = Math.min(bins.length - 1, Math.floor(distance * bins.length));
    bins[index].members.push(Object.freeze({
      nodeId: candidate.nodeId,
      memoryId: candidate.memoryId,
      differingBits,
      distance,
    }));
  }
  return Object.freeze({
    status: 'available',
    dimensions: DIMENSIONS,
    cap: MAX_VECTORS,
    retainedVectorCount: internals.vectors.length,
    comparedCount: internals.vectors.length - 1,
    bins: Object.freeze(bins.map(bin => Object.freeze({ ...bin, members: Object.freeze(bin.members) }))),
  });
}

/** Sort already-computed exact neighbors without changing the distance values. */
export function sortBscNeighbors(rows, mode = 'most', nodeById = new Map()) {
  const ordered = [...(rows || [])];
  const idOrder = (left, right) => left.nodeId < right.nodeId ? -1 : left.nodeId > right.nodeId ? 1 : 0;
  if (mode === 'least') ordered.sort((left, right) => left.similarity - right.similarity || idOrder(left, right));
  else if (mode === 'label') ordered.sort((left, right) => String(nodeById.get(left.nodeId)?.label || '').localeCompare(String(nodeById.get(right.nodeId)?.label || '')) || idOrder(left, right));
  else ordered.sort((left, right) => right.similarity - left.similarity || idOrder(left, right));
  return Object.freeze(ordered);
}

/** Compare two already-loaded 8,192-bit representations without requesting data. */
export function compareBscRepresentations(space, leftNodeId, rightNodeId) {
  const internals = space && privateSpaces.get(space);
  if (!internals) fail('Invalid BSC space.');
  if (leftNodeId === rightNodeId) return Object.freeze({ status: 'same_record', differingBits: 0, similarity: 1, positions: Object.freeze([]) });
  const left = internals.byNodeId.get(leftNodeId);
  const right = internals.byNodeId.get(rightNodeId);
  if (!left || !right) return Object.freeze({ status: 'unavailable', differingBits: null, similarity: null, positions: null });
  const differingBits = hamming(left.bytes, right.bytes);
  const positions = differingBitPositions(left.bytes, right.bytes);
  return Object.freeze({ status: 'compared', differingBits, similarity: 1 - (2 * differingBits / DIMENSIONS), positions: Object.freeze(positions) });
}
