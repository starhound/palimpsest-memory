import{observedEvidence}from'./brain-activity.mjs';
import{GRAPH_DATA_BUDGET}from'./graph-data-budget.mjs';
export function wholeEvidence(graph,batch,now){
 if(!graph||!graph.complete||graph.revalidating||!Array.isArray(graph.nodes)||graph.nodes.length>20000||!Array.isArray(graph.edges)||graph.edges.length>60000||!Array.isArray(batch?.events)||batch.events.length>16)return [];
 const wanted=new Set(batch.events.flatMap(e=>Array.isArray(e?.node_ids)?e.node_ids.slice(0,2):[]));
 const nodes=graph.nodes.filter(n=>wanted.has(n.id));const edges=graph.edges.filter(e=>wanted.has(e.source)&&wanted.has(e.target)&&e.relation==='stored_provenance_record'&&e.basis==='recorded').map(e=>({...e,relation:'provenance'}));
 return observedEvidence({nodes,edges},batch,now);
}
export const RECEIPT_TIMELINE_LIMIT=GRAPH_DATA_BUDGET.receiptEvents;
export const RECEIPT_TIMELINE_BYTE_LIMIT=GRAPH_DATA_BUDGET.receiptBytes;
export const RECEIPT_TIMELINE_EVENT_LIMIT=GRAPH_DATA_BUDGET.receiptEventsPerReplay;
export const RECEIPT_TIMELINE_RANGES=Object.freeze([1,3,5,10]);

function timelineEvents(graph,events,now){
 const batch={version:'graph-subscription-v1',evidence_paths:true,evidence_semantics:'returned_citation_not_traversal',retrieval_paths:false,events};
 if(!Array.isArray(events))return[];
 return events.slice(0,RECEIPT_TIMELINE_LIMIT+16).flatMap(event=>wholeEvidence(graph,{...batch,events:[event]},now));
}

// Keep only already-delivered, currently authorized receipts in component memory.
// This is a short viewer buffer, not server history or an activity query.
export function retainReceiptTimeline(previous,graph,batch,now,scopeKey){
 if(typeof scopeKey!=='string'||!scopeKey||scopeKey.length>1024||!Number.isFinite(now))return{scopeKey:null,events:[],gap:false,dropped:0,source:'authenticated-viewer-receipt'};
 const sameScope=previous?.scopeKey===scopeKey;
 const prior=sameScope&&Array.isArray(previous?.events)?previous.events:[];
 const contract=batch?.version==='graph-subscription-v1'&&batch.evidence_paths===true&&batch.evidence_semantics==='returned_citation_not_traversal'&&batch.retrieval_paths===false&&Array.isArray(batch.events)&&batch.events.length<=16;
 const incoming=contract?batch.events:[];
 const eligible=timelineEvents(graph,[...prior,...incoming],now);
 const validIds=new Set(eligible.map(event=>event.id));
 const seen=new Map();let gap=!!(sameScope&&previous?.gap&&Number.isFinite(previous.gapExpires)&&previous.gapExpires>now),gapExpires=gap?previous.gapExpires:0,dropped=sameScope&&Number.isSafeInteger(previous?.dropped)?previous.dropped:0;
 for(const event of [...prior,...incoming]){
  if(!event||!validIds.has(event.id))continue;
  const old=seen.get(event.id);
  if(old){if(JSON.stringify(old)!==JSON.stringify(event)){gap=true;dropped++}continue}
  seen.set(event.id,event);
 }
 if(batch?.gap===true){gap=true;gapExpires=now+10;const incoming=Number.isSafeInteger(batch.dropped_events)?batch.dropped_events:1;dropped+=Math.max(1,incoming)}
 let events=[...seen.values()].sort((a,b)=>a.occurred_at-b.occurred_at||a.id.localeCompare(b.id));
 let bytes=events.reduce((total,event)=>total+new TextEncoder().encode(JSON.stringify(event)).length,0);
 while(events.length>RECEIPT_TIMELINE_LIMIT||bytes>RECEIPT_TIMELINE_BYTE_LIMIT){const removed=events.shift();bytes-=new TextEncoder().encode(JSON.stringify(removed)).length;gap=true;gapExpires=now+10;dropped++}
 if(!events.length&&gapExpires<=now){gap=false;dropped=0}
 return{scopeKey,events,gap,gapExpires,dropped,source:'authenticated-viewer-receipt'};
}

export function selectReceiptTimeline(graph,timeline,now,rangeSeconds,playhead,scopeKey){
 const range=RECEIPT_TIMELINE_RANGES.includes(rangeSeconds)?rangeSeconds:5;
 const empty={version:'graph-subscription-v1',evidence_paths:true,evidence_semantics:'returned_citation_not_traversal',retrieval_paths:false,events:[]};
 if(!graph?.complete||graph.revalidating||timeline?.scopeKey!==scopeKey||!Number.isFinite(now)||!Number.isFinite(playhead))return{...empty,batch:empty,eligible:0,omitted:0,gap:false,dropped:0,rangeSeconds:range};
 const bounded=timelineEvents(graph,timeline.events||[],now)
  .filter(event=>event.occurred_at>=playhead-range&&event.occurred_at<=playhead)
  .sort((a,b)=>a.occurred_at-b.occurred_at||a.id.localeCompare(b.id));
 const sampled=sampleTimelineEvents(bounded,RECEIPT_TIMELINE_EVENT_LIMIT);
 const sourceById=new Map((timeline.events||[]).map(event=>[event.id,event]));
 const sourceEvents=sampled.map(event=>sourceById.get(event.id)).filter(Boolean);
 const replayGap=!!timeline.gap,replayDropped=timeline.dropped||0;
 const replayBatch={...empty,events:sourceEvents,gap:replayGap,dropped_events:replayDropped,history_complete:false,delivery_semantics:'client_buffered_sample'};
 return{...replayBatch,events:sampled,batch:replayBatch,eligible:bounded.length,omitted:Math.max(0,bounded.length-sampled.length),gap:replayGap,dropped:replayDropped,rangeSeconds:range,source:timeline.source};
}

function sampleTimelineEvents(events,limit){
 if(events.length<=limit)return events;
 return Array.from({length:limit},(_,index)=>events[Math.floor(index*(events.length-1)/(limit-1))]);
}

export function stitchDraft(_previous,draft){
 // Stable ID coordinates preserve geometry; only freshly admitted records render.
 return draft;
}

// Context is already-authorized recorded topology, not an observed retrieval path.
export function receiptVisuals(graph,batch,now){
 const pulses=wholeEvidence(graph,batch,now),context=[];
 if(!pulses.length)return{pulses,context};
 const sources=new Set(pulses.map(p=>p.source)),entities=new Set(graph.nodes.filter(n=>n.type==='entity').map(n=>n.id));
 for(const e of graph.edges){if(context.length>=128)break;if(sources.has(e.source)&&entities.has(e.target)&&e.relation==='tagged_entity'&&e.basis==='recorded')context.push({...e,semantics:'recorded_context_not_traversal'})}
 return{pulses,context};
}
