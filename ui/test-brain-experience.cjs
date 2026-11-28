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
  try{await node.waitFor({timeout:5000})}catch(e){console.log('BODY',await page.locator('body').innerText());console.log('ERRORS',errors);throw e}assert.equal(await page.locator('[data-brain-node][data-type="memory"]').count(),1);assert.equal(await page.locator('[data-brain-node][data-type="experimental_bsc"]').count(),1);
  assert(!(await page.locator('body').textContent()).includes('hidden private'));
  await page.getByRole('button',{name:'Zoom in',exact:true}).click();assert.equal(await page.getByLabel('Map zoom').textContent(),'120%');
  await page.getByRole('button',{name:'Reset view',exact:true}).click();assert.equal(await page.getByLabel('Map zoom').textContent(),'100%');
  await page.getByLabel('Arrange by node type').check();assert.equal(await page.locator('.brain-cluster-label').count(),4);
  await page.getByLabel('Arrange by node type').uncheck();
  const memoryCluster=page.locator('[data-metadata-cluster]').filter({hasText:'Memories · 1 node'}).first();
  const memoryMemberIds=await memoryCluster.getAttribute('data-member-ids');
  assert.equal(JSON.parse(memoryMemberIds).length,1,'type cluster exposes exact member ids');
  assert.equal(await memoryCluster.getAttribute('data-member-count'),'1');
  const memoryMember=memoryCluster.locator('summary');await memoryMember.click();
  const memberButton=memoryCluster.locator('button').first();assert((await memberButton.textContent()).includes('Cobalt atlas reviewed project.'));
  await memberButton.click();assert.equal(await page.locator('[data-brain-node][data-type="memory"].selected').count(),1);
  await page.getByRole('button',{name:'Zoom in',exact:true}).click();const cameraBefore=await page.getByLabel('Map zoom').textContent();
  await page.getByLabel('Cluster by returned metadata').selectOption('status');
  const activeCluster=page.locator('[data-metadata-cluster]').filter({hasText:'Memories · memory status: active'}).first();
  assert.equal(await activeCluster.getAttribute('data-member-ids'),memoryMemberIds,'stable member identity across metadata choices');
  assert.equal(await page.getByLabel('Map zoom').textContent(),cameraBefore,'changing cluster metadata preserves camera');
  assert.equal(await page.locator('[data-brain-node].selected').count(),1,'changing cluster metadata preserves selection');
  await page.getByRole('button',{name:/^Entities /}).click();assert.equal(await page.locator('[data-brain-node][data-type="entity"]').count(),0);
  assert.equal(await page.locator('[data-metadata-cluster]').filter({hasText:'Entities'}).count(),0,'metadata membership follows authorized type filters');
  await page.getByRole('button',{name:/^Entities /}).click();assert.equal(await page.locator('[data-brain-node][data-type="entity"]').count(),1);
  await page.getByLabel('Cluster by returned metadata').selectOption('type');
  const bscCluster=page.locator('[data-metadata-cluster]').filter({hasText:'BSC representations · 1 node'});
  assert.equal(await bscCluster.getAttribute('data-member-count'),'1','BSC representation remains a separate typed node');
  assert(!(await page.locator('body').textContent()).includes('hidden private'),'clusters never cross the authorized ownership scope');
  await page.getByRole('button',{name:/^Entities /}).click();assert.equal(await page.locator('[data-brain-node][data-type="entity"]').count(),0);
  await page.getByRole('button',{name:/^Entities /}).click();assert.equal(await page.locator('[data-brain-node][data-type="entity"]').count(),1);
  await page.getByLabel('Filter returned nodes').fill('no-such-node');assert.equal(await page.locator('.brain-table tbody tr').count(),0);
  await page.getByLabel('Filter returned nodes').fill('');assert.equal(await page.locator('.brain-table tbody tr').count(),4);
  await page.locator('[data-brain-node][data-type="experimental_bsc"]').click();assert.equal(await page.locator('.brain-bits span').count(),128);
  await page.getByRole('button',{name:'Clear graph selection',exact:true}).click();
  await page.getByText('Explore BSC binding / unbinding',{exact:true}).click();
  await page.getByLabel('Operand A',{exact:true}).fill('10100101');await page.getByLabel('Role B',{exact:true}).fill('00111100');
  assert((await page.locator('.brain-equations').textContent()).includes('10011001'));
  await page.getByLabel('Role B',{exact:true}).fill('bad');await page.getByText('Use exactly eight binary digits in each operand.',{exact:true}).waitFor();
  await page.getByLabel('Role B',{exact:true}).fill('00111100');
  await page.getByLabel('Illustrative flow',{exact:true}).check();assert.equal(await page.locator('.brain-stage').getAttribute('data-motion'),'running');
  assert.equal(await page.locator('.brain-mode').textContent(),'ILLUSTRATIVE FLOW');
  await page.getByRole('button',{name:'Pause animation',exact:true}).click();assert.equal(await page.locator('.brain-stage').getAttribute('data-motion'),'paused');
  assert(await page.locator('.brain-stage svg').evaluate(s=>s.animationsPaused()));
  await page.getByRole('button',{name:'Resume animation',exact:true}).click();assert(!(await page.locator('.brain-stage svg').evaluate(s=>s.animationsPaused())));
  await page.getByLabel('Animation speed',{exact:true}).selectOption('2');
  const preference=await page.evaluate(()=>JSON.parse(localStorage.getItem('palimpsest.brain.motion.v1')));assert.deepEqual(preference,{version:1,enabled:true,paused:false,speed:2});
  await page.getByRole('button',{name:'Overview',exact:true}).click();await page.getByRole('button',{name:'Brain map',exact:true}).click();await page.getByText(/memories loaded · no graph pages/).waitFor();await page.getByRole('button',{name:'Memory overview (2D)',exact:true}).click();await page.getByRole('button',{name:'Query snapshot',exact:true}).click();
  await page.getByLabel('Brain map query').fill('Cobalt');await page.getByLabel('Compute experimental Binary Spatter Codes').check();await page.getByRole('button',{name:'Load brain map',exact:true}).click();await node.waitFor();
  assert(await page.getByLabel('Illustrative flow',{exact:true}).isChecked());assert.equal(await page.getByLabel('Animation speed',{exact:true}).inputValue(),'2');

  await page.emulateMedia({reducedMotion:'reduce'});await page.waitForFunction(()=>document.querySelector('.brain-motion input').disabled);assert(await page.getByLabel('Illustrative flow',{exact:true}).isDisabled());
  assert.equal(await page.locator('.brain-stage').getAttribute('data-motion'),'paused');assert.equal(await page.locator('animateMotion').count(),0);
  await page.emulateMedia({reducedMotion:'no-preference'});
  const original=await page.locator('[data-brain-node]').first().getAttribute('transform');await page.getByRole('button',{name:'Load brain map',exact:true}).click();await node.waitFor();
  assert.equal(await page.locator('[data-brain-node]').first().getAttribute('transform'),original,'refresh layout is stable by ID');

  const entryRequests=requests.splice(0);assertRepresentationReads(entryRequests,2);assert(entryRequests.filter(x=>x.path==='brain-stream').length<=2,'at most one automatic collection subscription per each of the two atlas mounts');assert(entryRequests.some(x=>x.path==='memories'),'whole entry reads authorized inventory');assert(entryRequests.every(x=>['overview','login','memories','brain-map','brain-stream','atlas-representations'].includes(x.path)||(x.path==='knowledge'&&['knowledge_status','source_graph'].includes(x.operation))),'entry reads only authorized source graph/status before node interaction');
  for(const width of [1440,390,320]){
   await page.setViewportSize({width,height:900});await node.focus();await page.keyboard.press('Enter');
   await page.getByRole('dialog').locator('.full-content').waitFor();assert.equal(await page.getByRole('dialog').locator('.full-content').textContent(),'Cobalt atlas reviewed project.');
   assert((await page.getByRole('dialog').textContent()).includes('Provenance'));assert.equal(await node.getAttribute('aria-pressed'),'true');
   await page.keyboard.press('Escape');assert.equal(await page.getByRole('dialog').count(),0);assert(await node.evaluate(n=>document.activeElement===n));assert.equal(await node.getAttribute('aria-pressed'),'false');
   assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),'map must fit viewport');
   require('node:fs').mkdirSync(path.join(__dirname,'reviews/neural-map'),{recursive:true});await page.screenshot({path:path.join(__dirname,'reviews/neural-map',width===1440?'desktop.png':width===390?'mobile.png':'narrow.png'),fullPage:true});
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
  await require('./workspace-navigation.cjs').assertSafeRouteStorage(page);  assert.deepEqual(await page.evaluate(()=>({keys:Object.keys(localStorage),preference:JSON.parse(localStorage.getItem('palimpsest.brain.motion.v1')),session:Object.keys(sessionStorage).filter(key=>key!=='palimpsest-view').length,cookies:document.cookie})),{keys:['palimpsest.brain.motion.v1'],preference:{version:1,enabled:true,paused:false,speed:2},session:0,cookies:''});assert.deepEqual(errors,[]);
  console.log('PASS actual graph inspector: Service/HTTP/viewer/Chromium, scoped real graph, keyboard/focus, query filtering, deletion, revoked login, no neighbor reads/storage, desktop/mobile');
 }finally{
  if(browser)await browser.close();child.stdin.end('stop\n');const result=await Promise.race([exited,new Promise(resolve=>setTimeout(()=>resolve(null),7000))]);if(!result){child.kill('SIGKILL');throw new Error('fixture cleanup timeout')}if(result.code!==0)throw new Error('fixture failed: '+stderr);
 }
})().catch(e=>{console.error(e);process.exitCode=1});
