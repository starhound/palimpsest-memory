// Authenticated Chromium -> viewer -> actual engine. Only fault cases intercept responses.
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
  const fixture=await next();await command('dense');browser=await chromium.launch({headless:true,args:['--no-sandbox'],...(process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE?{executablePath:process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE}:{})});
  const page=await browser.newPage(),requests=[],errors=[],observations=[];page.setDefaultTimeout(3000);
  page.on('pageerror',e=>errors.push(e.message));page.on('request',r=>{if(r.url().endsWith('/api/brain-map'))requests.push(r.postDataJSON())});
  // Passive test-only clone of actual browser bytes: CDP may discard streamed
  // response bodies before Playwright response.json can read them. No route mock.
  await page.addInitScript(()=>{window.__neighborhoodBodies=[];const original=window.fetch;window.fetch=async(...args)=>{const response=await original(...args);if(response.url.endsWith('/api/brain-map')&&response.ok){const request=JSON.parse(args[1].body);response.clone().json().then(graph=>window.__neighborhoodBodies.push({request,graph})).catch(()=>{})}return response}});
  await page.goto(fixture.origin);await page.getByLabel('Local login code').fill(fixture.code);await page.getByRole('button',{name:'Unlock dashboard'}).click();await page.getByRole('button',{name:'Brain map',exact:true}).click();await page.getByText(/memories loaded · no graph pages/).waitFor();await page.getByRole('button',{name:'Memory overview (2D)',exact:true}).click();await page.getByRole('button',{name:'Query snapshot',exact:true}).click();
  async function settled(){await page.getByText('Loading scoped graph…',{exact:true}).waitFor({state:'hidden'})}
  async function load(){await page.getByRole('button',{name:'Load brain map',exact:true}).click();await settled()}
  await page.getByLabel('Brain map query').fill('Cobalt');await load();assert(await page.locator('.brain-table tbody tr').count()>24,'real eligible bounded cohort must exceed initial server allowance');
  console.log('Real eligible graph loaded; requiring server-neighborhood opt-in');
  await page.getByLabel('Load server neighborhoods',{exact:true}).check();assert.equal(await page.locator('.brain-table').count(),0);
  for(const width of [1440,390]){
   await page.setViewportSize({width,height:900});const times=[];
   for(let i=0;i<3;i++){
    const begin=performance.now();await load();await page.getByText('Server neighborhood: 24 nodes',{exact:false}).waitFor();times.push(performance.now()-begin);
    assert.equal(requests.at(-1).neighborhood_nodes,24);assert.equal(await page.locator('.brain-table tbody tr').count(),24);
   }
   assert(Math.max(...times)<1500,'prespecified descriptive loopback settle budget');
   const before=requests.length;
   const captured=await page.evaluate(()=>window.__neighborhoodBodies.length);
   await page.getByRole('button',{name:'Load up to 24 more server nodes',exact:true}).click();await settled();
   await page.waitForFunction(count=>window.__neighborhoodBodies.slice(count).some(item=>item.request.neighborhood_nodes===48),captured);
   const graph=await page.evaluate(count=>window.__neighborhoodBodies.slice(count).find(item=>item.request.neighborhood_nodes===48).graph,captured);
   assert.equal(requests.length,before+1);assert.equal(requests.at(-1).neighborhood_nodes,48);assert.equal(requests.at(-1).anchor_node,graph.neighborhood.anchor);
   assert(graph.nodes.length>24&&graph.nodes.length<=48);assert.equal(await page.locator('.brain-table tbody tr').count(),graph.nodes.length);
   const reads=requests.length;await page.getByRole('button',{name:'Zoom in',exact:true}).click();await page.getByRole('button',{name:'Zoom out',exact:true}).click();assert.equal(requests.length,reads);
   const own=graph.nodes.find(n=>n.memory_id===fixture.memory_id);assert(own,'actual authorized original record must be present');
   await page.getByLabel('Server neighborhood anchor',{exact:true}).selectOption(own.id);await settled();
   await page.locator('.brain-table').getByRole('button',{name:'Inspect graph memory '+fixture.memory_id,exact:true}).focus();await page.keyboard.press('Enter');await page.getByRole('dialog').locator('.full-content').waitFor();assert.equal(await page.getByRole('dialog').locator('.full-content').textContent(),'Cobalt atlas reviewed project.');await page.keyboard.press('Escape');
   fs.mkdirSync(path.join(__dirname,'reviews/server-neighborhood'),{recursive:true});await page.locator('.brain-map').screenshot({path:path.join(__dirname,'reviews/server-neighborhood',width===1440?'desktop.png':'mobile.png')});
   assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth));observations.push({width,samples:3,settle_ms:times,source:'actual authenticated disposable viewer/engine; natural clock',source_node_cap:60,source_edge_cap:100,source_byte_cap:12000,expanded_nodes:graph.nodes.length});
  }
  // Hold a real expansion after it reached the viewer. Old authorized snapshots must disappear while pending.
  let release,entered;const ready=new Promise(r=>entered=r),held=new Promise(r=>release=r);
  await page.route('**/api/brain-map',async route=>{const response=await route.fetch();entered();await held;await route.fulfill({response})});
  const click=page.getByRole('button',{name:'Load up to 24 more server nodes',exact:true}).click();await ready;assert.equal(await page.locator('.brain-table').count(),0);release();await click;await settled();await page.unroute('**/api/brain-map');
  // Malformed/legacy server response must not silently masquerade as neighborhood mode.
  await page.route('**/api/brain-map',async route=>{const response=await route.fetch();const value=await response.json();delete value.neighborhood;await route.fulfill({json:value})});
  await load();await page.getByRole('alert').filter({hasText:'Unsupported server neighborhood response'}).waitFor();assert.equal(await page.locator('.brain-table').count(),0);await page.unroute('**/api/brain-map');
  await load();const refreshCount=await page.evaluate(()=>window.__neighborhoodBodies.length);await page.getByRole('button',{name:'Load up to 24 more server nodes',exact:true}).click();await settled();await page.waitForFunction(count=>window.__neighborhoodBodies.slice(count).some(item=>item.request.neighborhood_nodes===48),refreshCount);const refreshed=await page.evaluate(count=>window.__neighborhoodBodies.slice(count).find(item=>item.request.neighborhood_nodes===48).graph,refreshCount);const ownAnchor=refreshed.nodes.find(n=>n.memory_id===fixture.memory_id)?.id;assert(ownAnchor);await page.getByLabel('Server neighborhood anchor',{exact:true}).selectOption(ownAnchor);await settled();await command('forget');await page.getByRole('button',{name:'Load up to 24 more server nodes',exact:true}).click();await settled();await page.getByText('Server anchor unavailable. Reload to select from current admitted evidence.',{exact:true}).waitFor();assert.equal(await page.locator('.brain-table tbody tr').count(),0);assert(!(await page.locator('.brain-map').innerText()).includes('Cobalt atlas reviewed project.'));
  await page.getByRole('button',{name:'Reset server neighborhood',exact:true}).click();await settled();assert(await page.locator('.brain-table tbody tr').count()>0);
  await command('revoke');await page.getByRole('button',{name:'Load up to 24 more server nodes',exact:true}).click();await page.getByLabel('Local login code').waitFor();assert.equal(await page.locator('.brain-table').count(),0);
  assert(requests.filter(r=>r.query?.trim()).every(r=>Object.keys(r).every(k=>['query','include_bsc','neighborhood_nodes','anchor_node'].includes(k))));assert(requests.filter(r=>!r.query?.trim()).every(r=>Object.keys(r).every(k=>['query','include_bsc','overview_page'].includes(k))));assert.deepEqual(errors,[]);fs.mkdirSync(path.join(__dirname,'../.palimpsest/evidence'),{recursive:true});fs.writeFileSync(path.join(__dirname,'../.palimpsest/evidence/server-ui-browser-observations.json'),JSON.stringify({version:'server-neighborhood-browser-v1',slo_ms:1500,observations,hard_frame_heap_bound:null,production:false,comparative_gain:null},null,2));
  console.log('PASS server neighborhoods: real authenticated progressive HTTP, keyboard inspector, pending snapshot clearing, invalid metadata, forgotten-anchor suppression/reset, revocation, desktop/mobile',JSON.stringify(observations));
 }finally{
  if(browser)await browser.close();child.stdin.end('stop\n');const result=await Promise.race([exited,new Promise(resolve=>setTimeout(()=>resolve(null),7000))]);if(!result){child.kill('SIGKILL');throw new Error('fixture cleanup timeout')}if(result.code!==0)throw new Error('fixture failed: '+stderr);
 }
})().catch(e=>{console.error(e);process.exitCode=1});
