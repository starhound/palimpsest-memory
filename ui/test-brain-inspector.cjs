const {assertRepresentationReads}=require('./atlas-entry-requests.cjs');
// Actual disposable Service → authenticated HTTP → viewer → Chromium.
const {chromium}=require('playwright');
const {spawn}=require('node:child_process');
const path=require('node:path'),assert=require('node:assert/strict'),readline=require('node:readline');
(async()=>{
 const child=spawn(process.env.PALIMPSEST_TEST_PYTHON||'python',['-u','-m','tests.brain_browser_fixture'],{cwd:path.resolve(__dirname,'..'),stdio:['pipe','pipe','pipe']});
 let stderr='';child.stderr.on('data',d=>stderr+=d);
 const exited=new Promise(resolve=>child.on('exit',(code,signal)=>resolve({code,signal})));
 require('node:fs').mkdirSync(path.join(__dirname,'../.palimpsest/evidence'),{recursive:true});
 const lines=readline.createInterface({input:child.stdout});
 function next(){return new Promise((resolve,reject)=>{const timer=setTimeout(()=>reject(new Error('fixture reply timeout: '+stderr)),15000);lines.once('line',line=>{clearTimeout(timer);try{resolve(JSON.parse(line))}catch(e){reject(e)}})})}
 async function command(value){const response=next();child.stdin.write(value+'\n');return response}
 let browser;
 try{
  const fixture=await next();
  browser=await chromium.launch({headless:true,args:['--no-sandbox'],...(process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE?{executablePath:process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE}:{})});
  const page=await browser.newPage();const errors=[],requests=[];page.on('pageerror',e=>errors.push(e.message));page.on('request',r=>{if(r.url().includes('/api/')){const path=r.url().split('/api/')[1];let operation=null,body=null;try{body=r.postDataJSON();operation=body?.operation||null}catch{}requests.push({path,operation,body})}});
  await page.goto(fixture.origin);await page.getByLabel('Local login code').fill(fixture.code);await page.getByRole('button',{name:'Unlock dashboard'}).click();
  await page.getByRole('button',{name:'Brain map',exact:true}).click({timeout:3000});await page.getByText(/memories loaded · no graph pages/).waitFor();await page.getByRole('button',{name:'Memory overview (2D)',exact:true}).click();await page.getByRole('button',{name:'Query snapshot',exact:true}).click();
  await page.getByLabel('Brain map query').fill('Cobalt');await page.getByLabel('Compute experimental Binary Spatter Codes').check();await page.getByRole('button',{name:'Load brain map',exact:true}).click();
  const node=page.getByRole('button',{name:'Inspect graph memory '+fixture.memory_id,exact:true}).first();
  await node.waitFor();assert.equal(await page.locator('[data-brain-node][data-type="memory"]').count(),1);assert.equal(await page.locator('[data-brain-node][data-type="experimental_bsc"]').count(),1);
  assert(!(await page.locator('body').textContent()).includes('hidden private'));
  const entryRequests=requests.splice(0);assertRepresentationReads(entryRequests);assert(entryRequests.filter(x=>x.path==='brain-stream').length<=1,'at most one automatic collection subscription at entry');assert(entryRequests.some(x=>x.path==='memories'),'whole-collection entry explicitly reads scoped inventory');assert(entryRequests.every(x=>['overview','login','memories','brain-map','brain-stream','atlas-representations'].includes(x.path)||(x.path==='knowledge'&&['knowledge_status','source_graph'].includes(x.operation))),'entry reads only the bounded inventory and authorized source graph, not hidden expansion');
  for(const width of [1440,390]){
   await page.setViewportSize({width,height:900});await node.focus();await page.keyboard.press('Enter');
   await page.getByRole('dialog').locator('.full-content').waitFor();assert.equal(await page.getByRole('dialog').locator('.full-content').textContent(),'Cobalt atlas reviewed project.');
   assert((await page.getByRole('dialog').textContent()).includes('Provenance'));assert.equal(await node.getAttribute('aria-pressed'),'true');
   await page.keyboard.press('Escape');assert.equal(await page.getByRole('dialog').count(),0);assert(await node.evaluate(n=>document.activeElement===n));assert.equal(await node.getAttribute('aria-pressed'),'false');
   assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),'map must fit viewport');
   require('node:fs').mkdirSync(path.join(__dirname,'reviews/brain-inspector'),{recursive:true});await page.screenshot({path:path.join(__dirname,'reviews/brain-inspector',width===1440?'desktop.png':'mobile.png'),fullPage:true});
  }
  assert.deepEqual([...new Set(requests.map(x=>x.path))].filter(x=>!['overview','login','brain-map','memory','knowledge','brain-stream','memories'].includes(x)),[],'node selection must not load neighbors');
  await page.getByLabel('Brain map query').fill('unrelatedquasar');assert.equal(await page.locator('[data-brain-node]').count(),0,'query edit removes old graph');await page.getByRole('button',{name:'Load brain map',exact:true}).click();await page.getByText('No eligible graph nodes matched.',{exact:true}).waitFor();
  await page.getByLabel('Brain map query').fill('Cobalt');await page.getByRole('button',{name:'Load brain map',exact:true}).click();await node.waitFor();
  await command('revoke');await node.click();await page.getByLabel('Local login code').waitFor();assert.equal(await page.getByRole('dialog').count(),0);assert.equal(await page.locator('[data-brain-node]').count(),0);
  const renewed=await command('code');await page.getByLabel('Local login code').fill(renewed.code);await page.getByRole('button',{name:'Unlock dashboard'}).click();await page.getByRole('button',{name:'Query snapshot',exact:true}).click();await page.getByLabel('Brain map query').fill('Cobalt');await page.getByRole('button',{name:'Load brain map',exact:true}).click();await node.waitFor();
  const measurements=await page.evaluate(async()=>{const observations=[];for(let i=0;i<5;i++){const start=performance.now();const r=await fetch('/api/brain-map',{method:'POST',headers:{'Content-Type':'application/json','X-Palimpsest-UI':'1'},body:JSON.stringify({query:'Cobalt',include_bsc:true})});const graph=await r.json();if(!r.ok||graph.nodes.filter(n=>n.type==='memory').length!==1)throw new Error('invalid measured graph');observations.push({wall_ms:performance.now()-start,nodes:graph.counts.nodes,edges:graph.counts.edges,result_utf8_bytes:new TextEncoder().encode(JSON.stringify(graph)).length})}return observations});
  require('node:fs').writeFileSync(path.join(__dirname,'../.palimpsest/evidence/inspector-browser-observations.json'),JSON.stringify({version:'brain-inspector-observations-v1',path:'Chromium loopback viewer to authenticated HTTP Service',samples:measurements,comparative_gain:null,relay_latency:null,task_benefit:null},null,2));
  await command('forget');await node.click();await page.getByRole('dialog').getByRole('heading',{name:'Record details unavailable',exact:true}).waitFor();assert.equal(await page.getByRole('dialog').locator('.full-content').count(),0);await page.keyboard.press('Escape');
  await page.getByRole('button',{name:'Load brain map',exact:true}).click();await page.getByText('No eligible graph nodes matched.',{exact:true}).waitFor();
  await command('revoke');await page.getByRole('button',{name:'Load brain map',exact:true}).click();await page.getByLabel('Local login code').waitFor();assert.equal(await page.getByRole('dialog').count(),0);assert.equal(await page.locator('[data-brain-node]').count(),0);
  await require('./workspace-navigation.cjs').assertSafeRouteStorage(page);  assert.deepEqual(await page.evaluate(()=>({local:localStorage.length,session:Object.keys(sessionStorage).filter(key=>key!=='palimpsest-view').length,cookies:document.cookie})),{local:0,session:0,cookies:''});assert.deepEqual(errors,[]);
  console.log('PASS actual graph inspector: Service/HTTP/viewer/Chromium, scoped real graph, keyboard/focus, query filtering, deletion, revoked login, no neighbor reads/storage, desktop/mobile');
 }finally{
  if(browser)await browser.close();child.stdin.end('stop\n');const result=await Promise.race([exited,new Promise(resolve=>setTimeout(()=>resolve(null),7000))]);if(!result){child.kill('SIGKILL');throw new Error('fixture cleanup timeout')}if(result.code!==0)throw new Error('fixture failed: '+stderr);
 }
})().catch(e=>{console.error(e);process.exitCode=1});
