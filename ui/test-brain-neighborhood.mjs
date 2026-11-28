import test from 'node:test';
import assert from 'node:assert/strict';
const module=await import('./src/brain-neighborhood.mjs').catch(e=>{if(e.code==='ERR_MODULE_NOT_FOUND')return {};throw e});
test('returned neighborhoods reveal deterministic breadth-first members, not disconnected or invented nodes',()=>{
 assert.equal(typeof module.neighborhoodGraph,'function','missing bounded returned-neighborhood behavior');
 const nodes=['a','b','c','d','unrelated'].map(id=>({id,type:'entity',label:id}));
 const edges=[['a','c'],['a','b'],['b','d']].map(([source,target])=>({source,target,relation:'recorded_link',basis:'recorded'}));
 const graph={nodes,edges},before=structuredClone(graph);
 const result=module.neighborhoodGraph(graph,'a',2);
 assert.deepEqual(result.nodes.map(n=>n.id),['a','b']);
 assert.deepEqual(result.edges,[edges[1]]);
 assert.equal(result.neighborhood.reachable,4);assert.equal(result.neighborhood.remaining,2);
 assert.equal(result.neighborhood.outside,1);assert.equal(result.neighborhood.omittedEdges,2);
 const expanded=module.neighborhoodGraph({nodes:[...nodes].reverse(),edges:[...edges].reverse()},'a',4);
 assert.deepEqual(expanded.nodes.map(n=>n.id),['a','b','c','d']);
 assert.deepEqual(new Set(expanded.edges.map(e=>e.source+e.target)),new Set(edges.map(e=>e.source+e.target)));
 assert.deepEqual(graph,before);
});

test('neighborhoods enforce returned input and output budgets and refuse unknown anchors',()=>{
 const nodes=Array.from({length:200},(_,i)=>({id:String(i).padStart(3,'0'),type:'entity',label:'Synthetic'}));
 const edges=Array.from({length:400},(_,i)=>({source:'000',target:nodes[(i%199)+1].id,relation:'recorded_link',basis:'recorded'}));
 const graph={nodes,edges};
 const first=module.neighborhoodGraph(graph,'000');assert.equal(first.nodes.length,24);assert.equal(first.neighborhood.remaining,176);
 const expanded=module.neighborhoodGraph(graph,'000',120);assert.equal(expanded.nodes.length,120);assert.equal(expanded.edges.length,240);
 assert.equal(expanded.neighborhood.omittedEdges,160);
 const dense={nodes:nodes.slice(0,120),edges:edges.map((e,i)=>({...e,target:nodes[(i%119)+1].id}))};
 const capped=module.neighborhoodGraph(dense,'000',120);assert.equal(capped.edges.length,240);assert.equal(capped.neighborhood.omittedEdges,160);
 for(const budget of [0,121,Infinity,NaN,1.5,'24',null])assert.throws(()=>module.neighborhoodGraph(graph,'000',budget),/Unsupported returned neighborhood/);
 for(const invalid of [{nodes:[...nodes,{id:'overflow'}],edges}, {nodes,edges:[...edges,edges[0]]}, {nodes,edges:[{...edges[0],target:'hidden'}]}, {nodes:[nodes[0],nodes[0]],edges:[]}])assert.throws(()=>module.neighborhoodGraph(invalid,'000'),/Unsupported returned neighborhood/);
 assert.throws(()=>module.neighborhoodGraph(graph,'hidden'),/Unsupported returned neighborhood/);
 assert.throws(()=>module.neighborhoodGraph({nodes:[],edges:[]},'000'),/Unsupported returned neighborhood/);
});
