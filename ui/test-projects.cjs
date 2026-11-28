// Real disposable Python viewer + authenticated engine; no API route mocks.
const {chromium}=require('playwright');
const assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path');
(async()=>{
 const origin=process.env.PALIMPSEST_TEST_UI_ORIGIN,repo=process.env.PALIMPSEST_TEST_REPOSITORY;
 assert(/^http:\/\/127\.0\.0\.1:\d+$/.test(origin),'explicit disposable loopback origin required');
 assert.equal(fs.readFileSync(path.join(repo,'app.py'),'utf8'),'def greet(name):\n    return name\n','only mutate the exact disposable fixture');
 const browser=await chromium.launch({headless:true,args:['--no-sandbox']});
 try{
  const page=await browser.newPage();page.setDefaultTimeout(5000);
  const errors=[];page.on('pageerror',e=>errors.push(e.message));
  await page.goto(origin);
  await page.getByLabel('Local login code').fill(process.env.PALIMPSEST_TEST_UI_CODE);
  assert(await page.getByRole('button',{name:'Unlock dashboard'}).isEnabled());
  await page.getByRole('button',{name:'Unlock dashboard'}).click();
  await page.getByRole('heading',{name:/Engine overview:/}).waitFor();
  await page.getByRole('button',{name:'Projects',exact:true}).click();
  try{await page.getByLabel('Project', {exact:true}).selectOption('demo')}catch(e){console.error(await page.locator('body').innerText());throw e}
  for(const step of ['register','index','context','propose','review','recall'])assert.equal(await page.locator(`[data-workflow-step="${step}"] .workflow-status`).getAttribute('data-workflow-status'),'unknown',`${step} is unknown until its own response is observed`);
  await page.getByRole('button',{name:'Inspect project',exact:true}).click();
  await page.getByTestId('project-freshness').waitFor();await page.getByText('Inspect indexed evidence details',{exact:true}).click();
  assert.equal(await page.locator('[data-workflow-step="index"] .workflow-status').getAttribute('data-workflow-status'),'completed');
  assert.equal(await page.locator('[data-workflow-step="register"] .workflow-status').getAttribute('data-workflow-status'),'unknown','an inspected index does not imply registration');
  await page.getByTestId('graph-resolution-coverage').waitFor();
  await page.getByRole('region',{name:'Edge resolution by indexed language and kind, scrollable'}).getByRole('rowheader',{name:'python',exact:true}).first().waitFor();
  assert.equal(await page.locator('[data-project-citation]').count(),3);
  const diagnostic=page.getByTestId('unresolved-edge-diagnostics');
  await diagnostic.getByText('ambiguous',{exact:true}).waitFor();
  assert((await diagnostic.innerText()).includes('SHA-256'));
  await page.getByRole('rowheader',{name:'app.py',exact:true}).waitFor();
  assert((await page.getByTestId('project-freshness').textContent()).includes('Not exhaustive'));
  const unresolvedDiagnostics=page.getByTestId('unresolved-edge-diagnostics');
  await unresolvedDiagnostics.getByText('ambiguous',{exact:true}).waitFor();
  assert((await unresolvedDiagnostics.innerText()).includes('app.py'));
  assert((await unresolvedDiagnostics.innerText()).includes('SHA-256'));
  // Separate synthetic interrupted-response rendering control; real public path above/below.
  await page.route('**/api/project',async route=>{
   const response=await route.fetch();const payload=await response.json();
   payload.graph.unresolved_diagnostics={version:'unresolved-diagnostics-v1',status:'incomplete',reason:'sql_step_limit',categories:[],diagnosed_count:null,row_limit:32,category_counts_exact:false,full_resolution_claim:false};
   await route.fulfill({response,json:payload});
  });
  await page.getByRole('button',{name:'Inspect project',exact:true}).click();
  await page.getByTestId('project-freshness').waitFor();await page.getByText('Inspect indexed evidence details',{exact:true}).click();
  await diagnostic.getByRole('status').filter({hasText:'Diagnostics unavailable'}).waitFor();
  assert(!(await diagnostic.innerText()).includes('No unresolved edges'));
  await page.unroute('**/api/project');
  await page.getByRole('button',{name:'Inspect project',exact:true}).click();
  await page.getByTestId('project-freshness').waitFor();await page.getByText('Inspect indexed evidence details',{exact:true}).click();
  await diagnostic.getByText('ambiguous',{exact:true}).waitFor();
  await page.getByLabel('Project task', {exact:true}).fill('greet');
  await page.getByRole('button',{name:'Find project context',exact:true}).click();
  await page.getByRole('heading',{name:/Relevant indexed evidence|No fresh supported evidence/}).waitFor();
  assert(await page.locator('[data-task-evidence]').count()>0);
  assert((await page.locator('[data-task-evidence]').first().innerText()).includes('greet'));
  assert((await page.getByTestId('project-test-evidence').innerText()).includes('test_app.py'));
  const testImpact=await page.getByTestId('project-test-evidence').innerText();
  assert(testImpact.includes('test_app.py:1 → greet (resolved_symbol)'));
  assert(testImpact.includes('indexed test relation app.greet (resolved_indexed_edge)'));
  assert(testImpact.includes('not report runtime coverage'));
  const contextMeasurements=await page.evaluate(async()=>{
   const samples=[];
   for(let i=0;i<5;i++){
    const start=performance.now();
    const r=await fetch('/api/project-context',{method:'POST',headers:{'Content-Type':'application/json','X-Palimpsest-UI':'1'},body:JSON.stringify({project:'demo',task:'greet'})});
    const raw=await r.text(),data=JSON.parse(raw);
    if(!r.ok||!data.evidence.some(e=>e.file_path==='app.py'))throw Error('context positive control failed');
    samples.push({ms:performance.now()-start,bytes:new TextEncoder().encode(raw).length});
   }
   const sorted=samples.map(x=>x.ms).sort((a,b)=>a-b);
   return {samples:5,errors:0,p50_ms:sorted[2],max_ms:sorted[4],response_bytes:samples.map(x=>x.bytes),scope:'warm disposable browser -> viewer -> HTTP task context; no comparator or relay/model benefit claim'};
  });
  console.log('CONTEXT_BENCHMARK '+JSON.stringify(contextMeasurements));
  for(const width of [1440,390,320]){
   await page.setViewportSize({width,height:900});
   assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),'no project overflow '+width);
  }
  // Prespecified five sequential warm loopback browser/proxy/HTTP samples.
  const measured=await page.evaluate(async()=>{
   const samples=[];
   for(let i=0;i<5;i++){
    const start=performance.now();
    const r=await fetch('/api/project',{method:'POST',headers:{'Content-Type':'application/json','X-Palimpsest-UI':'1'},body:JSON.stringify({project:'demo'})});
    const raw=await r.text(),data=JSON.parse(raw);
    if(!r.ok||data.modules.length!==3)throw Error('benchmark eligible citation control failed');
    samples.push({ms:performance.now()-start,bytes:new TextEncoder().encode(raw).length});
   }
   const sorted=samples.map(x=>x.ms).sort((a,b)=>a-b);
   return {samples:5,errors:0,p50_ms:sorted[2],max_ms:sorted[4],response_bytes:samples.map(x=>x.bytes),scope:'warm loopback browser -> viewer -> HTTP; not relay/model or tail stability'};
  });
  console.log('BENCHMARK '+JSON.stringify(measured));
  fs.writeFileSync(path.join(repo,'app.py'),'def changed(): return 2\n');
  await page.getByRole('button',{name:'Inspect project',exact:true}).click();
  await page.waitForFunction(()=>document.querySelectorAll('[data-project-citation]').length===2);
  assert.equal(await page.getByRole('rowheader',{name:'app.py',exact:true}).count(),0);
  assert((await page.getByTestId('project-freshness').textContent()).includes('1 stale sampled file'));
  await page.getByRole('button',{name:'Find project context',exact:true}).click();
  await page.waitForFunction(()=>!Array.from(document.querySelectorAll('[data-task-evidence]')).some(e=>e.textContent.includes('app.py:')));
  await page.getByTestId('task-context-status').waitFor();
  assert.match(await page.locator('[data-workflow-step="context"]').innerText(),/stale files withheld/,'stale context stays visible as withheld evidence in the dashboard progress ledger');
  assert.equal(await page.locator('[data-task-evidence]').filter({hasText:'app.py:'}).count(),0);
  const refused=await page.evaluate(async()=>{const r=await fetch('/api/project',{method:'POST',headers:{'Content-Type':'application/json','X-Palimpsest-UI':'1'},body:JSON.stringify({repository:'/etc'})});return r.status});
  assert.equal(refused,400);
  await page.setViewportSize({width:1440,height:900});
  // A response admitted under the old session must not repopulate the next session's ledger.
  let releaseHeld,resolveHeld,resolveDelivered;
  const held=new Promise(resolve=>resolveHeld=resolve),delivered=new Promise(resolve=>resolveDelivered=resolve);
  await page.route('**/api/project-context',async route=>{
   const response=await route.fetch();resolveHeld();
   await new Promise(resolve=>releaseHeld=resolve);
   await route.fulfill({response});resolveDelivered();
  });
  await page.getByRole('button',{name:'Find project context',exact:true}).click();await held;
  await page.getByRole('button',{name:'Sign out'}).click();
  await page.getByLabel('Local login code').waitFor();
  const relogin=async()=>{await page.getByLabel('Local login code').fill(fs.readFileSync(process.env.PALIMPSEST_TEST_UI_CODE_FILE,'utf8').trim());await page.getByRole('button',{name:'Unlock dashboard'}).click();await page.getByLabel('Local login code').waitFor({state:'hidden'});await page.getByRole('button',{name:'Projects',exact:true}).click();};
  await relogin();releaseHeld();await delivered;await page.unroute('**/api/project-context');
  await page.evaluate(()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve))));
  for(const step of ['register','index','context','propose','review','recall'])assert.equal(await page.locator(`[data-workflow-step="${step}"] .workflow-status`).getAttribute('data-workflow-status'),'unknown','old-session response cannot populate '+step);
  await page.getByRole('button',{name:'Inspect project',exact:true}).click();await page.getByTestId('project-freshness').waitFor();
  assert.equal(await page.locator('[data-workflow-step="index"] .workflow-status').getAttribute('data-workflow-status'),'completed');
  const revoked=await page.evaluate(async()=>{const r=await fetch('/api/logout',{method:'POST',headers:{'Content-Type':'application/json','X-Palimpsest-UI':'1'},body:'{}'});return r.status});assert.equal(revoked,200);
  await page.getByRole('button',{name:'Inspect project',exact:true}).click();await page.getByLabel('Local login code').waitFor();
  await relogin();assert.equal(await page.locator('[data-workflow-step="index"] .workflow-status').getAttribute('data-workflow-status'),'unknown','auth refusal clears prior session receipts');
  await page.getByRole('button',{name:'Sign out'}).click();
  await page.getByLabel('Local login code').waitFor();
  assert.equal(await page.locator('[data-project-citation]').count(),0);
  const expired=await page.evaluate(async()=>{const r=await fetch('/api/projects',{method:'POST',headers:{'Content-Type':'application/json','X-Palimpsest-UI':'1'},body:'{}'});return r.status});
  assert.equal(expired,401);assert.deepEqual(errors,[]);
  console.log('PASS real authenticated engine -> viewer -> browser: fresh login, project alias, 3 hash-checked citations, task snippets/resolved test evidence, context stale withholding, path refusal, 1440/390/320px, logout revocation');
 }finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1});
