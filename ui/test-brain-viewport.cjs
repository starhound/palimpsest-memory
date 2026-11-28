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
  await page.getByRole('button',{name:'Brain map',exact:true}).click({timeout:3000});await page.getByText(/memories loaded · no graph pages/).waitFor();await page.getByRole('button',{name:'Memory overview (2D)',exact:true}).click();await page.getByRole('button',{name:'Query snapshot',exact:true}).click();

  async function load(query){await page.getByLabel('Brain map query').fill(query);await page.getByRole('button',{name:'Load brain map',exact:true}).click()}
  await load('Cobalt');await page.locator('[data-brain-node][data-type="memory"]').waitFor();
  await page.locator('[data-brain-node][data-type="memory"]').click();await page.getByRole('dialog').locator('.full-content').waitFor();await page.keyboard.press('Escape');
  function sample(n,edges){const nodes=Array.from({length:n},(_,i)=>({id:'lod-'+i,type:'memory',memory_id:'fixture-'+i,preview:'Synthetic viewport fixture '+i}));return {version:'brain-map-v1',nodes,edges:Array.from({length:edges},(_,i)=>({source:nodes[i%n].id,target:nodes[(i*7+1)%n].id,relation:'synthetic_recorded_'+i,basis:'recorded'})),counts:{nodes:n,edges},truncated:false,exhaustive:false,live_activity:false}}
  // Structural LOD requires admitted coordinates; separate real-clock deadline
  // and natural-density acceptance run in renderer/states tests without this override.
  // Keep real rAF scheduling/focus, but hold callback timestamps inside the
  // structural cohort so the independent frame observer cannot turn machine
  // scheduling jitter into a renderer failure.
  await page.evaluate(()=>{window.__structuralNow=Object.getOwnPropertyDescriptor(performance,'now');window.__structuralRaf=window.requestAnimationFrame.bind(window);Object.defineProperty(performance,'now',{configurable:true,value:()=>0});window.requestAnimationFrame=callback=>window.__structuralRaf(()=>callback(0))});
  const rendererState=()=>page.evaluate(()=>{const svg=document.querySelector('[role="group"][aria-label="Memory evidence graph"]');return {svgPresent:!!svg,fallback:document.querySelector('.brain-renderer-fallback')?.innerText||null,zoom:document.querySelector('[aria-label="Map zoom"]')?.textContent||null,lod:document.querySelector('.brain-lod-status')?.textContent||null,transform:svg?.querySelector('g')?.getAttribute('transform')||null,nodeCount:document.querySelectorAll('[data-brain-node]').length}});
  const waitForFullGraph=async()=>{try{await page.waitForFunction(()=>document.querySelectorAll('[data-brain-node]').length===120)}catch(error){throw new Error(`${error.message}; renderer state: ${JSON.stringify(await rendererState())}`)}const state=await rendererState();assert(state.svgPresent,'the SVG renderer remains mounted after reset');assert.equal(state.fallback,null,'frame-budget fallback is not a culling result');assert.equal(state.zoom,'100%','reset restores the baseline zoom');assert.equal(state.nodeCount,120,'reset restores every admitted node')};
  let current=sample(120,240);await page.route('**/api/brain-map',route=>route.fulfill({json:current}));
  await load('synthetic-dense');await waitForFullGraph();
  await page.getByRole('button',{name:'Zoom out',exact:true}).click();await page.getByRole('button',{name:'Zoom out',exact:true}).click();
  await page.locator('[data-brain-cluster]').first().waitFor({timeout:3000});
  const requestsBefore=requests.filter(x=>x==='brain-map').length;
  const members=await page.locator('[data-brain-cluster]').first().getAttribute('data-member-count');assert(Number(members)>1);
  assert.equal(await page.locator('.brain-table tbody tr').count(),120);assert.equal(await page.locator('.brain-edge-list li').count(),240);
  await page.locator('[data-brain-cluster]').first().focus();await page.keyboard.press('Enter');
  assert.equal(await page.getByLabel('Map zoom').textContent(),'125%');assert.equal(await page.locator('[data-brain-cluster]').count(),0);
  assert.equal(requests.filter(x=>x==='brain-map').length,requestsBefore,'expansion must not fetch hidden neighbors');
  await page.getByRole('button',{name:'Reset view',exact:true}).click();
  for(let i=0;i<7;i++)await page.getByRole('button',{name:'Zoom in',exact:true}).click();
  const map=page.getByRole('group',{name:'Memory evidence graph',exact:true});await map.focus();
  for(let i=0;i<20;i++)await page.keyboard.press('ArrowRight');
  const culledState=await rendererState();assert(culledState.svgPresent,'the SVG remains active while offscreen nodes are culled');assert.equal(culledState.fallback,null,'renderer fallback cannot be mistaken for viewport culling');assert(await page.locator('[data-brain-node]').count()<120,'offscreen nodes must be culled');
  assert.equal(await page.locator('.brain-table tbody tr').count(),120);
  await page.getByRole('button',{name:'Reset view',exact:true}).click();
  await waitForFullGraph();
  const observations=[];
  for(const width of [1440,390]){
   await page.setViewportSize({width,height:900});
   for(const [nodes,edges] of [[24,23],[120,240]]){
    current=sample(nodes,edges);const times=[];
    for(let i=0;i<5;i++){const begin=performance.now();await load('fixture-'+width+'-'+nodes+'-'+i);await page.waitForFunction(n=>document.querySelectorAll('[data-brain-node]').length===n&&!document.body.textContent.includes('Loading scoped graph'),nodes);times.push(performance.now()-begin)}
    assert(Math.max(...times)<1500,'prespecified synthetic settle budget 1500ms');
    await page.getByRole('button',{name:'Zoom out',exact:true}).click();await page.getByRole('button',{name:'Zoom out',exact:true}).click();
    await page.locator('[data-brain-cluster]').first().waitFor();
    const counts=await page.locator('.brain-lod-status').innerText();
    assert.equal(await page.locator('.brain-table tbody tr').count(),nodes);
    assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth));
    observations.push({width,nodes,edges,settle_ms:times,status:counts});
    const fs=require('node:fs');fs.mkdirSync(path.join(__dirname,'reviews/viewport-lod'),{recursive:true});
    if(nodes===120)await page.locator('.brain-map').screenshot({path:path.join(__dirname,'reviews/viewport-lod',width===1440?'desktop.png':'mobile.png')});
    await page.getByRole('button',{name:'Reset view',exact:true}).click();
   }
  }
  require('node:fs').writeFileSync(path.join(__dirname,'../.palimpsest/evidence/viewport-browser-observations.json'),JSON.stringify({version:'viewport-observations-v1',kind:'synthetic-route-render-not-production',layout_clock:'frozen structural cohort; not natural deadline acceptance',slo_ms:1500,samples_per_fixture:5,observations,frame_budget_ms:null,memory_budget_bytes:null,relay_latency:null,task_gain:null},null,2));
  current=sample(121,240);await load('capacity-fallback');await page.getByText('Map capacity reached:',{exact:false}).waitFor();assert.equal(await page.locator('.brain-table tbody tr').count(),121);
  await page.evaluate(()=>{if(window.__structuralNow)Object.defineProperty(performance,'now',window.__structuralNow);else delete performance.now;if(window.__structuralRaf)window.requestAnimationFrame=window.__structuralRaf;delete window.__structuralNow;delete window.__structuralRaf});
  await page.unroute('**/api/brain-map');await load('Cobalt');await page.locator('[data-brain-node][data-type="memory"]').waitFor();
  await command('revoke');await page.getByRole('button',{name:'Load brain map',exact:true}).click();await page.getByLabel('Local login code').waitFor();assert.equal(await page.locator('[data-brain-node]').count(),0);
  assert.deepEqual(errors,[]);console.log('PASS viewport LOD: real authenticated inspector/revocation; synthetic bins/culling/expansion/table/desktop/mobile',JSON.stringify(observations));
 }finally{
  if(browser)await browser.close();child.stdin.end('stop\n');const result=await Promise.race([exited,new Promise(resolve=>setTimeout(()=>resolve(null),7000))]);if(!result){child.kill('SIGKILL');throw new Error('fixture cleanup timeout')}if(result.code!==0)throw new Error('fixture failed: '+stderr);
 }
})().catch(e=>{console.error(e);process.exitCode=1});
