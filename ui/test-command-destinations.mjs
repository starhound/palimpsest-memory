import test from 'node:test';
import assert from 'node:assert/strict';
import {destinationMatches} from './src/command-destinations.mjs';
import {viewNames,viewRoute,routeView,workspaceDocumentTitle} from './src/workspace-navigation.mjs';

test('common task language opens existing canonical destinations',()=>{
 for(const [query,name] of [['documents','Integrations'],['sources','Integrations'],['approvals','Review inbox'],['configuration','Settings'],['sphere','Brain map'],['repos','Projects']]){
  const [match]=destinationMatches(query);
  assert.equal(match.name,name,query);
  assert.equal(match.reason,'Matches task: '+query);
  assert.equal(routeView(viewRoute(match.name)),name);
 }
});
test('canonical names outrank synonym matches and ambiguous terms keep distinct destinations',()=>{
 assert.equal(destinationMatches('System')[0].name,'System');
 assert.equal(destinationMatches('System')[0].reason,'Destination name');
 const rows=destinationMatches('memory');
 assert(rows.some(row=>row.name==='Brain map'));
 assert(rows.some(row=>row.name==='All memories'));
 assert.equal(new Set(rows.map(row=>row.name)).size,rows.length);
 for(const row of rows)assert(viewNames.includes(row.name));
});
test('normalization, exact names, empty and no-match queries stay deterministic and allowlisted',()=>{
 assert.equal(destinationMatches('  DOCUMENTS  ')[0].name,'Integrations');
 for(const name of viewNames)assert.equal(destinationMatches(name)[0].name,name);
 const all=destinationMatches('');
 assert.equal(all[0].name,'Search');
 assert.deepEqual(new Set(all.map(row=>row.name)),new Set(viewNames));
 for(const query of ['unfindable-xyz','https://evil.example/','#/settings?token=x'])assert.deepEqual(destinationMatches(query),[]);
 assert.deepEqual(destinationMatches('memory'),destinationMatches('memory'));
});
test('document titles use canonical allowlisted destinations and neutral auth states',()=>{
 assert.equal(workspaceDocumentTitle('All memories',true),'Library · Palimpsest');
 assert.equal(workspaceDocumentTitle('Brain map',true),'Memory space · Palimpsest');
 for(const [view] of [['Overview'],['Search'],['Review inbox'],['Projects'],['Integrations'],['Lifecycle'],['System'],['Settings'],['Help']])
  assert.equal(workspaceDocumentTitle(view,true),`${view} · Palimpsest`);
 assert.equal(workspaceDocumentTitle('Search',false),'Sign in · Palimpsest');
 assert.equal(workspaceDocumentTitle('Search',null),'Connecting · Palimpsest');
 for(const privateValue of ['/record/secret-id','query=private','Personal statement'])
  assert.equal(workspaceDocumentTitle(privateValue,true),'Overview · Palimpsest');
});
