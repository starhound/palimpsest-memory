import test from 'node:test';
import assert from 'node:assert/strict';
import {citationEntry} from './src/citation-entry.mjs';
import {citationFragment} from './src/knowledge-reader.mjs';
const target={source_id:'10000000-0000-4000-8000-000000000001',document_id:'20000000-0000-4000-8000-000000000002',chunk_id:'30000000-0000-4000-8000-000000000003',revision_id:'40000000-0000-4000-8000-000000000004',content_hash:'a'.repeat(64)};
test('one-shot entry accepts only exact bounded citation identities and discards malformed payloads',()=>{
 assert.deepEqual(citationEntry(citationFragment(target)),{intent:target});
 for(const value of ['#/integrations/citation','#/integrations/citation?token=secret','#/integrations/citation?'+ 'x'.repeat(2000),citationFragment(target)+'&label=private'])assert.deepEqual(citationEntry(value),{intent:{unavailable:true}});
 for(const value of ['#/integrations','#/atlas','#/search?query=private',null])assert.equal(citationEntry(value),null);
});
