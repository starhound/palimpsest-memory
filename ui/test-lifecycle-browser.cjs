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
  const page=await browser.newPage();const errors=[],requests=[];page.on('pageerror',e=>errors.push(e.message));page.on('request',r=>{if(r.url().includes('/api/'))requests.push(r.url().split('/api/')[1])});
  await page.goto(fixture.origin);await page.getByLabel('Local login code').fill(fixture.code);await page.getByRole('button',{name:'Unlock dashboard'}).click();
  await page.getByRole('button',{name:'Brain map',exact:true}).click({timeout:3000});await page.getByRole('button',{name:'Query snapshot',exact:true}).click();
  async function load(query){await page.getByLabel('Brain map query').fill(query);await page.getByRole('button',{name:'Load brain map',exact:true}).click();await page.getByText('Loading scoped graph…',{exact:true}).waitFor({state:'hidden'})}
  await load('Cobalt');
  const mapNode=page.locator('[data-brain-node][data-type="memory"]');await mapNode.waitFor();
  assert.equal(await mapNode.locator('[data-lifecycle-glyph]').count(),4,'graph must render four independently shaped lifecycle marks');
  assert.equal(await page.locator('.brain-table .lifecycle-badges').count(),1);
  await page.getByRole('group',{name:'Lifecycle legend',exact:true}).getByText('not calibrated truth probabilities',{exact:false}).waitFor();
  await mapNode.focus();await page.keyboard.press('Enter');
  await page.getByRole('dialog').getByText('Evidence bound',{exact:true}).waitFor();
  await page.keyboard.press('Escape');
  const observed=await page.evaluate(async()=>{const start=performance.now();const r=await fetch('/api/brain-map',{method:'POST',headers:{'Content-Type':'application/json','X-Palimpsest-UI':'1'},body:JSON.stringify({query:'Cobalt'})});const graph=await r.json();return {wall_ms:performance.now()-start,status:r.status,nodes:graph.counts.nodes,bytes:new TextEncoder().encode(JSON.stringify(graph)).length,lifecycle:graph.nodes.find(n=>n.type==='memory').lifecycle}});
  assert.equal(observed.status,200);assert.equal(observed.lifecycle.provenance_status,'verified');
  await command('stale');await load('Cobalt');assert.equal(await page.locator('[data-brain-node]').count(),0,'no widening recall to show stale badges');
  await page.getByRole('button',{name:'All memories',exact:true}).click();
  await page.getByRole('button',{name:'Inspect memory '+fixture.memory_id,exact:true}).waitFor();
  const renderedRecords=await page.locator('[data-record]').evaluateAll(nodes=>nodes.map(n=>n.dataset.record));
  assert.deepEqual(
   renderedRecords.sort(),[fixture.memory_id,fixture.legacy_id].sort(),
   'browser inventory must contain only the current principal authorized records'
  );
  assert.equal(
   await page.getByText('Cobalt hidden private payload.',{exact:true}).count(),0,
   'foreign private content must not render in the inventory'
  );
  await page.getByRole('button',{name:'Inspect memory '+fixture.memory_id,exact:true}).click();
  await page.getByRole('dialog').getByText('Freshness unverified',{exact:true}).waitFor();await page.keyboard.press('Escape');
  const legacy=page.locator('[data-record="'+fixture.legacy_id+'"]');await legacy.getByText('Unverified provenance',{exact:true}).waitFor();
  await legacy.getByRole('button',{name:'Inspect memory '+fixture.legacy_id,exact:true}).click();await page.getByRole('dialog').getByText('Unverified provenance',{exact:true}).waitFor();await page.keyboard.press('Escape');
  await page.getByRole('button',{name:'Brain map',exact:true}).click();await page.getByRole('button',{name:'Query snapshot',exact:true}).click();await load('Amber');assert.equal(await page.locator('[data-brain-node]').count(),0,'unverified inventory is not graph eligibility');
  // Deliberate synthetic overlap/unknown rendering fixture, NOT production admission.
  const current={version:'brain-map-v1',nodes:[{id:'synthetic-overlap',type:'memory',memory_id:'synthetic',preview:'Synthetic overlap — rendering only',lifecycle:{version:'memory-lifecycle-labels-v1',status:'active',provenance_status:'legacy',stale_status:'unverifiable',conflict_status:'unresolved'}},{id:'synthetic-unknown',type:'memory',memory_id:'synthetic-unknown',preview:'Synthetic missing labels — rendering only'}],edges:[],counts:{nodes:2,edges:0},truncated:false,live_activity:false,exhaustive:false};
  await page.route('**/api/brain-map',route=>route.fulfill({json:current}));await load('synthetic rendering only');
  for(const text of ['Unverified provenance','Freshness unverified','Unresolved conflict','Provenance unknown'])await page.locator('.brain-table').getByText(text,{exact:true}).waitFor();
  const dir=path.join(__dirname,'reviews/lifecycle-labels');require('node:fs').mkdirSync(dir,{recursive:true});
  for(const width of [1440,390])for(const contrast of ['none','active']){
   await page.setViewportSize({width,height:1000});await page.emulateMedia({forcedColors:contrast,reducedMotion:'reduce'});
   await page.waitForFunction(()=>document.querySelectorAll('[data-lifecycle-glyph]').length===8);
   assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth));
   assert.equal(await page.locator('[data-brain-node][data-type="memory"]').count(),2);
   if(contrast==='active')assert.equal(await page.locator('.lifecycle-badge').first().evaluate(n=>getComputedStyle(n).borderTopStyle),'solid');
   await page.screenshot({path:path.join(dir,width+'-'+contrast+'.png'),fullPage:true});
  }
  await page.unroute('**/api/brain-map');await command('revoke');await load('Cobalt');await page.getByLabel('Local login code').waitFor();assert.equal(await page.locator('[data-brain-node]').count(),0);
  assert.deepEqual(errors,[]);
  require('node:fs').writeFileSync(path.join(__dirname,'../.palimpsest/evidence/lifecycle-browser-observation.json'),JSON.stringify({kind:'actual-authenticated-loopback-public-path',observation:observed,synthetic_render_cases:{nodes:2,widths:[1440,390],forced_colors:['none','active']},production_activation:false,comparative_gain:null},null,2));
  console.log('PASS lifecycle browser: actual scoped graph/inspector/inventory, real stale and unverified suppression, synthetic overlap/unknown, desktop/mobile forced colors, revocation');
 }finally{
  if(browser)await browser.close();child.stdin.end('stop\n');const result=await Promise.race([exited,new Promise(resolve=>setTimeout(()=>resolve(null),7000))]);if(!result){child.kill('SIGKILL');throw new Error('fixture cleanup timeout')}if(result.code!==0)throw new Error('fixture failed: '+stderr);
 }
})().catch(e=>{console.error(e);process.exitCode=1});
