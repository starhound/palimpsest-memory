const {chromium}=require('playwright');
const {spawn}=require('node:child_process');
const assert=require('node:assert/strict');
const path=require('node:path');
const readline=require('node:readline');

async function startFixture(){
 const child=spawn(process.env.PALIMPSEST_TEST_PYTHON||'python',['-u','-m','tests.whole_atlas_browser_fixture','--reviewed'],{cwd:path.resolve(__dirname,'..'),stdio:['pipe','pipe','pipe']});
 let stderr='';child.stderr.on('data',chunk=>stderr+=chunk);
 const exit=new Promise(resolve=>child.once('exit',resolve));
 const lines=readline.createInterface({input:child.stdout});
 const fixture=await new Promise((resolve,reject)=>{const timer=setTimeout(()=>reject(Error(`fixture startup timeout: ${stderr}`)),20000);lines.once('line',line=>{clearTimeout(timer);resolve(JSON.parse(line))})});
 return {child,exit,lines,fixture,stderr:()=>stderr};
}
async function stopFixture(fixture){
 fixture.child.stdin.end('stop\n');
 const code=await Promise.race([fixture.exit,new Promise(resolve=>setTimeout(()=>resolve(null),7000))]);
 if(code===null){fixture.child.kill('SIGKILL');throw Error('fixture failed to stop')}
 assert.equal(code,0,fixture.stderr());
}

(async()=>{
 const browser=await chromium.launch({headless:true,args:['--no-sandbox'],...(process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE?{executablePath:process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE}:{})});
 const fixture=await startFixture();let page;
 try{
  page=await browser.newPage({viewport:{width:1440,height:1000}});page.setDefaultTimeout(15000);
  const errors=[];page.on('pageerror',error=>errors.push(error.message));
  let retained=0;
  await page.route('**/api/atlas-representations',async route=>{
   const response=await route.fetch();if(!response.ok)return route.fulfill({response});
   const payload=await response.json();
   const items=payload.items.map(item=>{
    if(item.status!=='encoded')return item;
    if(retained<3){retained++;return {...item,vector_hex:'0'.repeat(2048)}}
    const {vector_hex,...rest}=item;return {...rest,status:'unavailable'};
   });
   await route.fulfill({response,body:JSON.stringify({...payload,items})});
  });
  await page.goto(fixture.fixture.origin);await page.getByLabel('Local login code').fill(fixture.fixture.code);await page.getByRole('button',{name:'Unlock dashboard'}).click();await page.getByRole('button',{name:'Brain map',exact:true}).click();
  const canvas=page.locator('.whole-stage canvas');await page.getByText('253 / 253 memories loaded · no graph pages',{exact:true}).waitFor();await page.locator('.atlas-representation-panel[data-bsc-status="ready"]').waitFor();
  await page.waitForFunction(()=>document.querySelector('.whole-stage canvas')?.dataset.bscVectorCount==='3');
  await page.locator('details.whole-alternative summary').click();
  const memorySelect=page.getByLabel('Select a memory in the complete collection');await memorySelect.selectOption({index:1});
  const previousSelection=await canvas.getAttribute('data-selected-node');assert(previousSelection);
  const openAtCenter=async()=>{await canvas.scrollIntoViewIfNeeded();await page.evaluate(()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve))));const box=await canvas.boundingBox();await page.mouse.click(box.x+box.width/2,box.y+box.height/2);await page.getByRole('dialog',{name:/Choose a point/}).waitFor()};
  await openAtCenter();
  const list=page.getByRole('listbox',{name:'Overlapping rendered points'});
  let rows=await list.getByRole('option').evaluateAll(nodes=>nodes.map(node=>({id:node.getAttribute('data-node-id'),type:node.querySelector('.whole-overlap-type')?.textContent.trim(),label:node.querySelector('.whole-overlap-label')?.textContent.trim()})));
  await page.locator('.whole-overlap-picker').screenshot({path:'/tmp/palimpsest-overlap-picker-desktop.png'});
  assert(rows.length>=3,'the three identical BSC vectors are present among the rendered overlap candidates');
  assert.equal(new Set(rows.map(row=>row.id)).size,rows.length,'each exact rendered ID appears once');
  const typeOrder={Memory:0,Entity:1,Source:2,Repository:3,Document:4,Citation:5};
  const sortedRows=[...rows].sort((a,b)=>(typeOrder[a.type]??6)-(typeOrder[b.type]??6)||(a.type<b.type?-1:a.type>b.type?1:0)||(a.label<b.label?-1:a.label>b.label?1:0)||(a.id<b.id?-1:a.id>b.id?1:0));
  assert.deepEqual(rows,sortedRows,'candidate order is stable by type, label, and exact ID');
  assert.equal(await canvas.getAttribute('data-selected-node'),previousSelection,'opening the chooser leaves the inspector selection unchanged');
  assert.equal(await list.getAttribute('aria-activedescendant'),'whole-overlap-option-0');
  await page.keyboard.press('Escape');await page.getByRole('dialog').waitFor({state:'detached'});assert.equal(await canvas.getAttribute('data-selected-node'),previousSelection,'Escape cancels without changing selection');await page.waitForFunction(()=>document.activeElement===document.querySelector('.whole-stage canvas'));assert.equal(await canvas.evaluate(node=>node===document.activeElement),true,'Escape restores focus to the canvas');
  await openAtCenter();rows=await list.getByRole('option').evaluateAll(nodes=>nodes.map(node=>({id:node.getAttribute('data-node-id'),label:node.querySelector('.whole-overlap-label')?.textContent.trim()})));
  await page.keyboard.press('ArrowDown');assert.equal(await list.getAttribute('aria-activedescendant'),'whole-overlap-option-1');await page.keyboard.press('Enter');
  await page.getByRole('dialog').waitFor({state:'detached'});assert.equal(await canvas.getAttribute('data-selected-node'),rows[1].id,'keyboard selection commits the exact active node');
  await page.locator('.atlas-connections').getByText(rows[1].label,{exact:false}).first().waitFor();await page.waitForFunction(()=>document.activeElement===document.querySelector('.whole-stage canvas'));assert.equal(await canvas.evaluate(node=>node===document.activeElement),true,'selection restores focus to the canvas');
  const chosen=await canvas.getAttribute('data-selected-node');await openAtCenter();assert.equal(await canvas.getAttribute('data-selected-node'),chosen,'opening the Cancel test leaves selection unchanged');await page.waitForFunction(()=>document.querySelector('.whole-overlap-list')===document.activeElement);await page.keyboard.press('Tab');assert.equal(await page.getByRole('button',{name:'Cancel',exact:true}).evaluate(node=>node===document.activeElement),true,'Tab moves focus from the listbox to Cancel');assert.equal(await canvas.getAttribute('data-selected-node'),chosen,'Tab to Cancel leaves selection unchanged');await page.keyboard.press('Enter');await page.getByRole('dialog').waitFor({state:'detached'});assert.equal(await canvas.getAttribute('data-selected-node'),chosen,'Enter on Cancel does not select the active point');await page.waitForFunction(()=>document.activeElement===document.querySelector('.whole-stage canvas'));assert.equal(await canvas.evaluate(node=>node===document.activeElement),true,'Enter on Cancel restores focus to the canvas');
  await openAtCenter();await page.waitForFunction(()=>document.querySelector('.whole-overlap-list')===document.activeElement);await page.keyboard.press('Tab');await page.keyboard.press('Space');await page.getByRole('dialog').waitFor({state:'detached'});assert.equal(await canvas.getAttribute('data-selected-node'),chosen,'Space on Cancel does not select the active point');await page.waitForFunction(()=>document.activeElement===document.querySelector('.whole-stage canvas'));assert.equal(await canvas.evaluate(node=>node===document.activeElement),true,'Space on Cancel restores focus to the canvas');
  await page.setViewportSize({width:390,height:844});await canvas.evaluate(node=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve))));await openAtCenter();
  await page.locator('.whole-overlap-picker').screenshot({path:'/tmp/palimpsest-overlap-picker-mobile.png'});
  const bounds=await page.locator('.whole-overlap-picker').boundingBox(),stage=await page.locator('.whole-stage').boundingBox();
  assert(bounds.x>=stage.x&&bounds.y>=stage.y&&bounds.x+bounds.width<=stage.x+stage.width&&bounds.y+bounds.height<=stage.y+stage.height,'mobile chooser stays inside the stage: '+JSON.stringify({bounds,stage}));
  assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),'mobile chooser adds no horizontal page overflow');
  await page.emulateMedia({reducedMotion:'reduce'});assert.equal(await page.locator('.whole-overlap-picker').evaluate(node=>getComputedStyle(node).transitionDuration),'0s','reduced motion does not animate the chooser');
  await page.keyboard.press('Escape');await page.waitForFunction(()=>document.activeElement===document.querySelector('.whole-stage canvas'));assert.equal(await canvas.evaluate(node=>node===document.activeElement),true);
  await openAtCenter();await page.getByLabel('Sphere view').selectOption('stored');await page.getByRole('dialog').waitFor({state:'detached'});await page.waitForFunction(()=>document.querySelector('.whole-stage canvas')?.dataset.sphereView==='stored','changing the underlying sphere view closes the stale chooser');
  const box=await canvas.boundingBox();await page.mouse.click(box.x+4,box.y+4);assert.equal(await page.getByRole('dialog').count(),0,'an empty-space click does not open an overlap chooser');
  assert.deepEqual(errors,[]);
  console.log('PASS #712 overlap picker: exact deduplicated candidates, stable order, unchanged selection until commit, keyboard selection, Escape/Cancel focus restoration, stale-view dismissal, mobile bounds, reduced motion, and empty-space behavior');
 }finally{
  if(page&&!page.isClosed())await page.close();await browser.close();await stopFixture(fixture);
 }
})().catch(error=>{console.error(error);process.exitCode=1});
