export const LIBRARY_FACET_KEYS=Object.freeze(['lifecycle_status','provenance_status','stale_status','conflict_status']);
export const emptyLibraryFacets=()=>Object.fromEntries(LIBRARY_FACET_KEYS.map(key=>[key,'']));
const text=value=>typeof value==='string'?value.slice(0,200):'';
export function libraryStart(intent,saved={}){
 const blank={query:'',category:'',provenance:'',facet:emptyLibraryFacets(),origin:null};
 if(intent?.source==='lifecycle'){
  const facet=intent.facet,valid=facet&&LIBRARY_FACET_KEYS.includes(facet.key)&&typeof facet.state==='string'&&facet.state.length>0&&facet.state.length<=200;
  if(!intent.general&&valid)return {...blank,facet:{...blank.facet,[facet.key]:facet.state},origin:{source:'lifecycle',facet:{key:facet.key,state:facet.state},reportedCount:Number.isSafeInteger(intent.reportedCount)&&intent.reportedCount>=0?intent.reportedCount:null}};
  return {...blank,origin:{source:'lifecycle',general:true,unsupported:!intent.general}};
 }
 if(intent?.source==='search'){
  if(intent.general)return {...blank,origin:{source:'search',general:true}};
  if(typeof intent.query==='string'&&intent.query.trim().length<=200){const query=intent.query.trim();return {...blank,query,origin:{source:'search',query}}}
  return {...blank,origin:{source:'search',unsupported:true}};
 }
 return {...blank,query:text(saved.query),category:text(saved.category),provenance:text(saved.provenance),facet:Object.fromEntries(LIBRARY_FACET_KEYS.map(key=>[key,text(saved.facet?.[key])])),origin:saved.origin||null};
}
export function matchesLibraryOrigin(origin,filters){
 if(!origin||origin.unsupported||filters.category||filters.provenance)return false;
 if(origin.source==='lifecycle'&&origin.facet)return !filters.query&&LIBRARY_FACET_KEYS.every(key=>filters[key]===(key===origin.facet.key?origin.facet.state:''));
 return filters.query===(origin.source==='search'&&!origin.general?origin.query:'')&&LIBRARY_FACET_KEYS.every(key=>!filters[key]);
}
