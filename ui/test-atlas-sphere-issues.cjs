const {chromium}=require('playwright');
const {spawn}=require('node:child_process');
const assert=require('node:assert/strict');
const path=require('node:path');
const readline=require('node:readline');

async function startFixture(args=[]){
 const child=spawn(process.env.PALIMPSEST_TEST_PYTHON||'python',['-u','-m','tests.whole_atlas_browser_fixture',...args],{cwd:path.resolve(__dirname,'..'),stdio:['pipe','pipe','pipe']});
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
 try{
  const fixture=await startFixture(['--reviewed','--sphere-issues']);
  let page;
  try{
   page=await browser.newPage({viewport:{width:1440,height:1000}});page.setDefaultTimeout(30000);
   const errors=[],requests=[];page.on('pageerror',error=>errors.push(error.message));page.on('request',request=>{if(request.url().includes('/api/atlas-representations'))requests.push(request.url())});
   const statusOverrides=new Map(fixture.fixture.representation_overrides.map(row=>[row.memory_id,row.status]));
   await page.route('**/api/atlas-representations',async route=>{const response=await route.fetch();if(!response.ok)return route.fulfill({response});const payload=await response.json();const items=payload.items.map(item=>{const status=statusOverrides.get(item.memory_id);if(!status)return item;const {vector_hex,...rest}=item;return {...rest,status}});await route.fulfill({response,body:JSON.stringify({...payload,items})})});
   await page.goto(fixture.fixture.origin);await page.getByLabel('Local login code').fill(fixture.fixture.code);await page.getByRole('button',{name:'Unlock dashboard'}).click();await page.getByRole('button',{name:'Brain map',exact:true}).click();
   const canvas=page.locator('.whole-stage canvas');await page.getByText('253 / 253 memories loaded · no graph pages',{exact:true}).waitFor();await page.locator('.atlas-representation-panel[data-bsc-status="ready"]').waitFor();
   const paletteRequests=requests.length,paletteCamera=await canvas.getAttribute('data-camera'),paletteSelection=await canvas.getAttribute('data-selected-node');
   await page.locator('details.whole-appearance summary').click();
   const defaultPalette=page.getByRole('button',{name:'Default',exact:true}),blueOrange=page.getByRole('button',{name:'Blue / orange',exact:true});
   assert.equal(await defaultPalette.getAttribute('aria-pressed'),'true');assert.equal(await canvas.getAttribute('data-palette'),'default');
   await blueOrange.click();await page.waitForFunction(()=>document.querySelector('.whole-stage canvas')?.dataset.palette==='blue-orange');
   assert.equal(await blueOrange.getAttribute('aria-pressed'),'true');assert.match(await page.getByLabel('Palette preview legend').innerText(),/Memory · orange \+ round[\s\S]*Entity · blue \+ round[\s\S]*Selected · mint outline/);const typeLegend=page.getByLabel('Knowledge point types');assert.equal(await typeLegend.locator('.marker-memory').getAttribute('data-palette'),'blue-orange');assert.equal(await typeLegend.locator('.marker-memory').evaluate(el=>getComputedStyle(el).backgroundColor),'rgb(243, 154, 74)');assert.equal(await typeLegend.locator('.marker-entity').evaluate(el=>getComputedStyle(el,'::before').backgroundColor),'rgb(121, 185, 255)');assert.equal(await typeLegend.getByText('7 entities').count(),1,'the type legend keeps entity identity explicit');
   assert.equal(await canvas.getAttribute('data-camera'),paletteCamera,'palette is presentation-only and preserves camera geometry');assert.equal(await canvas.getAttribute('data-selected-node'),paletteSelection,'palette is presentation-only and preserves selection');assert.equal(requests.length,paletteRequests,'palette choice does not request new BSC representations');await page.screenshot({path:'/tmp/palimpsest-atlas-palette-desktop.png',fullPage:true});
   await page.emulateMedia({reducedMotion:'reduce'});assert.equal(await page.locator('.whole-palette-options button').first().evaluate(el=>getComputedStyle(el).transitionDuration),'0s','palette controls respect reduced motion');
   await page.emulateMedia({forcedColors:'active'});assert.equal(await blueOrange.innerText(),'Blue / orange','forced colors retain named palette alternatives');assert.equal(await page.getByLabel('Palette preview legend').count(),1,'forced colors retain the non-color legend');
   await page.emulateMedia({forcedColors:'none',reducedMotion:'reduce'});await page.setViewportSize({width:390,height:844});await page.waitForFunction(()=>document.querySelector('.whole-palette-options')?.getBoundingClientRect().width>0);assert.equal(await blueOrange.getAttribute('aria-pressed'),'true','mobile retains the selected session palette');assert.equal(await page.getByLabel('Palette preview legend').isVisible(),true,'mobile exposes the preview legend');assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),'mobile palette adds no horizontal overflow');await page.screenshot({path:'/tmp/palimpsest-atlas-palette-mobile.png',fullPage:true});await page.setViewportSize({width:1440,height:1000});
   await defaultPalette.click();await page.waitForFunction(()=>document.querySelector('.whole-stage canvas')?.dataset.palette==='default');assert.equal(await defaultPalette.getAttribute('aria-pressed'),'true');await page.emulateMedia({forcedColors:'none',reducedMotion:'no-preference'});
   await page.locator('details.whole-alternative summary').click();
   const memoryValues=await page.getByLabel('Select a memory in the complete collection').locator('option').evaluateAll(options=>options.map(option=>({value:option.value,text:option.textContent})).filter(option=>option.value));
   assert.equal(memoryValues.length,253);assert(!memoryValues.some(option=>option.text.includes('Foreign private')));
   const byText=text=>memoryValues.find(option=>option.text.startsWith(`${text} ·`)).value;
   const memoryOne=byText('Atlas recorded item 1'),memoryTwo=byText('Atlas recorded item 2'),memoryFour=byText('Atlas recorded item 4'),memorySix=byText('Atlas recorded item 6'),isolated=byText('Atlas recorded item 252');
   await page.getByLabel('Select a memory in the complete collection').selectOption(memoryFour);
   await page.getByRole('complementary',{name:'Selected atlas node'}).waitFor();
   const panel=page.getByRole('complementary',{name:'Selected atlas node'});
   assert.match(await panel.locator('.atlas-selection-placement').innerText(),/Exact BSC projection/);

   const beforePresetRequests=requests.length;await page.getByRole('button',{name:'Camera preset Front'}).focus();await page.keyboard.press('Enter');assert.equal(requests.length,beforePresetRequests,'camera presets do not request representations');assert.equal(await canvas.getAttribute('data-selected-node'),memoryFour);
   assert.deepEqual(JSON.parse(await canvas.getAttribute('data-camera')),{yaw:0,pitch:0,zoom:1,panX:0,panY:0});
   const beforePairRequests=requests.length;
   await page.getByLabel('Find any loaded memory for exact BSC comparison').fill('Atlas recorded item 6');
   const pairOptions=await page.getByLabel('Compare selected memory with another encoded memory').locator('option').evaluateAll(options=>options.map(option=>({value:option.value,text:option.textContent})));
   assert(pairOptions.some(option=>option.value===memorySix),`pair selector is local but did not contain target: ${JSON.stringify({memorySix,pairOptions:pairOptions.slice(0,5)})}`);
   await page.getByLabel('Compare selected memory with another encoded memory').selectOption(memorySix);
   await page.locator('.atlas-bsc-pair[data-pair-status="compared"]').waitFor();
   assert.equal(requests.length,beforePairRequests,'pair selection uses the already loaded BSC space');
   const pairText=await page.locator('.atlas-bsc-pair').innerText();assert.match(pairText,/of 8,192 differing bits/);assert.match(pairText,/raw vector differences only/);
   for(const limit of ['8','16','32']){await page.getByLabel('BSC comparison list size').selectOption(limit);assert((await page.locator('.atlas-bsc-neighbors li').count())<=Number(limit))}
   for(const sort of ['most','least','label']){await page.getByLabel('Sort BSC candidates').selectOption(sort);assert.equal(await page.getByLabel('Compare selected memory with another encoded memory').inputValue(),memorySix)}
   const overlayPair=await page.getByLabel('Recall results').isChecked();await page.getByLabel('Recall results').uncheck();await page.getByLabel('Recall results').check();assert.equal(await page.getByLabel('Compare selected memory with another encoded memory').inputValue(),memorySix,'overlay changes preserve the selected pair');assert.equal(await page.getByLabel('Recall results').isChecked(),overlayPair);
   await page.getByLabel('Sphere view').selectOption('stored');await page.getByLabel('Sphere view').selectOption('bsc');assert.equal(await page.getByLabel('Compare selected memory with another encoded memory').inputValue(),memorySix,'pair selection survives view switching');
   const requestsAfterVectors=requests.length,statusFilter=page.getByLabel('Filter memories by returned BSC status');assert.equal(await statusFilter.locator('option').count(),5);
   await page.getByLabel('Depth slice').selectOption('near');const statusCamera=await canvas.getAttribute('data-camera'),statusOverlays=[await page.getByLabel('Stored connections').isChecked(),await page.getByLabel('Recall results').isChecked()];
   for(const [memoryIndex,status,label] of [[0,'source_limit','source limit'],[1,'empty','empty code'],[2,'batch_limit','batch limit'],[3,'unavailable','unavailable']]){await statusFilter.selectOption(status);const entry=page.locator('.atlas-unavailable-codes li button').filter({hasText:`Atlas recorded item ${memoryIndex} · ${label}`});await entry.click();assert.equal(await canvas.getAttribute('data-selected-node'),byText(`Atlas recorded item ${memoryIndex}`));assert((await panel.locator('.atlas-selection-placement').innerText()).includes(`engine status ${status}`));assert.equal(await canvas.getAttribute('data-camera'),statusCamera);assert.equal(await page.getByLabel('Depth slice').inputValue(),'near');assert.deepEqual([await page.getByLabel('Stored connections').isChecked(),await page.getByLabel('Recall results').isChecked()],statusOverlays);assert.equal(requests.length,requestsAfterVectors,'status selection does not request more vectors')}
   assert((await page.getByLabel('Select a memory in the complete collection').locator('option').filter({hasText:'Atlas recorded item 0'}).innerText()).includes('source_limit'));
   await page.getByLabel('Select a memory in the complete collection').selectOption(memoryFour);

   await page.getByLabel('Provenance nodes').check();
   await page.getByLabel('Select a memory in the complete collection').selectOption(memoryFour);
   const relatedBefore=await panel.locator('.atlas-neighbor-list button').count();assert(relatedBefore>0);
   await page.getByLabel('Connection detail').selectOption('all');
   await page.getByLabel('Depth slice').selectOption('near');
   const overlay=await page.getByLabel('Stored connections').isChecked();
   const selectedId=await canvas.getAttribute('data-selected-node');
   const neighbor=panel.locator('.atlas-neighbor-list button').first();await neighbor.click();
   const nextId=await canvas.getAttribute('data-selected-node');assert.notEqual(nextId,selectedId);
   assert.match(await panel.locator('.atlas-selection-placement').innerText(),/Organizational position/);
   await page.getByLabel('Depth slice').selectOption('near');
   const chosenLens=page.locator('.whole-lens-groups .whole-lens-group').first();await chosenLens.click();
   const trailCamera=await canvas.getAttribute('data-camera'),trailDepth=await page.getByLabel('Depth slice').inputValue();
   const lensPressed=await chosenLens.getAttribute('aria-pressed');
   await panel.getByRole('button',{name:'Previous point'}).click();await page.waitForFunction(id=>document.querySelector('.whole-stage canvas').dataset.selectedNode===id,selectedId);
   assert.equal(await canvas.getAttribute('data-camera'),trailCamera);assert.equal(await page.getByLabel('Depth slice').inputValue(),trailDepth);assert.equal(await page.getByLabel('Stored connections').isChecked(),overlay);assert.equal(await chosenLens.getAttribute('aria-pressed'),lensPressed);
   await panel.getByRole('button',{name:'Next point'}).click();await page.waitForFunction(id=>document.querySelector('.whole-stage canvas').dataset.selectedNode===id,nextId);
   assert.equal(await canvas.getAttribute('data-camera'),trailCamera);assert(await panel.getByRole('button',{name:'Next point'}).isDisabled());
   await page.getByLabel('Select a memory in the complete collection').selectOption(memoryFour);
   const baselineLinks=Number(await canvas.getAttribute('data-available-links'));
   const baselineVisibleLinks=Number(await canvas.getAttribute('data-visible-links'));
   assert(baselineLinks>=2,'verified memory has stored entity and provenance edges');
   await panel.locator('.atlas-relation-filter button').filter({hasText:'tagged entity'}).first().click();
   await page.waitForFunction(()=>Number(document.querySelector('.whole-stage canvas').dataset.visibleLinks)<Number(document.querySelector('.whole-stage canvas').dataset.availableLinks));
   assert.equal(Number(await canvas.getAttribute('data-available-links')),baselineLinks,'relation filter leaves eligible graph count intact');
   assert(Number(await canvas.getAttribute('data-visible-links'))<baselineVisibleLinks,'relation filter also changes sphere edges');
   assert(await page.getByRole('button',{name:/Relationship union/}).count());
   const taggedOnlyLinks=Number(await canvas.getAttribute('data-visible-links'));await panel.locator('.atlas-relation-filter button').filter({hasText:'stored provenance record'}).first().click();await page.getByText(/union of 2 relationship filters/).waitFor();assert(Number(await canvas.getAttribute('data-visible-links'))>=taggedOnlyLinks,'multiple relation types use a visible union');
   await page.getByLabel('Path depth').selectOption('two');
   await page.getByText(/two-hop paths in this current authorized graph; showing/).waitFor();
   assert((await panel.locator('.atlas-two-hop-paths li').count())>0);
   const pathCamera=await canvas.getAttribute('data-camera');await panel.locator('.atlas-two-hop-paths button').first().click();const pathEndpoint=await canvas.getAttribute('data-selected-node');assert.notEqual(pathEndpoint,selectedId);assert.equal(await canvas.getAttribute('data-camera'),pathCamera,'following a recorded path does not frame or move the camera');
   for(const mode of ['label','type','relation-types','degree'])await page.getByLabel('Sort neighbors').selectOption(mode);
   await page.getByRole('button',{name:'Clear relationship filters'}).click();
   assert.equal(await canvas.getAttribute('data-selected-node'),pathEndpoint);

   await page.getByLabel('Recall query').fill('Atlas recorded item 1');await page.getByRole('button',{name:'Run recall'}).click();await page.locator('[data-recall-result]').first().waitFor();
   const firstSnapshot=await page.getByLabel('Recall snapshot history',{exact:true}).locator('option').nth(1).getAttribute('value');
   const cameraBeforeRecall=await canvas.getAttribute('data-camera');
   await page.getByLabel('Recall query').fill('Atlas recorded item 2');await page.getByRole('button',{name:'Run recall'}).click();await page.locator('[data-recall-result]').first().waitFor();
   const history=page.getByLabel('Recall snapshot history',{exact:true});assert.equal(await history.locator('option').count(),3);
   const secondSnapshot=await history.locator('option').nth(2).getAttribute('value');
   await page.getByLabel('Compare recall snapshot history',{exact:true}).selectOption(firstSnapshot);
   assert(await page.getByText(/Query-to-query returned-ID difference/).count());
   await page.getByLabel('Recall snapshot history',{exact:true}).selectOption(secondSnapshot);
   const currentResults=page.locator('[data-recall-result]');const rows=await currentResults.count();if(rows>=2){const resultIds=await currentResults.evaluateAll(items=>items.map(item=>item.getAttribute('data-recall-result'))),selectionBeforeComparison=await canvas.getAttribute('data-selected-node'),queryBeforeComparison=await page.getByLabel('Recall query').inputValue();await currentResults.nth(0).getByRole('button',{name:'Compare this returned result'}).click();await currentResults.nth(1).getByRole('button',{name:'Compare this returned result'}).click();await page.getByRole('region',{name:'Recall comparison table, scrollable'}).waitFor();await page.getByRole('button',{name:'Close comparison'}).click();assert.deepEqual(await currentResults.evaluateAll(items=>items.map(item=>item.getAttribute('data-recall-result'))),resultIds);assert.equal(await canvas.getAttribute('data-selected-node'),selectionBeforeComparison);assert.equal(await page.getByLabel('Recall query').inputValue(),queryBeforeComparison)}
   await page.getByLabel('Recall query').fill('next query typed only');
   await page.getByText(/Snapshot query: “Atlas recorded item 2”/).waitFor();
   assert.equal(await canvas.getAttribute('data-camera'),cameraBeforeRecall);

   await page.getByLabel('Provenance nodes').uncheck();
   await page.getByLabel('Depth slice').selectOption('whole');
   const structureFilter=page.getByLabel('Graph structure filter');await page.waitForFunction(()=>document.querySelector('[aria-label="Graph structure filter"]')?.disabled===false);
   await structureFilter.selectOption('isolated');
   await page.getByText(/1 zero-degree points/).waitFor();
   await page.getByLabel('Select a memory in the complete collection').selectOption(isolated);
   assert.equal(await canvas.getAttribute('data-selected-node'),isolated);assert.equal(await panel.locator('.atlas-neighbor-count strong').innerText(),'0');
   await structureFilter.selectOption('all');
   const clearCamera=await canvas.getAttribute('data-camera'),selectedBeforeClear=await canvas.getAttribute('data-selected-node'),viewBeforeClear=await page.getByLabel('Sphere view').inputValue(),historyCount=await page.getByLabel('Recall snapshot history',{exact:true}).locator('option').count();
   await page.getByLabel('Depth slice').selectOption('far');await page.getByRole('button',{name:'Clear visual filters'}).click();await page.getByLabel('Provenance nodes').check();await page.getByLabel('Isolate selected neighborhood').check();await page.getByLabel('Recall results').uncheck();
   assert.equal(await canvas.getAttribute('data-camera'),clearCamera);assert.equal(await canvas.getAttribute('data-selected-node'),selectedBeforeClear);assert.equal(await page.getByLabel('Sphere view').inputValue(),viewBeforeClear);assert(await page.getByLabel('Stored connections').isChecked());assert.equal(await page.getByLabel('Recall results').isChecked(),false);assert.equal(await page.getByLabel('Recall snapshot history',{exact:true}).locator('option').count(),historyCount);
   await page.waitForFunction(()=>{const canvas=document.querySelector('.whole-stage canvas');return canvas&&document.querySelectorAll('[data-rendered-point]').length===Number(canvas.dataset.candidateRenderNodes)});
   for(const width of [390,768]){await page.setViewportSize({width,height:900});if(width===390)await page.screenshot({path:'/tmp/palimpsest-atlas-palette-mobile.png',fullPage:true});const camera=await canvas.getAttribute('data-camera'),selection=await canvas.getAttribute('data-selected-node');if(width===390){await page.getByRole('button',{name:'Details',exact:true}).click();assert.equal(await page.locator('.whole-exploration').getAttribute('data-mobile-pane'),'details');assert.equal(await page.locator('.whole-stage').evaluate(el=>getComputedStyle(el).display),'none');await page.getByRole('button',{name:'Map',exact:true}).click();assert.equal(await page.locator('.whole-exploration').getAttribute('data-mobile-pane'),'map')}assert.equal(await canvas.getAttribute('data-camera'),camera);assert.equal(await canvas.getAttribute('data-selected-node'),selection);assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth))}
   const clearControl=page.getByRole('button',{name:'Clear selection',exact:true}),clearPanel=page.locator('.atlas-connections'),filtersBeforeClear=await page.locator('.whole-active-filters li>span').allTextContents(),overlaysBeforeClear=[await page.getByLabel('Stored connections').isChecked(),await page.getByLabel('Recall results').isChecked(),await page.getByLabel('Live activity').isChecked(),await page.getByLabel('Provenance nodes').isChecked(),await page.getByLabel('Depth slice').inputValue(),await page.getByLabel('Isolate selected neighborhood').isChecked()],lensStateBeforeClear=await page.locator('.whole-lens-group').evaluateAll(rows=>rows.map(row=>row.getAttribute('aria-pressed')));
   await clearControl.focus();await page.keyboard.press('Enter');assert.equal(await canvas.getAttribute('data-selected-node'),'');assert.equal(await page.locator('.atlas-selection-trail').count(),0);await clearPanel.getByRole('status').getByText('Selection cleared. The sphere point trail is empty.',{exact:true}).waitFor();assert.equal(await clearControl.evaluate(node=>node===document.activeElement),true,'the persistent initiating clear control receives focus after clearing');assert.equal(await clearControl.getAttribute('aria-disabled'),'true','the clear control remains focusable and announces its unavailable state');assert.equal(await canvas.getAttribute('data-camera'),clearCamera);assert.equal(await page.getByLabel('Sphere view').inputValue(),viewBeforeClear);assert.deepEqual([await page.getByLabel('Stored connections').isChecked(),await page.getByLabel('Recall results').isChecked(),await page.getByLabel('Live activity').isChecked(),await page.getByLabel('Provenance nodes').isChecked(),await page.getByLabel('Depth slice').inputValue(),await page.getByLabel('Isolate selected neighborhood').isChecked()],[...overlaysBeforeClear.slice(0,-1),false],'clearing selection preserves independent view controls and disables selection-dependent isolation');assert.deepEqual(await page.locator('.whole-lens-group').evaluateAll(rows=>rows.map(row=>row.getAttribute('aria-pressed'))),lensStateBeforeClear);assert.deepEqual(await page.locator('.whole-active-filters li>span').allTextContents(),filtersBeforeClear.filter(label=>label!=='Selected neighborhood only'));
   await clearControl.press('Enter');assert.equal(await canvas.getAttribute('data-selected-node'),'','aria-disabled clear action is guarded without a selection');assert.equal(await clearControl.evaluate(node=>node===document.activeElement),true);
   const focusCanvas=page.locator('.whole-stage canvas');await page.getByLabel('Select a memory in the complete collection').selectOption(memoryOne);await focusCanvas.focus();await page.keyboard.press('Escape');assert.equal(await canvas.getAttribute('data-selected-node'),'');assert.equal(await focusCanvas.evaluate(node=>node===document.activeElement),true,'selection cleared elsewhere does not steal focus from the canvas');
   const addition=new Promise(resolve=>fixture.lines.once('line',line=>resolve(JSON.parse(line))));fixture.child.stdin.write('add\n');assert.equal((await addition).added,true);await page.getByRole('button',{name:'Refresh collection',exact:true}).click();await page.getByText('254 / 254 memories loaded · no graph pages',{exact:true}).waitFor();assert.equal(await page.getByLabel('Recall snapshot history',{exact:true}).count(),0,'query history clears when the authorized collection snapshot changes');
   assert.deepEqual(errors,[]);await page.unrouteAll({behavior:'wait'});await page.close();
   console.log('PASS sphere exploration browser: BSC pair/list without extra requests, trail state preservation, relation edge filtering/direction/paths/sorting, recall snapshots/comparison, isolated census, filters, mobile panes');
  }finally{if(page&&!page.isClosed()){await page.unrouteAll({behavior:'wait'});await page.close()}await stopFixture(fixture)}

  const partial=await startFixture(['--reviewed','--partial-knowledge']);
  try{
   const page=await browser.newPage({viewport:{width:1280,height:900}});page.setDefaultTimeout(10000);await page.goto(partial.fixture.origin);await page.getByLabel('Local login code').fill(partial.fixture.code);await page.getByRole('button',{name:'Unlock dashboard'}).click();await page.getByRole('button',{name:'Brain map',exact:true}).click();await page.getByText(/Partial structure sample.*component census is unknown/).waitFor();assert.equal(await page.getByLabel('Graph structure filter').isDisabled(),true);assert.deepEqual(await page.locator('[data-structure-complete="true"]').count(),0);await page.close();
   console.log('PASS partial source-layer census remains explicitly unknown and component controls stay disabled');
  }finally{await stopFixture(partial)}
 }finally{await browser.close()}
})().catch(error=>{console.error(error);process.exitCode=1});
