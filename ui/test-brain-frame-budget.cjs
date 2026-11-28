const {assertRepresentationReads}=require('./atlas-entry-requests.cjs');
// Positive graph/inspection uses the actual disposable authenticated HTTP stack.
// Only requestAnimationFrame timestamps are faulted; no graph routes are mocked.
const {chromium}=require('playwright'),{spawn}=require('node:child_process');
const path=require('node:path'),assert=require('node:assert/strict'),readline=require('node:readline'),fs=require('node:fs');
(async()=>{
 const child=spawn(process.env.PALIMPSEST_TEST_PYTHON||'python',['-u','-m','tests.brain_browser_fixture'],{cwd:path.resolve(__dirname,'..'),stdio:['pipe','pipe','pipe']});
 let stderr='';child.stderr.on('data',d=>stderr+=d);const exited=new Promise(resolve=>child.on('exit',(code,signal)=>resolve({code,signal})));
 const lines=readline.createInterface({input:child.stdout});
 function next(){return new Promise((resolve,reject)=>{const timer=setTimeout(()=>reject(new Error('fixture reply timeout: '+stderr)),15000);lines.once('line',line=>{clearTimeout(timer);try{resolve(JSON.parse(line))}catch(e){reject(e)}})})}
 async function command(value){const response=next();child.stdin.write(value+'\n');return response}
 let browser;
 try{
  const fixture=await next();browser=await chromium.launch({headless:true,args:['--no-sandbox'],...(process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE?{executablePath:process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE}:{})});
  const page=await browser.newPage(),requests=[],errors=[],observations=[];page.setDefaultTimeout(3000);
  page.on('pageerror',e=>errors.push(e.message));page.on('request',r=>{if(r.url().includes('/api/')){const path=r.url().split('/api/')[1];let operation=null,body=null;try{body=r.postDataJSON();operation=body?.operation||null}catch{}requests.push({path,operation,body})}});
  await page.addInitScript(()=>{
   const raf=requestAnimationFrame.bind(window),cancel=cancelAnimationFrame.bind(window);let offset=0;const pending=new Set();
   window.__slowFrameBudget=false;window.__frameBudgetTicks=0;window.__framePending=()=>pending.size;
   window.requestAnimationFrame=fn=>{const id=raf(time=>{pending.delete(id);if(window.__slowFrameBudget){offset+=64;window.__frameBudgetTicks++}fn(time+offset)});pending.add(id);return id};
   window.cancelAnimationFrame=id=>{pending.delete(id);cancel(id)};
   window.__naturalFrames=()=>new Promise(resolve=>{const gaps=[];let last;function sample(t){if(last!==undefined)gaps.push(t-last);last=t;if(gaps.length===30)resolve(gaps);else raf(sample)}raf(sample)});
  });
  await page.goto(fixture.origin);await page.getByLabel('Local login code').fill(fixture.code);await page.getByRole('button',{name:'Unlock dashboard'}).click();await page.getByRole('button',{name:'Brain map',exact:true}).click();await page.getByText(/memories loaded · no graph pages/).waitFor();await page.getByRole('button',{name:'Memory overview (2D)',exact:true}).click();await page.getByRole('button',{name:'Query snapshot',exact:true}).click();const entryRequests=requests.splice(0);assertRepresentationReads(entryRequests);assert(entryRequests.filter(x=>x.path==='brain-stream').length<=1,'at most one automatic collection subscription at entry');assert(entryRequests.some(x=>x.path==='memories'));assert(entryRequests.every(x=>['overview','login','memories','brain-map','brain-stream','atlas-representations'].includes(x.path)||(x.path==='knowledge'&&['knowledge_status','source_graph'].includes(x.operation))),'whole-entry reads include only scope overview and source-graph operations, not focused-node reads');
  async function load(){await page.getByRole('button',{name:'Load brain map',exact:true}).click();await page.getByText('Loading scoped graph…',{exact:true}).waitFor({state:'hidden'})}
  const fallback=page.getByText('Map frame budget exceeded. Graphics and illustrative flow are stopped. The complete filtered returned sample remains in the table below. Reload the graph to try again.',{exact:true});
  for(const width of [1440,390]){
   await page.setViewportSize({width,height:900});await page.getByLabel('Brain map query').fill('Cobalt');await load();await page.locator('[data-brain-node]').first().waitFor();
   const count=await page.locator('.brain-table tbody tr').count(),edges=await page.locator('.brain-edge-list li').count();assert(count>=2);
   const natural=await page.evaluate(()=>window.__naturalFrames());assert.equal(natural.length,30);
   console.log('Real eligible graph loaded; requiring visible-frame fallback',width);
   await page.getByLabel('Illustrative flow',{exact:true}).check();const reads=requests.filter(x=>x.path==='brain-map').length;
   const start=performance.now();await page.evaluate(()=>{window.__slowFrameBudget=true});
   await fallback.waitFor();assert(await page.evaluate(()=>window.__frameBudgetTicks)>=3);
   assert(await page.getByLabel('Illustrative flow',{exact:true}).isDisabled(),'frame failure must prevent restarting flow until reload');
   const fallbackMs=performance.now()-start;assert.equal(await page.locator('[data-brain-node]').count(),0);assert.equal(await page.locator('.brain-packet').count(),0);
   assert.equal(await page.locator('.brain-table tbody tr').count(),count);assert.equal(await page.locator('.brain-edge-list li').count(),edges);
   assert.equal(await page.evaluate(()=>window.__framePending()),0,'observer must stop after failure');
   await page.getByRole('button',{name:'Zoom in',exact:true}).click();await page.getByLabel('Arrange by node type',{exact:true}).check();
   await page.getByLabel('Filter returned nodes').fill(fixture.memory_id);assert.equal(await page.locator('.brain-table tbody tr').count(),1);
   await page.locator('.brain-table').getByRole('button',{name:'Inspect graph memory '+fixture.memory_id,exact:true}).focus();await page.keyboard.press('Enter');await page.getByRole('dialog').locator('.full-content').waitFor();assert.equal(await page.getByRole('dialog').locator('.full-content').textContent(),'Cobalt atlas reviewed project.');await page.keyboard.press('Escape');
   await page.getByLabel('Filter returned nodes').fill('');await fallback.waitFor();assert.equal(requests.filter(x=>x.path==='brain-map').length,reads);
   await page.getByRole('button',{name:'Use graph table',exact:true}).click();assert(await page.getByRole('region',{name:'Graph node table, scrollable'}).evaluate(n=>document.activeElement===n));
   assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth));
   fs.mkdirSync(path.join(__dirname,'reviews/frame-budget'),{recursive:true});await page.locator('.brain-map').screenshot({path:path.join(__dirname,'reviews/frame-budget',width===1440?'desktop.png':'mobile.png')});
   observations.push({width,nodes:count,edges,natural_frame_intervals_ms:natural,synthetic_timestamp_fallback_ms:fallbackMs,inspector:true});
   await page.evaluate(()=>{window.__slowFrameBudget=false});await load();await page.locator('[data-brain-node]').first().waitFor();assert.equal(await fallback.count(),0);
   await page.getByLabel('Arrange by node type',{exact:true}).uncheck();await page.getByLabel('Illustrative flow',{exact:true}).uncheck();
  }
  await page.evaluate(()=>{window.__slowFrameBudget=true});await fallback.waitFor();await command('revoke');await page.locator('.brain-table').getByRole('button',{name:'Inspect graph memory '+fixture.memory_id,exact:true}).click();await page.getByLabel('Local login code').waitFor();assert.equal(await page.locator('.brain-table').count(),0);assert.equal(await fallback.count(),0);assert.equal(await page.evaluate(()=>window.__framePending()),0);
  assert.deepEqual(errors,[]);assert.deepEqual([...new Set(requests.map(x=>x.path))].filter(x=>!['overview','login','brain-map','memory','brain-stream','knowledge','memories'].includes(x)),[]);
  fs.mkdirSync(path.join(__dirname,'../.palimpsest/evidence'),{recursive:true});fs.writeFileSync(path.join(__dirname,'../.palimpsest/evidence/frame-browser-observations.json'),JSON.stringify({version:'frame-budget-browser-v1',interval_threshold_ms:50,consecutive_slow:3,observations,production:false,preemption:false,heap_bound:null,comparative_gain:null},null,2));
  console.log('PASS actual authenticated frame-health fallback/table/keyboard inspector/fresh-load recovery/revocation; injected rAF intervals, natural observations separate',JSON.stringify(observations));
 }finally{
  if(browser)await browser.close();child.stdin.end('stop\n');const result=await Promise.race([exited,new Promise(resolve=>setTimeout(()=>resolve(null),7000))]);if(!result){child.kill('SIGKILL');throw new Error('fixture cleanup timeout')}if(result.code!==0)throw new Error('fixture failed: '+stderr);
 }
})().catch(e=>{console.error(e);process.exitCode=1});
