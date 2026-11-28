// Whole authorized stored inventory; layout never grants evidence authority.
import{GRAPH_DATA_BUDGET,GRAPH_DATA_BUDGET_VERSION,utf8JsonBytes}from'./graph-data-budget.mjs';
export const ATLAS_LIMITS=Object.freeze({
 memories:GRAPH_DATA_BUDGET.wholeAtlasMemories,nodes:GRAPH_DATA_BUDGET.wholeAtlasNodes,
 edges:GRAPH_DATA_BUDGET.wholeAtlasEdges,requests:100,graphDataBytes:GRAPH_DATA_BUDGET.wholeAtlasBytes,
});
const INVENTORY_FIELDS=new Set(['id','content','category','status','created_at','t_valid','t_invalid',
 'provenance_status','stale_status','visibility','confidence','trust','parent_id','superseded_by',
 'conflict_status','memory_type','vector_revision','provenance_complete','provenance_version',
 'filtered_reason','source_revision_state','entities']);
const ENTITY_FIELDS=new Set(['name','type']);
const boundedString=(value,max)=>typeof value==='string'&&value.length<=max;
const optionalText=(row,key,max)=>row[key]===undefined||row[key]===null||boundedString(row[key],max);
const optionalScalar=(row,key)=>row[key]===undefined||row[key]===null||typeof row[key]==='string'&&row[key].length<=64||typeof row[key]==='number'&&Number.isFinite(row[key]);
const check=signal=>{if(signal?.aborted)throw new DOMException('Atlas request cancelled','AbortError')};
export async function opaqueNode(namespace,workspace,type,ident){
 const ascii=JSON.stringify([namespace,workspace,type,ident]).replace(/[\u007f-\uffff]/g,c=>'\\u'+c.charCodeAt(0).toString(16).padStart(4,'0'));
 const bytes=await crypto.subtle.digest('SHA-256',new TextEncoder().encode(ascii));return type+':'+Array.from(new Uint8Array(bytes),b=>b.toString(16).padStart(2,'0')).join('');
}
function position(id,type){
 const h=id.slice(id.indexOf(':')+1),u=parseInt(h.slice(0,8),16)/4294967296,v=parseInt(h.slice(8,16),16)/4294967296,w=parseInt(h.slice(16,24),16)/4294967296;
 const z=1-2*v,radial=Math.sqrt(Math.max(0,1-z*z)),angle=u*Math.PI*2,radius=type==='memory'?100+w*150:type==='entity'?310+w*50:500;
 return{x:Math.cos(angle)*radial*radius,y:Math.sin(angle)*radial*radius,z:z*radius};
}
export async function loadWholeAtlas(api,signal,onProgress=()=>{},options={}){
 check(signal);const overview=await api('overview',{refresh:true},{signal});check(signal);
 const {namespace,workspace}=overview?.health||{};if(!boundedString(namespace,GRAPH_DATA_BUDGET.wholeAtlasScopeChars)||!namespace||!boundedString(workspace,GRAPH_DATA_BUDGET.wholeAtlasScopeChars)||!workspace)throw new Error('Atlas scope unavailable');
 const scope={namespace,workspace},nodes=new Map(),edges=[],seen=new Set();let snapshot=null,total=null,stamp=null,entityLinks=0,nodeBytes=0,edgeBytes=0,graphDataBytes=0;
 const yieldControl=options.yieldControl||(()=>new Promise(resolve=>setTimeout(resolve,0)));
 const graph=complete=>({version:'whole-atlas-v1',nodes:[...nodes.values()],edges:[...edges],memories:seen.size,expected_memories:total,snapshot,sampled_at:stamp,scope,complete,graph_data_budget:GRAPH_DATA_BUDGET_VERSION,graph_data_bytes:graphDataBytes,...(typeof overview?.health?.collection_activity_enabled==='boolean'?{streaming_available:overview.health.collection_activity_enabled}:{}),semantics:'authorized active stored inventory; progressive sample until complete; no truth promotion'});
 for(let page=1;page<=ATLAS_LIMITS.requests;page++){
  check(signal);const p=await api('memories',{page,page_size:100},{signal});check(signal);
  if(!p||!Array.isArray(p.items)||p.items.length>100||!Number.isInteger(p.total)||p.total<0||p.total>ATLAS_LIMITS.memories||p.page!==page||p.page_size!==100||p.pages!==Math.ceil(p.total/100)||!boundedString(p.snapshot,GRAPH_DATA_BUDGET.wholeAtlasSnapshotChars))throw new Error('Incomplete or oversized atlas inventory');
  if(snapshot===null){snapshot=p.snapshot;total=p.total;stamp=p.sampled_at;if(stamp!==undefined&&stamp!==null&&!boundedString(stamp,GRAPH_DATA_BUDGET.wholeAtlasSampledAtChars))throw new Error('Atlas metadata exceeds its field budget');
   const envelope={version:'whole-atlas-v1',nodes:[],edges:[],memories:ATLAS_LIMITS.memories,expected_memories:total,snapshot,sampled_at:stamp,scope,complete:true,graph_data_budget:GRAPH_DATA_BUDGET_VERSION,graph_data_bytes:ATLAS_LIMITS.graphDataBytes,...(typeof overview?.health?.collection_activity_enabled==='boolean'?{streaming_available:overview.health.collection_activity_enabled}:{}),semantics:'authorized active stored inventory; progressive sample until complete; no truth promotion'};
   graphDataBytes=utf8JsonBytes(envelope);
  }else if(p.snapshot!==snapshot||p.total!==total){const e=new Error('Collection changed while loading; refresh for one consistent chart');e.code='collection_changed';throw e}
  for(let offset=0;offset<p.items.length;offset+=24){
   check(signal);
   const inputGroup=p.items.slice(offset,offset+24),groupIds=new Set();let nextEntityLinks=entityLinks;
   for(const row of inputGroup){
    if(!row||typeof row!=='object'||Object.keys(row).some(key=>!INVENTORY_FIELDS.has(key))||typeof row.id!=='string'||!row.id||row.id.length>128||seen.has(row.id)||groupIds.has(row.id)||row.status!=='active'||typeof row.content!=='string'||row.content.length>1000000||!Array.isArray(row.entities)||row.entities.length>100)throw new Error('Invalid atlas inventory record');
    if(row.category!==undefined&&row.category!==null&&!boundedString(row.category,GRAPH_DATA_BUDGET.wholeAtlasCategoryChars))throw new Error('Atlas metadata exceeds its field budget');
    if(row.provenance_status!==undefined&&row.provenance_status!==null&&!boundedString(row.provenance_status,GRAPH_DATA_BUDGET.wholeAtlasProvenanceChars))throw new Error('Atlas metadata exceeds its field budget');
    if(!['created_at','t_valid','t_invalid','visibility','stale_status','conflict_status','memory_type','provenance_version','source_revision_state'].every(key=>optionalText(row,key,64))||
      !['parent_id','superseded_by','vector_revision'].every(key=>optionalText(row,key,128))||
      !optionalText(row,'filtered_reason',128)||!optionalScalar(row,'confidence')||!optionalScalar(row,'trust')||
      row.provenance_complete!==undefined&&row.provenance_complete!==null&&![true,false,0,1,'true','false','0','1'].includes(row.provenance_complete))throw new Error('Atlas metadata exceeds its field budget');
    groupIds.add(row.id);nextEntityLinks+=row.entities.length;
    for(const raw of row.entities){
     if(typeof raw==='string'){if(!boundedString(raw,GRAPH_DATA_BUDGET.wholeAtlasEntityLabelChars)||!raw)throw new Error('Invalid recorded entity')}
     else if(!raw||typeof raw!=='object'||Object.keys(raw).some(key=>!ENTITY_FIELDS.has(key))||!boundedString(raw.name,GRAPH_DATA_BUDGET.wholeAtlasEntityLabelChars)||!raw.name||(raw.type!==undefined&&!boundedString(raw.type,64)))throw new Error('Invalid recorded entity');
    }
   }
   if(nextEntityLinks+2*(seen.size+inputGroup.length)>ATLAS_LIMITS.edges)throw new Error('Atlas link budget reached');
   const group=await Promise.all(inputGroup.map(async row=>{
    const mid=await opaqueNode(namespace,workspace,'memory',row.id),cid=await opaqueNode(namespace,workspace,'citation',row.id),linked=[];
    for(const raw of row.entities){const name=typeof raw==='string'?raw:raw.name;linked.push({id:await opaqueNode(namespace,workspace,'entity',name),label:name,type:'entity'})}
    const digest=await crypto.subtle.digest('SHA-256',new TextEncoder().encode(row.content)),content_sha256=Array.from(new Uint8Array(digest),b=>b.toString(16).padStart(2,'0')).join('');
    return{memory:{id:mid,type:'memory',memory_id:row.id,content_sha256,label:[...row.content.slice(0,320)].slice(0,GRAPH_DATA_BUDGET.wholeAtlasLabelChars).join(''),status:row.status,provenance:row.provenance_status||'unknown',category:typeof row.category==='string'?row.category:'unknown'},citation:{id:cid,type:'citation',label:'Stored provenance record',memory_id:row.id},linked};
   }));check(signal);
   const stagedNodes=new Map(),stagedEdges=[];
   for(const{memory,citation,linked}of group){for(const n of [memory,citation,...linked])if(!nodes.has(n.id)&&!stagedNodes.has(n.id)){const positioned={...n,...position(n.id,n.type)};stagedNodes.set(n.id,positioned)}stagedEdges.push({source:memory.id,target:citation.id,relation:'stored_provenance_record',basis:'recorded'});for(const entity of linked)stagedEdges.push({source:memory.id,target:entity.id,relation:'tagged_entity',basis:'recorded'})}
   if(nodes.size+stagedNodes.size>ATLAS_LIMITS.nodes||edges.length+stagedEdges.length>ATLAS_LIMITS.edges)throw new Error('Atlas geometry budget reached; chart withdrawn');
   let addedNodeBytes=0,addedEdgeBytes=0,nodeIndex=nodes.size,edgeIndex=edges.length;
   for(const node of stagedNodes.values()){addedNodeBytes+=utf8JsonBytes(node)+(nodeIndex++?1:0)}
   for(const edge of stagedEdges){addedEdgeBytes+=utf8JsonBytes(edge)+(edgeIndex++?1:0)}
   const nextGraphDataBytes=graphDataBytes+addedNodeBytes+addedEdgeBytes;
   if(nextGraphDataBytes>ATLAS_LIMITS.graphDataBytes)throw new Error('Atlas graph data byte budget exceeded; chart withdrawn');
   for(const[id,node]of stagedNodes)nodes.set(id,node);edges.push(...stagedEdges);
   for(const row of inputGroup)seen.add(row.id);entityLinks=nextEntityLinks;nodeBytes+=addedNodeBytes;edgeBytes+=addedEdgeBytes;graphDataBytes=nextGraphDataBytes;
   onProgress({loaded:seen.size,total,data_bytes:graphDataBytes,node_bytes:nodeBytes,edge_bytes:edgeBytes});if(options.onChunk)await options.onChunk(graph(false));await yieldControl();check(signal);
  }
  if(seen.size===total)break;if(!p.items.length||page>=p.pages)throw new Error('Incomplete atlas inventory');
 }
 if(seen.size!==total)throw new Error('Atlas collection budget reached; chart withdrawn');
 const finalScope=await api('overview',{},{signal});check(signal);if(finalScope?.health?.namespace!==namespace||finalScope?.health?.workspace!==workspace)throw new Error('Collection scope changed during load');
 const result=graph(true);result.nodes.sort((a,b)=>a.type.localeCompare(b.type)||a.id.localeCompare(b.id));return result;
}
export function project3D(n,camera,width,height){
 const cy=Math.cos(camera.yaw),sy=Math.sin(camera.yaw),cp=Math.cos(camera.pitch),sp=Math.sin(camera.pitch),x=n.x*cy+n.z*sy,z=-n.x*sy+n.z*cy,y=n.y*cp-z*sp,depth=n.y*sp+z*cp;
 const distance=1400,scale=Math.min(width,height)/1100*camera.zoom*distance/(distance+depth);return{x:width/2+x*scale+camera.panX,y:height/2+y*scale+camera.panY,depth,scale};
}

// Caps retained decoded payload, not browser/network-owned heap.
export async function readAtlasResponse(response){
 const cap=GRAPH_DATA_BUDGET.wholeAtlasResponseBytes,reader=response.body?.getReader();let complete=false;
 try{
  if(!response.ok){const e=new Error('Collection request unavailable');e.status=response.status;throw e}
  if(!reader)throw new Error('Collection response unavailable');
  const length=response.headers.get('content-length');if(length!==null&&/^\d+$/.test(length)&&Number(length)>cap)throw new Error('Collection response byte budget exceeded');
  const bytes=new Uint8Array(cap);let total=0;
  while(true){const{done,value}=await reader.read();if(done){complete=true;break}if(value.byteLength>cap-total)throw new Error('Collection response byte budget exceeded');bytes.set(value,total);total+=value.byteLength}
  try{return JSON.parse(new TextDecoder('utf-8',{fatal:true}).decode(bytes.subarray(0,total)))}catch{throw new Error('Invalid collection response')}
 }finally{if(reader&&!complete)try{await reader.cancel()}catch{}reader?.releaseLock()}
}
