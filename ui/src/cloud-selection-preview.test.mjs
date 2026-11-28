import assert from 'node:assert/strict';
import test from 'node:test';
import {addCloudSelection,previewCloudSelections,CLOUD_SELECTION_MAX_ITEM_BYTES} from './cloud-selection-preview.mjs';

test('basket rejects duplicate rows and nested selection covered by a chosen parent',()=>{
 const parent={account_id:'acct',selection_id:'sel:parent',label:'Research',kind:'folder',ancestor_selection_ids:[]};
 const file={account_id:'acct',selection_id:'sel:file',label:'notes.md',kind:'file',ancestor_selection_ids:['sel:parent']};
 const added=addCloudSelection([],parent);
 assert.equal(added.outcome,'added');
 const covered=addCloudSelection(added.basket,file);
 assert.equal(covered.outcome,'covered_by_parent');
 assert.equal(covered.basket.length,1);
 assert.equal(addCloudSelection(added.basket,parent).outcome,'already_selected');
});

test('choosing a parent folder replaces already selected descendants instead of duplicating ingestion',()=>{
 const child={account_id:'acct',selection_id:'sel:child',label:'notes.md',kind:'file',ancestor_selection_ids:['sel:parent']};
 const parent={account_id:'acct',selection_id:'sel:parent',label:'Research',kind:'folder',ancestor_selection_ids:[]};
 const result=addCloudSelection([child],parent);
 assert.equal(result.outcome,'parent_replaced_children');
 assert.equal(result.replaced,1);
 assert.deepEqual(result.basket.map(row=>row.selection_id),['sel:parent']);
});

test('metadata preview separates supported, unsupported, oversize, unknown, and unenumerated folder scope',()=>{
 const rows=[
  {kind:'file',mime_type:'text/markdown',size_bytes:12},
  {kind:'file',mime_type:'application/vnd.ms-excel',size_bytes:42},
  {kind:'file',mime_type:'application/pdf',size_bytes:CLOUD_SELECTION_MAX_ITEM_BYTES+1},
  {kind:'file',mime_type:null,size_bytes:null},
  {kind:'folder',label:'Nested folder'},
 ];
 const preview=previewCloudSelections(rows,true);
 assert.equal(preview.selected_count,5);
 assert.equal(preview.file_count,4);
 assert.equal(preview.supported_count,1);
 assert.equal(preview.unsupported_count,1);
 assert.equal(preview.too_large_count,1);
 assert.equal(preview.unknown_count,1);
 assert.equal(preview.folder_scope_count,1);
 assert.equal(preview.descendants_not_enumerated_count,1);
 assert.equal(preview.complete,false);
 const incomplete=previewCloudSelections(rows.slice(0,1),false);
 assert.equal(incomplete.complete,false);
 assert.equal(incomplete.supported_count,1);
});
