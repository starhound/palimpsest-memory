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
  const fixture=await next();await command('overview-extra');
  browser=await chromium.launch({headless:true,args:['--no-sandbox'],...(process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE?{executablePath:process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE}:{})});
  const page=await browser.newPage({viewport:{width:1440,height:1000}}),errors=[],requests=[];
  page.on('pageerror',e=>errors.push(e.message));page.on('request',r=>{if(r.url().includes('/api/'))requests.push({path:r.url().split('/api/')[1],body:r.postDataJSON()})});
  await page.goto(fixture.origin);await page.getByLabel('Local login code').fill(fixture.code);await page.getByRole('button',{name:'Unlock dashboard'}).click();
  await page.getByRole('button',{name:'Brain map',exact:true}).click();await page.getByText(/memories loaded · no graph pages/).waitFor();await page.getByRole('button',{name:'Memory overview (2D)',exact:true}).click();
  const map=page.getByRole('group',{name:'Memory evidence graph',exact:true});await map.waitFor({timeout:5000});
  const memoryNodes=page.locator('[data-brain-node][data-type="memory"]');assert.equal(await memoryNodes.count(),2,'overview loads without a query, including unrelated eligible record');
  const tableCount=await page.locator('.brain-table tbody tr').count();assert.equal(tableCount,6);
  assert(!(await page.locator('.brain-overview').textContent()).includes('hidden private'));assert(!(await page.locator('.brain-overview').textContent()).includes('Amber unreviewed'));
  const before=await page.locator('[data-brain-node]').evaluateAll(nodes=>nodes.map(n=>[n.getAttribute('data-type'),n.getAttribute('transform')]));
  await page.getByLabel('Highlight a query',{exact:true}).fill('Cobalt');await page.getByRole('button',{name:'Highlight evidence',exact:true}).click();
  await page.waitForFunction(()=>document.querySelectorAll('[data-brain-node][data-relevance="match"]').length===3);
  assert.equal(await page.locator('[data-brain-node][data-relevance="other"]').count(),3,'nonmatches stay gray, not removed');
  assert.equal(await page.locator('.brain-table tbody tr').count(),tableCount);assert.equal(await memoryNodes.count(),2);
  assert.deepEqual(await page.locator('[data-brain-node]').evaluateAll(nodes=>nodes.map(n=>[n.getAttribute('data-type'),n.getAttribute('transform')])),before,'query overlay must not relayout constellation');
  await page.getByLabel('Highlight a query',{exact:true}).fill('unrelatedquasar');await page.getByRole('button',{name:'Highlight evidence',exact:true}).click();
  await page.waitForFunction(()=>document.querySelectorAll('[data-brain-node][data-relevance="other"]').length===6);assert.equal(await memoryNodes.count(),2);
  await page.getByRole('button',{name:'Clear highlight',exact:true}).click();assert.equal(await page.locator('[data-brain-node][data-relevance="other"]').count(),0);
  await map.focus();await page.keyboard.press('+');await page.waitForFunction(()=>document.querySelector('[aria-label="Map zoom"]').textContent==='120%');await page.keyboard.press('Home');assert.equal(await page.getByLabel('Map zoom').textContent(),'100%');
  const entity=page.locator('[data-brain-node][data-type="entity"]').first();const requestCount=requests.length;await entity.click();await page.getByRole('complementary',{name:'Selected overview node'}).waitFor();assert.equal(requests.length,requestCount,'selection does not fetch neighbors');
  await map.focus();await page.keyboard.press('Escape');assert.equal(await page.getByRole('complementary',{name:'Selected overview node'}).count(),0);
  // A highlight is evidence from one snapshot, not authority after a changed read.
  await page.getByLabel('Highlight a query',{exact:true}).fill('Cobalt');await page.getByRole('button',{name:'Highlight evidence',exact:true}).click();
  await page.waitForFunction(()=>document.querySelectorAll('[data-brain-node][data-relevance="match"]').length===3);
  // The live snapshot shows newly stored real associations, not made-up pulses.
  const added=await command('overview-add');await page.waitForFunction(()=>document.querySelectorAll('[data-brain-node][data-type="memory"]').length===3,{},{timeout:9000});
  assert.equal(await page.locator('[data-observed-pulse]').count(),0,'refresh must never invent a retrieval event');
  assert.equal(await page.locator('.brain-highlight-key').count(),0,'changed snapshot must invalidate old query evidence');
  assert.equal(await page.locator('[data-brain-node][data-relevance="other"]').count(),0,'new snapshot must not inherit stale gray decisions');
  await page.getByRole('button',{name:'Inspect graph memory '+added.memory_id,exact:true}).click();await page.getByRole('button',{name:'Inspect selected memory',exact:true}).click();await page.getByRole('dialog').locator('.full-content').waitFor({timeout:3000});assert.equal(await page.getByRole('dialog').locator('.full-content').textContent(),'Cobalt newly linked reviewed record.');await page.keyboard.press('Escape');
  await page.getByLabel('Live snapshot updates',{exact:true}).uncheck();
  // The delay is synthetic; the response and abort are actual HTTP/browser work.
  let enterHeld,releaseHeld,settleHeld;
  const heldEntered=new Promise(resolve=>enterHeld=resolve),heldGate=new Promise(resolve=>releaseHeld=resolve),heldSettled=new Promise(resolve=>settleHeld=resolve);
  const holdHighlight=async route=>{enterHeld();await heldGate;settleHeld()};
  await page.route('**/api/brain-map',holdHighlight,{times:1});
  await page.getByRole('button',{name:'Highlight evidence',exact:true}).click();await heldEntered;
  const cancelledHighlight=page.waitForEvent('requestfailed',{predicate:r=>r.url().endsWith('/api/brain-map'),timeout:2000});
  await page.getByRole('button',{name:'Refresh overview',exact:true}).click();
  try{assert.equal((await cancelledHighlight).failure().errorText,'net::ERR_ABORTED')}finally{releaseHeld()}
  await heldSettled;await page.unroute('**/api/brain-map',holdHighlight);
  await page.getByText('Loading authorized memory overview…',{exact:true}).waitFor({state:'hidden'});
  assert.equal(await memoryNodes.count(),3);assert.equal(await page.locator('.brain-highlight-key').count(),0);
  assert.equal(await page.getByLabel('Highlight a query',{exact:true}).inputValue(),'Cobalt','refresh keeps user query but invalidates its old evidence');

  await page.getByLabel('Highlight a query',{exact:true}).fill('Cobalt');await page.getByRole('button',{name:'Observe one search',exact:true}).click();
  await page.getByRole('region',{name:'Observed search evidence',exact:true}).waitFor();
  assert(await page.locator('[data-observed-pulse]').count()>0,'actual observed citation receipts animate on unchanged overview');
  const fs=require('node:fs'),dir=path.join(__dirname,'reviews/brain-polish');fs.mkdirSync(dir,{recursive:true});
  await page.emulateMedia({reducedMotion:'reduce'});await page.waitForFunction(()=>document.querySelectorAll('[data-observed-pulse]').length===0);
  for(const width of [1440,390,320]){
   await page.setViewportSize({width,height:1000});await page.waitForTimeout(100);
   assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),'overview fits viewport');
   const target=await page.getByRole('button',{name:'Zoom in',exact:true}).boundingBox();assert(target.height>=40);
   await page.locator('.brain-experience').screenshot({path:path.join(dir,width===1440?'desktop.png':width===390?'mobile.png':'narrow.png')});
  }
  await memoryNodes.first().click();await page.getByRole('button',{name:'Inspect selected memory',exact:true}).click();await page.getByRole('dialog').locator('.full-content').waitFor({timeout:5000}).catch(async e=>{console.error('INSPECTOR_DIAGNOSTIC',await page.getByRole('dialog').innerText());throw e});await page.keyboard.press('Escape');assert.equal(await page.getByRole('dialog').count(),0);
  await command('forget');await page.getByRole('button',{name:'Refresh overview',exact:true}).click();await page.waitForFunction(()=>document.querySelectorAll('[data-brain-node][data-type="memory"]').length===2);
  assert.equal(await page.locator('.brain-highlight-key').count(),0);assert.equal(await page.getByRole('region',{name:'Observed search evidence',exact:true}).count(),0,'forget refresh drops old observation receipts');
  await command('revoke');await page.getByRole('button',{name:'Refresh overview',exact:true}).click();await page.getByLabel('Local login code').waitFor();assert.equal(await page.locator('[data-brain-node]').count(),0);
  await require('./workspace-navigation.cjs').assertSafeRouteStorage(page);  assert.deepEqual(await page.evaluate(()=>({local:Object.keys(localStorage),session:Object.keys(sessionStorage).filter(key=>key!=='palimpsest-view').length})),{local:[],session:0});assert.deepEqual(errors,[]);
  console.log('PASS overview-first real Service/HTTP/viewer: no required query, gray nonmatches+stable geometry, recorded observation, live snapshot update, forget/revoke, mobile/reduced-motion/no persistence');
 }finally{
  if(browser)await browser.close();child.stdin.end('stop\n');const result=await Promise.race([exited,new Promise(resolve=>setTimeout(()=>resolve(null),7000))]);if(!result){child.kill('SIGKILL');throw new Error('fixture cleanup timeout')}if(result.code!==0)throw new Error('fixture failed: '+stderr);
 }
})().catch(e=>{console.error(e);process.exitCode=1});
