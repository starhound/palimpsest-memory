import test from 'node:test';
import assert from 'node:assert/strict';
import {CLUSTER_EXPANSION_LIMIT,CLUSTER_EXPANSION_STEP,clusterVisibleMembers,metadataClusters} from './src/brain-clusters.mjs';

const nodes = [
 {id:'m-a',type:'memory',lifecycle:{status:'active',provenance_status:'verified',conflict_status:null},owner:'workspace-a'},
 {id:'m-b',type:'memory',lifecycle:{status:'active',provenance_status:'verified'},owner:'workspace-b'},
 {id:'m-c',type:'memory',lifecycle:{status:'quarantined',provenance_status:'unverifiable'},owner:'workspace-b'},
 {id:'entity',type:'entity',label:'Cobalt'},
 {id:'citation',type:'citation'},
 {id:'bsc',type:'experimental_bsc',dimensions:8192,basis:'computed_on_request',retrieval_used:false},
];

test('metadata clusters retain exact disjoint membership, separate BSC nodes, and bucket missing fields by node type',()=>{
 const all=metadataClusters(nodes,'status');
 assert.deepEqual(all.find(group=>group.label==='Memories · memory status: active').memberIds,['m-a','m-b']);
 for(const [type,id] of [['entity','entity'],['citation','citation'],['experimental_bsc','bsc']]){
  const missing=all.find(group=>group.nodeType===type&&group.value===null);
  assert.deepEqual(missing.memberIds,[id]);
 }
 const typed=metadataClusters(nodes,'type');
 assert.deepEqual(typed.find(group=>group.nodeType==='experimental_bsc').memberIds,['bsc']);
 assert.equal(typed.find(group=>group.nodeType==='experimental_bsc').label,'BSC representations');
 assert(!JSON.stringify(all).includes('workspace-'),'cluster output must not disclose ownership metadata');
 assert.deepEqual(new Set(all.flatMap(group=>group.memberIds)),new Set(nodes.map(node=>node.id)));
});

test('membership is deterministic across input order and type filtering, including explicit empty versus missing metadata',()=>{
 const stable=metadataClusters(nodes,'provenance_status');
 assert.deepEqual(metadataClusters([...nodes].reverse(),'provenance_status'),stable);
 const memories=metadataClusters(nodes.filter(node=>node.type==='memory'),'provenance_status');
 assert.deepEqual(memories.find(group=>group.value==='verified').memberIds,['m-a','m-b']);
 const conflict=metadataClusters(nodes,'conflict_status');
 assert.deepEqual(conflict.find(group=>group.value==='none').memberIds,['m-a']);
 assert(conflict.some(group=>group.nodeType==='memory'&&group.value===null&&group.memberIds.includes('m-b')));
 assert.deepEqual(metadataClusters(nodes,'private_owner_field'),[]);
});

test('member expansion is deterministic and capped per cluster',()=>{
 const group=metadataClusters(Array.from({length:70},(_,i)=>({id:`m-${String(i).padStart(2,'0')}`,type:'memory'})),'type')[0];
 assert.equal(CLUSTER_EXPANSION_STEP,12);assert.equal(CLUSTER_EXPANSION_LIMIT,48);
 assert.equal(clusterVisibleMembers(group).length,12);assert.equal(clusterVisibleMembers(group,36).length,36);
 assert.equal(clusterVisibleMembers(group,70).length,48);assert.deepEqual(clusterVisibleMembers(group,12),group.memberIds.slice(0,12));
});
