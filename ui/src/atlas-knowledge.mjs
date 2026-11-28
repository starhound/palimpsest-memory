import {opaqueNode} from './whole-atlas.mjs';
import{GRAPH_DATA_BUDGET,utf8JsonBytes}from'./graph-data-budget.mjs';

const REPOSITORIES=new Set(['github','gitlab','local_git','local-git','git']);
const SOURCE_FIELDS=new Set(['id','source_id','type','provider','state','label','document_count']);
const DOCUMENT_FIELDS=new Set(['id','source_id','type','provider','document_id','path','label','revision','revision_id']);
const MEMORY_FIELDS=new Set(['id','type','memory_id','label']);
const EDGE_FIELDS=new Set(['source','target','type']);
const exactKeys=(value,fields)=>value&&typeof value==='object'&&!Array.isArray(value)&&Object.keys(value).every(key=>fields.has(key));
const boundedString=(value,max)=>typeof value==='string'&&value.length<=max;
export function knowledgePreviewStatus(available,knowledge){
 if(!available)return {state:'unavailable',title:'Source layer unavailable',message:'No source preview status is available for this snapshot.',omitted:'Omitted total not reported.'};
 if(knowledge?.truncated===true)return {state:'truncated',title:'Preview may be limited',message:'The source layer reports truncation.',omitted:'Omitted total not reported · no count shown.'};
 if(knowledge?.truncated===false)return {state:'complete',title:'Source layer reports no truncation',message:'This response explicitly reports a complete source preview.',omitted:'No omitted count was supplied.'};
 return {state:'unknown',title:'Preview completeness not reported',message:'This response does not report whether the preview is complete.',omitted:'Omitted total not reported · no count shown.'};
}
export async function mergeAtlasKnowledge(base,layer){
 if(!base?.scope||!Array.isArray(layer?.nodes)||!Array.isArray(layer?.edges)||layer.nodes.length>2000||layer.edges.length>6000)throw new Error('Knowledge graph exceeds its display budget');
 const nodes=[...base.nodes],edges=[...base.edges],mapped=new Map(),seen=new Set(),memory=new Map(base.nodes.filter(n=>n.type==='memory').map(n=>[n.memory_id,n]));
 for(const raw of layer.nodes){
  const fields=raw?.type==='source'?SOURCE_FIELDS:raw?.type==='document'?DOCUMENT_FIELDS:raw?.type==='memory'?MEMORY_FIELDS:null;
  if(!raw||!fields||!exactKeys(raw,fields)||typeof raw.id!=='string'||!raw.id||raw.id.length>128||seen.has(raw.id))throw new Error('Invalid knowledge graph point');
  seen.add(raw.id);
  if(raw.type==='memory'){
   if(raw.label!==undefined&&!boundedString(raw.label,320))throw new Error('Invalid knowledge graph memory label');
   if(memory.has(raw.id))mapped.set(raw.id,memory.get(raw.id).id);continue;
  }
  if(!boundedString(raw.label,160)||!raw.label||!boundedString(raw.source_id||raw.id,128)||
     raw.type==='document'&&(!boundedString(raw.path,512)||!raw.path)||
     raw.provider!==undefined&&!boundedString(raw.provider,64)||raw.state!==undefined&&!boundedString(raw.state,64)||
     raw.revision!==undefined&&!boundedString(raw.revision,256)||raw.revision_id!=null&&!/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(raw.revision_id))throw new Error('Invalid knowledge graph label or document path');
  const type=raw.type==='source'?(REPOSITORIES.has(raw.provider)?'repository':'source'):'document';
  const id=await opaqueNode(base.scope.namespace,base.scope.workspace,type,raw.id),hash=id.slice(id.indexOf(':')+1),u=parseInt(hash.slice(0,8),16)/4294967296,v=parseInt(hash.slice(8,16),16)/4294967296,z=1-2*v,r=Math.sqrt(Math.max(0,1-z*z)),a=u*Math.PI*2,radius=type==='document'?390:450;
  mapped.set(raw.id,id);nodes.push({id,type,label:raw.label,path:raw.type==='document'?raw.path:undefined,state:raw.state,source_id:raw.source_id||(raw.type==='source'?raw.id:undefined),document_id:raw.type==='document'?raw.id:undefined,provider:raw.provider,revision:raw.revision,revision_id:raw.revision_id,x:Math.cos(a)*r*radius,y:Math.sin(a)*r*radius,z:z*radius});
 }
 for(const edge of layer.edges){
  if(!exactKeys(edge,EDGE_FIELDS)||!seen.has(edge.source)||!seen.has(edge.target)||!['contains','supports'].includes(edge.type))throw new Error('Invalid recorded knowledge link');
  if(mapped.has(edge.source)&&mapped.has(edge.target))edges.push({source:mapped.get(edge.source),target:mapped.get(edge.target),relation:edge.type==='supports'?'source_support':'source_contains',basis:'recorded'});
 }
 if(nodes.length>20000||edges.length>60000)throw new Error('Combined graph exceeds its display budget');
 let result={...base,nodes,edges,knowledge:{points:nodes.length-base.nodes.length,truncated:typeof layer.truncated==='boolean'?layer.truncated:null}};
 for(let attempt=0;attempt<3;attempt++){
  const graphDataBytes=utf8JsonBytes(result);
  if(graphDataBytes>GRAPH_DATA_BUDGET.wholeAtlasBytes)throw new Error('Combined graph exceeds its UTF-8 byte budget');
  if(result.graph_data_bytes===graphDataBytes)return result;
  result={...result,graph_data_bytes:graphDataBytes};
 }
 throw new Error('Combined graph byte accounting did not stabilize');
}
