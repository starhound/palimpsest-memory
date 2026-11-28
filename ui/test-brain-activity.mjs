import test from 'node:test';
import assert from 'node:assert/strict';
import {observedEvidence} from './src/brain-activity.mjs';
const m='memory:'+ 'a'.repeat(64),c='citation:'+ 'b'.repeat(64),e='entity:'+ 'c'.repeat(64),b='experimental_bsc:'+ 'd'.repeat(64);
const edge={source:m,target:c,relation:'provenance',basis:'recorded'};
const graph={nodes:[{id:m,type:'memory'},{id:c,type:'citation'},{id:e,type:'entity'},{id:b,type:'experimental_bsc'}],edges:[edge,{source:m,target:e,relation:'entity',basis:'recorded'},{source:m,target:b,relation:'encoding',basis:'computed_on_request'}]};
const event={id:'e'.repeat(32),operation_class:'search',phase:'returned_evidence',path_kind:'returned_citation_not_traversal',occurred_at:1000,expires_at:1010,node_ids:[m,c],edges:[{...edge,evidence_binding:'f'.repeat(64)}],mutation_committed:false,retrieval_path:false};
const batch={version:'graph-subscription-v1',events:[event,event],evidence_paths:true,evidence_operations:['search'],evidence_semantics:'returned_citation_not_traversal',retrieval_paths:false,replay_supported:false,history_complete:false,gap:false};
test('observed evidence selects one exact directional recorded citation edge, without inventing traversal',()=>{
 const result=observedEvidence(graph,batch,1001);
 assert.equal(result.length,1);assert.deepEqual(result[0],{id:event.id,occurred_at:1000,expires_at:1010,source:m,target:c,relation:'provenance',basis:'recorded'});
 assert.deepEqual(observedEvidence(graph,null,1001),[]);
 assert.deepEqual(observedEvidence(graph,{...batch,events:[]},1001),[]);
});

test('expired, future, unversioned, overbound, malformed and wrong-route receipts cannot animate',()=>{
 const invalid=[
  {...event,expires_at:1001}, {...event,occurred_at:1002}, {...event,expires_at:Infinity}, {...event,expires_at:1020},
  {...event,id:'raw unbounded identifier'}, {...event,id:null}, {...event,retrieval_path:true}, {...event,mutation_committed:true},
  {...event,operation_class:'search_hybrid'}, {...event,phase:'selected'}, {...event,path_kind:'retrieval'},
  {...event,node_ids:[m,e]}, {...event,edges:[{...event.edges[0],source:c,target:m}]},
  {...event,edges:[{...event.edges[0],target:b}]}, {...event,edges:[{...event.edges[0],basis:'computed_on_request'}]},
  {...event,edges:[{...event.edges[0],evidence_binding:'bad'}]}, {...event,edges:[event.edges[0],event.edges[0]]}
 ];
 for(const bad of invalid)assert.deepEqual(observedEvidence(graph,{...batch,events:[bad]},1001),[],JSON.stringify(bad));
 for(const bad of [{...batch,version:'unknown'},{...batch,retrieval_paths:true},{...batch,evidence_paths:false},{...batch,events:Array(17).fill(event)}])assert.deepEqual(observedEvidence(graph,bad,1001),[]);
 assert.deepEqual(observedEvidence({...graph,nodes:graph.nodes.filter(n=>n.id!==c)},batch,1001),[]);
 assert.deepEqual(observedEvidence(graph,batch,NaN),[]);
});
