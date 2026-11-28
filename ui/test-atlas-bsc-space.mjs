import test from 'node:test';
import assert from 'node:assert/strict';
import { ATLAS_BSC_SPACE, bscDistanceDistribution, bscNeighbors, buildBscSpace, bscProjectionMetadata, clampBscDifferencePage, compareBscRepresentations, sortBscNeighbors } from './src/atlas-bsc-space.mjs';
import { GRAPH_DATA_BUDGET } from './src/graph-data-budget.mjs';

const hash = char => char.repeat(64);
const vector = (...bits) => {
  const chars = Array(ATLAS_BSC_SPACE.dimensions / 4).fill('0');
  for (const bit of bits) {
    const digit = Math.floor(bit / 4);
    const bitInDigit = 3 - (bit % 4);
    chars[digit] = (Number.parseInt(chars[digit], 16) | (1 << bitInDigit)).toString(16);
  }
  return chars.join('');
};
function fixture(records) {
  const nodes = records.map(({ id, memoryId, digest }) => ({ id, type: 'memory', memory_id: memoryId, content_sha256: digest }));
  return { nodes, records: records.map(({ memoryId, digest, vector_hex, status = 'encoded' }) => ({ memory_id: memoryId, content_sha256: digest, status, vector_hex })) };
}

test('projects actual vectors with one global scale and exact Hamming neighbors', () => {
  const f = fixture([
    { id: 'opaque:a', memoryId: 'memory-a', digest: hash('a'), vector_hex: vector() },
    { id: 'opaque:b', memoryId: 'memory-b', digest: hash('b'), vector_hex: vector(0) },
    { id: 'opaque:c', memoryId: 'memory-c', digest: hash('c'), vector_hex: vector(0, 1) },
  ]);
  const inputBefore = structuredClone(f);
  const space = buildBscSpace(f, f.records);
  assert.equal(space.method, 'fastmap-3d-normalized-hamming-v1');
  assert.equal(space.dimensions, 8192);
  assert.equal(space.encodedCount, 3);
  assert.equal(space.unavailableCount, 0);
  assert.equal(Math.max(...[...space.positions.values()].map(point => Math.hypot(point.x, point.y, point.z))), 230);
  for (const axis of ['x', 'y', 'z']) {
    const mean = [...space.positions.values()].reduce((sum, point) => sum + point[axis], 0) / space.encodedCount;
    assert(Math.abs(mean) < 1e-10, `FastMap axis ${axis} is centered with one shared translation`);
  }
  assert.notDeepEqual(space.positions.get('opaque:a'), space.positions.get('opaque:c'), 'different vectors retain distance in the projection');
  assert.deepEqual(f, inputBefore, 'projection does not mutate graph or backend records');

  const nearest = bscNeighbors(space, 'opaque:a', 2);
  assert.deepEqual(nearest, [
    { nodeId: 'opaque:b', similarity: 1 - 2 / 8192, differingBits: 1 },
    { nodeId: 'opaque:c', similarity: 1 - 4 / 8192, differingBits: 2 },
  ]);
});

test('distance distribution uses exact 8,192-bit boundaries and excludes the selected vector', () => {
  const vectorWithCount = count => {
    const chars = Array(ATLAS_BSC_SPACE.dimensions / 4).fill('0');
    let remaining = count;
    for (let index = 0; remaining > 0; index++) {
      const bits = Math.min(4, remaining);
      chars[index] = ((1 << bits) - 1).toString(16);
      remaining -= bits;
    }
    return chars.join('');
  };
  const counts = [0,1638,1639,3276,3277,4915,4916,6553,6554,8192];
  const f = fixture(counts.map((bits,index)=>({id:`node-${index}`,memoryId:`memory-${index}`,digest:hash('a'),vector_hex:vectorWithCount(bits)})));
  const space = buildBscSpace(f,f.records);
  const distribution = bscDistanceDistribution(space,'node-0');
  assert.equal(distribution.status,'available');
  assert.equal(distribution.dimensions,8192);
  assert.equal(distribution.cap,ATLAS_BSC_SPACE.maxVectors);
  assert.equal(distribution.retainedVectorCount,counts.length);
  assert.equal(distribution.comparedCount,counts.length-1,'selected memory is excluded');
  assert.deepEqual(distribution.bins.map(bin=>bin.label),['0.00–0.20','0.20–0.40','0.40–0.60','0.60–0.80','0.80–1.00']);
  assert.deepEqual(distribution.bins.map(bin=>bin.members.length),[1,2,2,2,2]);
  assert.equal(distribution.bins.reduce((sum,bin)=>sum+bin.members.length,0),distribution.comparedCount);
  assert.deepEqual(distribution.bins.flatMap(bin=>bin.members).map(member=>member.differingBits).sort((a,b)=>a-b),counts.slice(1).sort((a,b)=>a-b));
  assert(!distribution.bins.flatMap(bin=>bin.members).some(member=>member.nodeId==='node-0'));
});

test('distribution declines unavailable selection and counts only the retained vector cap', () => {
  const unavailable = fixture([{id:'node-a',memoryId:'memory-a',digest:hash('a'),status:'unavailable'}]);
  assert.equal(bscDistanceDistribution(buildBscSpace(unavailable,unavailable.records),'node-a').status,'selected_unavailable');
  const records = Array.from({length:ATLAS_BSC_SPACE.maxVectors+1},(_,index)=>({id:`node-${String(index).padStart(4,'0')}`,memoryId:`memory-${String(index).padStart(4,'0')}`,digest:hash('b'),vector_hex:vector()}));
  const f = fixture(records);
  const space = buildBscSpace(f,f.records);
  assert.equal(space.encodedCount,ATLAS_BSC_SPACE.maxVectors);
  assert.equal(space.projectionOmittedCount,1);
  const distribution = bscDistanceDistribution(space,'node-0000');
  assert.equal(distribution.comparedCount,ATLAS_BSC_SPACE.maxVectors-1);
  assert.equal(distribution.bins.reduce((sum,bin)=>sum+bin.members.length,0),ATLAS_BSC_SPACE.maxVectors-1);
  assert.equal(bscDistanceDistribution(space,'node-0512').status,'selected_unavailable','encoded rows omitted by the cap are not included');
});

test('hex bit orientation is exact and equal vectors honestly overlap', () => {
  const f = fixture([
    { id: 'a', memoryId: 'a', digest: hash('a'), vector_hex: vector() },
    { id: 'b', memoryId: 'b', digest: hash('b'), vector_hex: vector() },
    { id: 'c', memoryId: 'c', digest: hash('c'), vector_hex: '8' + '0'.repeat(2047) },
  ]);
  const space = buildBscSpace(f, f.records);
  assert.deepEqual(space.positions.get('a'), space.positions.get('b'));
  assert.equal(bscNeighbors(space, 'a', 2)[0].nodeId, 'b');
  assert.equal(bscNeighbors(space, 'a', 2)[0].differingBits, 0);
  assert.equal(bscNeighbors(space, 'a', 2)[1].differingBits, 1);
});

test('pair difference positions are zero-based MSB-first, grouped by byte, and bounded to the vector', () => {
  const f = fixture([
    { id: 'zero', memoryId: 'zero', digest: hash('a'), vector_hex: vector() },
    { id: 'edges', memoryId: 'edges', digest: hash('b'), vector_hex: vector(0, 7, 8, 8191) },
    { id: 'full', memoryId: 'full', digest: hash('c'), vector_hex: 'f'.repeat(2048) },
    { id: 'unavailable', memoryId: 'unavailable', digest: hash('d'), status: 'empty' },
  ]);
  const space = buildBscSpace(f, f.records);
  const edges = compareBscRepresentations(space, 'zero', 'edges');
  assert.equal(edges.differingBits, 4);
  assert.deepEqual(edges.positions, [0, 7, 8, 8191]);
  assert.deepEqual(edges.positions.map(position => [Math.floor(position / 8), position % 8]), [[0, 0], [0, 7], [1, 0], [1023, 7]]);
  const full = compareBscRepresentations(space, 'zero', 'full');
  assert.equal(full.differingBits, 8192);
  assert.equal(full.positions.length, 8192);
  assert.deepEqual(full.positions.slice(0, 3), [0, 1, 2]);
  assert.deepEqual(full.positions.slice(-3), [8189, 8190, 8191]);
  assert.equal(compareBscRepresentations(space, 'zero', 'unavailable').positions, null);
});

test('difference pagination clamps a prior high page immediately when the selected pair has fewer positions', () => {
  const page = clampBscDifferencePage(62, 5, 16);
  assert.equal(page, 0);
  const positions = [0, 3, 19, 42, 8191];
  assert.deepEqual(positions.slice(page * 16, (page + 1) * 16), positions);
  assert.equal(clampBscDifferencePage(1, 0, 16), 0);
  assert.equal(clampBscDifferencePage(-1, 5, 16), 0);
});

test('projection disclosure reports exact metadata and keeps a missing method or count unknown', () => {
  assert.deepEqual(bscProjectionMetadata({ method: 'fastmap-3d-normalized-hamming-v1', dimensions: 8192, encodedCount: 4, projectionOmittedCount: 2 }), {
    method: 'fastmap-3d-normalized-hamming-v1', dimensions: 8192, encodedCount: 4, omittedVectorCount: 2,
  });
  assert.deepEqual(bscProjectionMetadata({ method: '', dimensions: 8192, encodedCount: undefined, projectionOmittedCount: null }), {
    method: null, dimensions: 8192, encodedCount: null, omittedVectorCount: null,
  });
});

test('FastMap projection coordinates may shift when encoded membership changes while exact vectors remain attached to records', () => {
  const original = fixture([
    { id: 'a', memoryId: 'a', digest: hash('a'), vector_hex: vector(0, 1, 10) },
    { id: 'b', memoryId: 'b', digest: hash('b'), vector_hex: vector(11, 20, 80) },
    { id: 'c', memoryId: 'c', digest: hash('c'), vector_hex: vector(100, 101, 300) },
  ]);
  const before = buildBscSpace(original, original.records);
  const addedNode = { id: 'd', type: 'memory', memory_id: 'd', content_sha256: hash('d') };
  const addedItem = { memory_id: 'd', content_sha256: hash('d'), status: 'encoded', vector_hex: vector(1000, 2000, 4095, 8191) };
  const after = buildBscSpace({ nodes: [...original.nodes, addedNode] }, [...original.records, addedItem]);
  assert.equal(before.encodedCount, 3);
  assert.equal(after.encodedCount, 4);
  assert.notDeepEqual(before.positions.get('a'), after.positions.get('a'), 'adding a member can change normalized coordinates for an existing vector');
  assert.equal(before.representations.get('a').vector_hex, original.records[0].vector_hex);
  assert.equal(after.representations.get('a').vector_hex, original.records[0].vector_hex, 'membership changes do not modify a retained record vector');
  assert.deepEqual(before.representations.get('a'), after.representations.get('a'));
});

test('row order does not change coordinates or exact neighbor tie order', () => {
  const f = fixture([
    { id: 'node-z', memoryId: 'z', digest: hash('a'), vector_hex: vector(12, 99) },
    { id: 'node-a', memoryId: 'a', digest: hash('b'), vector_hex: vector() },
    { id: 'node-m', memoryId: 'm', digest: hash('c'), vector_hex: vector(7) },
  ]);
  const first = buildBscSpace(f, f.records);
  const second = buildBscSpace(f, [...f.records].reverse());
  assert.deepEqual([...first.positions], [...second.positions]);
  assert.deepEqual(bscNeighbors(first, 'node-a'), bscNeighbors(second, 'node-a'));
});

test('empty, single, and identical vectors remain finite without invented jitter', () => {
  const empty = buildBscSpace({ nodes: [] }, []);
  assert.equal(empty.encodedCount, 0);
  assert.equal(empty.unavailableCount, 0);
  const f = fixture([
    { id: 'a', memoryId: 'a', digest: hash('a'), vector_hex: vector() },
    { id: 'b', memoryId: 'b', digest: hash('b'), vector_hex: vector() },
  ]);
  const one = buildBscSpace(f, [f.records[0]]);
  assert.deepEqual(one.positions.get('a'), { x: 0, y: 0, z: 0 });
  assert.equal(one.unavailableCount, 1);
  const identical = buildBscSpace(f, f.records);
  assert.deepEqual(identical.positions.get('a'), identical.positions.get('b'));
  for (const point of identical.positions.values()) assert(Object.values(point).every(Number.isFinite));
});

test('known unavailable statuses bind to current graph rows and carry no vectors', () => {
  const f = fixture([
    { id: 'a', memoryId: 'a', digest: hash('a'), vector_hex: vector() },
    { id: 'b', memoryId: 'b', digest: hash('b'), vector_hex: undefined, status: 'source_limit' },
    { id: 'c', memoryId: 'c', digest: hash('c'), vector_hex: undefined, status: 'empty' },
    { id: 'd', memoryId: 'd', digest: hash('d'), vector_hex: undefined, status: 'batch_limit' },
  ]);
  const space = buildBscSpace(f, f.records);
  assert.equal(space.encodedCount, 1);
  assert.equal(space.reportedUnavailableCount, 3);
  assert.equal(space.unavailableCount, 3);
  assert.equal(space.positions.has('b'), false);
  assert.throws(() => buildBscSpace(f, [f.records[0], { ...f.records[1], vector_hex: vector() }]), /cannot carry a vector/);
  assert.throws(() => buildBscSpace(f, [f.records[0], { ...f.records[1], status: 'invented' }]), /Unknown representation status/);
});

test('projection cap keeps a deterministic bounded subset and counts omitted encoded records', () => {
  const records = Array.from({ length: 513 }, (_, index) => ({
    id: `node-${String(index).padStart(3, '0')}`,
    memoryId: `memory-${String(index).padStart(3, '0')}`,
    digest: hash((index % 16).toString(16)),
    vector_hex: vector(index % 8192),
  }));
  const f = fixture(records);
  const space = buildBscSpace(f, f.records);
  assert.equal(space.encodedCount, 512);
  assert.equal(space.projectionOmittedCount, 1);
  assert.equal(space.unavailableCount, 1);
  assert.equal(space.positions.has('node-512'), false);
  assert.equal(space.positions.has('node-000'), true);
});
test('BSC retained vector payload matches its declared independent byte ceiling',()=>{
 assert.equal(ATLAS_BSC_SPACE.maxVectors,GRAPH_DATA_BUDGET.bscVectors);
 assert.equal(ATLAS_BSC_SPACE.maxVectorHexBytes,GRAPH_DATA_BUDGET.bscVectors*GRAPH_DATA_BUDGET.bscVectorHexChars);
 const f=fixture(Array.from({length:ATLAS_BSC_SPACE.maxVectors+1},(_,index)=>({id:`n${index}`,memoryId:`m${String(index).padStart(4,'0')}`,digest:hash('a'),vector_hex:vector(index%8192)})));
 const space=buildBscSpace(f,f.records);
 assert.equal(space.encodedVectorHexBytes,ATLAS_BSC_SPACE.maxVectorHexBytes);
 assert.equal(space.projectionOmittedCount,1);
});

test('stale, foreign, duplicate, malformed, unsupported, and oversized records fail closed', () => {
  const f = fixture([{ id: 'a', memoryId: 'a', digest: hash('a'), vector_hex: vector() }]);
  const reject = records => assert.throws(() => buildBscSpace(f, records), { name: 'BscSpaceValidationError' });
  reject([{ ...f.records[0], content_sha256: hash('b') }]);
  reject([{ ...f.records[0], memory_id: 'foreign' }]);
  reject([f.records[0], f.records[0]]);
  reject([{ ...f.records[0], vector_hex: f.records[0].vector_hex.slice(1) }]);
  reject([{ ...f.records[0], vector_hex: 'A' + f.records[0].vector_hex.slice(1) }]);
  reject([{ ...f.records[0], status: 'stale' }]);
  assert.throws(() => buildBscSpace({ nodes: [{ id: 'bad', type: 'memory', memory_id: 'bad' }] }, []), /SHA-256/);
});

test('nearest neighbor ordering is stable for ties and excludes self', () => {
  const f = fixture([
    { id: 'z', memoryId: 'z', digest: hash('a'), vector_hex: vector() },
    { id: 'b', memoryId: 'b', digest: hash('b'), vector_hex: vector(0) },
    { id: 'a', memoryId: 'a', digest: hash('c'), vector_hex: vector(1) },
  ]);
  const space = buildBscSpace(f, f.records);
  const neighbors = bscNeighbors(space, 'z');
  assert.deepEqual(neighbors.map(row => row.nodeId), ['a', 'b']);
  assert(neighbors.every(row => row.nodeId !== 'z' && row.differingBits === 1));
  assert.deepEqual(bscNeighbors(space, 'unknown'), []);
  assert.throws(() => bscNeighbors(space, 'z', -1), /limit/);
});

test('nearest candidate sort modes preserve exact values and use deterministic label/ID ties', () => {
  const rows=[{nodeId:'z',similarity:.8,differingBits:819},{nodeId:'b',similarity:.8,differingBits:819},{nodeId:'a',similarity:.2,differingBits:3277}];
  const nodes=new Map([['z',{label:'Zulu'}],['b',{label:'Alpha'}],['a',{label:'Alpha'}]]);
  assert.deepEqual(sortBscNeighbors(rows,'most').map(row=>row.nodeId),['b','z','a']);
  assert.deepEqual(sortBscNeighbors(rows,'least').map(row=>row.nodeId),['a','b','z']);
  assert.deepEqual(sortBscNeighbors(rows,'label',nodes).map(row=>row.nodeId),['a','b','z']);
  assert.deepEqual(sortBscNeighbors(rows,'label',nodes)[0],rows[2]);
});
