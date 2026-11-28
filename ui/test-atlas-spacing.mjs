import test from 'node:test';
import assert from 'node:assert/strict';
import * as model from './src/brain-model.mjs';
const graph=n=>({nodes:Array.from({length:n},(_,i)=>({id:'atlas-'+String(i).padStart(3,'0'),type:i%4===0?'memory':i%4===1?'citation':'entity',memory_id:'fact-'+i,preview:'Memory evidence '+i,label:'Entity label '+i})),edges:Array.from({length:n-1},(_,i)=>({source:'atlas-'+String(i).padStart(3,'0'),target:'atlas-'+String(i+1).padStart(3,'0'),relation:'tagged_entity',basis:'recorded'}))});
test('spacious atlas has actual node clearance, stable IDs and bounded work at 60/120 nodes',()=>{
 for(const size of [60,120]){
  const g=graph(size),before=structuredClone(g),saved=Object.getOwnPropertyDescriptor(performance,'now');
  Object.defineProperty(performance,'now',{configurable:true,value:()=>0});
  try{
   const nodes=model.layout(g,false,true);assert(Array.isArray(nodes));
   let closest=Infinity;for(let i=0;i<nodes.length;i++)for(let j=i+1;j<nodes.length;j++)closest=Math.min(closest,Math.hypot(nodes[i].x-nodes[j].x,nodes[i].y-nodes[j].y));
   assert(closest>=69.9,'spacious layout must separate centers by >=70 units, got '+closest);
   assert.deepEqual(nodes,model.layout({...g,nodes:[...g.nodes].reverse()},false,true));
   assert.deepEqual(g,before);assert.equal(nodes.length,size);
   assert(nodes.every(n=>n.x>=45&&n.x<=955&&n.y>=45&&n.y<=655));
  }finally{if(saved)Object.defineProperty(performance,'now',saved);else delete performance.now}
 }
});
test('atlas labels avoid each other and every node body, while selected evidence gets priority',t=>{
 t.mock.method(performance,'now',()=>0);
 assert.equal(typeof model.atlasLabels,'function','collision-aware atlas labels missing');
 const nodes=[{id:'a',type:'memory',preview:'First long memory label',x:300,y:250},{id:'b',type:'entity',label:'Second nearby entity',x:370,y:250},{id:'c',type:'citation',x:300,y:320},{id:'d',type:'entity',label:'Other entity',x:580,y:400}];
 const labels=model.atlasLabels(nodes,'a');assert(labels.some(l=>l.id==='a'));assert(!labels.some(l=>l.id==='c'),'generic provenance labels stay in inspector/table');
 for(let i=0;i<labels.length;i++){
  const a=labels[i];
  for(const b of labels.slice(i+1))assert(a.right<=b.left||b.right<=a.left||a.bottom<=b.top||b.bottom<=a.top);
  for(const n of nodes)assert(a.right<=n.x-26||a.left>=n.x+26||a.bottom<=n.y-26||a.top>=n.y+26);
 }
 assert.deepEqual(model.atlasLabels(nodes,'a'),labels);
});

test('spacious packing avoids pairwise repulsion and bounds edge relaxation before clearance placement',()=>{
 const g=graph(120),sqrt=Math.sqrt,saved=Object.getOwnPropertyDescriptor(performance,'now');let pairs=0;
 Object.defineProperty(performance,'now',{configurable:true,value:()=>0});Math.sqrt=x=>{pairs++;return sqrt(x)};
 try{assert(Array.isArray(model.layout(g,false,true)));assert(pairs<=2,'extra relaxation defeats cold bounded layout: '+pairs)}
 finally{Math.sqrt=sqrt;if(saved)Object.defineProperty(performance,'now',saved);else delete performance.now}
});

test('atlas labels also clear displayed LOD bins and preserve Unicode characters',t=>{
 t.mock.method(performance,'now',()=>0);
 const nodes=[{id:'a',type:'memory',preview:'ABCDEFGHIJKLMNOPQRSTUVWX😀 evidence',x:300,y:250}];
 const bins=[{x:300,y:294}];
 const labels=model.atlasLabels(nodes,'a',bins);assert(labels.length);
 for(const a of labels)for(const b of bins)assert(a.right<=b.x-34||a.left>=b.x+34||a.bottom<=b.y-34||a.top>=b.y+34,'label collides with grouped node');
 assert(!labels[0].text.includes('\ud83d…'),'truncation must not split a Unicode surrogate');
 assert.equal(model.VIEW_LIMITS.nodes,120,'clearance capacity is verified against120-node admission cap');
});

test('label placement refuses expired work without publishing partial labels',t=>{let calls=0;t.mock.method(performance,'now',()=>calls++<2?0:32);const nodes=[{id:'a',type:'entity',label:'First',x:300,y:200},{id:'b',type:'entity',label:'Second',x:600,y:400}];assert.deepEqual(model.atlasLabels(nodes),[])});
