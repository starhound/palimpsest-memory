const assert=require('node:assert/strict');
const {spawn}=require('node:child_process');
const fs=require('node:fs');
const http=require('node:http');
const path=require('node:path');
const readline=require('node:readline');
const {chromium}=require('playwright');

const ui=__dirname,repo=path.resolve(ui,'..');
const site=path.resolve(process.env.UI_SITE_DIR||path.join(repo,'adapters'));
function startFixture(){return new Promise((resolve,reject)=>{
 const child=spawn(process.env.PALIMPSEST_TEST_PYTHON||'python3',['-u','source_policy_engine_fixture.py'],{cwd:ui,env:{...process.env,PYTHONPATH:repo}});
 const lines=readline.createInterface({input:child.stdout});let stderr='',first=true;const pending=[];const waiters=[];
 function deliver(value){const waiter=waiters.shift();if(waiter)waiter(value);else pending.push(value)}
 lines.on('line',line=>{let value;try{value=JSON.parse(line)}catch{return}if(first){first=false;resolve({child,config:value,send:command=>{child.stdin.write(`${JSON.stringify(command)}\n`);return new Promise(done=>waiters.push(done))},close:()=>{child.stdin.end();return new Promise(done=>child.once('exit',done))}})}else deliver(value)});
 child.stderr.on('data',chunk=>{stderr+=chunk.toString()});child.once('exit',code=>{if(code!==null&&code!==0)reject(new Error(`Disposable engine fixture exited ${code}: ${stderr}`))});setTimeout(()=>{if(first)reject(new Error(`Disposable engine fixture start timed out: ${stderr}`))},15000);
 })}
function serveSite(upstream){return new Promise(resolve=>{
 const server=http.createServer((request,response)=>{
  if(request.url.startsWith('/api/')){
   const target=new URL(upstream);const headers={...request.headers,host:target.host};
   if(headers.origin)headers.origin=target.origin;
   const proxy=http.request({hostname:target.hostname,port:target.port,path:request.url,method:request.method,headers},upstreamResponse=>{response.writeHead(upstreamResponse.statusCode||502,upstreamResponse.headers);upstreamResponse.pipe(response)});
   proxy.on('error',error=>{response.writeHead(502);response.end(error.message)});request.pipe(proxy);return;
  }
  const pathname=new URL(request.url,'http://fixture').pathname;const file=pathname==='/'?'local_ui.html':pathname.startsWith('/local_ui_assets/')?pathname.slice(1):null;
  if(!file){response.writeHead(404);response.end();return}
  const resolved=path.resolve(site,file);if(!resolved.startsWith(`${site}${path.sep}`)&&resolved!==path.join(site,'local_ui.html')){response.writeHead(404);response.end();return}
  try{const raw=fs.readFileSync(resolved);response.writeHead(200,{'content-type':resolved.endsWith('.js')?'text/javascript':resolved.endsWith('.css')?'text/css':'text/html','cache-control':'no-store'});response.end(raw)}catch{response.writeHead(404);response.end()}
 });server.listen(0,'127.0.0.1',()=>resolve(server));
 })}
async function navigate(page,name){const button=page.getByRole('button',{name,exact:true});if(!await button.isVisible())await page.getByLabel('More workspace sections',{exact:true}).click();await button.click()}
async function openPolicy(page){await navigate(page,'Integrations');const workbench=page.locator('.knowledge-workbench');if(!await workbench.evaluate(node=>node.open))await workbench.locator(':scope > summary').click();const row=page.locator('.source-row').filter({hasText:'Local policy fixture'});await row.getByRole('button',{name:/Local policy fixture/}).click();await page.getByRole('heading',{name:'Source settings and access'}).waitFor();await page.getByRole('tab',{name:'Indexing policy'}).click()}
async function snapshot(fixture,label){const result=await fixture.send({command:'snapshot',label});assert.equal(result.type,'snapshot',JSON.stringify(result));assert.equal(result.label,label);return result}
function snapshotState(value){const{type,label,...state}=value;return state}
function sourceState(value){const{audit_rows,...state}=snapshotState(value);return state}
async function apiCall(page,operation,args){return page.evaluate(async({operation,args})=>{const response=await fetch('/api/knowledge',{method:'POST',headers:{'content-type':'application/json','X-Palimpsest-UI':'1'},body:JSON.stringify({operation,args})});let body;try{body=await response.json()}catch{body=null}return {status:response.status,body}}, {operation,args})}

(async()=>{
 assert(fs.existsSync(path.join(site,'local_ui.html')),`UI site does not exist: ${site}`);
 const fixture=await startFixture();let viewer,server,browser;
 try{
  viewer=fixture.config;server=await serveSite(viewer.url);
  browser=await chromium.launch({...(process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE?{executablePath:process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE}:{}),headless:true,args:['--no-sandbox']});
  const context=await browser.newContext({viewport:{width:1280,height:920},reducedMotion:'reduce'});const page=await context.newPage();page.setDefaultTimeout(10000);
  const pageErrors=[],responses=[];
  page.on('pageerror',error=>pageErrors.push(error.message));
  // Capture cloned bodies while the page's fetch still owns the response. A
  // DevTools response.json() listener can lose the body after Chromium evicts
  // its response cache, even when the request completed successfully.
  await page.addInitScript(()=>{
   window.__sourcePolicyReplies=[];const original=window.fetch;
   window.fetch=function(input,options){
    const response=original.call(this,input,options),url=new URL(typeof input==='string'?input:input.url,location.href);
    let request;try{request=JSON.parse(options?.body)}catch{}
    if(url.pathname==='/api/knowledge'&&request?.operation){const receipt={operation:request.operation,done:false};window.__sourcePolicyReplies.push(receipt);response.then(value=>{receipt.status=value.status;return value.clone().json()}).then(body=>{receipt.body=body;receipt.done=true},error=>{receipt.error=error.message;receipt.done=true})}
    return response;
   };
  });
  async function syncResponses(){await page.waitForFunction(()=>window.__sourcePolicyReplies.every(item=>item.done));const captured=await page.evaluate(()=>window.__sourcePolicyReplies);for(const item of captured.slice(responses.length)){if(item.error)pageErrors.push(item.error);else responses.push(item)}}
  await page.goto(`http://127.0.0.1:${server.address().port}`);
  await page.locator('input[type=password]').first().fill(fs.readFileSync(viewer.viewer_code_file,'utf8').trim());await page.getByRole('button',{name:/Unlock dashboard|Sign in|Continue/i}).click();await page.getByRole('heading',{name:'Overview'}).waitFor();
  await navigate(page,'Settings');await page.getByLabel('Separate local admin login code').fill(fs.readFileSync(viewer.admin_code_file,'utf8').trim());await page.getByRole('button',{name:'Enable admin for this session'}).click();await page.getByText('Separate admin capability active for this session.',{exact:true}).waitFor();
  await openPolicy(page);
  const fields=page.getByLabel('Proposed exclude patterns');await fields.fill('private/**');
  const beforePreview=await snapshot(fixture,'before-preview');
  await page.getByRole('button',{name:'Preview policy change'}).click();const previewRegion=page.locator('.source-policy-preview');await previewRegion.waitFor();
  await syncResponses();
  const previewRecord=responses.filter(item=>item.operation==='source_policy_preview'&&item.status===200).at(-1);assert(previewRecord,'real engine returned a successful policy preview');const preview=previewRecord.body;
  assert.equal(preview.source_id,viewer.source_id);assert.equal(preview.policy_schema,1);assert.equal(preview.generation,viewer.initial_generation);assert.equal(typeof preview.preview_sha256,'string');assert.equal(preview.impact.readable_active_documents,2);assert.equal(preview.impact.readable_withdrawal_count,1);
  const accountRecord=responses.filter(item=>item.operation==='source_accounts'&&item.status===200).at(-1);assert(accountRecord,'real engine source_accounts response captured');const binding=accountRecord.body.bindings.find(item=>item.source_id===viewer.source_id);assert(binding,'source binding found in actual source_accounts result');assert.equal(typeof binding.indexed_revision,'string','binding revision stays scalar');assert.equal(preview.indexed_revision.status,'verified_commit','preview revision is a descriptor');assert.equal(preview.indexed_revision.value,viewer.repo_commit,'preview exposes only the verified local Git commit');
  const afterPreview=await snapshot(fixture,'after-preview');
  assert.deepEqual(snapshotState(afterPreview),snapshotState(beforePreview),'policy preview leaves source, document, revision, audit, and fetch state unchanged');assert.equal(afterPreview.provider_fetch_calls,0,'no local provider fetch after fixture setup');
  const bad=await apiCall(page,'source_policy_apply',{source_id:viewer.source_id,expected_generation:preview.generation,preview_sha256:'0'.repeat(64),proposed_policy:preview.proposed_policy});assert.equal(bad.status,409,'engine refuses an altered preview digest');
  const unauthorized=await fixture.send({command:'unauthorized_apply',args:{source_id:viewer.source_id,expected_generation:preview.generation,preview_sha256:preview.preview_sha256,proposed_policy:preview.proposed_policy}});assert.equal(unauthorized.refused,true,'engine rejects a different read-write principal');
  const afterRefusals=await snapshot(fixture,'after-refusals');assert.deepEqual(sourceState(afterRefusals),sourceState(beforePreview),'failed and unauthorized applies leave source, documents, revisions, and fetch state unchanged');assert(afterRefusals.audit_rows>=beforePreview.audit_rows,'refusal handling preserves required audit behavior');
  await previewRegion.getByRole('button',{name:'Review and apply policy'}).click();const dialog=page.getByRole('alertdialog');await dialog.getByRole('button',{name:'Apply policy change'}).click();await page.getByText(new RegExp(`Indexing policy for source ${viewer.source_id} was saved\\. 1 readable documents were withdrawn`)).waitFor();
  await syncResponses();
  const applied=responses.filter(item=>item.operation==='source_policy_apply'&&item.status===200).at(-1);assert(applied,'real engine confirmed the explicit UI policy apply');assert.equal(applied.body.applied,true);assert.equal(applied.body.generation,preview.generation+1);assert.equal(applied.body.readable_withdrawn_count,1);assert.equal(responses.some(item=>item.operation==='source_refresh'),false,'UI save did not start a refresh');assert.equal(responses.some(item=>item.operation==='source_memory_propose'),false,'UI save did not create a proposal');
  const afterApply=await snapshot(fixture,'after-apply');assert.equal(afterApply.generation,preview.generation+1);assert.equal(afterApply.active_documents,1);assert.deepEqual(afterApply.active_paths,['public.md']);assert.equal(afterApply.provider_fetch_calls,0,'apply made no provider fetch');
  const noopPreview=await apiCall(page,'source_policy_preview',{source_id:viewer.source_id,proposed_policy:applied.body.effective_policy});assert.equal(noopPreview.status,200);assert.equal(noopPreview.body.generation,applied.body.generation);
  const noopApply=await apiCall(page,'source_policy_apply',{source_id:viewer.source_id,expected_generation:applied.body.generation,preview_sha256:noopPreview.body.preview_sha256,proposed_policy:applied.body.effective_policy});assert.equal(noopApply.status,200);assert.equal(noopApply.body.applied,false);assert.equal(noopApply.body.generation,applied.body.generation,'same-policy apply is a generation-preserving no-op');
  await syncResponses();
  const afterNoop=await snapshot(fixture,'after-noop');assert.equal(afterNoop.generation,afterApply.generation);assert.equal(afterNoop.active_documents,afterApply.active_documents);assert.equal(afterNoop.active_paths.join('|'),afterApply.active_paths.join('|'));assert.equal(afterNoop.provider_fetch_calls,0);assert.deepEqual(pageErrors,[]);
  console.log('PASS real-engine source-policy browser workflow: scalar binding vs preview revision descriptor; read-only preview; engine digest refusal and unauthorized principal refusal; explicit UI apply/readback; same-policy no-op; no implicit refresh, provider fetch, or memory proposal. Disposable local Git only.');
  await context.close();
 }finally{
  await browser?.close();if(server)await new Promise(resolve=>server.close(resolve));if(fixture)await fixture.close();
 }
})().catch(error=>{console.error(error.stack||error.message);process.exitCode=1});
