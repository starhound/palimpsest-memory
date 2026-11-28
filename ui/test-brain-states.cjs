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
  function sample(n=12,edges=20){const nodes=Array.from({length:n},(_,i)=>({id:'fixture-memory-'+i,type:'memory',memory_id:'fixture-'+i,preview:'Synthetic bounded fixture '+i}));return {version:'brain-map-v1',nodes,edges:Array.from({length:edges},(_,i)=>({source:nodes[i%n].id,target:nodes[(i*7+1)%n].id,relation:'fixture_link_'+i,basis:'recorded'})),counts:{nodes:n,edges},truncated:false,exhaustive:false,live_activity:false}}
  let current=sample(),oldRoute,hold=false;
  await page.route('**/api/brain-map',async route=>{if(hold){oldRoute=route;hold=false;return}await route.fulfill({json:current})});
  await load('stable');await page.locator('[data-brain-node]').first().waitFor();
  const map=page.getByRole('group',{name:'Memory evidence graph',exact:true});
  await map.focus();const before=await map.locator('g').first().getAttribute('transform');await page.keyboard.press('ArrowRight');assert.notEqual(await map.locator('g').first().getAttribute('transform'),before);
  const box=await map.boundingBox();await page.mouse.move(box.x+20,box.y+30);await page.mouse.down();await page.mouse.move(box.x+80,box.y+40);await page.mouse.up();assert.notEqual(await map.locator('g').first().getAttribute('transform'),before);
  await page.getByRole('button',{name:'Reset view',exact:true}).click();
  // Deterministic reproduction: a later-painted label crosses another node's
  // center. Text decorations must not steal that node's actual pointer click.
  const target=page.locator('[data-brain-node]').nth(0);
  const blocker=page.locator('[data-brain-node]').nth(1);
  await target.evaluate(n=>n.setAttribute('transform','translate(500 350)'));
  await blocker.evaluate(n=>{n.setAttribute('transform','translate(500 307)');n.parentNode.appendChild(n)});
  await target.locator('.brain-shape').click({timeout:2000});
  await page.getByRole('dialog').waitFor();
  await page.keyboard.press('Escape');
  // Every rendered relation has an equivalent text edge, including a truncated sample.
  current=sample(12,20);current.truncated=true;await load('truncated');await page.getByText('Partial graph: server limits omitted whole groups.',{exact:false}).waitFor();
  assert.equal(await page.locator('.brain-table tbody tr').count(),12);assert.equal(await page.locator('.brain-edge-list li').count(),20);assert.equal(await page.locator('[data-brain-node]').count(),12);
  await page.getByLabel('Illustrative flow',{exact:true}).check();
  // Refresh during animation retains the same current sample, not inferred neighbors.
  const stable=await page.locator('[data-brain-node]').first().getAttribute('transform');await page.getByRole('button',{name:'Load brain map',exact:true}).click();await page.getByText('Loading scoped graph…',{exact:true}).waitFor({state:'hidden'});assert.equal(await page.locator('[data-brain-node]').first().getAttribute('transform'),stable);
  hold=true;await load('old-query');await page.waitForFunction(()=>document.body.textContent.includes('Loading scoped graph'));
  current=sample(2,1);current.nodes[0].preview='NEWEST RESPONSE';await load('new-query');await page.getByText('NEWEST RESPONSE',{exact:true}).first().waitFor();
  assert(oldRoute);await oldRoute.fulfill({json:sample(30,30)});await page.waitForTimeout(50);assert.equal(await page.locator('[data-brain-node]').count(),2,'stale response must not replace newest query');
  current=sample(2,1);current.nodes[0].preview='<img src=x onerror=alert(1)>';await load('escaped');await page.waitForFunction(()=>document.querySelector('.brain-table tbody')?.textContent.includes('<img src=x onerror=alert(1)>'));assert.equal(await page.locator('.brain-map img').count(),0);
  // Prespecified maximum rendered graph, followed by table-only overflow fallback.
  current=sample(120,240);const times=[];
  const outcomes=[];
  for(let i=0;i<5;i++){
   const begin=performance.now();await load('natural-clock-fixture-'+i);
   await page.waitForFunction(()=>document.querySelectorAll('.brain-table tbody tr').length===120&&!document.body.textContent.includes('Loading scoped graph'));
   const rendered=await page.locator('[data-brain-node]').count(),fallback=await page.locator('.brain-renderer-fallback').count();
   assert(rendered===120||fallback===1);assert.equal(await page.locator('.brain-edge-list li').count(),240);
   if(fallback){assert.equal(rendered,0);assert.equal(await page.locator('animateMotion').count(),0)}
   outcomes.push({outcome:fallback?'deadline_table':'graphical',wall_ms:performance.now()-begin});
  }
  assert(Math.max(...outcomes.map(x=>x.wall_ms))<1500,'natural-clock sample must settle to complete graph or table within 1500ms');
  // Preserve every original maximum-density SVG/animation assertion without
  // making structural LOD coverage depend on device speed or deadline admission.
  await page.evaluate(()=>{window.__structuralNow=Object.getOwnPropertyDescriptor(performance,'now');Object.defineProperty(performance,'now',{configurable:true,value:()=>0})});
  for(let i=0;i<5;i++){const begin=performance.now();await load('load-fixture-'+i);await page.waitForFunction(()=>document.querySelectorAll('[data-brain-node]').length===120&&!document.body.textContent.includes('Loading scoped graph'));times.push(performance.now()-begin)}
  assert.equal(await page.locator('.brain-table tbody tr').count(),120);assert.equal(await page.locator('.brain-edge-list li').count(),240);assert.equal(await page.locator('animateMotion').count(),48);
  const fs=require('node:fs');fs.mkdirSync(path.join(__dirname,'../.palimpsest/evidence'),{recursive:true});fs.writeFileSync(path.join(__dirname,'../.palimpsest/evidence/brain-render-fixture.json'),JSON.stringify({kind:'synthetic-browser-render-not-production',layout_clock:'frozen structural cohort; not natural deadline acceptance',nodes:120,edges:240,iterations:64,animation_cap:48,desktop_load_ms:times,slo_ms:1500},null,2));assert(Math.max(...times)<1500,'bounded synthetic fixture should settle within 1500ms');
  await page.evaluate(()=>{if(window.__structuralNow)Object.defineProperty(performance,'now',window.__structuralNow);else delete performance.now;delete window.__structuralNow});
  require('node:fs').writeFileSync(path.join(__dirname,'../.palimpsest/evidence/layout-budget-natural-dense.json'),JSON.stringify({version:'layout-natural-dense-v1',nodes:120,edges:240,outcomes,slo_ms:1500,clock:'unmodified browser performance.now',structural_cohort_clock:'frozen; not deadline acceptance'},null,2));
  current=sample(121,240);await load('over-budget');await page.getByText('Map capacity reached:',{exact:false}).waitFor();assert.equal(await page.locator('[data-brain-node]').count(),0);assert.equal(await page.locator('.brain-table tbody tr').count(),121);
  current=sample(1,0);current.counts.nodes=2;await load('invalid');await page.getByRole('alert').waitFor();assert.equal(await page.locator('.brain-map').count(),0);
  await page.unroute('**/api/brain-map');await page.route('**/api/brain-map',route=>route.fulfill({status:503,json:{error:'fixture provider unavailable'}}));await load('error');await page.getByRole('alert').waitFor();assert.equal(await page.locator('[data-brain-node]').count(),0);
  await page.unroute('**/api/brain-map');
  await load('Cobalt');const bsc=page.locator('[data-brain-node][data-type="entity"]');await bsc.waitFor();await bsc.focus();await page.keyboard.press('Enter');assert.equal(await bsc.getAttribute('aria-pressed'),'true');
  await page.getByRole('button',{name:'Load brain map',exact:true}).click();await page.getByText('Loading scoped graph…',{exact:true}).waitFor({state:'hidden'});assert.equal(await bsc.getAttribute('aria-pressed'),'true');
  await command('forget');await page.getByRole('button',{name:'Load brain map',exact:true}).click();await page.getByText('No eligible graph nodes matched.',{exact:true}).waitFor();assert.equal(await page.getByRole('complementary',{name:'Selected graph node'}).count(),0);
  assert.deepEqual(errors,[]);console.log('PASS browser graph states: synthetic capacity/cancellation/escaping + actual deletion/selection; render observations',JSON.stringify(times));
 }finally{
  if(browser)await browser.close();child.stdin.end('stop\n');const result=await Promise.race([exited,new Promise(resolve=>setTimeout(()=>resolve(null),7000))]);if(!result){child.kill('SIGKILL');throw new Error('fixture cleanup timeout')}if(result.code!==0)throw new Error('fixture failed: '+stderr);
 }
})().catch(e=>{console.error(e);process.exitCode=1});
