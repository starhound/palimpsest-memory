import test from 'node:test';
import assert from 'node:assert/strict';
let module={};try{module=await import('./src/brain-frame-budget.mjs')}catch(e){if(e.code!=='ERR_MODULE_NOT_FOUND')throw e}
test('three consecutive visible intervals over 50ms latch once and detach the observer',()=>{
 assert.equal(typeof module.monitorFrames,'function','missing visible-frame budget behavior');
 const queue=new Map(),listeners=new Set();let next=0,calls=0;
 const host={requestAnimationFrame:fn=>{queue.set(++next,fn);return next},cancelAnimationFrame:id=>queue.delete(id)};
 const doc={visibilityState:'visible',addEventListener:(name,fn)=>{assert.equal(name,'visibilitychange');listeners.add(fn)},removeEventListener:(name,fn)=>{assert.equal(name,'visibilitychange');listeners.delete(fn)}};
 const stop=module.monitorFrames(()=>{calls++},host,doc);
 function frame(time){assert.equal(queue.size,1);const [id,fn]=queue.entries().next().value;queue.delete(id);fn(time)}
 frame(0);frame(51);frame(102);assert.equal(calls,0);frame(153);
 assert.equal(calls,1);assert.equal(queue.size,0);assert.equal(listeners.size,0);stop();stop();assert.equal(calls,1);
});

test('hidden time and visibility transitions never become slow visible-frame evidence',()=>{
 const queue=new Map(),listeners=new Set();let next=0,calls=0;
 const host={requestAnimationFrame:fn=>{queue.set(++next,fn);return next},cancelAnimationFrame:id=>queue.delete(id)};
 const doc={visibilityState:'visible',addEventListener:(name,fn)=>listeners.add(fn),removeEventListener:(name,fn)=>listeners.delete(fn)};
 const stop=module.monitorFrames(()=>calls++,host,doc);
 function frame(time){const [id,fn]=queue.entries().next().value;queue.delete(id);fn(time)}
 frame(0);frame(51);frame(102);doc.visibilityState='hidden';for(const fn of listeners)fn();
 frame(10000);assert.equal(calls,0,'hidden tab must not trip the budget');frame(20000);frame(30000);
 doc.visibilityState='visible';for(const fn of listeners)fn();frame(60000);frame(60051);frame(60102);assert.equal(calls,0);frame(60153);assert.equal(calls,1);stop();assert.equal(listeners.size,0);
});

test('invalid frame timestamps reset evidence instead of certifying a third slow interval',()=>{
 const queue=new Map();let next=0,calls=0;
 const host={requestAnimationFrame:fn=>{queue.set(++next,fn);return next},cancelAnimationFrame:id=>queue.delete(id)};
 const doc={visibilityState:'visible',addEventListener:()=>{},removeEventListener:()=>{}};
 const stop=module.monitorFrames(()=>calls++,host,doc);
 function frame(time){const [id,fn]=queue.entries().next().value;queue.delete(id);fn(time)}
 frame(0);frame(51);frame(102);frame(Infinity);assert.equal(calls,0,'nonfinite timestamp is not measured frame evidence');
 frame(1000);frame(1051);frame(1102);assert.equal(calls,0);frame(1153);assert.equal(calls,1);stop();
});

test('equality, isolated slow intervals, and nonmonotonic samples do not accumulate a false breach',()=>{
 const queue=new Map();let next=0,calls=0;
 const host={requestAnimationFrame:fn=>{queue.set(++next,fn);return next},cancelAnimationFrame:id=>queue.delete(id)};
 const doc={visibilityState:'visible',addEventListener:()=>{},removeEventListener:()=>{}};
 const stop=module.monitorFrames(()=>calls++,host,doc);
 function frame(time){const [id,fn]=queue.entries().next().value;queue.delete(id);fn(time)}
 for(const time of [0,50,100,150,201,252,268,319,370,369,420,471,472])frame(time);
 assert.equal(calls,0);stop();assert.equal(queue.size,0);
});
test('cancellation detaches once and ignores a callback already queued at teardown',()=>{
 const queue=new Map(),listeners=new Set();let next=0,calls=0;
 const host={requestAnimationFrame:fn=>{queue.set(++next,fn);return next},cancelAnimationFrame:id=>queue.delete(id)};
 const doc={visibilityState:'visible',addEventListener:(name,fn)=>listeners.add(fn),removeEventListener:(name,fn)=>listeners.delete(fn)};
 const stop=module.monitorFrames(()=>calls++,host,doc);const late=[...queue.values()][0];assert.equal(listeners.size,1);
 stop();stop();late(1000);assert.equal(calls,0);assert.equal(queue.size,0);assert.equal(listeners.size,0);
});
