// Real disposable authenticated overview; only rAF timestamps are fault-injected.
const {chromium}=require('playwright'),{spawn}=require('node:child_process');
const {freshResponseJSON}=require('./response-probe.cjs');
const path=require('node:path'),assert=require('node:assert/strict'),readline=require('node:readline');
(async()=>{
 const child=spawn(process.env.PALIMPSEST_TEST_PYTHON||'python',['-u','-m','tests.brain_browser_fixture'],{cwd:path.resolve(__dirname,'..'),stdio:['pipe','pipe','pipe']});
 let stderr='';child.stderr.on('data',d=>stderr+=d);
 const exited=new Promise(resolve=>child.on('exit',(code,signal)=>resolve({code,signal})));
 const lines=readline.createInterface({input:child.stdout});
 function next(){return new Promise((resolve,reject)=>{const t=setTimeout(()=>reject(new Error('fixture reply timeout: '+stderr)),15000);lines.once('line',line=>{clearTimeout(t);try{resolve(JSON.parse(line))}catch(e){reject(e)}})})}
 async function command(value){const p=next();child.stdin.write(value+'\n');return p}
 let browser;
 try{
  const fixture=await next();browser=await chromium.launch({headless:true,args:['--no-sandbox'],...(process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE?{executablePath:process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE}:{})});
  const page=await browser.newPage({viewport:{width:1440,height:1000}}),errors=[];page.setDefaultTimeout(3000);page.on('pageerror',e=>errors.push(e.message));
  await page.addInitScript(()=>{
   const raf=requestAnimationFrame.bind(window);let offset=0;window.__slowOverviewFrames=false;
   window.requestAnimationFrame=fn=>raf(t=>{if(window.__slowOverviewFrames)offset+=64;fn(t+offset)});
  });
  await page.goto(fixture.origin);await page.getByLabel('Local login code').fill(fixture.code);await page.getByRole('button',{name:'Unlock dashboard'}).click();
  const overviewRequest={path:'/api/brain-map',body:{query:''}};
  await page.getByRole('button',{name:'Brain map',exact:true}).click();await page.getByText(/memories loaded · no graph pages/).waitFor();const original=await freshResponseJSON(page,overviewRequest,()=>page.getByRole('button',{name:'Memory overview (2D)',exact:true}).click());
  const nodes=page.locator('[data-brain-node]'),fallback=page.getByText('Map frame budget exceeded. Graphics and illustrative flow are stopped. The complete filtered returned sample remains in the table below. Reload the graph to try again.',{exact:true});
  await nodes.first().waitFor();await page.getByLabel('Live snapshot updates',{exact:true}).uncheck();const count=await nodes.count();assert(count>=3);
  const geometry=()=>nodes.evaluateAll(ns=>ns.map(n=>[n.getAttribute('aria-label'),n.getAttribute('transform')]));const before=await geometry();
  for(const width of [1440,390]){
   await page.setViewportSize({width,height:1000});
   await page.getByLabel('Highlight a query',{exact:true}).fill('Cobalt');await page.getByRole('button',{name:'Highlight evidence',exact:true}).click();await page.locator('.brain-highlight-key').waitFor();
   await page.evaluate(()=>{window.__slowOverviewFrames=true});await fallback.waitFor();assert.equal(await nodes.count(),0);
   assert.equal(await page.locator('.brain-table tbody tr').count(),count,'failure retains all authorized table rows');
   await page.getByRole('button',{name:'Use graph table',exact:true}).click();assert(await page.getByRole('region',{name:'Overview node table',exact:true}).evaluate(n=>document.activeElement===n));
   // Neither unrelated state changes nor recovery of frame timing silently restart graphics.
   await page.evaluate(()=>{window.__slowOverviewFrames=false});await page.getByLabel('Highlight a query',{exact:true}).fill('Cobalt');await fallback.waitFor();
   const background=await freshResponseJSON(page,overviewRequest,()=>page.getByLabel('Live snapshot updates',{exact:true}).check(),9000);assert.deepEqual(background,original);
   await page.getByLabel('Live snapshot updates',{exact:true}).uncheck();await fallback.waitFor();assert.equal(await nodes.count(),0,'unchanged background reads must not silently restart graphics');
   const response=await freshResponseJSON(page,overviewRequest,()=>page.getByRole('button',{name:'Refresh overview',exact:true}).click());assert.deepEqual(response,original,'recovery does not require changed stored evidence');
   await page.getByText('Loading authorized memory overview…',{exact:true}).waitFor({state:'hidden'});
   await nodes.first().waitFor();assert.equal(await nodes.count(),count);assert.equal(await fallback.count(),0);assert.deepEqual(await geometry(),before);
   assert.equal(await page.locator('.brain-highlight-key').count(),0,'explicit reload retires old evidence');assert.equal(await page.getByLabel('Highlight a query',{exact:true}).inputValue(),'Cobalt');
   const reads=page.waitForResponse(r=>r.url().endsWith('/api/memory'));
   await page.getByRole('button',{name:'Inspect graph memory '+fixture.memory_id,exact:true}).click();await page.getByRole('button',{name:'Inspect selected memory',exact:true}).click();await reads;
   await page.getByRole('dialog').locator('.full-content').waitFor();assert.equal(await page.getByRole('dialog').locator('.full-content').textContent(),'Cobalt atlas reviewed project.');await page.keyboard.press('Escape');
  }
  await command('revoke');await page.getByRole('button',{name:'Refresh overview',exact:true}).click();await page.getByLabel('Local login code').waitFor();assert.equal(await nodes.count(),0);assert.equal(await page.locator('.brain-table').count(),0);assert.deepEqual(errors,[]);
  console.log('PASS actual overview same-snapshot explicit frame-failure recovery; unchanged graph/geometry, preserved table/keyboard inspector, retired highlight, desktop/mobile/revocation; synthetic rAF fault only');
 }finally{
  if(browser)await browser.close();child.stdin.end('stop\n');const result=await Promise.race([exited,new Promise(r=>setTimeout(()=>r(null),7000))]);if(!result){child.kill('SIGKILL');throw new Error('fixture cleanup timeout')}assert.equal(result.code,0,stderr);
 }
})().catch(e=>{console.error(e);process.exitCode=1});
