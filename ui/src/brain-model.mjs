// Presentation only: coordinates, distance and clusters never establish evidence.
import{GRAPH_DATA_BUDGET,utf8JsonBytes}from'./graph-data-budget.mjs';
export const TYPES = ['memory', 'entity', 'citation', 'experimental_bsc'];
export const TYPE_LABELS = {memory:'Memories', entity:'Entities', citation:'Citations', experimental_bsc:'BSC representations'};
export const LAYOUT_DEADLINE=Symbol('layout-deadline');
export const VIEW_LIMITS = Object.freeze({nodes:GRAPH_DATA_BUDGET.querySvgNodes, edges:GRAPH_DATA_BUDGET.querySvgEdges, iterations:64, layoutMs:GRAPH_DATA_BUDGET.queryLayoutMs, tableNodes:GRAPH_DATA_BUDGET.queryTableNodes, tableEdges:GRAPH_DATA_BUDGET.queryTableEdges});
const GRAPH_FIELDS=new Set(['version','nodes','edges','counts','truncated','representations','live_activity','exhaustive','interpretation','overview','neighborhood','activity']);
const NODE_FIELDS={
 memory:new Set(['id','type','memory_id','preview','lifecycle','bsc_status']),
 entity:new Set(['id','type','label']),
 citation:new Set(['id','type','content_sha256']),
 experimental_bsc:new Set(['id','type','encoding','dimensions','vector_hex','content_sha256','basis','retrieval_used']),
};
const EDGE_FIELDS=new Set(['source','target','relation','basis']);
const LIFECYCLE_FIELDS=new Set(['version','status','provenance_status','stale_status','conflict_status']);
const OVERVIEW_FIELDS=new Set(['version','page','has_more','next_page','source_count','shown_memories','omitted_groups','population','omitted_records']);
const NEIGHBORHOOD_FIELDS=new Set(['version','anchor','node_limit','edge_limit','source_nodes','source_edges','source_truncated','omitted_nodes','omitted_edges','status']);
const ACTIVITY_FIELDS=new Set(['version','retention','stream','events']);
const ACTIVITY_EVENT_FIELDS=new Set(['id','operation_class','phase','occurred_at','expires_at','node_ids','mutation_committed','retrieval_path']);
const QUERY_VECTOR_HEX=new RegExp(`^[a-f0-9]{${GRAPH_DATA_BUDGET.queryVectorHexChars}}$`);
const exactKeys=(value,allowed)=>value&&typeof value==='object'&&!Array.isArray(value)&&Object.keys(value).every(key=>allowed.has(key));
export function validateGraph(value) {
  if (!value || value.version !== 'brain-map-v1' || !Array.isArray(value.nodes) || !Array.isArray(value.edges) ||
      value.nodes.length > VIEW_LIMITS.tableNodes || value.edges.length > VIEW_LIMITS.tableEdges ||
      value.counts?.nodes !== value.nodes.length || value.counts?.edges !== value.edges.length ||
      !exactKeys(value,GRAPH_FIELDS)||!exactKeys(value.counts,new Set(['nodes','edges']))||
      typeof value.truncated !== 'boolean' || value.live_activity !== false || value.exhaustive !== false) throw new Error('Unsupported or incomplete graph response. No map displayed.');
  if(value.representations!==undefined&&(!exactKeys(value.representations,new Set(['experimental_bsc','source_max_bytes']))||
     !['unavailable','computed_on_request'].includes(value.representations.experimental_bsc)||
     (value.representations.source_max_bytes!==undefined&&value.representations.source_max_bytes!==1024)))throw new Error('Invalid graph representation metadata.');
  if(value.interpretation!==undefined&&(!boundedText(value.interpretation,256)))throw new Error('Invalid graph interpretation metadata.');
  if(value.overview!==undefined){const o=value.overview;if(!exactKeys(o,OVERVIEW_FIELDS)||o.version!=='brain-overview-v1'||
    !Number.isInteger(o.page)||typeof o.has_more!=='boolean'||!(o.next_page===null||Number.isInteger(o.next_page))||
    !Number.isInteger(o.source_count)||!Number.isInteger(o.shown_memories)||!Number.isInteger(o.omitted_groups)||
    o.page<1||o.page>100000||o.source_count<0||o.source_count>20||o.shown_memories<0||o.shown_memories>200||
    o.omitted_groups<0||o.omitted_groups>20||o.population!=='current eligible authorized collection'||!Array.isArray(o.omitted_records)||o.omitted_records.length>20||
    o.omitted_records.some(row=>!exactKeys(row,new Set(['memory_id']))||!boundedText(row.memory_id,128)))throw new Error('Invalid graph overview metadata.');}
  if(value.neighborhood!==undefined){const n=value.neighborhood;if(!exactKeys(n,NEIGHBORHOOD_FIELDS)||n.version!=='server-neighborhood-v1'||
    !(n.anchor===null||boundedText(n.anchor,256))||![n.node_limit,n.edge_limit,n.source_nodes,n.source_edges,n.omitted_nodes,n.omitted_edges].every(Number.isInteger)||
    n.node_limit<1||n.node_limit>VIEW_LIMITS.tableNodes||n.edge_limit<1||n.edge_limit>VIEW_LIMITS.tableEdges||
    [n.source_nodes,n.source_edges,n.omitted_nodes,n.omitted_edges].some(count=>count<0)||
    typeof n.source_truncated!=='boolean'||!['available','unavailable'].includes(n.status))throw new Error('Invalid graph neighborhood metadata.');}
  if(value.activity!==undefined){const a=value.activity;if(!exactKeys(a,ACTIVITY_FIELDS)||a.version!=='graph-activity-v1'||a.retention!=='response_only'||typeof a.stream!=='boolean'||!Array.isArray(a.events)||a.events.length>20||
    a.events.some(e=>!exactKeys(e,ACTIVITY_EVENT_FIELDS)||!boundedText(e.id,64)||!boundedText(e.operation_class,64)||!boundedText(e.phase,64)||
      !Number.isFinite(e.occurred_at)||!Number.isFinite(e.expires_at)||e.expires_at<e.occurred_at||typeof e.mutation_committed!=='boolean'||
      typeof e.retrieval_path!=='boolean'||!Array.isArray(e.node_ids)||e.node_ids.length>VIEW_LIMITS.tableNodes||
      e.node_ids.some(id=>!boundedText(id,256))))throw new Error('Invalid graph activity metadata.');}
  const ids = new Set();
  for (const n of value.nodes) {
    if (!n || !TYPES.includes(n.type)||!exactKeys(n,NODE_FIELDS[n.type])||typeof n.id !== 'string' || n.id.length > 256 || !n.id || ids.has(n.id)) throw new Error('Invalid graph node.');
    ids.add(n.id);
    for (const key of ['preview','label','memory_id']) if (n[key] !== undefined && !boundedText(n[key],512)) throw new Error('Invalid graph label.');
    if(n.content_sha256!==undefined&&n.content_sha256!==null&&!/^[a-f0-9]{64}$/.test(n.content_sha256))throw new Error('Invalid graph content hash.');
    if(n.type==='memory'&&(!n.memory_id||n.memory_id.length>128||n.preview!==undefined&&!boundedText(n.preview,160)))throw new Error('Missing or oversized memory identifier.');
    if(n.type==='entity'&&!boundedText(n.label,160))throw new Error('Invalid graph entity label.');
    if(n.type==='citation'&&n.content_sha256!==null&&!/^[a-f0-9]{64}$/.test(n.content_sha256||''))throw new Error('Invalid graph citation hash.');
    if(n.lifecycle!==undefined&&(!exactKeys(n.lifecycle,LIFECYCLE_FIELDS)||n.lifecycle.version!=='memory-lifecycle-labels-v1'||
      ['status','provenance_status','stale_status','conflict_status'].some(key=>n.lifecycle[key]!==null&&!boundedText(n.lifecycle[key],64))))throw new Error('Invalid graph lifecycle metadata.');
    if(n.bsc_status!==undefined&&n.bsc_status!=='source_limit')throw new Error('Invalid graph representation status.');
    if (n.type === 'experimental_bsc' && (n.dimensions !== 8192 || n.encoding !== 'bsc-encode-text-v1' ||
        typeof n.vector_hex!=='string'||!QUERY_VECTOR_HEX.test(n.vector_hex) || n.retrieval_used !== false || n.basis !== 'computed_on_request'||! /^[a-f0-9]{64}$/.test(n.content_sha256||''))) throw new Error('Unsupported experimental representation.');
  }
  for (const e of value.edges) if (!exactKeys(e,EDGE_FIELDS)||!ids.has(e.source) || !ids.has(e.target) ||
      !['recorded','computed_on_request'].includes(e.basis) || !boundedText(e.relation,100)) throw new Error('Invalid graph edge.');
  if(utf8JsonBytes(value)>GRAPH_DATA_BUDGET.queryGraphBytes)throw new Error('Graph data byte budget exceeded. No map displayed.');
  return value;
}
function boundedText(value,max){return typeof value==='string'&&value.length<=max}
export function label(node) { return node.preview || node.label || (node.type === 'citation' ? (node.content_sha256 ? 'Source fingerprint' : 'Provenance record · no fingerprint') : node.type === 'experimental_bsc' ? 'Binary Spatter Code' : node.type); }
function hash(id) { let h=2166136261;for (const c of id) h=Math.imul(h^c.codePointAt(0),16777619);return h>>>0; }
export function layout(graph, grouped=false, spacious=false) {
  if (graph.nodes.length > VIEW_LIMITS.nodes || graph.edges.length > VIEW_LIMITS.edges) return null;
  // Cooperative CPU-work deadline, not a browser frame/heap or preemption guarantee.
  // Check each bounded pairwise row; never publish partly relaxed coordinates.
  const deadline=performance.now()+VIEW_LIMITS.layoutMs;
  const expired=()=>performance.now()>=deadline;
  if(expired())return LAYOUT_DEADLINE;
  const nodes=[...graph.nodes].sort((a,b)=>a.id.localeCompare(b.id)).map(n=>{
    const h=hash(n.id), angle=(h%6283)/1000, radius=110+(h%150);
    return {...n,x:500+Math.cos(angle)*radius*1.4,y:350+Math.sin(angle)*radius};
  });
  const centers=[[330,265],[690,265],[330,490],[690,490]];
  const byId=new Map(nodes.map(n=>[n.id,n]));
  if(expired())return LAYOUT_DEADLINE;
  for(let step=0;step<(spacious?16:VIEW_LIMITS.iterations);step++) {
    if(expired())return LAYOUT_DEADLINE;
    const forces=nodes.map(n=>{const c=grouped?centers[TYPES.indexOf(n.type)]:[500,350];return {x:(c[0]-n.x)*.015,y:(c[1]-n.y)*.015};});
    if(!spacious)for(let i=0;i<nodes.length;i++){
     if(expired())return LAYOUT_DEADLINE;
     for(let j=i+1;j<nodes.length;j++){
      const a=nodes[i],b=nodes[j],dx=a.x-b.x,dy=a.y-b.y,d2=Math.max(dx*dx+dy*dy,36),d=Math.sqrt(d2),force=Math.min(14,2400/d2);
      forces[i].x+=dx/d*force;forces[i].y+=dy/d*force;forces[j].x-=dx/d*force;forces[j].y-=dy/d*force;
    }
    }
    if(expired())return LAYOUT_DEADLINE;
    const indices=new Map(nodes.map((n,i)=>[n.id,i]));
    for(const e of graph.edges){const a=byId.get(e.source),b=byId.get(e.target);if(!a||!b)continue;const dx=b.x-a.x,dy=b.y-a.y,d=Math.max(1,Math.hypot(dx,dy)),f=(d-140)*(grouped?.002:.015);const ai=indices.get(a.id),bi=indices.get(b.id);forces[ai].x+=dx/d*f;forces[ai].y+=dy/d*f;forces[bi].x-=dx/d*f;forces[bi].y-=dy/d*f;}
    nodes.forEach((n,i)=>{n.x=Math.max(65,Math.min(935,n.x+forces[i].x));n.y=Math.max(85,Math.min(615,n.y+forces[i].y));});
  }
  if(expired())return LAYOUT_DEADLINE;
  if(spacious&&nodes.length){const spread=spreadAtlas(nodes,expired);if(expired()||spread===LAYOUT_DEADLINE||spread.some(n=>!n))return LAYOUT_DEADLINE;return spread}
  return nodes;
}
export function visibleGraph(data, enabled) {
  const nodes=data.nodes.filter(n=>enabled.has(n.type));const ids=new Set(nodes.map(n=>n.id));
  return {...data,nodes,edges:data.edges.filter(e=>ids.has(e.source)&&ids.has(e.target))};
}
export function bitPreview(vectorHex, limit=128) {
  if (!/^[a-f0-9]{2048}$/.test(vectorHex)) return [];
  return [...vectorHex.slice(0,Math.min(128,limit)/4)].flatMap(x=>parseInt(x,16).toString(2).padStart(4,'0').split('').map(Number));
}
export function xorBits(a,b) {
  if(!/^[01]{8}$/.test(a)||!/^[01]{8}$/.test(b)) throw new Error('Use exactly eight binary digits.');
  return [...a].map((x,i)=>x===b[i]?'0':'1').join('');
}

// Presentation clearance only, never evidence or semantic clustering.
function spreadAtlas(nodes,expired){
 const gap=nodes.length<=60?96:nodes.length<=90?80:70,dy=gap*Math.sqrt(3)/2,slots=[];
 for(let row=0,y=60;y<=640;row++,y=60+row*dy){
  for(let x=50+(row%2)*gap/2;x<=950;x+=gap)slots.push({x,y});
 }
 if(slots.length<nodes.length)return LAYOUT_DEADLINE;
 const minX=Math.min(...nodes.map(n=>n.x)),maxX=Math.max(...nodes.map(n=>n.x)),minY=Math.min(...nodes.map(n=>n.y)),maxY=Math.max(...nodes.map(n=>n.y));
 return nodes.map(n=>{
  if(expired())return null;
  const tx=maxX>minX?110+(n.x-minX)/(maxX-minX)*780:500,ty=maxY>minY?110+(n.y-minY)/(maxY-minY)*480:350;
  let best=0,distance=Infinity;
  for(let i=0;i<slots.length;i++){const s=slots[i],d=(s.x-tx)**2+(s.y-ty)**2;if(d<distance){distance=d;best=i}}
  const [point]=slots.splice(best,1);return {...n,...point};
 });
}

export function atlasLabels(nodes,selected=null,bins=[]){
 if(!Array.isArray(nodes)||nodes.length>VIEW_LIMITS.nodes||!Array.isArray(bins)||bins.length>VIEW_LIMITS.nodes)return [];
 const started=performance.now();
 const occupied=[...nodes.map(n=>({left:n.x-26,right:n.x+26,top:n.y-26,bottom:n.y+26})),...bins.map(n=>({left:n.x-34,right:n.x+34,top:n.y-34,bottom:n.y+34}))],placed=[];
 const overlap=(a,b)=>a.left<b.right&&a.right>b.left&&a.top<b.bottom&&a.bottom>b.top;
 const order=[...nodes].sort((a,b)=>(a.id===selected?-1:b.id===selected?1:0)||(a.type==='entity'?0:1)-(b.type==='entity'?0:1)||a.id.localeCompare(b.id));
 for(const n of order){
  if(performance.now()-started>=32)return [];
  if(n.type==='citation'&&n.id!==selected)continue;
  const text=[...label(n)].slice(0,25).join('')+([...label(n)].length>25?'…':''),width=[...text].reduce((sum,c)=>sum+(c.codePointAt(0)>255?16:8),12);
  const options=[{x:n.x,y:n.y+44},{x:n.x,y:n.y-36},{x:n.x+34+width/2,y:n.y+4},{x:n.x-34-width/2,y:n.y+4}];
  for(const point of options){
   const rect={left:point.x-width/2,right:point.x+width/2,top:point.y-14,bottom:point.y+6};
   if(rect.left<15||rect.right>985||rect.top<12||rect.bottom>675||occupied.some(r=>overlap(rect,r))||placed.some(r=>overlap(rect,r)))continue;
   placed.push({id:n.id,text,...point,...rect});break;
  }
 }
 return placed;
}
