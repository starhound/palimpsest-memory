const {chromium}=require('playwright');
const fs=require('node:fs');
const http=require('node:http');
const path=require('node:path');
const assert=require('node:assert/strict');

const site=path.resolve(__dirname,'../adapters');
let logged=false,generation=1,share=false,management=true,malformedAccessResponse=false;
const calls=[];
const source={id:'source-1',source_id:'source-1',provider:'google_drive',label:'Engineering docs',display_name:'Engineering docs',state:'active',generation:1};
const binding=()=>({binding_id:'binding-1',source_id:'source-1',account_id:'account-1',provider:'google_drive',state:'active',generation,share_with_workspace:share,selection_label:'Engineering folder',selection_kind:'folder',capabilities:{can_update_access:true,can_edit_selection_scope:false,can_edit_exclusions:false}});
const server=http.createServer((req,res)=>{
 const url=new URL(req.url,'http://localhost');
 if(req.method==='GET'){
  const files={'/':'local_ui.html','/local_ui_assets/app.min.js':'local_ui_assets/app.min.js','/local_ui_assets/app.min.css':'local_ui_assets/app.min.css'};
  const file=files[url.pathname];if(!file){res.writeHead(404);res.end();return}
  res.writeHead(200,{'content-type':file.endsWith('.js')?'text/javascript':file.endsWith('.css')?'text/css':'text/html'});res.end(fs.readFileSync(path.join(site,file)));return;
 }
 if(req.method!=='POST'){res.writeHead(405);res.end();return}
 let raw='';req.on('data',chunk=>raw+=chunk);req.on('end',()=>{
  let input={};try{input=JSON.parse(raw||'{}')}catch{}
  let status=200,response={};
  if(url.pathname==='/api/login'){logged=true;response={ok:true}}
  else if(!logged){status=401;response={error:'login required'}}
  else if(url.pathname==='/api/logout'){logged=false;response={ok:true}}
  else if(url.pathname==='/api/overview')response={health:{status:'ok',active_facts:0,namespace:'fixture',workspace:'team',version:'test',commit:'test',integrity_check:'ok'},inventory:{total_active:0},lifecycle:{counts:{active:0,all:0}},maintenance:{actions:[]},backend:{components:{}},limitations:[]}
  else if(url.pathname==='/api/knowledge'){
   calls.push(input);const args=input.args||{};
   if(input.operation==='knowledge_status')response={status:'ready',can_manage:management,capabilities:{can_manage:management,can_refresh:management,can_attach:management,can_propose:management}}
   else if(input.operation==='source_accounts')response={workspace:'team',accounts:[{account_id:'account-1',provider:'google_drive',state:'connected',identity:{label:'owner@example.test'}}],bindings:[binding()],providers:[{provider:'google_drive',state:'connected',capabilities:{can_authorize:true}}]}
   else if(input.operation==='source_list')response={sources:[{...source,generation,state:'active'}]}
   else if(input.operation==='source_graph')response={nodes:[],edges:[]}
   else if(input.operation==='source_memory_list')response={proposals:[]}
   else if(input.operation==='source_inspect')response={source_id:'source-1',documents:[],document_count:2,document_count_complete:true,offset:0,next_offset:null,truncated:false,state:{provider:'google_drive',label:'Engineering docs',state:'active',generation}}
   else if(input.operation==='source_documents')response={source_id:'source-1',documents:[],document_count:2,document_count_complete:true,offset:0,next_offset:null,truncated:false}
   else if(input.operation==='source_access_apply'){
    if(args.expected_generation!==generation){status=409;response={error:'source generation changed'}}
    else if(malformedAccessResponse){response={source_id:'other-source',generation:generation+1,state:'active',workspace_access:true,document_count:2,applied:true}}
    else{const next=args.acl.some(grant=>grant.workspace==='team');const applied=next!==share;if(applied){share=next;generation+=1}response={source_id:'source-1',generation,state:'active',workspace_access:share,document_count:2,applied}}
   }else response={};
  }else if(url.pathname==='/api/review')response={results:[]};
  else response={};
  res.writeHead(status,{'content-type':'application/json'});res.end(JSON.stringify(response));
 });
});
async function navigate(page,name){const target=page.getByRole('button',{name,exact:true});if(!await target.isVisible())await page.getByLabel('More workspace sections',{exact:true}).click();await target.click()}
async function openSource(page){await navigate(page,'Integrations');await page.getByText('Search and inspect sources · documents · source graph').click();await page.locator('.source-select').filter({hasText:'Engineering docs'}).click();await page.getByRole('heading',{name:'Source settings and access'}).waitFor()}
(async()=>{
 await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));let browser;
 try{
  browser=await chromium.launch({...(process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE?{executablePath:process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE}:{}),headless:true,args:['--no-sandbox','--disable-dev-shm-usage','--renderer-process-limit=2']});
  const page=await browser.newPage({viewport:{width:390,height:844}});page.setDefaultTimeout(7000);const errors=[];page.on('pageerror',error=>errors.push(error.message));
  await page.goto(`http://127.0.0.1:${server.address().port}`);await page.getByLabel('Local login code').fill('fixture');await page.getByRole('button',{name:'Unlock dashboard'}).click();await page.getByRole('heading',{name:'Engine overview'}).waitFor();
  await openSource(page);await page.getByText('Engineering folder',{exact:true}).waitFor();await page.getByText('Review included paths and exclusions in the Indexing policy tab',{exact:false}).waitFor();await page.getByRole('tab',{name:'Indexing policy',exact:true}).waitFor();
  const preview=page.getByRole('button',{name:'Preview access change'});assert.equal(await preview.isDisabled(),true,'no-op edits cannot be submitted');assert.equal(calls.filter(call=>call.operation==='source_access_apply').length,0);
  await page.getByLabel('Shared with workspace team').check();await navigate(page,'Help');await page.getByRole('heading',{name:'Unapplied source settings',exact:true}).waitFor();assert.equal(await page.getByRole('button',{name:'Keep drafts and leave'}).count(),0,'source drafts have no unimplemented keep-across-view action');await page.getByRole('button',{name:'Stay in source settings'}).click();assert.equal(await page.getByLabel('Shared with workspace team').isChecked(),true,'shell Stay keeps the local source draft');
  await page.evaluate(()=>{location.hash='#/help'});await page.getByRole('heading',{name:'Unapplied source settings',exact:true}).waitFor();assert.equal(new URL(page.url()).hash,'#/integrations','history navigation restores the guarded view');await page.getByRole('button',{name:'Stay in source settings'}).click();
  const citation='#/integrations/citation?'+new URLSearchParams({source_id:'10000000-0000-4000-8000-000000000001',document_id:'20000000-0000-4000-8000-000000000002',chunk_id:'30000000-0000-4000-8000-000000000003',revision_id:'40000000-0000-4000-8000-000000000004',content_hash:'a'.repeat(64)});const documentReadsBefore=calls.filter(call=>call.operation==='source_document').length;await page.evaluate(hash=>{location.hash=hash},citation);await page.getByRole('heading',{name:'Unapplied source settings',exact:true}).waitFor();await page.getByRole('button',{name:'Stay in source settings'}).click();assert.equal(calls.filter(call=>call.operation==='source_document').length,documentReadsBefore,'a canceled same-view citation never reads a document');
  await navigate(page,'Help');await page.getByRole('button',{name:'Discard source changes and leave'}).click();await page.getByRole('heading',{name:'Find your way through memory'}).waitFor();assert.equal(calls.filter(call=>call.operation==='source_access_apply').length,0,'shell discard sends no access update');await openSource(page);assert.equal(await page.getByLabel('Private to you').isChecked(),true,'source draft is discarded on approved outer navigation');assert.equal(calls.filter(call=>call.operation==='source_document').length,documentReadsBefore,'ordinary return cannot revive a canceled citation intent');
  await page.getByLabel('Shared with workspace team').check();assert.equal(await page.evaluate(()=>{const event=new Event('beforeunload',{cancelable:true});window.dispatchEvent(event);return event.defaultPrevented}),true,'an unsaved settings draft warns before leaving the page');
  await page.getByRole('tab',{name:'Search'}).click();await page.getByRole('alertdialog').getByRole('heading',{name:'Discard source settings changes?'}).waitFor();await page.getByRole('alertdialog').getByRole('button',{name:'Cancel'}).click();assert.equal(await page.getByLabel('Shared with workspace team').isChecked(),true,'cancel keeps the draft and source view');assert.equal(calls.filter(call=>call.operation==='source_access_apply').length,0,'staying in the view sends no mutation');
  await page.getByRole('tab',{name:'Search'}).click();await page.getByRole('alertdialog').getByRole('button',{name:'Discard changes and continue'}).click();await page.getByRole('textbox',{name:'Search authorized sources'}).waitFor();assert.equal(calls.filter(call=>call.operation==='source_access_apply').length,0,'discard only changes local UI state');await page.getByRole('tab',{name:'Selected source'}).click();await page.getByRole('heading',{name:'Source settings and access'}).waitFor();assert.equal(await page.getByLabel('Private to you').isChecked(),true,'discard resets the proposed access choice');
  await page.getByLabel('Shared with workspace team').check();await preview.click();await page.getByRole('heading',{name:'Access change preview'}).waitFor();await page.getByText(/2 active source documents are attached/).waitFor();await page.getByText(/Existing document-level grants still apply/).waitFor();assert.equal(calls.filter(call=>call.operation==='source_access_apply').length,0,'preview is read-only');
  await page.getByRole('button',{name:'Review and apply access change'}).click();await page.getByRole('alertdialog').getByRole('button',{name:'Cancel'}).click();assert.equal(calls.filter(call=>call.operation==='source_access_apply').length,0,'cancel has no effect');await page.getByRole('button',{name:'Cancel changes'}).click();assert.equal(await page.evaluate(()=>{const event=new Event('beforeunload',{cancelable:true});window.dispatchEvent(event);return event.defaultPrevented}),false,'cancel clears the unsaved-change warning');
  await page.getByLabel('Shared with workspace team').check();
  await preview.click();await page.getByRole('button',{name:'Review and apply access change'}).click();generation=2;await page.getByRole('alertdialog').getByRole('button',{name:'Apply access change'}).click();await page.getByText(/access change outcome was not confirmed/).waitFor();assert.equal(share,false,'stale generation did not apply');assert.equal(calls.filter(call=>call.operation==='source_access_apply').length,1,'the stale write was not retried');
  await page.reload();await page.getByRole('heading',{name:'Provider accounts',exact:true}).waitFor();await openSource(page);
  await page.getByLabel('Shared with workspace team').check();await page.getByRole('button',{name:'Preview access change'}).click();await page.getByRole('button',{name:'Review and apply access change'}).click();malformedAccessResponse=true;const applyCallsBefore=calls.filter(call=>call.operation==='source_access_apply').length;await page.getByRole('alertdialog').getByRole('button',{name:'Apply access change'}).click();await page.getByText(/access change outcome was not confirmed/).waitFor();malformedAccessResponse=false;assert.equal(calls.filter(call=>call.operation==='source_access_apply').length,applyCallsBefore+1,'a malformed successful response is not retried');assert.equal(share,false,'a malformed response does not imply access changed');assert.equal(await page.getByLabel('Private to you').isChecked(),true,'the status readback replaces the ambiguous draft');
  await page.getByLabel('Shared with workspace team').check();await page.getByRole('button',{name:'Preview access change'}).click();await page.getByRole('button',{name:'Review and apply access change'}).click();await page.getByRole('alertdialog').getByRole('button',{name:'Apply access change'}).click();await page.getByText(/Source access is now workspace team/).waitFor();const applied=calls.find(call=>call.operation==='source_access_apply'&&call.args.expected_generation===2);assert.deepEqual(applied.args.acl,[{workspace:'team'}]);assert.equal(share,true);assert.equal(applied.args.expected_generation,2);await page.getByText(/Current source access: Workspace team/).waitFor();assert.equal(await page.evaluate(()=>{const event=new Event('beforeunload',{cancelable:true});window.dispatchEvent(event);return event.defaultPrevented}),false,'successful CAS readback clears the draft state');assert(errors.length===0,errors.join('\n'));
  management=false;logged=false;const readonly=await browser.newPage({viewport:{width:390,height:844}});await readonly.goto(`http://127.0.0.1:${server.address().port}`);await readonly.getByLabel('Local login code').fill('fixture');await readonly.getByRole('button',{name:'Unlock dashboard'}).click();await readonly.getByRole('heading',{name:'Engine overview'}).waitFor();await openSource(readonly);assert.equal(await readonly.getByRole('tab',{name:'Access'}).getAttribute('aria-selected'),'true','fresh source settings open on the Access tab');assert.equal(await readonly.locator('.source-settings input[type=radio]').first().isDisabled(),true,'read-only mode disables source access controls');assert.equal(await readonly.getByRole('button',{name:'Preview access change'}).isDisabled(),true);await readonly.close();
  console.log('PASS source-access review: no-op, preview-only, cancel, stale generation, explicit CAS apply, exact count and read-only mode; synthetic local API only');
 }finally{if(browser)await browser.close();server.close()}
})().catch(error=>{console.error(error.stack||error.message);process.exitCode=1});
