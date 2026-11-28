import test from 'node:test';
import assert from 'node:assert/strict';
const {viewportGraph} = await import('./src/brain-viewport.mjs').catch(()=>({}));
test('viewport projection culls offscreen nodes and incident edges without changing the sample',()=>{
 assert.equal(typeof viewportGraph,'function','viewport-aware projection is missing');
 const a={id:'a',type:'memory',x:500,y:350},b={id:'b',type:'entity',x:900,y:350};
 const graph={nodes:[a,b],edges:[{source:'a',target:'b',relation:'recorded'}]};
 const projected=viewportGraph(graph,{x:0,y:0,scale:3},1000);
 assert.deepEqual(projected.nodes,[a]);assert.deepEqual(projected.edges,[]);
 assert.equal(projected.culled,1);assert.equal(projected.omittedEdges,1);
 assert.equal(projected.exhaustive,false);assert.equal(graph.nodes.length,2);
 assert.equal(viewportGraph(graph,{x:-1200,y:0,scale:3},1000).nodes[0].id,'b');
});

test('low zoom bins have exact disjoint membership and no invented edges; selection stays individual',()=>{
 const nodes=Array.from({length:12},(_,i)=>({id:'m'+i,type:'memory',x:490+i,y:350}));
 nodes.push({id:'entity',type:'entity',x:500,y:350});
 const graph={nodes,edges:[{source:'m0',target:'entity',relation:'recorded'}]};
 const v=viewportGraph(graph,{x:0,y:0,scale:.5},390,'m0');
 assert.equal(v.clusters.length,1,'low zoom needs an expandable presentation bin');
 assert.deepEqual(v.clusters[0].memberIds,nodes.slice(1,12).map(n=>n.id).sort());
 assert.equal(v.clusters[0].type,'memory');assert.equal(v.aggregated,11);
 assert.deepEqual(v.nodes.map(n=>n.id),['m0','entity']);
 assert.deepEqual(v.edges,graph.edges);assert.equal(v.labels,false);
 assert.equal(v.nodes.length+v.aggregated+v.culled,graph.nodes.length);
 const expanded=viewportGraph(graph,{x:0,y:0,scale:1.25},390);
 assert.equal(expanded.clusters.length,0);assert.equal(expanded.nodes.length,13);
 assert.deepEqual(graph.nodes,nodes);
});
