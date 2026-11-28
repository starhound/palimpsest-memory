import test from 'node:test';
import assert from 'node:assert/strict';
import {buildSearchReceipt} from './search-receipt.mjs';

test('receipt contains only bounded returned metadata and exact IDs',()=>{
 const text=buildSearchReceipt('restart lease worker',{
  results:[{id:'fact-1',retrieval_method:'exact',content:'private statement',actor:'actor-secret',token:'api-secret'}],
  effective_search_scope:{version:'effective-search-scope-v1',namespace:'team',workspace:'ops',workspace_coverage:['authorized_workspace','unrecognized'],visibility_mode:'global_workspace_and_current_principal_owned',principal:'private-user'},
  secret:'response-secret',sampled_at:'2026-11-12T14:22:09Z',
 });
 assert.match(text,/Query: restart lease worker/);
 assert.match(text,/Method: exact/);
 assert.match(text,/Time: Not reported by the search response/);
 assert.match(text,/Result IDs returned: fact-1/);
 assert.match(text,/Namespace: team/);
 assert.match(text,/Workspace: ops/);
 assert.match(text,/Workspace coverage: authorized_workspace/);
 assert.match(text,/Statement text: excluded/);
 for(const secret of ['private statement','actor-secret','api-secret','response-secret','private-user','2026-11-12'])assert.equal(text.includes(secret),false,secret);
});

test('missing scope, method, IDs, time and stale metadata remain unreported',()=>{
 const text=buildSearchReceipt('query',{results:[{content:'hidden'}]});
 assert.match(text,/Method: Not reported/);
 assert.match(text,/Time: Not reported/);
 assert.match(text,/Result IDs returned: None reported/);
 assert.match(text,/Staleness: Not reported/);
 assert.equal(text.includes('hidden'),false);
 assert.equal(text.includes('workspace'),false);
});

test('response cap and malformed strings are bounded without invented completeness',()=>{
 const text=buildSearchReceipt('q\nInjected: secret',{
  results:Array.from({length:23},(_,index)=>({id:`id-${index}`,retrieval_method:'exact'})),
 });
 assert.match(text,/Query: q Injected: secret/);
 assert.match(text,/Returned rows: 20 \(at response cap; completeness not reported\)/);
 assert.equal((text.match(/id-/g)||[]).length,20);
 assert.doesNotMatch(text,/truncated|complete results/i);
});
