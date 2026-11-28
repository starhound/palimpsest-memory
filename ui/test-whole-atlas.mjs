import test from 'node:test';import assert from 'node:assert/strict';
import{webcrypto}from'node:crypto';if(!globalThis.crypto)globalThis.crypto=webcrypto;
test('one collection canvas loads every inventory record beyond the old120-node window',async()=>{
 let model;try{model=await import('./src/whole-atlas.mjs')}catch{}assert(model,'whole-collection 3D atlas loader missing');
 const rows=Array.from({length:253},(_,i)=>({id:'fact-'+i,content:'record '+i,status:'active',entities:[{name:'Shared '+(i%7),type:'concept'}],provenance_status:i%3?'verified':'legacy'}));const calls=[];
 const api=async(name,args={})=>{calls.push([name,args]);if(name==='overview')return{health:{namespace:'test',workspace:'w'}};assert.equal(name,'memories');const start=(args.page-1)*100;return{items:rows.slice(start,start+100),total:253,pages:3,page:args.page,page_size:100,snapshot:'unchanged',sampled_at:'2026-11-03'}};
 const g=await model.loadWholeAtlas(api,new AbortController().signal);
 assert.equal(g.memories,253);assert.equal(g.nodes.filter(n=>n.type==='memory').length,253);assert.equal(g.nodes.filter(n=>n.type==='entity').length,7);assert.equal(g.edges.filter(e=>e.relation==='tagged_entity').length,253);assert.equal(g.complete,true);assert.equal(calls.filter(c=>c[0]==='memories').length,3);assert(g.nodes.every(n=>Number.isFinite(n.x)&&Number.isFinite(n.y)&&Number.isFinite(n.z)));
 assert.equal(g.graph_data_budget,'graph-data-budget-v1');assert(g.graph_data_bytes>0&&g.graph_data_bytes<=model.ATLAS_LIMITS.graphDataBytes);
 assert.deepEqual(await model.loadWholeAtlas(api,new AbortController().signal),g);
});

test('whole atlas refuses changed snapshots, missing rows and oversized totals rather than claiming everything',async()=>{
 const{loadWholeAtlas}=await import('./src/whole-atlas.mjs');
 for(const mode of ['changed','missing','too-big']){
  const api=async(name,args={})=>{if(name==='overview')return{health:{namespace:'n',workspace:'w'}};return{items:args.page===1?[{id:'a',content:'record',status:'active',entities:[]}]:[],total:mode==='too-big'?10001:101,pages:mode==='too-big'?101:2,page:args.page,page_size:100,snapshot:mode==='changed'&&args.page>1?'different':'same'}};
  await assert.rejects(()=>loadWholeAtlas(api,new AbortController().signal),/changed|Incomplete|oversized/);
 }
});
test('whole-atlas refuses graph data before retaining beyond the declared byte budget',async()=>{
 const{ATLAS_LIMITS,loadWholeAtlas}=await import('./src/whole-atlas.mjs');
 assert.equal(ATLAS_LIMITS.graphDataBytes,8388608,'prespecified retained graph-data envelope');
 const rows=Array.from({length:ATLAS_LIMITS.memories},(_,i)=>({
  id:String(i).padStart(128,'x'),content:'Å'.repeat(160),status:'active',entities:[],
  provenance_status:'verified',category:'Cedar'.repeat(20)}));
 const api=async(name,args={})=>name==='overview'?{health:{namespace:'n',workspace:'w'}}:{
  items:rows.slice((args.page-1)*100,args.page*100),total:rows.length,pages:100,
  page:args.page,page_size:100,snapshot:'stable',sampled_at:'2026-11-06'};
 const chunks=[],progress=[];
 await assert.rejects(()=>loadWholeAtlas(api,new AbortController().signal,p=>progress.push(p),{onChunk:g=>chunks.push(g)}),/graph data byte budget/);
 assert(chunks.length>0&&chunks.every(g=>g.graph_data_bytes<=ATLAS_LIMITS.graphDataBytes),'only within-budget progressive snapshots are published');
 assert(progress.every(p=>p.data_bytes<=ATLAS_LIMITS.graphDataBytes),'the refused batch is not reported as admitted');
 assert(chunks.at(-1).memories<rows.length,'an over-budget collection is never published as complete');
});
test('whole-atlas refuses oversized retained metadata instead of preserving unknown-length labels',async()=>{
 const{loadWholeAtlas}=await import('./src/whole-atlas.mjs');
 for(const item of [
  {id:'long-category',content:'record',status:'active',entities:[],category:'x'.repeat(161)},
  {id:'long-provenance',content:'record',status:'active',entities:[],provenance_status:'x'.repeat(65)},
  {id:'long-parent-metadata',content:'record',status:'active',entities:[],parent_id:'x'.repeat(129)},
  {id:'long-entity',content:'record',status:'active',entities:['x'.repeat(513)]},
  {id:'unknown-metadata',content:'record',status:'active',entities:[],new_unreviewed_field:'value'},
 ]){
  const api=async(name)=>name==='overview'?{health:{namespace:'n',workspace:'w'}}:{items:[item],total:1,pages:1,page:1,page_size:100,snapshot:'stable',sampled_at:'2026-11-06'};
  const chunks=[];
  await assert.rejects(()=>loadWholeAtlas(api,new AbortController().signal,()=>{},{onChunk:g=>chunks.push(g)}),/metadata exceeds|Invalid atlas|Invalid recorded entity/);
  assert.equal(chunks.length,0,'invalid metadata is rejected before publishing its row');
 }
});
test('abort stops further batches and projectedXYZ camera really changes depth/perspective',async()=>{
 const{loadWholeAtlas,project3D}=await import('./src/whole-atlas.mjs');const c=new AbortController();c.abort();let calls=0;await assert.rejects(()=>loadWholeAtlas(async()=>{calls++},c.signal),e=>e.name==='AbortError');assert.equal(calls,0);
 const n={x:140,y:90,z:80},camera={yaw:0,pitch:0,panX:0,panY:0,zoom:1};assert.notDeepEqual(project3D(n,camera,800,600),project3D(n,{...camera,yaw:.6},800,600));assert.notEqual(project3D(n,camera,800,600).depth,project3D(n,{...camera,pitch:.3},800,600).depth);
});

test('atlas response reader caps bytes before JSON parse and closes failed streams',async()=>{
 const m=await import('./src/whole-atlas.mjs');assert.equal(typeof m.readAtlasResponse,'function');
 let cancelled=false;const r=new Response(new ReadableStream({pull(c){c.enqueue(new Uint8Array(2097153))},cancel(){cancelled=true}}),{headers:{'content-type':'application/json'}});
 await assert.rejects(()=>m.readAtlasResponse(r),/budget/);assert(cancelled);
 assert.deepEqual(await m.readAtlasResponse(new Response('{"items":[]}')),{items:[]});
 const denied=new Response('unauthorized',{status:401});await assert.rejects(()=>m.readAtlasResponse(denied),e=>e.status===401);
});
test('scope is checked again after collection load before publishing geometry',async()=>{
 const{loadWholeAtlas}=await import('./src/whole-atlas.mjs');let reads=0;
 const api=async(name)=>name==='overview'?{health:{namespace:++reads===1?'one':'two',workspace:'w'}}:{items:[],page:1,page_size:100,total:0,pages:0,snapshot:'same'};
 await assert.rejects(()=>loadWholeAtlas(api,new AbortController().signal),/scope changed/);
});

test('progressive loader yields admitted chunks before later pages and keeps coordinates stable on insertion',async()=>{
 const{loadWholeAtlas}=await import('./src/whole-atlas.mjs');const make=i=>({id:'stable-'+i,content:'Record '+i,status:'active',entities:['Entity shared'],provenance_status:'legacy'});const rows=Array.from({length:201},(_,i)=>make(i));let chunks=[],yields=0;
 const api=async(name,args={})=>{if(name==='overview')return{health:{namespace:'n',workspace:'w'}};if(args.page===2&&rows.length===201)assert(chunks.length>0,'first batch must be rendered before waiting on next page');return{items:rows.slice((args.page-1)*100,args.page*100),total:rows.length,pages:Math.ceil(rows.length/100),page:args.page,page_size:100,snapshot:'s'+rows.length}};
 const before=await loadWholeAtlas(api,new AbortController().signal,()=>{},{onChunk:g=>{assert.equal(g.complete,false);assert.equal(g.expected_memories,201);chunks.push(g)},yieldControl:async()=>{yields++}});assert(chunks[0].memories<=100);assert(chunks.length>=3&&yields>=3);
 rows.unshift(make(999));chunks=[];const after=await loadWholeAtlas(api,new AbortController().signal);
 const byId=new Map(after.nodes.map(n=>[n.id,n]));for(const n of before.nodes){const p=byId.get(n.id);assert.deepEqual([p.x,p.y,p.z],[n.x,n.y,n.z],'existing coordinates must survive inserted record')}
});

test('radial hierarchy puts stored facts inside entities and source provenance outside',async()=>{
 const{loadWholeAtlas}=await import('./src/whole-atlas.mjs');const api=async name=>name==='overview'?{health:{namespace:'n',workspace:'w'}}:{items:[{id:'layered',content:'Fact at center',status:'active',entities:['Outer entity']}],page:1,page_size:100,pages:1,total:1,snapshot:'layers'};
 const g=await loadWholeAtlas(api,new AbortController().signal),radius=type=>{const n=g.nodes.find(x=>x.type===type);return Math.hypot(n.x,n.y,n.z)};assert(radius('memory')<radius('entity'));assert(radius('entity')<radius('citation'));assert(radius('memory')<=250);assert(radius('entity')>=290);
});

test('whole pulses accept only actual valid returned-citation receipts present in current graph',async()=>{
 const{wholeEvidence}=await import('./src/whole-atlas-live.mjs');const id='memory:'+ 'a'.repeat(64),cid='citation:'+'b'.repeat(64),g={complete:true,nodes:[{id,type:'memory'},{id:cid,type:'citation'}],edges:[{source:id,target:cid,relation:'stored_provenance_record',basis:'recorded'}]};const now=Date.now()/1000,batch={version:'graph-subscription-v1',evidence_paths:true,evidence_semantics:'returned_citation_not_traversal',retrieval_paths:false,events:[{id:'c'.repeat(32),operation_class:'search',phase:'returned_evidence',path_kind:'returned_citation_not_traversal',retrieval_path:false,mutation_committed:false,occurred_at:now,expires_at:now+9,node_ids:[id,cid],edges:[{source:id,target:cid,relation:'provenance',basis:'recorded',evidence_binding:'d'.repeat(64)}]}]};
 assert.equal(wholeEvidence(g,batch,now).length,1);assert.equal(wholeEvidence({...g,nodes:[]},batch,now).length,0);assert.equal(wholeEvidence(g,batch,now+11).length,0);assert.equal(wholeEvidence(g,{...batch,events:[]},now).length,0);
});

test('drafts cannot pulse or retain forgotten prior labels',async()=>{
 const{wholeEvidence,stitchDraft}=await import('./src/whole-atlas-live.mjs');const prior={nodes:[{id:'private',type:'memory',label:'forgotten content',memory_id:'private'}],edges:[],scope:{namespace:'n',workspace:'w'},complete:true},draft={nodes:[],edges:[],scope:prior.scope,complete:false};const value=stitchDraft(prior,draft);assert.equal(value.nodes.length,0);assert.deepEqual(wholeEvidence({...prior,complete:false},{events:[]},Date.now()/1000),[]);
});

test('receipt visual state uses evidence lifetime and recorded entity context, never camera age',async()=>{
 const{receiptVisuals}=await import('./src/whole-atlas-live.mjs');const source='memory:'+'a'.repeat(64),target='citation:'+'b'.repeat(64),entity='entity:'+'d'.repeat(64),now=Date.now()/1000,g={complete:true,nodes:[{id:source,type:'memory'},{id:target,type:'citation'},{id:entity,type:'entity'}],edges:[{source,target,relation:'stored_provenance_record',basis:'recorded'},{source,target:entity,relation:'tagged_entity',basis:'recorded'}]},batch={version:'graph-subscription-v1',evidence_paths:true,evidence_semantics:'returned_citation_not_traversal',retrieval_paths:false,events:[{id:'c'.repeat(32),operation_class:'search',phase:'returned_evidence',path_kind:'returned_citation_not_traversal',retrieval_path:false,mutation_committed:false,occurred_at:now,expires_at:now+9,node_ids:[source,target],edges:[{source,target,relation:'provenance',basis:'recorded',evidence_binding:'e'.repeat(64)}]}]};
 const late=receiptVisuals(g,batch,now+5);assert.equal(late.pulses.length,1,'must remain visible beyond old3second limit');assert.deepEqual(late.context.map(x=>x.target),[entity]);assert.equal(late.context[0].semantics,'recorded_context_not_traversal');assert.equal(receiptVisuals(g,batch,now+10).pulses.length,0);assert.equal(receiptVisuals({...g,complete:false},batch,now+1).context.length,0);assert.equal(receiptVisuals({...g,edges:g.edges.slice(0,1)},batch,now+1).context.length,0);
});

test('receipt context refuses malformed graphs before reading entity collections',async()=>{const{receiptVisuals}=await import('./src/whole-atlas-live.mjs');assert.deepEqual(receiptVisuals({nodes:{}},null,0),{pulses:[],context:[]});});
