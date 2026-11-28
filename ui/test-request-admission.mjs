import test from 'node:test';
import assert from 'node:assert/strict';
import {createRequestAdmission} from './src/request-admission.mjs';
const deferred=()=>{let resolve;const promise=new Promise(r=>{resolve=r});return {promise,resolve}};
const turn=()=>new Promise(resolve=>setImmediate(resolve));
test('overlapping view loads reserve capacity and preserve dispatch order',async()=>{
 const admit=createRequestAdmission(),hold=deferred(),order=[];let active=0,max=0;
 const jobs=Array.from({length:5},(_,i)=>admit(async()=>{order.push(i);active++;max=Math.max(max,active);if(i<2)await hold.promise;active--;return i}));
 await turn();assert.deepEqual(order,[0,1]);hold.resolve();assert.deepEqual(await Promise.all(jobs),[0,1,2,3,4]);assert.equal(max,2);assert.deepEqual(order,[0,1,2,3,4]);
});
test('canceled queued reads never reach the network and release their queue place',async()=>{
 const admit=createRequestAdmission({maxActive:1,maxQueued:1}),hold=deferred();const first=admit(()=>hold.promise),controller=new AbortController();let calls=0;
 const queued=admit(()=>{calls++},controller.signal);controller.abort();await assert.rejects(queued,{name:'AbortError'});const next=admit(()=>42);hold.resolve();await first;assert.equal(await next,42);assert.equal(calls,0);
});
test('queue overflow refuses before dispatch and failed mutations are never retried',async()=>{
 const admit=createRequestAdmission({maxActive:1,maxQueued:1}),hold=deferred();const first=admit(()=>hold.promise),second=admit(()=>1);let calls=0;
 await assert.rejects(admit(()=>{calls++}),{status:503});hold.resolve();await Promise.all([first,second]);assert.equal(calls,0);
 await assert.rejects(admit(()=>{calls++;throw new Error('unknown mutation outcome')}),/unknown mutation outcome/);assert.equal(calls,1);assert.equal(await admit(()=>2),2);
});
