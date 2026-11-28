const {chromium}=require('playwright');
const {spawn}=require('node:child_process');
const assert=require('node:assert/strict');
const path=require('node:path');
const readline=require('node:readline');
const fs=require('node:fs');

(async()=>{
 const child=spawn(process.env.PALIMPSEST_TEST_PYTHON||'python',['-u','-m','tests.whole_atlas_browser_fixture','--reviewed'],{cwd:path.resolve(__dirname,'..'),stdio:['pipe','pipe','pipe']});
 let stderr='';child.stderr.on('data',s=>stderr+=s);
 const exited=new Promise(resolve=>child.once('exit',resolve));
 const lines=readline.createInterface({input:child.stdout});let browser;
 try{
  const fixture=await new Promise((resolve,reject)=>{const t=setTimeout(()=>reject(Error(stderr||'fixture startup timed out')),20000);lines.once('line',s=>{clearTimeout(t);resolve(JSON.parse(s))})});
  browser=await chromium.launch({headless:true,args:['--no-sandbox'],...(process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE?{executablePath:process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE}:{})});
  const page=await browser.newPage({viewport:{width:1440,height:1100},reducedMotion:'reduce'});
  page.setDefaultTimeout(10000);const errors=[],requests=[];page.on('pageerror',e=>errors.push(e.message));page.on('request',r=>{if(r.url().includes('/api/'))requests.push(r.url())});
  await page.goto(fixture.origin);await page.getByLabel('Local login code').fill(fixture.code);await page.getByRole('button',{name:'Unlock dashboard'}).click();await page.getByRole('button',{name:'Brain map',exact:true}).click();await page.getByText('253 / 253 memories loaded · no graph pages',{exact:true}).waitFor();
  const canvas=page.locator('.whole-stage canvas');
  await page.waitForFunction(()=>document.querySelector('.whole-stage canvas')?.dataset.surface==='shaded-3d');
  const state=()=>canvas.evaluate(n=>({visible:Number(n.dataset.visibleLinks),available:Number(n.dataset.availableLinks),points:Number(n.dataset.visibleNodes)}));
  let overview=await state();assert.equal(overview.available,253);assert(overview.visible>0&&overview.visible<=220&&overview.visible<overview.available,'overview admits a bounded representative set of actual connections');
  assert.equal(await page.getByLabel('Connection detail',{exact:true}).inputValue(),'overview');assert.equal(await page.getByLabel('Flat view',{exact:true}).isChecked(),false);
  assert(await page.locator('.whole-stage').evaluate(n=>n.getBoundingClientRect().width)>1.5*await page.locator('.atlas-connections').evaluate(n=>n.getBoundingClientRect().width),'desktop gives the sphere the larger column');
  await page.locator('.atlas-entry-list button').filter({hasText:'Recorded entity 0'}).click();
  const panel=page.getByRole('complementary',{name:'Selected atlas node'});await panel.waitFor();assert.equal(await panel.locator('.atlas-neighbor-count strong').innerText(),'37');assert.match(await panel.locator('.atlas-relation-counts').innerText(),/tagged entity\s*37/);
  assert.equal(await panel.locator('.atlas-neighbor-list li').count(),8);
  await page.getByLabel('Isolate selected neighborhood',{exact:true}).check();await page.waitForFunction(()=>Number(document.querySelector('.whole-stage canvas').dataset.visibleNodes)===38);
  assert.equal((await state()).visible,37,'selected entity has exactly its recorded memory links');
  await page.getByLabel('Connection detail',{exact:true}).selectOption('all');await page.waitForFunction(()=>Number(document.querySelector('.whole-stage canvas').dataset.visibleNodes)===38);assert.equal((await state()).visible,37,'all-links plus isolation retains the real neighborhood');await page.getByLabel('Connection detail',{exact:true}).selectOption('overview');
  const yaw=await canvas.getAttribute('data-camera-yaw');await panel.getByRole('button',{name:'Frame selection',exact:true}).click();await page.waitForFunction(y=>document.querySelector('.whole-stage canvas').dataset.cameraYaw!==y,yaw);
  const screens=process.env.ATLAS_DEPTH_REVIEW_DIR||'/tmp/palimpsest-atlas-depth-review';fs.mkdirSync(screens,{recursive:true});await page.locator('.whole-exploration').screenshot({path:path.join(screens,'focused-neighborhood.png')});
  await panel.locator('.atlas-neighbor-list button').first().click();assert.equal(await panel.locator('.atlas-neighbor-count strong').innerText(),'1');await panel.getByRole('button',{name:'Inspect memory',exact:true}).click();await page.getByRole('dialog').waitFor();await page.keyboard.press('Escape');
  await panel.getByRole('button',{name:'Clear selection',exact:true}).click();assert.equal(await page.getByLabel('Isolate selected neighborhood',{exact:true}).isChecked(),false);
  await page.getByLabel('Find a point',{exact:true}).fill('Atlas recorded item 252');await page.locator('.atlas-find-point button').filter({hasText:'Atlas recorded item 252'}).click();assert.equal(await panel.locator('.atlas-neighbor-count strong').innerText(),'1');await panel.getByRole('button',{name:'Clear selection',exact:true}).click();
  await page.getByLabel('Connection detail',{exact:true}).selectOption('all');await page.waitForFunction(()=>Number(document.querySelector('.whole-stage canvas').dataset.visibleLinks)===253);
  const allPoints=(await state()).points;await page.getByLabel('Depth slice',{exact:true}).selectOption('near');await page.waitForFunction(n=>Number(document.querySelector('.whole-stage canvas').dataset.visibleNodes)<n,allPoints);assert((await state()).points>0);
  await page.getByLabel('Depth slice',{exact:true}).selectOption('whole');await page.getByLabel('Connection detail',{exact:true}).selectOption('overview');
  const pulse=new Promise(resolve=>lines.once('line',s=>resolve(JSON.parse(s))));child.stdin.write('pulse\n');assert.equal((await pulse).pulsed,true);await page.waitForFunction(()=>Number(document.querySelector('.whole-stage canvas').dataset.receiptHighlights)>0);const receipts=Number(await canvas.getAttribute('data-receipt-highlights'));
  await page.getByLabel('Depth slice',{exact:true}).selectOption('near');await page.waitForTimeout(50);const nearReceipts=Number(await canvas.getAttribute('data-receipt-highlights'));
  await page.getByLabel('Depth slice',{exact:true}).selectOption('far');await page.waitForTimeout(50);const farReceipts=Number(await canvas.getAttribute('data-receipt-highlights'));assert(nearReceipts+farReceipts<=receipts,'receipt overlays respect spatial slices; excluded endpoints are not repainted');
  await page.getByLabel('Depth slice',{exact:true}).selectOption('whole');
  const canvasRenders=async()=>page.waitForFunction(()=>{const c=document.querySelector('.whole-stage canvas');if(!c)return false;const r=c.getBoundingClientRect(),dpr=Math.min(devicePixelRatio||1,2);return c.isConnected&&r.width>0&&r.height>0&&c.width===Math.round(r.width*dpr)&&c.height===Math.round(r.height*dpr)&&c.dataset.surface==='shaded-3d'&&Number(c.dataset.visibleNodes)>0});
  const exploration=page.locator('.whole-exploration'),priorDisplay=await exploration.evaluate(n=>n.style.display);
  await exploration.evaluate(n=>{n.style.display='none'});
  await page.waitForFunction(()=>{const r=document.querySelector('.whole-stage canvas')?.getBoundingClientRect();return r?.width===0&&r?.height===0});
  await page.evaluate(()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))));
  assert.deepEqual(errors,[],'zero-size hidden canvas must not throw while drawing');
  await exploration.evaluate((n,display)=>{n.style.display=display},priorDisplay);
  await canvasRenders();
  assert.deepEqual(errors,[],'restored canvas must redraw without page errors');
  await page.locator('.whole-exploration').screenshot({path:path.join(screens,'overview-3d-1440.png')});
  for(const width of [2193,390,320]){await page.setViewportSize({width,height:1000});assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),'no horizontal overflow');await page.locator('.whole-exploration').screenshot({path:path.join(screens,`overview-3d-${width}.png`)})}
  for(const width of [390,1440,320,1440,390,1440]){await page.setViewportSize({width,height:1000});await canvasRenders();assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),'repeated resizes must not create horizontal overflow');assert.deepEqual(errors,[],'repeated mobile/desktop resizes must not throw')}
  assert(!requests.some(x=>x.includes('brain-observe')),'exploration never creates retrieval receipts');assert(!await page.getByText('Foreign private memory',{exact:true}).count());assert.deepEqual(errors,[]);
  await page.getByRole('button',{name:'Sign out',exact:true}).click();await page.getByLabel('Local login code').waitFor();assert.equal(await canvas.count(),0);assert.equal(await page.locator('.atlas-connections').count(),0);assert.deepEqual(errors,[],'sign-out must cancel canvas rendering without page errors');
  console.log('PASS real-engine shaded 3D overview, bounded links, exact recorded neighbors, isolation, depth slices, inspection, desktop/mobile and logout');
 }finally{await browser?.close();child.stdin.end('stop\n');const code=await Promise.race([exited,new Promise(r=>setTimeout(()=>r(null),7000))]);if(code===null)child.kill('SIGKILL');assert.equal(code,0,stderr)}
})().catch(e=>{console.error(e);process.exitCode=1});
