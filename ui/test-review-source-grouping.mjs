import test from 'node:test';
import assert from 'node:assert/strict';
import {sourceGroupOf} from './src/review-source-grouping.mjs';

const proposal=(source_id,document_id,revision_id,title='Shared title')=>({
  title,
  evidence:[{revision_id,citation:{source_id,document_id,title,path:'same/path.md'}}],
});

test('proposal grouping uses exact source, document, and revision identifiers',()=>{
  const left=sourceGroupOf(proposal('source-a','doc-a','revision-1'));
  const same=sourceGroupOf(proposal('source-a','doc-a','revision-1','Different display title'));
  const anotherSource=sourceGroupOf(proposal('source-b','doc-a','revision-1'));
  const anotherDocument=sourceGroupOf(proposal('source-a','doc-b','revision-1'));
  const anotherRevision=sourceGroupOf(proposal('source-a','doc-a','revision-2'));
  assert.equal(left.key,same.key,'display titles and paths do not define the group');
  for(const other of [anotherSource,anotherDocument,anotherRevision])assert.notEqual(left.key,other.key);
});

test('missing IDs and mixed incomplete passages remain ungrouped',()=>{
  assert.equal(sourceGroupOf({evidence:[{citation:{title:'Same title',path:'same.md'}}]}),null);
  assert.equal(sourceGroupOf({evidence:[
    {revision_id:'rev-1',citation:{source_id:'src',document_id:'doc'}},
    {revision_id:'',citation:{source_id:'src',document_id:'doc'}},
  ]}),null);
  assert.equal(sourceGroupOf({evidence:[]}),null);
});

test('a source context with multiple passages binds the complete exact passage set',()=>{
  const first={evidence:[
    {revision_id:'rev-1',citation:{source_id:'src',document_id:'doc'}},
    {revision_id:'rev-2',citation:{source_id:'src',document_id:'other-doc'}},
  ]};
  const reversed={evidence:[...first.evidence].reverse()};
  assert.equal(sourceGroupOf(first).key,sourceGroupOf(reversed).key);
});
