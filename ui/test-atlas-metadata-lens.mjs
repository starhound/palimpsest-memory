import test from 'node:test';
import assert from 'node:assert/strict';
import {ATLAS_LENS_MEMBER_LIMIT,ATLAS_LENS_STEP,atlasMetadataGroups,visibleLensMembers} from './src/atlas-metadata-lens.mjs';

const points=[
 {id:'m1',type:'memory',category:'fact',provenance:'verified',project:'migration-q4',lifecycle:{status:'active'}},
 {id:'m2',type:'memory',category:'fact',provenance:'legacy',lifecycle:{status:'active'},owner:'workspace-b'},
 {id:'m3',type:'memory',category:'project',provenance:'verified',lifecycle:{status:'forgotten'}},
 {id:'repo',type:'repository',provider:'gitlab',state:'indexed',label:'work/project'},
 {id:'source',type:'source',provider:'github',label:'example'},
 {id:'doc',type:'document',label:'README.md'},
];

test('metadata lens groups exact currently loaded fields and scopes missing values by node type',()=>{
 const categories=atlasMetadataGroups(points,'category');
 assert.deepEqual(categories.find(group=>group.value==='fact').memberIds,['m1','m2']);
 assert.deepEqual(categories.filter(group=>group.value===null).map(group=>[group.nodeType,group.memberIds]),[['document',['doc']],['repository',['repo']],['source',['source']]]);
 const status=atlasMetadataGroups(points,'lifecycle');
 assert.deepEqual(status.find(group=>group.nodeType==='memory'&&group.value==='active').memberIds,['m1','m2']);
 assert(status.some(group=>group.label==='repository · lifecycle / source state: indexed'&&group.memberIds[0]==='repo'));
 assert.deepEqual(atlasMetadataGroups(points,'project').find(group=>group.value==='migration-q4').memberIds,['m1']);
 assert(atlasMetadataGroups(points,'project').some(group=>group.nodeType==='memory'&&group.value===null&&group.memberIds.includes('m2')));
 assert(!JSON.stringify(categories).includes('workspace-b'),'owner data never becomes a client lens');
 assert.deepEqual(new Set(categories.flatMap(group=>group.memberIds)),new Set(points.map(point=>point.id)));
});

test('metadata lens membership is stable under order changes and bounded member pages expose later IDs',()=>{
 const all=atlasMetadataGroups(points,'provenance');
 assert.deepEqual(atlasMetadataGroups([...points].reverse(),'provenance'),all);
 const nodes=Array.from({length:130},(_,i)=>({id:`memory-${String(i).padStart(3,'0')}`,type:'memory',category:'fixture'}));
 const group=atlasMetadataGroups(nodes,'category')[0];
 assert.equal(ATLAS_LENS_STEP,12);assert.equal(ATLAS_LENS_MEMBER_LIMIT,48);
 assert.equal(visibleLensMembers(group).length,12);
 assert.equal(visibleLensMembers(group,48,48).length,48);
 assert.notDeepEqual(visibleLensMembers(group,48,0),visibleLensMembers(group,48,48));
 assert.equal(visibleLensMembers(group,48,82).length,48);
 assert.equal(visibleLensMembers(group,48,1000).length,0);
});


test('long metadata labels never merge distinct exact groups',()=>{
 const prefix='x'.repeat(160);
 const groups=atlasMetadataGroups([{id:'a',type:'memory',category:prefix+'a'},{id:'b',type:'memory',category:prefix+'b'}],'category');
 assert.equal(groups.length,2);
 assert.deepEqual(groups.map(group=>group.memberIds).sort(),[['a'],['b']]);
 assert.notEqual(groups[0].id,groups[1].id);
});
