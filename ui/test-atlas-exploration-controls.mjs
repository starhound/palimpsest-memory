import test from 'node:test';
import assert from 'node:assert/strict';
import { indexAtlas } from './src/atlas-exploration.mjs';
import {
  CAMERA_PRESETS,
  activeVisualFilters,
  appendSelectionTrail,
  edgeDirection,
  enumerateRecordedEndpointPaths,
  enumerateTwoHopPaths,
  exactMemoryNode,
  filterAtlasViewEdges,
  filterNeighborhood,
  graphStructure,
  moveSelectionTrail,
  paginateStatusRows,
  placementForNode,
  recordedNeighborhood,
  sortNeighborhood,
  unavailableRepresentationRows,
} from './src/atlas-exploration-controls.mjs';
import { compareRecallSnapshots, recallComparisonRows, retainRecallSnapshot, toggleRecallComparison } from './src/atlas-recall-review.mjs';

function graph(edges, { complete = true, knowledgeTruncated = false } = {}) {
  const nodes = ['a','b','c','d','isolated'].map((id, index) => ({ id, type: 'memory', memory_id: `m-${id}`, label: `Node ${id}`, content_sha256: String(index).padStart(64, 'a') }));
  const index = indexAtlas({ nodes, edges, complete });
  return { index, nodes, knowledgeTruncated };
}

test('selection trail supports bounded backward navigation and branching', () => {
  let trail = { ids: [], cursor: -1 };
  for (let i = 0; i < 25; i++) trail = appendSelectionTrail(trail, `node-${i}`);
  assert.equal(trail.ids.length, 20);
  assert.equal(trail.ids[0], 'node-5');
  const back = moveSelectionTrail(trail, -1);
  assert.equal(back.selectedId, 'node-23');
  trail = appendSelectionTrail(back.trail, 'branch');
  assert.deepEqual(trail.ids.slice(-2), ['node-23', 'branch']);
  assert.equal(moveSelectionTrail(trail, 1).moved, false);
  trail = appendSelectionTrail(trail, 'node-23');
  assert.equal(trail.cursor, trail.ids.lastIndexOf('node-23'));
  assert.equal(appendSelectionTrail(trail, 'node-23').ids.length, trail.ids.length, 'reselecting current point does not append duplicates');
  assert.deepEqual(appendSelectionTrail(trail, null), { ids: [], cursor: -1 });
});

test('inspector navigation resolves only the exact memory ID in the loaded authorized snapshot', () => {
  const nodes=[{id:'mem:a',type:'memory',memory_id:'a'},{id:'source:a',type:'source',source_id:'a'},{id:'mem:other',type:'memory',memory_id:'other'}];
  assert.equal(exactMemoryNode(nodes,'a'),nodes[0]);
  assert.equal(exactMemoryNode(nodes,'source:a'),null);
  assert.equal(exactMemoryNode(nodes,'missing'),null);
  assert.equal(exactMemoryNode(nodes,''),null);
});

test('pair comparison matches exact neighbor distance and refuses unavailable IDs', async () => {
  const { buildBscSpace, bscNeighbors, compareBscRepresentations } = await import('./src/atlas-bsc-space.mjs');
  const nodes = [
    { id: 'a', type: 'memory', memory_id: 'a', content_sha256: 'a'.repeat(64) },
    { id: 'b', type: 'memory', memory_id: 'b', content_sha256: 'b'.repeat(64) },
    { id: 'c', type: 'memory', memory_id: 'c', content_sha256: 'c'.repeat(64) },
  ];
  const space = buildBscSpace({ nodes }, nodes.slice(0,2).map((node,index) => ({ memory_id: node.memory_id, content_sha256: node.content_sha256, status: 'encoded', vector_hex: index ? `${'0'.repeat(2047)}1` : `${'0'.repeat(2048)}` })));
  const comparison = compareBscRepresentations(space, 'a', 'b');
  assert.equal(comparison.status, 'compared');
  assert.equal(comparison.differingBits, bscNeighbors(space, 'a', 1)[0].differingBits);
  assert.equal(comparison.similarity, bscNeighbors(space, 'a', 1)[0].similarity);
  assert.equal(compareBscRepresentations(space, 'a', 'c').status, 'unavailable');
  assert.equal(compareBscRepresentations(space, 'a', 'a').status, 'same_record');
});

test('placement and unavailable grouping use only returned statuses', () => {
  const memory = { id: 'm1', type: 'memory', memory_id: 'id-1' };
  const status = new Map([['id-1','empty'],['id-2','source_limit'],['id-3','mystery']]);
  assert.equal(placementForNode(memory, { status: 'ready', space: { representations: new Map() } }, status).status, 'empty');
  assert.equal(placementForNode({ id: 'entity', type: 'entity' }, {}, status).kind, 'organizational');
  assert.equal(placementForNode({ id: 'm2', type: 'memory', memory_id: 'id-3' }, { status:'ready', space:{representations:new Map()} }, status).status, null);
  const groups = unavailableRepresentationRows([{...memory},{id:'m2',type:'memory',memory_id:'id-2'},{id:'m3',type:'memory',memory_id:'id-3'}], status);
  assert.deepEqual([...groups.keys()], ['empty','source_limit']);
  assert.equal(groups.get('empty')[0].memory_id, 'id-1');
});

test('unavailable-code rows paginate locally with a bounded page size', () => {
  const rows=Array.from({length:47},(_,index)=>({id:`node-${index}`}));
  assert.deepEqual(paginateStatusRows(rows,0).rows,rows.slice(0,20));
  assert.deepEqual(paginateStatusRows(rows,1).rows,rows.slice(20,40));
  assert.deepEqual(paginateStatusRows(rows,99).rows,rows.slice(40));
  assert.equal(paginateStatusRows(rows,99).page,2);
  assert.equal(paginateStatusRows(rows,0).pageCount,3);
  assert.throws(()=>paginateStatusRows(rows,0,101),/page size/);
});

test('recorded neighborhood preserves parallel endpoints, filters by union, and never infers unknown direction', () => {
  const { index } = graph([
    { source:'a', target:'b', relation:'tagged_entity' },
    { source:'b', target:'a', relation:'tagged_entity' },
    { source:'c', target:'a', relation:'mystery_relation' },
  ]);
  const neighborhood = recordedNeighborhood(index, 'a');
  assert.equal(neighborhood.links, 3);
  const row = neighborhood.neighbors.find(item => item.node.id === 'b');
  assert.equal(row.edges.length, 2);
  assert.deepEqual(row.edges.map(edge => edge.direction), ['outgoing','incoming']);
  assert.equal(neighborhood.neighbors.find(item=>item.node.id==='c').edges[0].direction, 'direction not reported');
  assert.equal(filterNeighborhood(neighborhood.neighbors, new Set(['tagged_entity'])).links, 2);
  assert.deepEqual(sortNeighborhood(neighborhood.neighbors, 'label', index).map(item=>item.node.id), ['b','c']);
  const ties=[{node:{id:'z',type:'memory',label:'Same'},edges:[]},{node:{id:'b',type:'entity',label:'Same'},edges:[]},{node:{id:'a',type:'entity',label:'Same'},edges:[]}];
  assert.deepEqual(sortNeighborhood(ties,'label').map(item=>item.node.id),['a','b','z'],'label ties use node type then ID');
  assert(edgeDirection({source:'a',target:'b',relation:'mystery_relation'},'a').includes('not reported'));
});

test('two-hop enumeration is deterministic, bounded, parallel-aware, and excludes cycles', () => {
  const { index } = graph([
    { source:'a', target:'b', relation:'r1' },
    { source:'a', target:'b', relation:'r1-parallel' },
    { source:'b', target:'c', relation:'r2' },
    { source:'b', target:'a', relation:'cycle' },
    { source:'b', target:'d', relation:'r3' },
  ]);
  const paths = enumerateTwoHopPaths(index,'a',{limit:2});
  assert.equal(paths.total, 6, 'all stored first-edge orientations and parallel edge combinations remain separate');
  assert.equal(paths.paths.length, 2);
  assert.equal(paths.omitted, 4);
  assert(paths.paths.every(path=>path.nodeIds[2] !== 'a'));
  assert.deepEqual(paths.paths[0].relations, ['r1','r2']);
  assert.deepEqual(enumerateTwoHopPaths(index,'isolated').paths, []);
  const relationPaths = enumerateTwoHopPaths(index,'a',{limit:100,selectedRelations:new Set(['r1','r2'])});
  assert.deepEqual(relationPaths.paths.map(path=>path.relations),[['r1','r2']]);
});

test('exact endpoint paths keep direct and two-hop stored edges, exact IDs, and honest cap counts', () => {
  const nodes=[
    {id:'start',type:'memory',label:'Review notes'},
    {id:'end-direct',type:'entity',label:'example-host'},
    {id:'middle',type:'memory',label:'Bridge'},
    {id:'end-two-hop',type:'entity',label:'example-host'},
    {id:'other',type:'memory',label:'Other'},
  ];
  const index=indexAtlas({nodes,edges:[
    {source:'start',target:'end-direct',relation:'tagged_entity'},
    {source:'start',target:'middle',relation:'source_support'},
    {source:'end-two-hop',target:'middle',relation:'mentions_entity'},
    {source:'start',target:'other',relation:'irrelevant'},
  ],complete:true});
  const direct=enumerateRecordedEndpointPaths(index,'start','end-direct');
  assert.equal(direct.total,1);assert.equal(direct.direct,1);assert.equal(direct.twoHop,0);
  assert.deepEqual(direct.paths[0].nodeIds,['start','end-direct']);assert.equal(direct.paths[0].edges[0].relation,'tagged_entity');
  const two=enumerateRecordedEndpointPaths(index,'start','end-two-hop');
  assert.equal(two.total,1);assert.equal(two.twoHop,1);assert.deepEqual(two.paths[0].nodeIds,['start','middle','end-two-hop']);
  assert.deepEqual(two.paths[0].edges.map(edge=>[edge.source,edge.target]),[['start','middle'],['end-two-hop','middle']],'undirected traversal retains each stored edge endpoint orientation');
  assert.equal(enumerateRecordedEndpointPaths(index,'start','missing').total,0);
  assert.equal(enumerateRecordedEndpointPaths(index,'start','start').total,0,'zero-edge self paths are not invented');
  assert.equal(enumerateRecordedEndpointPaths(index,'start','end-two-hop',{selectedRelations:new Set(['tagged_entity'])}).total,0,'relationship filters still apply to both recorded edges');
});

test('endpoint counts are exact for the target and the 100-path output remains capped', () => {
  const nodes=[{id:'start',type:'memory',label:'Same'}];
  const edges=[];
  for(let i=0;i<11;i++){nodes.push({id:`m${i}`,type:'memory',label:`Middle ${i}`},{id:`end${i}`,type:'entity',label:'Duplicate target'});edges.push({source:'start',target:`m${i}`,relation:'left'},{source:`m${i}`,target:`end${i}`,relation:'right'});}
  const index=indexAtlas({nodes,edges,complete:true});
  const capped=enumerateRecordedEndpointPaths(index,'start','end10',{limit:1});
  assert.equal(capped.total,1);assert.equal(capped.paths.length,1);assert.equal(capped.omitted,0);assert.deepEqual(capped.paths[0].nodeIds,['start','m10','end10']);
  const manyNodes=[{id:'start',type:'memory',label:'Start'},{id:'target',type:'entity',label:'Exact target'}],manyEdges=[];
  for(let i=0;i<104;i++){manyNodes.push({id:`middle-${i}`,type:'memory',label:`Middle ${i}`});manyEdges.push({source:'start',target:`middle-${i}`,relation:'first'},{source:`middle-${i}`,target:'target',relation:'second'});}
  const many=indexAtlas({nodes:manyNodes,edges:manyEdges,complete:true});
  const result=enumerateRecordedEndpointPaths(many,'start','target',{limit:100});
  assert.equal(result.total,104);assert.equal(result.paths.length,100);assert.equal(result.omitted,4);assert(result.paths.every(path=>path.nodeIds.at(-1)==='target'));
});

test('structure census separates complete snapshots from partial inputs', () => {
  const { index } = graph([{source:'a',target:'b',relation:'tagged_entity'},{source:'b',target:'c',relation:'tagged_entity'}]);
  const complete = graphStructure(index,{complete:true});
  assert.equal(complete.complete,true);
  assert.deepEqual(complete.isolatedIds,['d','isolated']);
  assert.deepEqual(complete.smallComponentIds,['a','b','c']);
  const partial = graphStructure(index,{complete:false});
  assert.equal(partial.complete,false);
  assert.deepEqual(partial.smallComponentIds,[]);
  assert.equal(graphStructure(index,{complete:true,showCitations:false}).edgeCount,2);
});

test('filter chips report only active visual filters and camera presets are fixed tuples', () => {
  const chips = activeVisualFilters({lensGroup:{label:'Build'},lensFilterOnly:true,depthSlice:'far',isolate:true,componentFilter:'isolated',renderSample:2,selectedRelations:new Set(['tagged_entity'])});
  assert.deepEqual(chips.map(chip=>chip.key),['lens','depth','isolate','relations','component','sample']);
  assert.deepEqual(activeVisualFilters({depthSlice:'whole',renderSample:0}),[]);
  assert.deepEqual(CAMERA_PRESETS.home,{yaw:0.3,pitch:-0.2,zoom:1,panX:0,panY:0});
  assert.deepEqual(CAMERA_PRESETS.front,{yaw:0,pitch:0,zoom:1,panX:0,panY:0});
  assert.equal(CAMERA_PRESETS.side.yaw,Math.PI/2);
  assert.equal(CAMERA_PRESETS.top.pitch,Math.PI/2);
});

test('sphere relationship filter changes only visible edge rows while retaining original counts and nodes', () => {
  const view={edges:[{source:'a',target:'b',relation:'one'},{source:'a',target:'c',relation:'two'}],totalEdges:2,nodes:['a','b','c'],truncated:false};
  const filtered=filterAtlasViewEdges(view,new Set(['two']));
  assert.deepEqual(filtered.edges,[view.edges[1]]);
  assert.equal(filtered.totalEdges,2);
  assert.equal(filtered.truncated,true);
  assert.deepEqual(filtered.nodes,view.nodes);
  assert.equal(filterAtlasViewEdges(view,new Set()),view);
});

test('recall comparison preserves returned fields and caps selected results at three', () => {
  const rows = [{id:'a',rank:1,score:0.91,entity_score:null},{id:'b',rank:2,score:0.8},{id:'c',rank:3,score:0.7},{id:'d',rank:4,score:0.6}];
  let selected = [];
  for (const row of rows) selected = toggleRecallComparison(selected,row.id);
  assert.deepEqual(selected,['a','b','c']);
  assert.deepEqual(recallComparisonRows(rows,selected).map(row=>row.score),[0.91,0.8,0.7]);
  assert.equal(recallComparisonRows(rows,['a'])[0].entity_score,null);
});

test('recall history keeps only three snapshots and query-to-query deltas use returned IDs', () => {
  let history = [];
  for (let i=0;i<4;i++) history = retainRecallSnapshot(history,{id:`s${i}`,query:`q${i}`,results:[{id:`m${i}`,score:i}]});
  assert.deepEqual(history.map(item=>item.id),['s1','s2','s3']);
  const diff = compareRecallSnapshots({results:[{id:'a'},{id:'b'}]},{results:[{id:'b'},{id:'c'}]});
  assert.deepEqual({shared:diff.sharedCount,left:diff.leftOnlyCount,right:diff.rightOnlyCount}, {shared:1,left:1,right:1});
  assert.deepEqual(diff.rankChanges,[{id:'b',leftRank:2,rightRank:1,movement:1}]);
});
