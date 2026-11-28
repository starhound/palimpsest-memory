export const ATLAS_LENS_FIELDS = Object.freeze({
  type: 'Record type',
  category: 'Record category',
  provenance: 'Provenance',
  provider: 'Source provider',
  project: 'Project',
  lifecycle: 'Lifecycle / source state',
});
export const ATLAS_LENS_STEP = 12;
export const ATLAS_LENS_MEMBER_LIMIT = 48;
const compare = (a,b)=>a<b?-1:a>b?1:0;

function valueFor(node,field){
  if(field==='type')return node.type;
  if(field==='category')return node.category;
  if(field==='provenance')return node.provenance;
  if(field==='provider')return node.provider;
  if(field==='project')return node.project??node.project_name;
  if(field==='lifecycle')return node.lifecycle?.status??node.lifecycle_status??node.status??node.state;
  return undefined;
}

// Groups only exact fields already present on the authorized inventory graph.
// Missing values stay explicit and scoped by node type; labels are not keys.
export function atlasMetadataGroups(nodes,field='type'){
 if(!ATLAS_LENS_FIELDS[field]||!Array.isArray(nodes))return [];
 const groups=new Map();
 for(const node of nodes){
  if(!node||typeof node.id!=='string'||typeof node.type!=='string')continue;
  const raw=valueFor(node,field),missing=typeof raw!=='string'||!raw.trim();
  const value=missing?null:raw,key=JSON.stringify([field,node.type,value]);
  let group=groups.get(key);
  if(!group){group={id:key,field,nodeType:node.type,value,label:field==='type'?node.type:`${node.type} · ${ATLAS_LENS_FIELDS[field].toLowerCase()}: ${missing?'Not reported':value.slice(0,160)}`,memberIds:[]};groups.set(key,group)}
  group.memberIds.push(node.id);
 }
 return [...groups.values()].map(group=>({...group,memberIds:group.memberIds.sort(compare),count:group.memberIds.length})).sort((a,b)=>compare(a.label,b.label)||compare(a.id,b.id));
}

export function visibleLensMembers(group,count=ATLAS_LENS_STEP,start=0){
 if(!group||!Array.isArray(group.memberIds)||!Number.isFinite(count))return [];
 const offset=Number.isSafeInteger(start)?Math.max(0,Math.min(group.memberIds.length, start)):0;
 return group.memberIds.slice(offset,offset+Math.max(0,Math.min(ATLAS_LENS_MEMBER_LIMIT,Math.floor(count))));
}
