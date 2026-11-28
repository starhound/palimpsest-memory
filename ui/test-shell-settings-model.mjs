import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import {viewNames,viewRoute,routeView,shortcutLabel,currentShortcut,snapshotTime,STATUS_GLOSSARY} from './src/workspace-navigation.mjs';
import {validateSetting,settingDrafts,settingDescription,settingsAccess,safeManagementRoute} from './src/settings-model.mjs';
import {diagnosticPreview} from './src/system-diagnostic.mjs';
test('allowlisted whole-view routes and platform hints',()=>{
 for(const name of viewNames)assert.equal(routeView(viewRoute(name)),name);
 for(const hash of ['#/search?q=private','#/library/secret-id','#/atlas?token=abc','#workspace-main','#/SYSTEM','https://evil/'])assert.equal(routeView(hash),null);
 assert.equal(shortcutLabel('MacIntel'),'⌘K');assert.equal(shortcutLabel('Win32'),'Ctrl+K');assert.equal(shortcutLabel('Linux x86_64'),'Ctrl+K');assert.equal(shortcutLabel('unknown'),null);assert.equal(currentShortcut({platform:'Linux',userAgentData:{mobile:true}}),null);assert.equal(new Set(Object.values(STATUS_GLOSSARY)).size,4);
});
test('snapshot timezone, missing and relative-time states',()=>{
 assert.equal(snapshotTime(undefined).absolute,'Not reported');assert.match(snapshotTime('2026-11-07T12:00:00').absolute,/timezone not reported/);assert.equal(snapshotTime('invalid').iso,null);assert.equal(snapshotTime('2026-11-07T12:00:00Z',Date.parse('2026-11-07T12:03:00Z')).age,'3 minutes ago');assert.match(snapshotTime('2026-11-07T12:00:00Z',0).age,/ahead/);
});
test('independent validated changed-only numeric drafts and backend-authorized access',()=>{
 const rows=[{key:'embedding_timeout',type:'number',minimum:0.1,maximum:10,effective:2,editable:true},{key:'future_integer',type:'integer',minimum:1,maximum:8,effective:3,editable:true},{key:'readonly',type:'number',effective:1,editable:false}];
 for(const value of ['', ' ', 'Infinity', 'NaN', '-1','11','0x10','0b10'])assert(validateSetting(rows[0],value).error,value);
 assert(validateSetting(rows[1],'2.5').error);assert.equal(validateSetting(rows[0],'2.5').value,2.5);assert.deepEqual(settingDrafts(rows,{embedding_timeout:'2',future_integer:'4',readonly:'99'}).changes,{future_integer:4});
 const invalid=settingDrafts(rows,{embedding_timeout:'',future_integer:'4'});assert.deepEqual(invalid.changes,{future_integer:4});assert.equal(Object.keys(invalid.errors).length,1);assert(invalid.dirty);assert.equal(settingDrafts(rows,{embedding_timeout:'2'}).dirty,false);
 assert.equal(settingDescription(rows[0]).unit,'seconds');assert.equal(settingDescription(rows[1]).unit,'Units not reported');assert.equal(settingsAccess({can_update:true,dashboard_admin_active:false}),'read-only');assert.equal(settingsAccess({dashboard_admin_active:true}),'authorized');assert.equal(settingsAccess({dashboard_admin_state:'expired'}),'expired');assert.equal(settingsAccess({dashboard_admin_provisioned:false}),'unprovisioned');assert.equal(safeManagementRoute('https://evil/'),null);assert.equal(safeManagementRoute('/auth/login'),'/auth/login');
});
test('exact diagnostic preview excludes unknown fields and secret-like injected values',()=>{
 const secret='secret-token-do-not-export',options={health:{version:'0.14.0',commit:'abcdef1234567',namespace:'cloud-hermes',workspace:'default',database_identity:'0bd06c59-9874-4c86-8cb5-b4b7e2ebed10',integrity_check:'ok',native_hms:{default_hybrid:'lexical+bsc+entity'},password:secret},backend:{configured_memory_backend:'bsc',components:{vector:secret}},status:{status:'ok',can_manage:true,error:secret},accounts:{providers:[{provider:'github',state:'connected',authorization_method:'github-cli-device',access_token:secret,identity:secret,capabilities:{can_index:true,token:secret,nested:{token:secret}}},{provider:secret,state:'connected'},{provider:'onedrive',state:secret,authorization_method:secret,capabilities:{can_index:secret}}]},now:'2026-11-07T12:00:00.000Z'};
 const preview=diagnosticPreview(options);assert(!preview.json.includes(secret));assert(!preview.json.includes('access_token'));assert.equal(preview.payload.knowledge.admin_provisioned,null);assert.equal(preview.payload.knowledge.provider_states[1].state,null);assert.equal(preview.payload.knowledge.provider_states.length,2);assert.equal(preview.filename,'palimpsest-diagnostic-2026-11-07T12-00-00-000Z.json');assert.deepEqual(JSON.parse(preview.json),preview.payload);assert(preview.fields.includes('runtime.version'));options.status.can_manage=false;assert.equal(preview.payload.knowledge.can_manage,true);
 const poisoned=diagnosticPreview({health:{version:secret,namespace:secret,commit:secret,database_identity:secret,integrity_check:secret,native_hms:{default_hybrid:secret}},backend:{configured_memory_backend:secret}});assert(!poisoned.json.includes(secret));
});

test('shared semantic tokens have AA text and visible control/focus contrast',()=>{
 const css=fs.readFileSync(new URL('./src/workspace-tokens.css',import.meta.url),'utf8'),tokens=Object.fromEntries([...css.matchAll(/(--[a-z0-9-]+):(#[0-9a-f]{6});/g)].map(match=>[match[1],match[2]]));
 function luminance(color){const rgb=color.slice(1).match(/../g).map(value=>parseInt(value,16)/255).map(value=>value<=0.04045?value/12.92:((value+0.055)/1.055)**2.4);return rgb[0]*0.2126+rgb[1]*0.7152+rgb[2]*0.0722}
 function contrast(foreground,background){const a=luminance(tokens[foreground]),b=luminance(tokens[background]);return (Math.max(a,b)+0.05)/(Math.min(a,b)+0.05)}
 for(const background of ['--ws-canvas','--ws-surface','--ws-raised'])for(const foreground of ['--ws-text','--ws-muted','--ws-dim','--ws-mint','--ws-error'])assert(contrast(foreground,background)>=4.5,foreground+' on '+background);
 assert(contrast('--ws-positive','--ws-positive-bg')>=4.5);assert(contrast('--ws-amber','--ws-warning-bg')>=4.5);assert(contrast('--ws-mint','--ws-mint-bg')>=4.5);assert(contrast('--ws-control-border','--ws-surface')>=3);assert(contrast('--ws-focus','--ws-canvas')>=3);
 for(const name of ['workspace-shell.css','workspace-accessibility.css'])assert(!/#[a-f0-9]{3,8}\b/i.test(fs.readFileSync(new URL('./src/'+name,import.meta.url),'utf8')),name+' shared colors use tokens');
});
