// Recorded returned-citation evidence, never inferred graph traversal or BSC use.
export function observedEvidence(graph,batch,now){
 if(!graph||!Array.isArray(graph.nodes)||graph.nodes.length>200||!Array.isArray(graph.edges)||graph.edges.length>400||!batch||batch.version!=='graph-subscription-v1'||batch.evidence_paths!==true||batch.evidence_semantics!=='returned_citation_not_traversal'||batch.retrieval_paths!==false||!Array.isArray(batch.events)||batch.events.length>16||!Number.isFinite(now))return [];
 const nodes=new Map(graph.nodes.map(n=>[n.id,n.type])),seen=new Set(),result=[];
 for(const event of batch.events){
  if(!event||typeof event.id!=='string'||!/^[a-f0-9]{32}$/.test(event.id)||seen.has(event.id)||event.operation_class!=='search'||event.phase!=='returned_evidence'||event.path_kind!=='returned_citation_not_traversal'||event.retrieval_path!==false||event.mutation_committed!==false||!Number.isFinite(event.occurred_at)||!Number.isFinite(event.expires_at)||event.occurred_at>now||event.expires_at<=now||event.expires_at<=event.occurred_at||event.expires_at-event.occurred_at>10.001||!Array.isArray(event.node_ids)||event.node_ids.length!==2||!Array.isArray(event.edges)||event.edges.length!==1)continue;
  const edge=event.edges?.[0];
  if(!edge||edge.relation!=='provenance'||edge.basis!=='recorded'||!/^memory:[a-f0-9]{64}$/.test(edge.source)||!/^citation:[a-f0-9]{64}$/.test(edge.target)||typeof edge.evidence_binding!=='string'||!/^[a-f0-9]{64}$/.test(edge.evidence_binding)||!event.node_ids.includes(edge.source)||!event.node_ids.includes(edge.target)||nodes.get(edge.source)!=='memory'||nodes.get(edge.target)!=='citation'||!graph.edges.some(e=>e.source===edge.source&&e.target===edge.target&&e.relation===edge.relation&&e.basis===edge.basis))continue;
  seen.add(event.id);result.push({id:event.id,occurred_at:event.occurred_at,expires_at:event.expires_at,source:edge.source,target:edge.target,relation:edge.relation,basis:edge.basis});
 }
 return result;
}
