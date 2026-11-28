import test from 'node:test';import assert from 'node:assert/strict';
import {COUNT_GROUPS,countGroup,activeFacetGroups,maintenanceActiveFacets,lifecycleTimestamp,reconcileLifecycleCounts} from './src/lifecycle-overview.mjs';
test('stable lifecycle categories preserve zeros and distinguish partial/unavailable/malformed groups',()=>{
 const full=countGroup({trust_events:0,rehearsal_events:2,learning_events:0},COUNT_GROUPS.evidence);assert.equal(full.state,'complete');assert.deepEqual(full.rows.map(row=>row.count),[0,2,0]);
 const partial=countGroup({trust_events:0},COUNT_GROUPS.evidence);assert.equal(partial.state,'partial');assert.equal(partial.rows[0].count,0);assert.equal(partial.rows[1].count,null);
 for(const value of [undefined,null,[],{},'bad',{trust_events:-1,rehearsal_events:'0',learning_events:Infinity}]){const group=countGroup(value,COUNT_GROUPS.evidence);assert.equal(group.state,'unavailable');assert.equal(group.rows.length,3);assert(group.rows.every(row=>row.count===null))}
 assert.equal(countGroup({legacy:2,extra_returned_state:1},COUNT_GROUPS.provenance).rows.find(row=>row.key==='extra_returned_state').count,1);
});
test('exact active filters require affirmative contract and complete count-consistent groups',()=>{
 for(const invalid of [null,undefined,[],false,'invalid'])assert(activeFacetGroups(invalid).every(group=>!group.supported));
 const inventory={total_active:3,lifecycle_filter_contract:'active-inventory-exact-v1',by_lifecycle:{lifecycle_status:{active:3},provenance_status:{legacy:2,verified:1},stale_status:{current:2,unknown:1},conflict_status:{none:3}}};
 const groups=activeFacetGroups(inventory);assert(groups.every(group=>group.supported));assert.deepEqual(groups[1].rows.map(row=>[row.key,row.count,row.drillable]),[['legacy',2,true],['verified',1,true]]);
 for(const sample of [{...inventory,lifecycle_filter_contract:undefined},{...inventory,total_active:undefined},{...inventory,total_active:4}])assert(activeFacetGroups(sample).every(group=>!group.supported&&group.rows.every(row=>!row.drillable)));
 const partial=activeFacetGroups({...inventory,by_lifecycle:{...inventory.by_lifecycle,stale_status:{current:2,unknown:null}}});assert.equal(partial.find(group=>group.key==='stale_status').supported,false);assert.equal(partial.find(group=>group.key==='provenance_status').supported,true);
});
test('maintenance drilldowns map only exact supported active facets and keep stale aggregate boundaries',()=>{
 const inventory={total_active:4,lifecycle_filter_contract:'active-inventory-exact-v1',by_lifecycle:{
  lifecycle_status:{active:4},provenance_status:{legacy:1,verified:3},
  stale_status:{current:2,revalidated:1,unknown:1},conflict_status:{none:3,unresolved:1},
 }};
 const groups=activeFacetGroups(inventory);
 assert.deepEqual(maintenanceActiveFacets('provenance',groups),[{key:'provenance_status',state:'legacy',count:1}]);
 assert.deepEqual(maintenanceActiveFacets('conflict',groups),[{key:'conflict_status',state:'unresolved',count:1}]);
 assert.deepEqual(maintenanceActiveFacets('stale',groups),[{key:'stale_status',state:'unknown',count:1}]);
 assert.deepEqual(maintenanceActiveFacets('unknown_future_action',groups),[]);
 assert.deepEqual(maintenanceActiveFacets('stale',activeFacetGroups({...inventory,lifecycle_filter_contract:null})),[]);
 assert.deepEqual(maintenanceActiveFacets('stale',activeFacetGroups({...inventory,total_active:5})),[]);
});
test('lifecycle and active inventory totals reconcile only reported nonnegative safe integers',()=>{
 assert.deepEqual(reconcileLifecycleCounts({all:128},{total_active:121}),{snapshotTotal:128,currentTotal:121,difference:-7});
 assert.deepEqual(reconcileLifecycleCounts({all:2},{total_active:2}),{snapshotTotal:2,currentTotal:2,difference:0});
 for(const missing of [undefined,null,'2',-1,1.5,Number.MAX_SAFE_INTEGER+1]){
  assert.equal(reconcileLifecycleCounts({all:missing},{total_active:2}).difference,null);
  assert.equal(reconcileLifecycleCounts({all:2},{total_active:missing}).difference,null);
 }
});
test('lifecycle time is only the overview sample, retained during refresh without browser-time substitution',()=>{
 const before=lifecycleTimestamp('2026-11-07T12:00:00+00:00'),pending=lifecycleTimestamp('2026-11-07T12:00:00+00:00',true);assert(before.available);assert.equal(before.iso,'2026-11-07T12:00:00.000Z');assert.equal(pending.iso,before.iso);assert(pending.refreshing);
 for(const value of [null,undefined,'','invalid','2026-11-07T12:00:00']){const time=lifecycleTimestamp(value);assert.equal(time.available,false);assert.equal(time.iso,null);assert.equal(time.label,'Lifecycle snapshot time unavailable')}
});
