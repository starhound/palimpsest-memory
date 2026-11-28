import test from 'node:test';import assert from 'node:assert/strict';
import{nodeAppearance,linkAppearance,MAX_ATLAS_AURAS}from'./src/atlas-appearance.mjs';
const fact=id=>({id,type:'memory',category:'fact'});
test('same category gains stable shades and hues without using evidence confidence',()=>{
 const values=Array.from({length:50},(_,i)=>nodeAppearance(fact('memory:'+i)));
 assert(new Set(values.map(x=>x.color)).size>30);
 const first=nodeAppearance(fact('memory:one'));assert.deepEqual(first,nodeAppearance({...fact('memory:one'),confidence:0,provenance:'legacy',trust:0}));
 assert.deepEqual(first,nodeAppearance(fact('memory:one')));
 const category=nodeAppearance(fact('memory:one'),{mode:'category'});assert(category.hue>=157&&category.hue<=179);
});
test('blue and orange presentation palette changes only memory and entity hues',()=>{
 const memory=fact('memory:palette'),entity={id:'entity:palette',type:'entity'},repository={id:'repository:palette',type:'repository'};
 const baseline=nodeAppearance(memory),orange=nodeAppearance(memory,{palette:'blue-orange'}),blue=nodeAppearance(entity,{palette:'blue-orange'});
 assert.deepEqual(baseline,nodeAppearance(memory,{palette:'default'}));
 assert.equal(orange.hue,29);assert.equal(blue.hue,210);assert.notEqual(orange.color,baseline.color);
 assert.deepEqual(nodeAppearance(repository),nodeAppearance(repository,{palette:'blue-orange'}));
 assert.equal(nodeAppearance(memory,{depth:300}).alpha,nodeAppearance(memory,{palette:'blue-orange',depth:300}).alpha);
 assert.equal(nodeAppearance(memory,{palette:'blue-orange',active:true}).alpha,1);
});
test('depth and focus expose interior context while retaining every point',()=>{
 const n=fact('stable');const near=nodeAppearance(n,{depth:-400}),far=nodeAppearance(n,{depth:400});assert(near.alpha>far.alpha);assert(far.alpha>0);
 assert(nodeAppearance(n,{focus:true,connected:false}).alpha<nodeAppearance(n,{focus:true,connected:true}).alpha);
 assert.equal(nodeAppearance(n,{active:true,focus:true,match:false}).alpha,1);
 assert.equal(nodeAppearance(n,{depth:-400,depthFade:false}).alpha,nodeAppearance(n,{depth:400,depthFade:false}).alpha);
 assert(Number.isFinite(nodeAppearance(n,{depth:NaN}).alpha));assert(MAX_ATLAS_AURAS<=128);
});
test('recorded neighborhood links receive emphasis with bounded batching',()=>{
 const a={node:fact('a'),depth:0},b={node:{id:'entity:a',type:'entity'},depth:200};
 const idle=linkAppearance(a,b),selected=linkAppearance(a,b,{active:true,focus:true}),outside=linkAppearance(a,b,{focus:true});
 assert(selected.width>idle.width);assert.notEqual(selected.color,idle.color);assert.notEqual(outside.color,selected.color);
 const keys=new Set(Array.from({length:10000},(_,i)=>linkAppearance({node:fact(i),depth:i%1000},b).key));assert(keys.size<=60);
});
