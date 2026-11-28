import test from 'node:test';
import assert from 'node:assert/strict';
let module={};try{module=await import('./src/brain-response.mjs')}catch(e){if(e.code!=='ERR_MODULE_NOT_FOUND')throw e}
const CAP=262144,ENC=new TextEncoder();
test('graph response is byte-bounded before parsing and owns its reader lifecycle',async()=>{
 assert.equal(typeof module.readGraphResponse,'function','missing bounded graph-response reader');
 assert.equal(module.GRAPH_RESPONSE_BYTES,CAP);
 const payload=ENC.encode(JSON.stringify({label:'é🧠',nodes:[],edges:[]}));
 let reads=0,cancelled=0,released=0;
 const reader={async read(){reads++;return reads===1?{done:false,value:payload.slice(0,12)}:reads===2?{done:false,value:payload.slice(12)}:{done:true}},async cancel(){cancelled++},releaseLock(){released++}};
 const response={ok:true,status:200,headers:new Headers(),body:{getReader:()=>reader},json(){assert.fail('unbounded json() must not run')}};
 assert.deepEqual(await module.readGraphResponse(response),{label:'é🧠',nodes:[],edges:[]});
 assert.equal(reads,3);assert.equal(cancelled,0);assert.equal(released,1);
 reads=0;cancelled=0;released=0;
 reader.read=async()=>{reads++;return {done:false,value:new Uint8Array(reads===1?CAP:1)}};
 await assert.rejects(module.readGraphResponse(response),{message:'Graph response byte budget exceeded. No map displayed. Reload with a narrower query.'});
 assert.equal(reads,2,'stop on the first crossing chunk');assert.equal(cancelled,1);assert.equal(released,1);
});

test('malformed graph responses refuse with a fixed content-free diagnostic',async()=>{
 for(const bytes of [ENC.encode('{"sensitive-synthetic-canary":'),new Uint8Array([0xff])]){
  const response=new Response(bytes);
  await assert.rejects(module.readGraphResponse(response),{message:'Invalid graph response. No map displayed.'});
  assert.equal(response.body.locked,false);
 }
});

test('failed reads cancel/release and never expose transport exception text',async()=>{
 let cancelled=0,released=0;
 const response={ok:true,status:200,headers:new Headers(),body:{getReader:()=>({async read(){throw new Error('synthetic-private-transport')},async cancel(){cancelled++;throw new Error('synthetic-cancel')},releaseLock(){released++}})}};
 await assert.rejects(module.readGraphResponse(response),{message:'Graph response unavailable. No map displayed.'});
 assert.equal(cancelled,1);assert.equal(released,1);
});

test('authentication status survives unread oversized and empty HTTP error bodies',async()=>{
 for(const body of [null,new Uint8Array(CAP+1)]){
  const response=new Response(body,{status:401,headers:{'Content-Length':String(CAP+1)}});
  await assert.rejects(module.readGraphResponse(response),{message:'Graph request unavailable. No map displayed.',status:401});
  if(response.body)assert.equal(response.body.locked,false);
 }
});

test('exact byte ceiling, split UTF-8 and advisory headers use actual decoded byte counts',async()=>{
 const prefix=ENC.encode('{"label":"🧠é"}');const bytes=new Uint8Array(CAP).fill(32);bytes.set(prefix);
 const response=new Response(new ReadableStream({start(c){c.enqueue(bytes.slice(0,12));c.enqueue(bytes.slice(12));c.close()}}));
 assert.deepEqual(await module.readGraphResponse(response),{label:'🧠é'});assert.equal(response.body.locked,false);
 for(const length of [null,'1','not-a-number']){
  let reads=0,cancelled=0,released=0,parses=0;
  const r={ok:true,status:200,headers:new Headers(length===null?{}:{'Content-Length':length}),body:{getReader:()=>({async read(){reads++;return {done:false,value:new Uint8Array(CAP+1)}},async cancel(){cancelled++},releaseLock(){released++}})}};
  const parse=JSON.parse;JSON.parse=()=>{parses++;throw new Error('must not parse oversize')};
  try{await assert.rejects(module.readGraphResponse(r),/byte budget exceeded/)}finally{JSON.parse=parse}
  assert.equal(reads,1);assert.equal(cancelled,1);assert.equal(released,1);assert.equal(parses,0);
 }
});
test('oversized declared length refuses before the first body read',async()=>{
 let reads=0,cancelled=0,released=0;
 const r={ok:true,status:200,headers:new Headers({'Content-Length':String(CAP+1)}),body:{getReader:()=>({async read(){reads++;throw new Error('must not read')},async cancel(){cancelled++},releaseLock(){released++}})}};
 await assert.rejects(module.readGraphResponse(r),/byte budget exceeded/);assert.equal(reads,0);assert.equal(cancelled,1);assert.equal(released,1);
});
