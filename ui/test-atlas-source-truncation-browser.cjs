const {chromium}=require('playwright');
const {spawn}=require('node:child_process');
const assert=require('node:assert/strict');
const path=require('node:path');
const readline=require('node:readline');

async function startFixture(){
 const child=spawn(process.env.PALIMPSEST_TEST_PYTHON||'python',['-u','-m','tests.whole_atlas_browser_fixture','--reviewed','--sphere-issues'],{cwd:path.resolve(__dirname,'..'),stdio:['pipe','pipe','pipe']});
 let stderr='';child.stderr.on('data',chunk=>stderr+=chunk);
 const exit=new Promise(resolve=>child.once('exit',resolve));
 const lines=readline.createInterface({input:child.stdout});
 const fixture=await new Promise((resolve,reject)=>{const timer=setTimeout(()=>reject(Error(`fixture startup timeout: ${stderr}`)),20000);lines.once('line',line=>{clearTimeout(timer);resolve(JSON.parse(line))})});
 return {child,exit,fixture,stderr:()=>stderr};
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
  const errors=[],operations=[];page.on('pageerror',error=>errors.push(error.message));
  let truncationMode='truncated';
  await page.route('**/api/knowledge',async route=>{
   const request=route.request(),payload=request.postDataJSON?.()||{},operation=payload.operation;
   operations.push(operation);
   if(operation==='source_graph'){
    const response=await route.fetch();if(!response.ok)return route.fulfill({response});
    const result=await response.json();
    result.nodes=[...(result.nodes||[]),{id:'ux731-source',type:'source',provider:'github',label:'Workspace documentation',state:'active',source_id:'ux731-source'},{id:'ux731-document',type:'document',source_id:'ux731-source',document_id:'ux731-document',path:'docs/guide.md',label:'Guide',revision:'fixture-r1'}];
    result.edges=[...(result.edges||[]),{source:'ux731-source',target:'ux731-document',type:'contains'}];
    if(truncationMode==='unknown')delete result.truncated;else result.truncated=truncationMode==='truncated';
    return route.fulfill({response,body:JSON.stringify(result)});
   }
   if(operation==='source_inspect')return route.fulfill({status:200,contentType:'application/json',body:JSON.stringify({source_id:'ux731-source',state:{state:'active'},revision:'fixture-r1',documents:[]})});
   if(operation==='source_document')return route.fulfill({status:200,contentType:'application/json',body:JSON.stringify({source_id:'ux731-source',document_id:'ux731-document',path:'docs/guide.md',revision:'fixture-r1',chunks:[{chunk_id:'ux731-chunk',ordinal:0,content:'Authorized synthetic document passage.'}]})});
   return route.continue();
  });
  await page.goto(fixture.fixture.origin);await page.getByLabel('Local login code').fill(fixture.fixture.code);await page.getByRole('button',{name:'Unlock dashboard'}).click();await page.getByRole('button',{name:'Brain map',exact:true}).click();
  const canvas=page.locator('.whole-stage canvas'),local=page.getByRole('status',{name:'Source and document preview status'});
  await page.getByText('253 / 253 memories loaded · no graph pages',{exact:true}).waitFor();await page.locator('.atlas-representation-panel[data-bsc-status="ready"]').waitFor();
  await page.waitForFunction(()=>document.querySelector('.whole-knowledge-preview')?.dataset.previewState==='truncated');
  assert.match(await local.innerText(),/Preview may be limited[\s\S]*reports truncation[\s\S]*Omitted total not reported/);
  assert.match(await page.locator('.whole-knowledge-status').innerText(),/reached its display limit/);
  await page.screenshot({path:'/tmp/palimpsest-atlas-source-truncation-desktop.png',fullPage:true});
  assert.equal(await canvas.getAttribute('data-sphere-view'),'bsc');assert(Number(await canvas.getAttribute('data-bsc-encoded'))>0);assert.equal(await page.locator('[data-structure-complete="false"]').count(),1,'truncated source layer does not yield a complete graph census');
  const detail=page.locator('details.whole-alternative');await detail.locator('summary').click();
  const sourceSelect=page.getByLabel('Select an authorized source or document point');
  const sourceOption=await sourceSelect.locator('option').evaluateAll(rows=>rows.find(row=>row.textContent.includes('Workspace documentation'))?.value);
  const documentOption=await sourceSelect.locator('option').evaluateAll(rows=>rows.find(row=>row.textContent.includes('docs/guide.md'))?.value);
  assert(sourceOption&&documentOption,'source and document controls receive the scoped synthetic layer points');
  await sourceSelect.selectOption(sourceOption);const sourceButton=page.getByRole('button',{name:'Inspect selected source'});await sourceButton.focus();await page.keyboard.press('Enter');
  let dialog=page.getByRole('dialog',{name:'Workspace documentation'});await dialog.waitFor();assert.match(await dialog.locator('.atlas-source-preview-boundary').innerText(),/Source layer · Preview may be limited[\s\S]*reports truncation[\s\S]*Omitted total not reported/);
  await page.keyboard.press('Escape');await dialog.waitFor({state:'detached'});assert.equal(await sourceButton.evaluate(el=>el===document.activeElement),true,'Escape returns keyboard focus to the source detail control');
  await sourceSelect.selectOption(documentOption);const documentButton=page.getByRole('button',{name:'Inspect selected document'});await documentButton.focus();await page.keyboard.press('Enter');dialog=page.getByRole('dialog',{name:'Guide'});await dialog.waitFor();assert.match(await dialog.locator('.atlas-source-preview-boundary').innerText(),/Preview may be limited/);await page.keyboard.press('Escape');await dialog.waitFor({state:'detached'});
  await page.setViewportSize({width:390,height:844});await local.scrollIntoViewIfNeeded();assert(await local.isVisible());assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),'mobile inline source warning does not introduce horizontal overflow');await page.screenshot({path:'/tmp/palimpsest-atlas-source-truncation-mobile.png',fullPage:true});
  const forbidden=['source_accounts','source_list','source_upload','source_register','source_refresh'];assert(operations.every(operation=>!forbidden.includes(operation)),`atlas preview warnings must not introduce provider/index operations: ${operations.join(', ')}`);
  const initialSourceGraphs=operations.filter(operation=>operation==='source_graph').length;
  async function refreshWith(mode,state,expected){truncationMode=mode;await page.getByRole('button',{name:'Refresh collection',exact:true}).click();await page.waitForFunction(value=>document.querySelector('.whole-knowledge-preview')?.dataset.previewState===value,state);assert.match(await local.innerText(),expected);assert.equal(await page.getByText('253 / 253 memories loaded · no graph pages',{exact:true}).count(),1,'source preview metadata does not alter the authorized memory count');assert.equal(await canvas.getAttribute('data-sphere-view'),'bsc','status refresh preserves the BSC memory space default')}
  await refreshWith('unknown','unknown',/Preview completeness not reported[\s\S]*does not report whether the preview is complete[\s\S]*Omitted total not reported/);assert.equal(await page.locator('[data-structure-complete="false"]').count(),1,'unknown source completeness does not present the graph census as complete');
  await refreshWith('complete','complete',/Source layer reports no truncation[\s\S]*explicitly reports a complete source preview/);assert.equal(await page.locator('[data-structure-complete="true"]').count(),1,'only explicit no-truncation metadata allows a complete source-layer census');
  assert.equal(operations.filter(operation=>operation==='source_graph').length,initialSourceGraphs+2,'the two explicit refreshes read exactly one source graph each');
  assert.deepEqual(errors,[]);
  console.log('PASS #731 source preview status: reported truncation, unknown and explicit complete stay distinct beside layer controls and in source/document details; no omitted count inferred, memory count/BSC mode unchanged, no provider/index calls, keyboard Escape focus restored, mobile width fits');
 }finally{if(page&&!page.isClosed())await page.close();await browser.close();await stopFixture(fixture)}
})().catch(error=>{console.error(error);process.exitCode=1});
