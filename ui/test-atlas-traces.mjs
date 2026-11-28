import test from 'node:test';import assert from 'node:assert/strict';
import{MAX_ATLAS_TRACES,selectTraceEdges,traceSegment,tracePhase,paintTrace}from'./src/atlas-traces.mjs';
test('distributed trace sample stays bounded and contains only supplied visible edges',()=>{
 const edges=Array.from({length:60000},(_,i)=>({source:`m${i}`,target:`e${i}`}));
 const picked=selectTraceEdges(edges);assert.equal(picked.length,MAX_ATLAS_TRACES);assert.equal(new Set(picked).size,MAX_ATLAS_TRACES);
 assert(picked.every(e=>edges.includes(e)));assert.equal(picked[0],edges[0]);assert(edges.indexOf(picked.at(-1))>59000);
 assert.deepEqual(selectTraceEdges([]),[]);assert.deepEqual(selectTraceEdges(edges.slice(0,2)),edges.slice(0,2));
});
test('moving head and trailing stroke remain on their actual projected edge',()=>{
 for(const[a,b]of [[{x:10,y:20},{x:410,y:220}],[{x:60,y:400},{x:60,y:10}],[{x:400,y:300},{x:20,y:300}]]){
  let previous=null;for(const phase of [0,.1,.4,.8,1]){const s=traceSegment(a,b,phase);assert(s);assert(Math.hypot(s.head.x-s.tail.x,s.head.y-s.tail.y)<=28.000001);
   for(const p of [s.head,s.tail]){assert(Math.abs((p.x-a.x)*(b.y-a.y)-(p.y-a.y)*(b.x-a.x))<.000001);assert(p.x>=Math.min(a.x,b.x)&&p.x<=Math.max(a.x,b.x));assert(p.y>=Math.min(a.y,b.y)&&p.y<=Math.max(a.y,b.y))}
   if(previous)assert.notDeepEqual(previous.head,s.head);previous=s;
  }
 }
 assert.equal(traceSegment({x:1,y:1},{x:1,y:1},.5),null);assert.equal(traceSegment({x:NaN,y:0},{x:2,y:2},.5),null);
});
test('phases stagger across connections without changing their endpoints',()=>{
 const edge={source:'m',target:'e',a:{x:0,y:0},b:{x:300,y:200}};
 assert.equal(tracePhase(edge,10),tracePhase(edge,10));assert.notEqual(tracePhase(edge,10),tracePhase(edge,10.3));assert.notEqual(tracePhase(edge,10),tracePhase({...edge,target:'other'},10));
 for(let t=0;t<20;t+=.1)assert(tracePhase(edge,t)>=0&&tracePhase(edge,t)<1);
});
test('canvas signal paints only a short edge segment and a small head, with distinct receipt styling',()=>{
 const calls=[],stops=[];const ctx={save(){},restore(){},beginPath(){},stroke(){},fill(){},createLinearGradient(...args){calls.push(['gradient',...args]);return{addColorStop(...args){stops.push(args)}}},moveTo(...args){calls.push(['move',...args])},lineTo(...args){calls.push(['line',...args])},arc(...args){calls.push(['arc',...args])}};
 const segment=traceSegment({x:10,y:20},{x:310,y:20},.5);paintTrace(ctx,segment);
 assert.deepEqual(calls.find(c=>c[0]==='move'),['move',segment.tail.x,20]);assert.deepEqual(calls.find(c=>c[0]==='line'),['line',160,20]);assert.equal(calls.find(c=>c[0]==='arc')[3],1.6);assert.equal(ctx.lineWidth,1.8);assert(stops.at(-1)[1].includes('153,208,255'));
 calls.length=0;paintTrace(ctx,segment,{recorded:true});assert.equal(ctx.lineWidth,3.5);assert.equal(calls.find(c=>c[0]==='arc')[3],3);assert(stops.at(-1)[1].includes('205,255,237'));
});
