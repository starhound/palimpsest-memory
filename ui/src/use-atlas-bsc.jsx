import {useEffect,useRef,useState} from 'react';
import {buildBscSpace} from './atlas-bsc-space.mjs';
import{GRAPH_DATA_BUDGET}from'./graph-data-budget.mjs';

export const BSC_DISPLAY_LIMIT=GRAPH_DATA_BUDGET.bscVectors;
const VECTOR_HEX=new RegExp(`^[a-f0-9]{${GRAPH_DATA_BUDGET.bscVectorHexChars}}$`);
export function useAtlasBsc(graph,enabled,api,authError){
 const [state,setState]=useState({status:'idle',space:null,loaded:0,error:''}),[retry,setRetry]=useState(0);
 const onAuth=useRef(authError);onAuth.current=authError;
 useEffect(()=>{
  const controller=new AbortController();let current=true;
  setState({graph,status:enabled?'loading':'idle',space:null,loaded:0,error:'',statusByMemoryId:new Map()});
  if(!enabled||!graph?.complete||graph.revalidating)return()=>{current=false;controller.abort()};
  const memories=graph.nodes.filter(n=>n.type==='memory').sort((a,b)=>a.id.localeCompare(b.id)).slice(0,BSC_DISPLAY_LIMIT);
  (async()=>{
    const items=[];let vectorHexBytes=0;
   for(let offset=0;offset<memories.length;offset+=8){
    const batch=memories.slice(offset,offset+8);
    const response=await api('atlas-representations',{snapshot:graph.snapshot,fact_ids:batch.map(n=>n.memory_id)},{signal:controller.signal});
    if(!current||controller.signal.aborted)return;
    if(response?.version!=='atlas-representations-v1'||response.encoding!=='bsc-encode-text-v1'||response.dimensions!==8192||response.basis!=='derived_from_current_authorized_content'||response.retrieval_used!==false||!Array.isArray(response.items)||response.items.length!==batch.length)throw new Error('Engine representation response does not match this view');
    const wanted=new Set(batch.map(n=>n.memory_id));
    for(const row of response.items){
     if(!wanted.delete(row?.memory_id))throw new Error('Engine representation identity mismatch');
     if(row?.status==='encoded'){
      if(Object.keys(row).some(key=>!['memory_id','content_sha256','status','vector_hex'].includes(key))||typeof row.vector_hex!=='string'||!VECTOR_HEX.test(row.vector_hex))throw new Error('Engine representation data is outside its budget');
      vectorHexBytes+=row.vector_hex.length;if(vectorHexBytes>GRAPH_DATA_BUDGET.bscVectors*GRAPH_DATA_BUDGET.bscVectorHexChars)throw new Error('Engine representation data is outside its budget');
     }else if(!['source_limit','empty','batch_limit','unavailable'].includes(row?.status)||Object.keys(row).some(key=>!['memory_id','content_sha256','status'].includes(key)))throw new Error('Engine representation data is outside its budget');
     items.push(row);
    }
    if(wanted.size)throw new Error('Engine representation batch is incomplete');
    setState({graph,status:'loading',space:null,loaded:items.length,error:'',statusByMemoryId:new Map(items.map(item=>[item.memory_id,item.status]))});
    await new Promise(resolve=>setTimeout(resolve,0));
   }
   const space=buildBscSpace(graph,items);
   if(current&&!controller.signal.aborted)setState({graph,status:'ready',space,loaded:items.length,error:'',statusByMemoryId:new Map(items.map(item=>[item.memory_id,item.status]))});
  })().catch(error=>{if(current&&error.name!=='AbortError'){setState({graph,status:'error',space:null,loaded:0,error:'Engine representations unavailable. Refresh the collection or retry.',statusByMemoryId:new Map()});if(error.status===401)onAuth.current(error)}});
  return()=>{current=false;controller.abort()};
 },[graph,enabled,api,retry]);
 // During invalidation render no previous snapshot's representation or labels.
 const active=enabled&&graph?.complete&&!graph.revalidating&&state.graph===graph;
 return {...(active?state:{status:enabled?'loading':'idle',space:null,loaded:0,error:'',statusByMemoryId:new Map()}),retry:()=>setRetry(n=>n+1)};
}
