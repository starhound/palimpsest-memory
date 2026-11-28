import test from 'node:test';
import assert from 'node:assert/strict';
import {firstSourceChecklist} from './src/source-onboarding.mjs';

test('first source steps distinguish account access, selected scope, indexing and citation inspection',()=>{
 const empty=firstSourceChecklist();
 assert.equal(empty.accessReady,false);assert.equal(empty.scopeKnown,false);assert.equal(empty.selectedSources,null);assert.equal(empty.documentCount,null);assert.equal(empty.citationInspected,false);assert.equal(empty.pendingProposals,null);
 const connected=firstSourceChecklist({accounts:[{state:'connected'}],sources:[],sourcesReported:true,sourcesTruncated:false,proposalCount:0});
 assert.equal(connected.accessReady,true);assert.equal(connected.selectedSources,0);assert.equal(connected.documentCount,0);assert.equal(connected.citationInspected,false);assert.equal(connected.pendingProposals,0);
 const emptySource=firstSourceChecklist({accounts:[],sources:[{source_id:'10000000-0000-4000-8000-000000000001',provider:'github',state:'active',documents:0}],sourcesReported:true,sourcesTruncated:false});
 assert.equal(emptySource.accessReady,false);assert.equal(emptySource.selectedSources,1);assert.equal(emptySource.documentCount,0,'attached scope is not reported as indexed evidence');
});

test('indexed and citation steps require exact returned IDs and matching revision-bound citation fields',()=>{
 const selectedDocument={source_id:'10000000-0000-4000-8000-000000000001',document_id:'20000000-0000-4000-8000-000000000002',revision_id:'40000000-0000-4000-8000-000000000004',revision:'provider-cursor-2',chunks:[{chunk_id:'30000000-0000-4000-8000-000000000003',revision_id:'40000000-0000-4000-8000-000000000004',content_hash:'a'.repeat(64),citation:{source_id:'10000000-0000-4000-8000-000000000001',document_id:'20000000-0000-4000-8000-000000000002',revision:'provider-cursor-2',path:'docs/readme.md',content_hash:'a'.repeat(64)}}]};
 const state=firstSourceChecklist({sources:[{source_id:'10000000-0000-4000-8000-000000000001',state:'active',documents:2}],sourcesReported:true,sourcesTruncated:false,selectedDocument});
 assert.equal(state.documentCount,2);assert.equal(state.citationInspected,true);
 assert.equal(firstSourceChecklist({selectedDocument:{...selectedDocument,chunks:[{...selectedDocument.chunks[0],content_hash:'not-a-digest'}]}}).citationInspected,false,'malformed exact identities cannot complete citation inspection');
 assert.equal(firstSourceChecklist({sources:[{source_id:'10000000-0000-4000-8000-000000000001',state:'active',documents:2}],sourcesReported:true,sourcesTruncated:false,selectedDocument:{...selectedDocument,chunks:[{...selectedDocument.chunks[0],revision_id:'revision-uuid-1'}]}}).citationInspected,false);
 assert.equal(firstSourceChecklist({sources:[{source_id:'10000000-0000-4000-8000-000000000001',state:'active'}],sourcesReported:true,sourcesTruncated:false,selectedDocument}).documentCount,null,'missing document counts stay unavailable');
 assert.equal(firstSourceChecklist({sources:[{source_id:'10000000-0000-4000-8000-000000000001',state:'active',documents:2}],sourcesReported:true,sourcesTruncated:true,selectedDocument}).documentCount,null,'a truncated source response cannot claim a complete count');
});
