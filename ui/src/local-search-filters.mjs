import {lifecycleLabels} from './lifecycle-model.mjs';

export const LOCAL_SEARCH_FILTERS=Object.freeze([
 {key:'category',label:'Category',kind:'category'},
 {key:'stale_status',label:'Freshness',kind:'lifecycle'},
 {key:'provenance_status',label:'Provenance',kind:'lifecycle'},
]);
export const ANY_LOCAL_FILTER='';
export const UNREPORTED_LOCAL_FILTER='unreported';

function returnedValue(row,field) {
 const raw=row?.[field.key];
 if(field.kind==='lifecycle'){
  const safe=lifecycleLabels(row).find(item=>item.key===field.key);
  return safe?.state==='unknown'?null:{token:`value:${encodeURIComponent(raw)}`,label:safe.label};
 }
 if(typeof raw!=='string'||!raw.trim()||raw.length>120)return null;
 return {token:`value:${encodeURIComponent(raw)}`,label:raw};
}

export function localSearchFilterOptions(results,field) {
 const options=new Map();let hasUnreported=false;
 for(const row of results){
  const value=returnedValue(row,field);
  if(value)options.set(value.token,value.label);
  else hasUnreported=true;
 }
 return [
  ...[...options].map(([value,label])=>({value,label})),
  ...(hasUnreported?[{value:UNREPORTED_LOCAL_FILTER,label:'Not reported or unsupported'}]:[]),
 ];
}

export function localSearchResultMatches(row,filters) {
 return LOCAL_SEARCH_FILTERS.every(field=>{
  const selected=filters?.[field.key]||ANY_LOCAL_FILTER;
  if(selected===ANY_LOCAL_FILTER)return true;
  const value=returnedValue(row,field);
  if(selected===UNREPORTED_LOCAL_FILTER)return value===null;
  return value?.token===selected;
 });
}

export function visibleLocalSearchIndexes(results,filters) {
 return results.flatMap((row,index)=>localSearchResultMatches(row,filters)?[index]:[]);
}

export function emptyLocalSearchFilters() {
 return Object.fromEntries(LOCAL_SEARCH_FILTERS.map(field=>[field.key,ANY_LOCAL_FILTER]));
}

export function hasLocalSearchFilters(filters) {
 return LOCAL_SEARCH_FILTERS.some(field=>filters?.[field.key]!==undefined&&filters[field.key]!==ANY_LOCAL_FILTER);
}
