const {assertRepresentationReads}=require('./atlas-entry-requests.cjs');
// Real disposable authenticated Service → HTTP → viewer → Chromium.
// Exercise arithmetic exceptions and cooperative deadline refusal in real layout.
// Neither mode mocks HTTP or uses the capacity branch.
const {chromium}=require('playwright');
const {spawn}=require('node:child_process');
const path=require('node:path'),assert=require('node:assert/strict'),readline=require('node:readline'),fs=require('node:fs');
(async()=>{
 const child=spawn(process.env.PALIMPSEST_TEST_PYTHON||'python',['-u','-m','tests.brain_browser_fixture'],{cwd:path.resolve(__dirname,'..'),stdio:['pipe','pipe','pipe']});
 let stderr='';child.stderr.on('data',d=>stderr+=d);
 const exited=new Promise(resolve=>child.on('exit',(code,signal)=>resolve({code,signal})));
 const lines=readline.createInterface({input:child.stdout});
 function next(){return new Promise((resolve,reject)=>{const timer=setTimeout(()=>reject(new Error('fixture reply timeout: '+stderr)),15000);lines.once('line',line=>{clearTimeout(timer);try{resolve(JSON.parse(line))}catch(e){reject(e)}})})}
 async function command(value){const response=next();child.stdin.write(value+'\n');return response}
 let browser;
 try{
  const fixture=await next();
  browser=await chromium.launch({headless:true,args:['--no-sandbox'],...(process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE?{executablePath:process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE}:{})});
  const page=await browser.newPage(),requests=[],errors=[],observations=[];
  page.on('request',r=>{if(r.url().includes('/api/')){const path=r.url().split('/api/')[1];let operation=null,body=null;try{body=r.postDataJSON();operation=body?.operation||null}catch{}requests.push({path,operation,body})}});
  page.on('pageerror',e=>errors.push(e.message));
  await page.goto(fixture.origin);await page.getByLabel('Local login code').fill(fixture.code);await page.getByRole('button',{name:'Unlock dashboard'}).click();
  await page.getByRole('button',{name:'Brain map',exact:true}).click();await page.getByText(/memories loaded · no graph pages/).waitFor();await page.getByRole('button',{name:'Memory overview (2D)',exact:true}).click();await page.getByRole('button',{name:'Query snapshot',exact:true}).click();const entryRequests=requests.splice(0);assertRepresentationReads(entryRequests);assert(entryRequests.filter(x=>x.path==='brain-stream').length<=1,'at most one automatic collection subscription at entry');assert(entryRequests.some(x=>x.path==='memories'));assert(entryRequests.every(x=>['overview','login','memories','brain-map','brain-stream','atlas-representations'].includes(x.path)||(x.path==='knowledge'&&['knowledge_status','source_graph'].includes(x.operation))),'whole-entry reads include only authorized source graph/status, not focused-node reads');
  async function load(){await page.getByRole('button',{name:'Load brain map',exact:true}).click();await page.getByText('Loading scoped graph…',{exact:true}).waitFor({state:'hidden'})}
  const fallback=page.getByText('Map renderer unavailable. The complete filtered returned sample remains in the table below. Reload the graph to try again.',{exact:true});
  for(const fault of ['exception','deadline'])for(const width of [1440,390]){
   await page.setViewportSize({width,height:900});
   await page.getByLabel('Brain map query').fill('Cobalt');await load();
   const count=await page.locator('.brain-table tbody tr').count(),edges=await page.locator('.brain-edge-list li').count();
   assert(count>=2,'real graph must exercise pairwise layout');
   await page.locator('[data-brain-node]').first().waitFor();
   // Browser-only fault injection: no production test flag or engine mutation.
   await page.evaluate(fault=>{
    window.__savedRendererSqrt=Math.sqrt;window.__savedRendererNow=Object.getOwnPropertyDescriptor(performance,'now');
    window.__rendererFaultCalls=0;let offset=0;const now=performance.now.bind(performance);
    if(fault==='deadline')Object.defineProperty(performance,'now',{configurable:true,value:()=>now()+offset});
    Math.sqrt=n=>{window.__rendererFaultCalls++;if(fault==='exception')throw new Error('SYNTHETIC_PRIVATE_RENDERER_DIAGNOSTIC');offset+=64;return window.__savedRendererSqrt(n)};
   },fault);
   const start=performance.now();await load();
   assert(await page.evaluate(()=>window.__rendererFaultCalls)>0,'fault must reach the real layout');
   console.log('Actual layout fault reached; awaiting table-preserving fallback',fault,width);
   await fallback.waitFor({timeout:3000});
   const fallbackMs=performance.now()-start;
   assert.equal(await page.locator('[data-brain-node]').count(),0);
   assert.equal(await page.locator('.brain-table tbody tr').count(),count);
   assert.equal(await page.locator('.brain-edge-list li').count(),edges);
   assert(!(await page.locator('body').textContent()).includes('SYNTHETIC_PRIVATE_RENDERER_DIAGNOSTIC'));
   fs.mkdirSync(path.join(__dirname,fault==='deadline'?'reviews/layout-budget':'reviews/renderer-recovery'),{recursive:true});
   await page.screenshot({path:path.join(__dirname,fault==='deadline'?'reviews/layout-budget':'reviews/renderer-recovery',width===1440?'desktop.png':'mobile.png'),fullPage:true});
   const attempts=await page.evaluate(()=>window.__rendererFaultCalls);assert(attempts>0);
   const graphReads=requests.filter(x=>x.path==='brain-map').length;
   await page.getByLabel('Filter returned nodes').fill(fixture.memory_id);
   assert.equal(await page.locator('.brain-table tbody tr').count(),1);
   const inspect=page.locator('.brain-table').getByRole('button',{name:'Inspect graph memory '+fixture.memory_id,exact:true});
   await inspect.focus();await page.keyboard.press('Enter');
   await page.getByRole('dialog').locator('.full-content').waitFor();
   assert.equal(await page.getByRole('dialog').locator('.full-content').textContent(),'Cobalt atlas reviewed project.');
   await page.keyboard.press('Escape');
   await page.getByLabel('Filter returned nodes').fill('');
   await page.getByRole('button',{name:'Zoom in',exact:true}).click();await page.getByLabel('Arrange by node type',{exact:true}).check();
   assert.equal(await page.evaluate(()=>window.__rendererFaultCalls),attempts,'view/filter changes must not retry a failed renderer');
   assert.equal(requests.filter(x=>x.path==='brain-map').length,graphReads,'fallback/inspector must not fetch hidden neighbors');
   assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth));
   await page.getByRole('button',{name:'Use graph table',exact:true}).click();
   assert(await page.getByRole('region',{name:'Graph node table, scrollable'}).evaluate(n=>document.activeElement===n));
   observations.push({fault,width,nodes:count,edges,fallback_ms:fallbackMs,full_interaction_ms:performance.now()-start,layout_fault_observed:true,inspector:true});
   await page.evaluate(()=>{Math.sqrt=window.__savedRendererSqrt;delete window.__savedRendererSqrt;if(window.__savedRendererNow)Object.defineProperty(performance,'now',window.__savedRendererNow);else delete performance.now;delete window.__savedRendererNow});
   // Recovery is explicit: restore the test fault and accept a fresh real graph.
   await load();await page.locator('[data-brain-node]').first().waitFor();assert.equal(await fallback.count(),0);
   assert.equal(await page.locator('.brain-table tbody tr').count(),count);
   await page.getByLabel('Arrange by node type',{exact:true}).uncheck();
  }
  // Revocation while failed must remove the table, not preserve stale private UI.
  await page.evaluate(()=>{const sqrt=Math.sqrt,now=performance.now.bind(performance);let offset=0;Object.defineProperty(performance,'now',{configurable:true,value:()=>now()+offset});Math.sqrt=n=>{offset+=64;return sqrt(n)}});await load();await fallback.waitFor();
  await command('revoke');await page.locator('.brain-table').getByRole('button',{name:'Inspect graph memory '+fixture.memory_id,exact:true}).click();
  await page.getByLabel('Local login code').waitFor();assert.equal(await page.locator('.brain-table').count(),0);assert.equal(await fallback.count(),0);assert.equal(await page.getByRole('dialog').count(),0);
  assert.deepEqual([...new Set(requests.map(x=>x.path))].filter(x=>!['overview','login','brain-map','memory','knowledge','brain-stream','memories'].includes(x)),[]);
  await require('./workspace-navigation.cjs').assertSafeRouteStorage(page);  assert.deepEqual(await page.evaluate(()=>({local:localStorage.length,session:Object.keys(sessionStorage).filter(key=>key!=='palimpsest-view').length,cookies:document.cookie})),{local:0,session:0,cookies:''});
  // React may report the deliberately thrown synthetic exception to the console;
  // a caught boundary must not produce an uncaught browser pageerror.
  assert.deepEqual(errors,[]);
  fs.mkdirSync(path.join(__dirname,'../.palimpsest/evidence'),{recursive:true});
  fs.writeFileSync(path.join(__dirname,'../.palimpsest/evidence/renderer-browser-observations.json'),JSON.stringify({version:'renderer-recovery-budget-v1',path:'actual authenticated loopback HTTP viewer in Chromium',observations,production:false,comparative_gain:null,frame_heap_bound:null},null,2));
  console.log('PASS actual renderer exception/deadline → fixed fallback → complete filtered table/edges → keyboard authenticated inspector → explicit fresh-graph recovery; desktop/mobile, no hidden fetch, revoked-session clears failed graph',JSON.stringify(observations));
 }finally{
  if(browser)await browser.close();child.stdin.end('stop\n');const result=await Promise.race([exited,new Promise(resolve=>setTimeout(()=>resolve(null),7000))]);if(!result){child.kill('SIGKILL');throw new Error('fixture cleanup timeout')}if(result.code!==0)throw new Error('fixture failed: '+stderr);
 }
})().catch(e=>{console.error(e);process.exitCode=1});
