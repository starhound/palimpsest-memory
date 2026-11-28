import test from 'node:test';
import assert from 'node:assert/strict';
import {lifecycleLabels,graphLifecycle} from './src/lifecycle-model.mjs';

test('overlapping lifecycle facets retain independent fixed text and shape cues',()=>{
 const labels=lifecycleLabels({status:'active',provenance_status:'legacy',stale_status:'unverifiable',conflict_status:'unresolved'});
 assert.deepEqual(labels.map(x=>x.label),['Active record','Unverified provenance','Freshness unverified','Unresolved conflict']);
 assert.deepEqual(labels.map(x=>x.glyph),['●','△','◷','!']);
 assert.equal(new Set(labels.map(x=>x.key)).size,4);
 assert(labels.every(x=>x.description.length>15));
});

test('unknown and absent facets are explicit and never echo untrusted raw values',()=>{
 for(const record of [undefined,{}, {status:'<script>',provenance_status:99,stale_status:null,conflict_status:'toString'}]){
  const labels=lifecycleLabels(record);assert(labels.every(x=>x.state==='unknown'&&x.glyph==='?'));
  assert(!JSON.stringify(labels).includes('<script>'));
 }
 assert.equal(lifecycleLabels({conflict_status:null})[3].label,'No recorded conflict');
 assert.equal(lifecycleLabels({provenance_status:'verified',stale_status:'revalidated'})[1].label,'Evidence bound');
});

test('unversioned and future graph labels stay unknown instead of asserting verified state',()=>{
 for(const lifecycle of [undefined,{provenance_status:'verified'},{version:'future',provenance_status:'verified'}])assert.equal(lifecycleLabels(graphLifecycle({lifecycle}))[1].state,'unknown');
 assert.equal(lifecycleLabels(graphLifecycle({lifecycle:{version:'memory-lifecycle-labels-v1',provenance_status:'verified'}}))[1].label,'Evidence bound');
});
