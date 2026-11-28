import {snapshotTime} from './workspace-navigation.mjs';
export const COUNT_GROUPS=Object.freeze({
 provenance:{verified:'Reviewed source provenance',legacy:'Legacy / unverified',imported:'Imported',unverifiable:'Unverifiable',superseded:'Superseded',unknown:'Unknown'},
 stale:{current:'Policy-current',revalidated:'Revalidated',superseded:'Superseded source state',unverifiable:'Unverifiable source state',unknown:'Unknown source state'},
 conflicts:{none:'No conflict label',unresolved:'Unresolved conflict labels',resolved:'Resolved conflict labels'},
 evidence:{trust_events:'Trust events',rehearsal_events:'Rehearsal events',learning_events:'Learning events'},
});
export const ACTIVE_FACETS=Object.freeze({lifecycle_status:'Lifecycle state',provenance_status:'Provenance',stale_status:'Freshness',conflict_status:'Conflict'});
export const countFor=(record,key)=>Number.isSafeInteger(record?.[key])&&record[key]>=0?record[key]:null;
export function reconcileLifecycleCounts(lifecycleCounts,inventory){
 const snapshotTotal=countFor(lifecycleCounts,'all'),currentTotal=countFor(inventory,'total_active');
 return {snapshotTotal,currentTotal,difference:snapshotTotal===null||currentTotal===null?null:currentTotal-snapshotTotal};
}
export const labelFor=value=>String(value).replaceAll('_',' ').replace(/\b\w/g,letter=>letter.toUpperCase());
export function countGroup(values,labels={}){
 const record=values&&typeof values==='object'&&!Array.isArray(values)?values:{};
 const keys=[...new Set([...Object.keys(labels),...Object.keys(record).filter(key=>key.length<=200).slice(0,100)])];
 const rows=keys.map(key=>({key,label:labels[key]||labelFor(key),count:countFor(record,key)}));
 const reported=rows.filter(row=>row.count!==null).length;
 return {rows,state:reported===0?'unavailable':reported===rows.length?'complete':'partial'};
}
export function activeFacetGroups(inventory={}){
 inventory=inventory&&typeof inventory==='object'&&!Array.isArray(inventory)?inventory:{};
 const contract=inventory.lifecycle_filter_contract==='active-inventory-exact-v1',total=countFor(inventory,'total_active');
 return Object.entries(ACTIVE_FACETS).map(([key,label])=>{
  const values=inventory.by_lifecycle?.[key],group=countGroup(values);
  const complete=contract&&total!==null&&group.state==='complete'&&group.rows.reduce((sum,row)=>sum+row.count,0)===total;
  return {key,label,rows:group.rows.map(row=>({...row,drillable:complete&&row.key.length>0&&row.key.length<=200})),supported:complete};
 });
}
export function maintenanceActiveFacets(kind,groups=[]){
 const definition={
  provenance:{key:'provenance_status',states:['legacy']},
  conflict:{key:'conflict_status',states:['unresolved']},
  stale:{key:'stale_status',states:null},
 }[kind];
 if(!definition||!Array.isArray(groups))return [];
 const group=groups.find(item=>item?.key===definition.key);
 if(!group?.supported||!Array.isArray(group.rows))return [];
 return group.rows.filter(row=>row?.drillable===true&&
  (definition.states?definition.states.includes(row.key):!['current','revalidated'].includes(row.key)))
  .map(row=>({key:group.key,state:row.key,count:row.count}));
}
export function lifecycleTimestamp(value,refreshing=false){const time=snapshotTime(value);return {...time,available:time.iso!==null,label:time.iso?'Last successful lifecycle snapshot':'Lifecycle snapshot time unavailable',refreshing:refreshing===true};}
