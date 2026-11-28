import test from 'node:test';
import assert from 'node:assert/strict';
import {groupParallelRecordedEdges, edgeRecordIdentity, opposingRecordedEndpointPairs} from './src/atlas-parallel-edges.mjs';
import {indexAtlas} from './src/atlas-exploration.mjs';
import {recordedNeighborhood} from './src/atlas-exploration-controls.mjs';

test('bundles only recorded edges with identical ordered endpoints and preserves every relation', () => {
  const edges = [
    {id:'e-1',source:'a',target:'b',relation:'tagged_entity',basis:'recorded'},
    {id:'e-2',source:'a',target:'b',relation:'source_support',basis:'recorded'},
    {id:'e-3',source:'b',target:'a',relation:'tagged_entity',basis:'recorded'},
    {id:'e-4',source:'a',target:'b',relation:'computed',basis:'computed'},
    {id:'e-5',source:'a',target:'b',relation:'unknown'},
  ];
  const groups = groupParallelRecordedEdges(edges);
  assert.deepEqual(groups.map(group=>[group.source,group.target,group.count,group.grouped]),[
    ['a','b',2,true],['b','a',1,false],['a','b',1,false],['a','b',1,false],
  ]);
  assert.deepEqual(groups[0].edges.map(edge=>edge.id),['e-1','e-2']);
  assert.deepEqual(edges.map(edge=>edge.id),['e-1','e-2','e-3','e-4','e-5'],'grouping does not mutate or drop source records');
});

test('selected neighborhood exposes exact relation, direction, basis and an honest missing-ID state', () => {
  const index = indexAtlas({nodes:[{id:'a',type:'memory'},{id:'b',type:'entity'}],edges:[
    {source:'a',target:'b',relation:'tagged_entity',basis:'recorded'},
    {source:'a',target:'b',relation:'source_support',basis:'recorded'},
  ]});
  const group = groupParallelRecordedEdges(recordedNeighborhood(index,'a').neighbors[0].edges)[0];
  assert.equal(group.count,2);
  assert.deepEqual(group.edges.map(edge=>[edge.relation,edge.direction,edge.basis]),[
    ['tagged_entity','outgoing','recorded'],['source_support','outgoing','recorded'],
  ]);
  assert.equal(edgeRecordIdentity(group.edges[0]).id,null);
  assert.equal(edgeRecordIdentity(group.edges[0]).basis,'recorded');
  assert.deepEqual(group.edges.map(edge=>edge.source),['a','a']);
});

test('bundles keep differing directions separate and reverse offsets require both orientations', () => {
  const edges = [
    {id:'out-1',source:'a',target:'b',relation:'links',direction:'outgoing',basis:'recorded'},
    {id:'out-2',source:'a',target:'b',relation:'supports',direction:'outgoing',basis:'recorded'},
    {id:'in-1',source:'a',target:'b',relation:'mentions',direction:'incoming',basis:'recorded'},
    {id:'unknown',source:'a',target:'b',relation:'custom_relation',basis:'recorded'},
    {id:'reverse',source:'b',target:'a',relation:'links',direction:'outgoing',basis:'recorded'},
    {id:'nearby',source:'c',target:'d',relation:'proximity',direction:'outgoing',basis:'computed'},
  ];
  const groups = groupParallelRecordedEdges(edges);
  assert.deepEqual(groups.map(group=>[group.source,group.target,group.direction,group.count,group.grouped]),[
    ['a','b','outgoing',2,true],['a','b','incoming',1,false],['a','b','not reported',1,false],['b','a','outgoing',1,false],['c','d','outgoing',1,false],
  ]);
  assert.deepEqual([...opposingRecordedEndpointPairs(edges)],['["a","b"]']);
  assert.deepEqual([...opposingRecordedEndpointPairs(edges.slice(0,3))],[],'a single orientation is never separated as if it had a reverse edge');
  assert.deepEqual([...opposingRecordedEndpointPairs([edges[0],edges.at(-1)])],[],'computed proximity never participates in recorded-edge separation');
});
