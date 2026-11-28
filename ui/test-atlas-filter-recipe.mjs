import test from 'node:test';
import assert from 'node:assert/strict';
import {parseAtlasFilterRecipe,serializeAtlasFilterRecipe} from './src/atlas-exploration-controls.mjs';

test('recipe serialization has canonical key and relationship order for equivalent filter state',()=>{
  const first=serializeAtlasFilterRecipe({depthSlice:'near',componentFilter:'small',selectedRelations:new Set(['source_support','tagged_entity']),renderSample:7});
  const second=serializeAtlasFilterRecipe({depthSlice:'near',componentFilter:'small',selectedRelations:new Set(['tagged_entity','source_support']),renderSample:7});
  assert.equal(first.text,second.text);
  assert.equal(first.text,'filters:v1\ncomponent=small\ndepth=near\nrelations=source_support,tagged_entity\nsample=7\nomitted=-');
  assert.deepEqual(parseAtlasFilterRecipe(first.text),{ok:true,error:null,filters:{component:'small',depth:'near',relations:['source_support','tagged_entity'],sample:7},omitted:[]});
});

test('recipe excludes identity, scope, content and selected metadata values while naming the omission class',()=>{
  const recipe=serializeAtlasFilterRecipe({depthSlice:'far',componentFilter:'all',selectedRelations:new Set(['tagged_entity']),renderSample:0,isolate:true,lensFilterOnly:true,selectedId:'PRIVATE-RECORD-ID',scope:'private-scope',query:'private words',lensGroup:{label:'sensitive user label'}});
  assert.equal(recipe.text,'filters:v1\ncomponent=all\ndepth=far\nrelations=tagged_entity\nsample=0\nomitted=selection,metadata_group');
  for(const secret of ['PRIVATE-RECORD-ID','private-scope','private words','sensitive user label'])assert(!recipe.text.includes(secret));
  assert.deepEqual(parseAtlasFilterRecipe(recipe.text).omitted,['selection','metadata_group']);
});

test('unknown relationships are omitted without copying their arbitrary values',()=>{
  const recipe=serializeAtlasFilterRecipe({selectedRelations:new Set(['tagged_entity','customer:alice@example.test'])});
  assert.equal(recipe.text,'filters:v1\ncomponent=all\ndepth=whole\nrelations=-\nsample=0\nomitted=unknown_relationships');
  assert(!recipe.text.includes('alice'));
});

test('invalid grammar, keys, values, duplicates, ordering and out-of-range sample are rejected',()=>{
  const valid=serializeAtlasFilterRecipe({}).text;
  const invalid=[
    `${valid}\nnode_id=secret`,
    valid.replace('depth=whole','depth=secret'),
    valid.replace('component=all','scope=secret'),
    valid.replace('relations=-','relations=tagged_entity,tagged_entity'),
    valid.replace('sample=0','sample=1000001'),
    valid.replace('omitted=-','omitted=content'),
    valid.replace('component=all\ndepth=whole','depth=whole\ncomponent=all'),
    valid.replace('filters:v1','filters:v2'),
    'x'.repeat(601),
  ];
  for(const value of invalid)assert.equal(parseAtlasFilterRecipe(value).ok,false,value);
  assert.throws(()=>serializeAtlasFilterRecipe({depthSlice:'all'}),/depth/);
  assert.throws(()=>serializeAtlasFilterRecipe({renderSample:1_000_001}),/render sample/);
});
