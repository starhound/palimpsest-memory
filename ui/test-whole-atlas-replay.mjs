import test from 'node:test';
import assert from 'node:assert/strict';
import {wholeEvidence,retainReceiptTimeline,selectReceiptTimeline} from './src/whole-atlas-live.mjs';

const source='memory:'+'a'.repeat(64),target='citation:'+'b'.repeat(64),now=1000,scope='viewer-session|workspace|snapshot-1';
const graph={complete:true,revalidating:false,scope:{namespace:'fixture',workspace:'atlas'},snapshot:'snapshot-1',nodes:[{id:source,type:'memory'},{id:target,type:'citation'}],edges:[{source,target,relation:'stored_provenance_record',basis:'recorded'}]};
const receipt=(index,occurredAt=now-index/10,overrides={})=>({id:index.toString(16).padStart(32,'0'),operation_class:'search',phase:'returned_evidence',path_kind:'returned_citation_not_traversal',retrieval_path:false,mutation_committed:false,occurred_at:occurredAt,expires_at:occurredAt+9,node_ids:[source,target],edges:[{source,target,relation:'provenance',basis:'recorded',evidence_binding:'c'.repeat(64)}],...overrides});
const batch=events=>({version:'graph-subscription-v1',evidence_paths:true,evidence_semantics:'returned_citation_not_traversal',retrieval_paths:false,events});

test('retains only current authorized receipt paths, sorts out-of-order delivery and deduplicates event IDs',()=>{
 const result=retainReceiptTimeline(null,graph,batch([receipt(2,now-.2),receipt(1,now-.8),receipt(1,now-.8)]),now,scope);
 assert.deepEqual(result.events.map(event=>event.id),[receipt(1).id,receipt(2).id]);
 assert.equal(result.events.length,2);
 assert.equal(result.gap,false);
});

test('rejects future clock skew, expired receipts, malformed activity sources and private/foreign graph nodes',()=>{
 const privateNode='memory:'+'d'.repeat(64),privateCitation='citation:'+'e'.repeat(64);
 const foreign=receipt(3,now-.1,{node_ids:[privateNode,privateCitation],edges:[{source:privateNode,target:privateCitation,relation:'provenance',basis:'recorded',evidence_binding:'f'.repeat(64)}]});
 const result=retainReceiptTimeline(null,graph,batch([
  receipt(4,now+.01),receipt(5,now-10,{expires_at:now-.01}),foreign,
  receipt(6,now-.1,{operation_class:'mutation'}),
 ]),now,scope);
 assert.deepEqual(result.events,[]);
 assert.equal(retainReceiptTimeline(null,graph,{...batch([receipt(7)]),evidence_paths:false},now,scope).events.length,0);
});

test('timeline range and playhead are clamped to retained timestamps, expiry and collection scope',()=>{
 const retained=retainReceiptTimeline(null,graph,batch([receipt(8,now-4),receipt(9,now-1)]),now,scope);
 assert.deepEqual(selectReceiptTimeline(graph,retained,now,3,now,scope).events.map(event=>event.id),[receipt(9).id]);
 assert.equal(selectReceiptTimeline(graph,retained,now,3,now,scope+'-other').events.length,0);
 assert.equal(selectReceiptTimeline({...graph,complete:false},retained,now,3,now,scope).events.length,0);
 assert.equal(selectReceiptTimeline(graph,retained,now+20,3,now,scope).events.length,0,'real expiry wins even when scrubbing an older playhead');
 assert.equal(selectReceiptTimeline(graph,retained,now,99,now,scope).rangeSeconds,5,'unsupported ranges fall back to a bounded default');
});

test('retention and replay sampling remain bounded and carry explicit gap status',()=>{
 const events=Array.from({length:20},(_,index)=>receipt(100+index,now-.5+index*.001));
 const first=retainReceiptTimeline(null,graph,{...batch(events.slice(0,10)),gap:true,dropped_events:3},now,scope);
 const retained=retainReceiptTimeline(first,graph,batch(events.slice(10)),now,scope);
 assert.equal(retained.events.length,20);
 assert.equal(retained.gap,true);
 assert.equal(retained.dropped,3);
 const replay=selectReceiptTimeline(graph,retained,now,1,now,scope);
 assert.equal(replay.eligible,20);
 assert.equal(replay.events.length,16);
 assert.equal(replay.omitted,4);
 assert.equal(replay.gap,true);
 assert.equal(replay.dropped,3);
 assert.equal(replay.batch.events[0].edges.length,1,'the replay renderer receives the original validated event payload');
 assert.equal(wholeEvidence(graph,replay.batch,now).length,16,'sampled replay events still pass the live receipt validator');
});

test('oversized retained receipt payloads are discarded at the client byte ceiling',()=>{
 const oversized=receipt(250,now-.2,{diagnostic:'x'.repeat(40000)});
 const result=retainReceiptTimeline(null,graph,batch([oversized]),now,scope);
 assert.deepEqual(result.events,[]);
 assert.equal(result.gap,true);
 assert.equal(result.dropped,1);
});

test('scope change and event-buffer expiry discard earlier session receipts',()=>{
 const first=retainReceiptTimeline(null,graph,batch([receipt(15,now-1)]),now,scope);
 const changed=retainReceiptTimeline(first,graph,batch([receipt(16,now-1)]),now,scope+'-next');
 assert.deepEqual(changed.events.map(event=>event.id),[receipt(16).id]);
 const noLongerVisible=retainReceiptTimeline(changed,{...graph,nodes:[graph.nodes[0]],edges:[]},batch([]),now+1,scope+'-next');
 assert.deepEqual(noLongerVisible.events,[],'a receipt is removed when its current authorized edge disappears');
 const expired=retainReceiptTimeline(changed,graph,batch([]),now+20,scope+'-next');
 assert.deepEqual(expired.events,[]);
 assert.equal(expired.gap,false);
});
