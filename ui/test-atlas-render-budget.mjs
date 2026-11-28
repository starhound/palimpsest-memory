import test from 'node:test';
import assert from 'node:assert/strict';
import {ATLAS_RENDER_BUDGET,boundedRenderEdges,boundedRenderPoints,canvasPixelRatio,recordedEdgeArrow} from './src/atlas-render-budget.mjs';
import {isDirectedStoredEdge} from './src/atlas-exploration-controls.mjs';

test('default sphere frame work has fixed point, edge candidate and canvas pixel budgets',()=>{
 assert.equal(ATLAS_RENDER_BUDGET.nodesPerFrame,1500);
 assert.equal(ATLAS_RENDER_BUDGET.edgesPerFrame,4000);
 assert.equal(ATLAS_RENDER_BUDGET.edgeCandidatesPerFrame,8000);
 assert.equal(ATLAS_RENDER_BUDGET.canvasPixelsPerSurface,1048576);
 for(const [width,height,dpr] of [[1440,850,2],[390,800,3],[5000,3000,1]]){
  const ratio=canvasPixelRatio(width,height,dpr);
  assert(width*height*ratio*ratio<=ATLAS_RENDER_BUDGET.canvasPixelsPerSurface+1);
 }
 assert.equal(canvasPixelRatio(0,300,1),0);
});

test('point sampling preserves selected IDs, uses stable positions and never reflows coordinates',()=>{
 const points=Array.from({length:10000},(_,i)=>({node:{id:`memory:${String(i).padStart(6,'0')}`},x:i,y:-i}));
 const a=boundedRenderPoints(points,{sample:0,priorityIds:['memory:000999']});
 const b=boundedRenderPoints(points,{sample:1,priorityIds:['memory:000999']});
 assert.equal(a.points.length,ATLAS_RENDER_BUDGET.nodesPerFrame);
 assert(a.points.some(point=>point.node.id==='memory:000999'));
 assert.equal(a.omitted,8500);
 assert.notDeepEqual(a.points.map(point=>point.node.id),b.points.map(point=>point.node.id));
 assert.deepEqual(points[999].x,999);assert.deepEqual(points[999].y,-999);
});

test('edge input scanning and drawing are separately bounded and preserve exact source edge records',()=>{
 const edges=Array.from({length:60000},(_,i)=>({source:`n${i}`,target:`n${i+1}`,relation:'stored',basis:'recorded'}));
 const visibleIds=new Set(edges.flatMap(edge=>[edge.source,edge.target]));
 const first=boundedRenderEdges(edges,{sample:0,visibleIds,focusIds:['n0']});
 const next=boundedRenderEdges(edges,{sample:1,visibleIds});
 assert.equal(first.edges.length,ATLAS_RENDER_BUDGET.edgesPerFrame);
 assert(first.considered<=ATLAS_RENDER_BUDGET.edgeCandidatesPerFrame);
 assert(first.edges.every(edge=>edges.includes(edge)));
 assert(first.edges.some(edge=>edge.source==='n0'),'focus edge receives first draw priority in its bounded source window');
 assert.notDeepEqual(first.edges.map(edge=>edge.source),next.edges.map(edge=>edge.source));
 assert(first.omitted>0);
});

test('recorded direction glyphs follow exact endpoints and exclude reverse, parallel, unknown, and nonstored facts',()=>{
 const source={x:10,y:20},target={x:110,y:20};
 const forward={source:'memory:a',target:'entity:b',relation:'tagged_entity',basis:'recorded'};
 const reverse={...forward,source:forward.target,target:forward.source};
 const parallel={...forward,relation:'source_support'};
 const marker=recordedEdgeArrow(forward,source,target,5,7);
 const reversed=recordedEdgeArrow(reverse,target,source,7,5);
 const alongside=recordedEdgeArrow(parallel,source,target,5,7);
 assert(isDirectedStoredEdge(forward));assert(isDirectedStoredEdge(reverse));assert(isDirectedStoredEdge(parallel));
 assert(marker.tip.x>marker.left.x&&marker.tip.x>marker.right.x,'forward glyph points at the exact target');
 assert(reversed.tip.x<reversed.left.x&&reversed.tip.x<reversed.right.x,'reverse record points the opposite way');
 assert(alongside.tip.x===marker.tip.x&&alongside.tip.y===marker.tip.y,'parallel relation keeps the same endpoint orientation');
 for(const edge of [
  {source:'memory:a',target:'entity:b',relation:'recorded_link',basis:'recorded'},
  {...forward,basis:'computed_on_request'},
  {...forward,source:'memory:a',target:'memory:a'},
  {...forward,source:'',target:'entity:b'},
 ]){assert.equal(isDirectedStoredEdge(edge),false);assert.equal(recordedEdgeArrow(edge,source,target,5,7),null)}
 assert.equal(recordedEdgeArrow(forward,source,{x:18,y:20},5,7),null,'no arrowhead is invented where point surfaces leave no readable line span');
});
