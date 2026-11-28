// Actual synthetic Service -> authenticated HTTP -> viewer -> Chromium, no positive route mocks.
const {chromium}=require('playwright');
const {spawn}=require('node:child_process');
const path=require('node:path'),assert=require('node:assert/strict'),readline=require('node:readline'),fs=require('node:fs');
(async()=>{
 const child=spawn(process.env.PALIMPSEST_TEST_PYTHON||'python',['-u','-m','tests.brain_browser_fixture'],{cwd:path.resolve(__dirname,'..'),stdio:['pipe','pipe','pipe']});
 let stderr='';child.stderr.on('data',d=>stderr+=d);
 const exited=new Promise(resolve=>child.on('exit',(code,signal)=>resolve({code,signal})));
 const lines=readline.createInterface({input:child.stdout});
 function next(){return new Promise((resolve,reject)=>{const timer=setTimeout(()=>reject(new Error('fixture timeout: '+stderr)),15000);lines.once('line',line=>{clearTimeout(timer);try{resolve(JSON.parse(line))}catch(e){reject(e)}})})}
 async function command(value){const reply=next();child.stdin.write(value+'\n');return reply}
 let browser;
 try{
  const fixture=await next();browser=await chromium.launch({headless:true,args:['--no-sandbox'],...(process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE?{executablePath:process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE}:{})});
  const page=await browser.newPage();page.setDefaultTimeout(3000);const errors=[],observations=[];page.on('pageerror',e=>errors.push(e.message));
  // Capture actual streamed browser bytes without relying on CDP body retention.
  await page.addInitScript(()=>{window.__observedBodies=[];const original=window.fetch;window.fetch=async(...args)=>{const response=await original(...args);if(response.url.endsWith('/api/brain-observe')&&response.ok)response.clone().json().then(out=>window.__observedBodies.push(out)).catch(()=>{});return response}});
  await page.goto(fixture.origin);await page.getByLabel('Local login code').fill(fixture.code);await page.getByRole('button',{name:'Unlock dashboard'}).click();await page.getByRole('button',{name:'Brain map',exact:true}).click();await page.getByText(/memories loaded · no graph pages/).waitFor();await page.getByRole('button',{name:'Memory overview (2D)',exact:true}).click();await page.getByRole('button',{name:'Query snapshot',exact:true}).click();
  await page.getByLabel('Brain map query').fill('Cobalt');await page.getByRole('button',{name:'Load brain map',exact:true}).click();await page.locator('[data-brain-node]').first().waitFor();
  assert.equal(await page.locator('[data-observed-pulse]').count(),0,'ordinary map load must not fabricate observed activity');
  assert.equal(await page.evaluate(async()=>{const r=await fetch('/api/brain-observe',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({query:'Cobalt'})});return r.status}),403,'CSRF header required even with an authenticated browser cookie');
  for(const width of [1440,390]){
   await page.setViewportSize({width,height:900});const start=performance.now();
   await page.getByRole('button',{name:'Observe one search',exact:true}).waitFor({timeout:1500});
   const captured=await page.evaluate(()=>window.__observedBodies.length);
   await page.getByRole('button',{name:'Observe one search',exact:true}).click({timeout:1500});
   await page.waitForFunction(count=>window.__observedBodies.length>count,captured);
   const out=await page.evaluate(count=>window.__observedBodies[count],captured);assert.equal(out.version,'brain-observation-v1');assert.equal(out.activity.events.length,1);
   const event=out.activity.events[0],edge=event.edges[0];
   await page.locator('[data-observed-pulse]').waitFor();
   const pulse=page.locator('[data-observed-pulse]');assert.equal(await pulse.count(),1);
   assert.equal(await pulse.getAttribute('data-event-id'),event.id);assert.equal(await pulse.getAttribute('data-source'),edge.source);assert.equal(await pulse.getAttribute('data-target'),edge.target);
   assert(await pulse.evaluate(n=>n.getAnimations().some(a=>a.effect.getTiming().iterations===1)),'recorded packet must own a one-shot animation independently of paused illustrative SMIL');
   const initial=await pulse.evaluate(n=>{const m=n.getCTM();return [m.e,m.f]});
   await page.waitForFunction(initial=>{const node=document.querySelector('[data-observed-pulse]'),m=node?.getCTM();return m&&Math.hypot(m.e-initial[0],m.f-initial[1])>1},initial,{timeout:1000});
   assert.equal(await page.locator('[data-brain-node][data-type="experimental_bsc"]').count(),0);
   assert((await page.locator('[aria-label="Observed search evidence"]').textContent()).includes('1 recorded citation path'));
   assert(!(await page.locator('body').textContent()).includes('hidden private'));
   assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth));
   const dir=path.join(__dirname,'reviews/observed-search');fs.mkdirSync(dir,{recursive:true});await page.screenshot({path:path.join(dir,width===1440?'desktop.png':'mobile.png'),fullPage:true});
   observations.push({width,wall_ms:performance.now()-start,events:1,edges:1});
   await pulse.waitFor({state:'detached',timeout:4500});
  }
  await page.emulateMedia({reducedMotion:'reduce'});await page.getByRole('button',{name:'Observe one search',exact:true}).click();await page.getByText('1 recorded citation path',{exact:false}).waitFor();assert.equal(await page.locator('[data-observed-pulse]').count(),0);
  await page.emulateMedia({reducedMotion:'no-preference'});await page.getByRole('button',{name:'Observe one search',exact:true}).click();await page.locator('[data-observed-pulse]').waitFor();await page.getByRole('button',{name:'Stop recorded pulses',exact:true}).click();assert.equal(await page.locator('[data-observed-pulse]').count(),0);
  await page.getByLabel('Compute experimental Binary Spatter Codes').check();assert(await page.getByRole('button',{name:'Observe one search',exact:true}).isDisabled());assert.equal(await page.locator('[aria-label="Observed search evidence"]').count(),0);await page.getByLabel('Compute experimental Binary Spatter Codes').uncheck();
  await page.getByLabel('Brain map query').fill('unrelatedquasar');await page.getByRole('button',{name:'Observe one search',exact:true}).click();await page.getByText('No recorded citation paths in this observation.',{exact:true}).waitFor();assert.equal(await page.locator('[data-observed-pulse]').count(),0);
  await page.getByLabel('Brain map query').fill('Cobalt');await page.getByRole('button',{name:'Observe one search',exact:true}).click();await page.getByText('1 recorded citation path',{exact:false}).waitFor();await command('forget');await page.getByRole('button',{name:'Observe one search',exact:true}).click();await page.getByText('No eligible graph nodes matched.',{exact:true}).waitFor();assert.equal(await page.locator('[data-observed-pulse]').count(),0);
  await command('revoke');await page.getByRole('button',{name:'Observe one search',exact:true}).click();await page.getByLabel('Local login code').waitFor();assert.equal(await page.locator('[data-brain-node]').count(),0);
  await require('./workspace-navigation.cjs').assertSafeRouteStorage(page);  assert.deepEqual(errors,[]);assert.deepEqual(await page.evaluate(()=>({local:localStorage.length,session:Object.keys(sessionStorage).filter(key=>key!=='palimpsest-view').length,cookies:document.cookie})),{local:0,session:0,cookies:''});
  fs.mkdirSync(path.join(__dirname,'../.palimpsest/evidence'),{recursive:true});fs.writeFileSync(path.join(__dirname,'../.palimpsest/evidence/observed-search-browser.json'),JSON.stringify({path:'Chromium loopback viewer -> authenticated Service, disposable synthetic records',observations,limits:'Two descriptive observations including screenshot; not latency/tail/relay/agent gain'},null,2));
  console.log('PASS actual observed search evidence: HTTP receipts -> one-shot exact directed paths, expiry, missing/unrelated/private/BSC/deletion/revocation, reduced motion/text, desktop/mobile');
 }finally{
  if(browser)await browser.close();child.stdin.end('stop\n');const result=await Promise.race([exited,new Promise(resolve=>setTimeout(()=>resolve(null),7000))]);if(!result){child.kill('SIGKILL');throw new Error('fixture cleanup timeout')}if(result.code!==0)throw new Error('fixture failed: '+stderr);
 }
})().catch(e=>{console.error(e);process.exitCode=1});
