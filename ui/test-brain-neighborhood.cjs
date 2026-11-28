const {assertRepresentationReads}=require('./atlas-entry-requests.cjs');
// Real authenticated fixture first; large graphs below are explicitly synthetic responses.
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
  await page.goto(fixture.origin);await page.getByLabel('Local login code').fill(fixture.code);await page.getByRole('button',{name:'Unlock dashboard'}).click();await page.getByRole('button',{name:'Brain map',exact:true}).click();await page.getByText(/memories loaded · no graph pages/).waitFor();await page.getByRole('button',{name:'Memory overview (2D)',exact:true}).click();await page.getByRole('button',{name:'Query snapshot',exact:true}).click();const entryRequests=requests.splice(0);assertRepresentationReads(entryRequests);assert(entryRequests.filter(x=>x.path==='brain-stream').length<=1,'at most one automatic collection subscription at entry');assert(entryRequests.some(x=>x.path==='memories'));assert(entryRequests.every(x=>['overview','login','memories','brain-map','brain-stream','atlas-representations'].includes(x.path)||(x.path==='knowledge'&&['knowledge_status','source_graph'].includes(x.operation))),'whole-entry reads include only authorized source graph/status, not focused-node reads');
  async function load(query){await page.getByLabel('Brain map query').fill(query);await page.getByRole('button',{name:'Load brain map',exact:true}).click();await page.getByText('Loading scoped graph…',{exact:true}).waitFor({state:'hidden'})}
  await load('Cobalt');await page.locator('[data-brain-node][data-type="memory"]').first().waitFor();
  console.log('Real eligible graph loaded; requiring opt-in neighborhood control');
  await page.getByLabel('Explore returned neighborhoods',{exact:true}).check();
  await page.locator('.brain-table').getByRole('button',{name:'Inspect graph memory '+fixture.memory_id,exact:true}).focus();await page.keyboard.press('Enter');
  await page.getByRole('dialog').locator('.full-content').waitFor();assert.equal(await page.getByRole('dialog').locator('.full-content').textContent(),'Cobalt atlas reviewed project.');await page.keyboard.press('Escape');
  assert(requests.some(x=>x.path==='memory'),'inspector must use the actual authenticated route');
  const nodes=Array.from({length:200},(_,i)=>i===199
   ? {id:'neighborhood-'+String(i).padStart(3,'0'),type:'citation',content_sha256:null}
   : {id:'neighborhood-'+String(i).padStart(3,'0'),type:'memory',memory_id:'synthetic-'+i,preview:'Synthetic returned fixture '+i});
  const edges=Array.from({length:398},(_,i)=>({source:nodes[0].id,target:nodes[(i%198)+1].id,relation:'synthetic_recorded_'+i,basis:'recorded'}));
  const sample={version:'brain-map-v1',nodes,edges,counts:{nodes:200,edges:398},truncated:false,exhaustive:false,live_activity:false};
  await page.route('**/api/brain-map',route=>route.fulfill({json:sample}));
  for(const width of [1440,390]){
   await page.setViewportSize({width,height:900});const times=[];
   for(let i=0;i<5;i++){
    const begin=performance.now();await load('synthetic-neighborhood-'+width+'-'+i);
    await page.getByText('Neighborhood: 24 / 199 connected returned nodes',{exact:false}).waitFor();
    assert.equal(await page.locator('.brain-table tbody tr').count(),200);assert.equal(await page.locator('.brain-edge-list li').count(),398);
    assert.equal(await page.locator('[data-brain-node]').count(),24,'small natural-clock layout must render its bounded cohort');times.push(performance.now()-begin);
   }
   assert(Math.max(...times)<1500,'prespecified synthetic settle budget 1500ms');
   fs.mkdirSync(path.join(__dirname,'reviews/returned-neighborhood'),{recursive:true});
   await page.locator('.brain-map').screenshot({path:path.join(__dirname,'reviews/returned-neighborhood',width===1440?'desktop.png':'mobile.png')});
   const reads=requests.filter(x=>x.path==='brain-map').length;
   for(const count of [48,72,96,120]){await page.getByRole('button',{name:'Reveal up to 24 more returned nodes',exact:true}).click();await page.getByText('Neighborhood: '+count+' / 199 connected returned nodes',{exact:false}).waitFor()}
   assert(await page.getByRole('button',{name:'Reveal up to 24 more returned nodes',exact:true}).isDisabled());
   assert((await page.locator('.brain-neighborhood-status').innerText()).includes('79 connected nodes not drawn'));
   assert((await page.locator('.brain-neighborhood-status').innerText()).includes('1 outside this component'));
   assert.equal(await page.locator('.brain-table tbody tr').count(),200);assert.equal(await page.locator('.brain-edge-list li').count(),398);
   assert((await page.locator('[data-brain-node]').count())<=120,'deadline fallback or bounded rendering, never the complete oversized graph');
   await page.getByLabel('Neighborhood anchor',{exact:true}).selectOption(nodes[199].id);
   await page.getByText('Neighborhood: 1 / 1 connected returned nodes',{exact:false}).waitFor();
   await page.getByRole('button',{name:'Citations 1',exact:true}).click();
   await page.getByText('Neighborhood: 24 / 199 connected returned nodes',{exact:false}).waitFor();assert.equal(await page.locator('.brain-table tbody tr').count(),199);
   await page.getByRole('button',{name:'Citations 1',exact:true}).click();
   await page.getByRole('button',{name:'Reset neighborhood',exact:true}).click();await page.getByText('Neighborhood: 24 / 199 connected returned nodes',{exact:false}).waitFor();
   // Deterministic deadline latch followed by the oversized complete sample.
   // Capacity must still be classified before retry/deadline state; preserve all original assertions.
   await page.evaluate(()=>{window.__capacitySqrt=Math.sqrt;window.__capacityNow=Object.getOwnPropertyDescriptor(performance,'now');const now=performance.now.bind(performance);let offset=0;Object.defineProperty(performance,'now',{configurable:true,value:()=>now()+offset});Math.sqrt=n=>{offset+=64;return window.__capacitySqrt(n)}});
   await page.getByLabel('Arrange by node type',{exact:true}).check();await page.getByText('Map renderer unavailable.',{exact:false}).waitFor();
   await page.evaluate(()=>{Math.sqrt=window.__capacitySqrt;if(window.__capacityNow)Object.defineProperty(performance,'now',window.__capacityNow);else delete performance.now});
   await page.getByLabel('Explore returned neighborhoods',{exact:true}).uncheck();await page.getByText('Map capacity reached:',{exact:false}).waitFor();assert.equal(await page.locator('.brain-table tbody tr').count(),200);
   await page.getByLabel('Arrange by node type',{exact:true}).uncheck();
   await page.getByLabel('Explore returned neighborhoods',{exact:true}).check();await page.getByText('Neighborhood: 24 / 199 connected returned nodes',{exact:false}).waitFor();
   for(const name of ['Memories 199','Entities 0','Citations 1','BSC representations 0'])await page.getByRole('button',{name,exact:true}).click();
   assert.equal(await page.locator('.brain-table tbody tr').count(),0);assert.equal(await page.locator('.brain-neighborhood-status').count(),0);assert(await page.getByLabel('Explore returned neighborhoods',{exact:true}).isDisabled());
   for(const name of ['Memories 199','Entities 0','Citations 1','BSC representations 0'])await page.getByRole('button',{name,exact:true}).click();
   await page.getByText('Neighborhood: 24 / 199 connected returned nodes',{exact:false}).waitFor();
   assert.equal(requests.filter(x=>x.path==='brain-map').length,reads,'local expansion/anchor/type controls must not fetch hidden neighbors');
   assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth));
   observations.push({width,nodes:200,edges:398,initial_render_nodes:24,step:24,max_render_nodes:120,max_render_edges:240,samples:5,settle_ms:times,source:'synthetic-response; natural layout clock',table_complete:true,extra_graph_reads:0});
  }
  await page.unroute('**/api/brain-map');await load('Cobalt');await page.locator('.brain-table').getByRole('button',{name:'Inspect graph memory '+fixture.memory_id,exact:true}).waitFor();
  await command('revoke');await page.locator('.brain-table').getByRole('button',{name:'Inspect graph memory '+fixture.memory_id,exact:true}).click();await page.getByLabel('Local login code').waitFor();assert.equal(await page.locator('.brain-table').count(),0);assert.equal(await page.locator('.brain-neighborhood-status').count(),0);
  assert.deepEqual(errors,[]);assert.deepEqual([...new Set(requests.map(x=>x.path))].filter(x=>!['overview','login','brain-map','memory','knowledge','brain-stream','memories'].includes(x)),[]);
  fs.mkdirSync(path.join(__dirname,'../.palimpsest/evidence'),{recursive:true});fs.writeFileSync(path.join(__dirname,'../.palimpsest/evidence/neighborhood-browser-observations.json'),JSON.stringify({version:'returned-neighborhood-v1',slo_ms:1500,observations,frame_heap_bound:null,production:false,comparative_gain:null},null,2));
  console.log('PASS returned neighborhoods: actual authenticated inspector/revocation; synthetic bounded progressive reveal/anchor/type filters/full table/no hidden fetch/desktop/mobile',JSON.stringify(observations));
 }finally{
  if(browser)await browser.close();child.stdin.end('stop\n');const result=await Promise.race([exited,new Promise(resolve=>setTimeout(()=>resolve(null),7000))]);if(!result){child.kill('SIGKILL');throw new Error('fixture cleanup timeout')}if(result.code!==0)throw new Error('fixture failed: '+stderr);
 }
})().catch(e=>{console.error(e);process.exitCode=1});
