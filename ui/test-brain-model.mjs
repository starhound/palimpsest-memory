import test from 'node:test';
import assert from 'node:assert/strict';
import {layout,validateGraph,visibleGraph,bitPreview,xorBits,VIEW_LIMITS,LAYOUT_DEADLINE} from './src/brain-model.mjs';
const graph=()=>({version:'brain-map-v1',nodes:[{id:'a',type:'memory',memory_id:'fact-a',preview:'A'},{id:'b',type:'entity',label:'Tag'}],edges:[{source:'a',target:'b',relation:'tagged_entity',basis:'recorded'}],counts:{nodes:2,edges:1},truncated:false,live_activity:false,exhaustive:false});
test('graph validates exact counts, unique scoped node references and bounded capacities',()=>{
 assert.equal(validateGraph(graph()).nodes.length,2);
 const nullable=graph();nullable.nodes[1]={id:'b',type:'citation',content_sha256:null};assert.doesNotThrow(()=>validateGraph(nullable));
 for(const transform of [g=>g.counts.nodes++,g=>g.nodes.push(g.nodes[0]),g=>g.edges[0].target='secret',g=>g.live_activity=true,g=>g.nodes[0].type='unknown',g=>g.nodes[0].preview='x'.repeat(513)]){const g=graph();transform(g);assert.throws(()=>validateGraph(g));}
 const g=graph();g.nodes[0]={id:'a',type:'experimental_bsc',dimensions:8192,encoding:'bsc-encode-text-v1',vector_hex:'f'.repeat(2048),content_sha256:'a'.repeat(64),basis:'computed_on_request',retrieval_used:false};assert.doesNotThrow(()=>validateGraph(g));g.nodes[0].retrieval_used=true;assert.throws(()=>validateGraph(g));
});
test('graph refuses unknown or oversized nested metadata before presentation',()=>{
 for(const mutate of [
  g=>g.nodes[0].unknown='x',g=>g.nodes[1].label='x'.repeat(161),
  g=>g.nodes[0].lifecycle={version:'memory-lifecycle-labels-v1',status:'x'.repeat(65)},
  g=>g.activity={version:'graph-activity-v1',retention:'response_only',stream:false,events:[{id:'e',operation_class:'read',phase:'selected',occurred_at:1,expires_at:2,node_ids:['x'.repeat(257)],mutation_committed:false,retrieval_path:false}]},
  g=>g.overview={version:'brain-overview-v1',page:1,has_more:false,next_page:null,source_count:0,shown_memories:0,omitted_groups:0,population:'x'.repeat(20000),omitted_records:[]},
 ]){const value=graph();mutate(value);assert.throws(()=>validateGraph(value));}
 const valid=graph();valid.nodes[0].lifecycle={version:'memory-lifecycle-labels-v1',status:'active',provenance_status:null,stale_status:'unknown',conflict_status:null};assert.doesNotThrow(()=>validateGraph(valid));
});
test('layout is finite, deterministic by stable IDs and refuses unbounded rendering',()=>{
 const g=graph(),a=layout(g),b=layout({...g,nodes:[...g.nodes].reverse()});assert.deepEqual(a,b);
 assert(a.every(n=>Number.isFinite(n.x)&&Number.isFinite(n.y)&&n.x>=65&&n.x<=935));
 assert.notDeepEqual(layout(g,true),a);
 assert.equal(layout({...g,nodes:Array.from({length:VIEW_LIMITS.nodes+1},(_,i)=>({id:''+i,type:'memory'}))}),null);
 assert.equal(layout({...g,edges:Array(VIEW_LIMITS.edges+1).fill(g.edges[0])}),null);
});
test('display filters never render dangling edges or claim hidden groups vanished',()=>{
 const g=graph(),v=visibleGraph(g,new Set(['memory']));assert.equal(v.nodes.length,1);assert.equal(v.edges.length,0);assert.equal(g.nodes.length,2);
});
test('BSC preview and educational XOR remain literal, bounded and reversible',()=>{
 assert.equal(bitPreview('f'.repeat(2048)).length,128);assert(bitPreview('f'.repeat(2048)).every(x=>x===1));assert.deepEqual(bitPreview('invalid'),[]);
 assert.equal(xorBits('10100101','00111100'),'10011001');assert.equal(xorBits(xorBits('10100101','00111100'),'00111100'),'10100101');assert.throws(()=>xorBits('a','1'));
});

// The clock is scoped to this synchronous test; no production clock override API.
test('expired force layout refuses before another pairwise row and never mutates its input',()=>{
 const g=graph(),before=structuredClone(g),saved=Object.getOwnPropertyDescriptor(performance,'now');
 let now=0,calls=0;const sqrt=Math.sqrt;
 Object.defineProperty(performance,'now',{configurable:true,value:()=>now});
 Math.sqrt=(n)=>{calls++;now=33;return sqrt(n)};
 try{assert.equal(layout(g),LAYOUT_DEADLINE);assert.equal(calls,1);assert.deepEqual(g,before)}
 finally{Math.sqrt=sqrt;if(saved)Object.defineProperty(performance,'now',saved);else delete performance.now}
});

test('layout deadline admits 31ms unchanged coordinates but refuses at exactly 32ms',()=>{
 const g=graph(),saved=Object.getOwnPropertyDescriptor(performance,'now'),sqrt=Math.sqrt;
 let now=0,elapsed=0;Object.defineProperty(performance,'now',{configurable:true,value:()=>now});
 Math.sqrt=n=>{now=elapsed;return sqrt(n)};
 try{const expected=layout(g);elapsed=31;now=0;assert.deepEqual(layout(g),expected);elapsed=32;now=0;assert.equal(layout(g),LAYOUT_DEADLINE)}
 finally{Math.sqrt=sqrt;if(saved)Object.defineProperty(performance,'now',saved);else delete performance.now}
});
test('layout deadline covers initialization before any pairwise arithmetic',()=>{
 const saved=Object.getOwnPropertyDescriptor(performance,'now'),compare=String.prototype.localeCompare,sqrt=Math.sqrt;
 let now=0,pairs=0;Object.defineProperty(performance,'now',{configurable:true,value:()=>now});
 String.prototype.localeCompare=function(...args){now=32;return compare.apply(this,args)};
 Math.sqrt=n=>{pairs++;return sqrt(n)};
 try{assert.equal(layout(graph()),LAYOUT_DEADLINE);assert.equal(pairs,0)}
 finally{String.prototype.localeCompare=compare;Math.sqrt=sqrt;if(saved)Object.defineProperty(performance,'now',saved);else delete performance.now}
});
test('layout deadline refuses expiry in the final edge pass without partial output',()=>{
 const g=graph(),before=structuredClone(g),saved=Object.getOwnPropertyDescriptor(performance,'now'),hypot=Math.hypot;
 let now=0,edges=0;Object.defineProperty(performance,'now',{configurable:true,value:()=>now});
 Math.hypot=(...args)=>{if(++edges===VIEW_LIMITS.iterations)now=32;return hypot(...args)};
 try{assert.equal(layout(g),LAYOUT_DEADLINE);assert.equal(edges,64);assert.deepEqual(g,before)}
 finally{Math.hypot=hypot;if(saved)Object.defineProperty(performance,'now',saved);else delete performance.now}
});
