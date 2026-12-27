const{chromium}=require('playwright'),{spawn}=require('node:child_process'),path=require('node:path'),assert=require('node:assert/strict'),readline=require('node:readline'),crypto=require('node:crypto'),fs=require('node:fs');
const{freshResponseJSON}=require('./response-probe.cjs');
(async()=>{
 const watchdogMs=Number(process.env.PALIMPSEST_BSC_TEST_WATCHDOG_MS)||180000;
 const child=spawn(process.env.PALIMPSEST_TEST_PYTHON||'python',['-u','-m','tests.atlas_representation_browser_fixture'],{cwd:path.resolve(__dirname,'..'),stdio:['pipe','pipe','pipe']});
 let stderr='';child.stderr.on('data',d=>stderr+=d);const exited=new Promise(r=>child.on('exit',r)),lines=readline.createInterface({input:child.stdout});
 function next(){return new Promise((resolve,reject)=>{const timer=setTimeout(()=>reject(new Error('fixture timeout '+stderr)),20000);lines.once('line',s=>{clearTimeout(timer);resolve(JSON.parse(s))})})}
 async function command(value){const result=next();child.stdin.write(value+'\n');return result}
 let browser,browserServer,primaryError=null,watchdogTimer=null,phase='fixture startup';const cleanupErrors=[];
 const markPhase=value=>{phase=value;console.log('BSC phase:',value)};
 try{
  const scenario=async()=>{
  const f=await next();browserServer=await chromium.launchServer({headless:true,host:'127.0.0.1',args:['--no-sandbox'],...(process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE?{executablePath:process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE}:{})});browser=await chromium.connect(browserServer.wsEndpoint(),{timeout:10000});
  const page=await browser.newPage({viewport:{width:1440,height:1000}});page.setDefaultTimeout(12000);const errors=[],representations=[],searchResponses=[],responseCaptureErrors=[];let streamRequests=0;
  await page.addInitScript(()=>{
   window.__bscCaptureState={pending:0,nextId:0,responses:[],allowInvalidatedBscAbort:false,withdrawing:false};const original=window.fetch;
   window.fetch=function(input,options){
    let url;try{url=new URL(typeof input==='string'?input:input.url,location.href)}catch{return original.call(this,input,options)}
    const kind=url.pathname==='/api/atlas-representations'?'representations':url.pathname==='/api/search'?'search':null;
    const response=original.call(this,input,options);if(!kind)return response;
    const state=window.__bscCaptureState,entry={id:++state.nextId,kind,done:false,acknowledged:false,invalidatedBsc:state.allowInvalidatedBscAbort,withdrawing:state.withdrawing};state.pending++;state.responses.push(entry);
    response.then(value=>{entry.status=value.status;if(value.ok)return value.clone().json().then(payload=>{entry.payload=payload})},error=>{entry.error={phase:'fetch',name:error?.name||'Error',message:error?.message||String(error)}}).then(()=>{entry.done=true},error=>{entry.error={phase:'response JSON',name:error?.name||'Error',message:error?.message||String(error)};entry.done=true});
    return response;
   };
  });
  async function drainResponseReads(){
   const deadline=Date.now()+20000;
   while(true){
    const timeout=Math.max(1,deadline-Date.now());
    await page.waitForFunction(()=>{const state=window.__bscCaptureState;return state.pending===0||state.responses.some(entry=>entry.done&&!entry.acknowledged)},undefined,{timeout}).catch(async error=>{const state=await page.evaluate(()=>({pending:window.__bscCaptureState?.pending,responses:window.__bscCaptureState?.responses.map(({id,kind,done,acknowledged})=>({id,kind,done,acknowledged}))}));throw new Error(`${error.message}; in-page API capture state: ${JSON.stringify(state)}`)});
    const batch=await page.evaluate(()=>window.__bscCaptureState.responses.filter(entry=>entry.done&&!entry.acknowledged));
    for(const entry of batch){
     if(entry.error){const permittedAbort=entry.error.name==='AbortError'&&(entry.withdrawing||entry.kind==='representations'&&entry.invalidatedBsc);if(!permittedAbort)responseCaptureErrors.push(`${entry.kind} ${entry.error.phase} ${entry.error.name}: ${entry.error.message}`)}
     else if(entry.status>=200&&entry.status<300)(entry.kind==='representations'?representations:searchResponses).push(entry.payload);
    }
    if(batch.length)await page.evaluate(ids=>{const state=window.__bscCaptureState;for(const entry of state.responses)if(ids.includes(entry.id)&&!entry.acknowledged){entry.acknowledged=true;state.pending--}},batch.map(entry=>entry.id));
    if(await page.evaluate(()=>window.__bscCaptureState.pending===0))break;
    if(Date.now()>=deadline)throw new Error('relevant API response clones were not acknowledged within 20 seconds');
   }
   assert.deepEqual(responseCaptureErrors,[],'completed API response JSON and relevant fetches must remain valid: '+responseCaptureErrors.join(' | '));
  }
  page.on('pageerror',e=>errors.push(e.message));
  page.on('request',request=>{if(request.url().endsWith('/api/brain-stream'))streamRequests++});
  markPhase('login and initial projection');await page.goto(f.origin);await page.getByLabel('Local login code').fill(f.code);await page.getByRole('button',{name:'Unlock dashboard'}).click();
  await page.getByRole('button',{name:'Brain map',exact:true}).click();
  const canvas=page.locator('.whole-stage canvas');await canvas.waitFor();
  const view=page.getByLabel('Sphere view',{exact:true}),storedToggle=page.getByLabel('Stored connections',{exact:true}),recallToggle=page.getByLabel('Recall results',{exact:true}),liveToggle=page.getByLabel('Live activity',{exact:true}),liveUpdatesToggle=page.getByLabel('Live updates',{exact:true});
  assert.equal(await view.inputValue(),'bsc','BSC memory space is the default view');
  assert.equal(await storedToggle.isChecked(),true,'stored connections are independently enabled by default');
  assert.equal(await recallToggle.isChecked(),true,'recall ranks are independently enabled by default');
  assert.equal(await liveToggle.isChecked(),true,'live activity remains enabled by default');
  assert.equal(await liveUpdatesToggle.isChecked(),true,'live updates remain enabled independently');
  await page.locator('.atlas-representation-panel[data-bsc-status="ready"]').waitFor().catch(async e=>{const pageState=await page.evaluate(()=>({captureState:window.__bscCaptureState||null,panel:document.querySelector('.atlas-representation-panel')?.textContent||'',bodyText:document.body.textContent.slice(0,1000)})).catch(error=>({evaluateError:error.message}));console.error('INVENTORY_DIAGNOSTICS',{stats:await command('stats'),pageErrors:errors,pageState});throw e});
  await drainResponseReads();
  const projectionDisclosure=page.locator('.atlas-projection-disclosure');await projectionDisclosure.waitFor();assert.equal(await projectionDisclosure.getAttribute('data-projection-method'),'fastmap-3d-normalized-hamming-v1');assert.deepEqual(await projectionDisclosure.locator('dd').allTextContents(),['FastMap v1 · normalized Hamming','8','0'],'initial disclosure uses exact current projection metadata');assert.match(await projectionDisclosure.innerText(),/not stable across revisions/);assert.match(await projectionDisclosure.locator('.atlas-projection-separation').textContent(),/all 8,192 bits/);assert.match(await projectionDisclosure.locator('.atlas-projection-separation').textContent(),/Stored positions are organizational/);await projectionDisclosure.screenshot({path:'/tmp/palimpsest-atlas-projection-membership-desktop.png',animations:'disabled'});
  await page.waitForFunction(()=>document.querySelector('.whole-stage canvas')?.dataset.sphereView==='bsc');
  markPhase('frame diagnostic and initial vectors');const frameDiagnostic=page.getByRole('region',{name:'Browser frame-time diagnostic',exact:true});await frameDiagnostic.waitFor();
  assert.equal(await frameDiagnostic.getAttribute('data-frame-diagnostic-status'),'idle','diagnostic is opt-in and does not start on mount');
  await drainResponseReads();const representationCountBeforeDiagnostic=representations.length,searchCountBeforeDiagnostic=searchResponses.length;
  await page.emulateMedia({reducedMotion:'reduce'});
  await frameDiagnostic.getByRole('button',{name:'Start 5-second sample',exact:true}).click();
  await page.waitForFunction(()=>document.querySelector('.atlas-frame-diagnostic')?.dataset.frameDiagnosticStatus==='running');
  await page.waitForTimeout(120);await frameDiagnostic.getByRole('button',{name:'Stop sample',exact:true}).click();
  const frameResult=frameDiagnostic.locator('.atlas-frame-diagnostic-result');await frameResult.waitFor();
  assert(Number(await frameResult.getAttribute('data-frame-sample-count'))>0,'real browser RAF frames were sampled');
  assert.match(await frameResult.innerText(),/p50 .* ms · p95 .* ms/);
  assert.match(await frameResult.innerText(),/\d+ frame intervals · \d+ points · \d+ edges currently rendered/);
  assert.match(await frameResult.innerText(),/Browser rendering measurement, not engine or server health/);
  await drainResponseReads();assert.equal(representations.length,representationCountBeforeDiagnostic,'local sampling does not request vectors');assert.equal(searchResponses.length,searchCountBeforeDiagnostic,'local sampling does not submit recall');await frameDiagnostic.screenshot({path:'/tmp/palimpsest-frame-diagnostic-desktop.png'});
  await page.emulateMedia({reducedMotion:'no-preference'});
  assert.equal(await canvas.getAttribute('data-bsc-encoded'),'8');
  assert.equal(await canvas.getAttribute('data-stored-connections'),'true');
  assert.equal(await canvas.getAttribute('data-recall-results'),'true');
  assert.equal(await canvas.getAttribute('data-recorded-pulses'),'0');assert.equal(await canvas.getAttribute('data-receipt-highlights'),'0');
  markPhase('oracle vectors and exact neighbors');await drainResponseReads();assert(representations.length>=1,'BSC mode must call the real representation endpoint');
  const encoded=new Map(representations.flatMap(r=>r.items||[]).filter(i=>i.status==='encoded').map(i=>[i.memory_id,i.vector_hex]));
  for(const [id,expected] of Object.entries(f.expected))assert.equal(crypto.createHash('sha256').update(encoded.get(id)).digest('hex'),expected.vector_sha256,`engine BSC vector matches oracle for ${id}`);
  assert(!encoded.has(f.foreign_id),'foreign private content must not be represented');
  let result=await command('stats');assert.equal(result.stats.search_hybrid,0);assert.equal(result.stats.search,0,'loading BSC never invokes retrieval');

  const selector=page.getByLabel('Select a memory in the complete collection',{exact:true});
  await page.getByText('Accessible memory selector and collection details',{exact:true}).click();
  await selector.selectOption({index:1});
  const selectedNodeId=await selector.inputValue();
  const opaqueId=id=>'memory:'+crypto.createHash('sha256').update(JSON.stringify(['fixture','atlas-bsc','memory',id])).digest('hex');
  const rawByNode=new Map(Object.keys(f.expected).map(id=>[opaqueId(id),id]));
  const selectedId=rawByNode.get(selectedNodeId),vector=encoded.get(selectedId);assert(vector,'selected memory has its engine vector');
  const dist=(a,b)=>{let bits=0;for(let i=0;i<a.length;i+=2){let n=parseInt(a.slice(i,i+2),16)^parseInt(b.slice(i,i+2),16);while(n){bits++;n&=n-1}}return bits};
  const expectedNeighbors=[...encoded].filter(([id])=>id!==selectedId).map(([id,v])=>({id:opaqueId(id),bits:dist(vector,v)})).sort((a,b)=>a.bits-b.bits||(a.id<b.id?-1:a.id>b.id?1:0)).slice(0,8);
  const neighbors=page.locator('[data-bsc-neighbor]');await neighbors.first().waitFor();
  const actual=await neighbors.evaluateAll(nodes=>nodes.map(n=>({id:n.getAttribute('data-bsc-neighbor'),bits:Number(n.getAttribute('data-differing-bits')),similarity:Number(n.querySelector('[data-bsc-similarity]')?.getAttribute('data-bsc-similarity'))})));
  assert.deepEqual(actual.map(n=>n.id),expectedNeighbors.map(n=>n.id),'displayed neighbor order is exact engine Hamming order');
  for(let i=0;i<actual.length;i++){assert.equal(actual[i].bits,expectedNeighbors[i].bits);assert(Math.abs(actual[i].similarity-(1-2*actual[i].bits/8192))<1e-8)}

  const peerId=Object.keys(f.expected).find(id=>id!==selectedId&&encoded.get(id)!==vector),peerNodeId=opaqueId(peerId),peerVector=encoded.get(peerId);assert(peerVector,'fixture has a second distinct current vector');
  await page.getByLabel('Find any loaded memory for exact BSC comparison',{exact:true}).fill(peerId);
  const pairSelector=page.getByLabel('Compare selected memory with another encoded memory',{exact:true});await pairSelector.selectOption(peerNodeId);
  const expectedPositions=[];for(let byte=0;byte<1024;byte++){let xor=parseInt(vector.slice(byte*2,byte*2+2),16)^parseInt(peerVector.slice(byte*2,byte*2+2),16);for(let bit=0;bit<8;bit++)if(xor&(0x80>>bit))expectedPositions.push(byte*8+bit)}
  assert(expectedPositions.length>32,'fixture pair exercises multiple bounded pages');
  assert.match(await page.locator('.atlas-bsc-pair [role="status"]').first().textContent(),new RegExp(`${expectedPositions.length} of 8,192 differing bits`));
  const shownPositions=()=>page.locator('.atlas-bsc-difference-byte').evaluateAll(rows=>rows.flatMap(row=>(row.querySelector('code')?.textContent||'').replace(/^bits\s+/,'').split(', ').filter(Boolean).map(bit=>Number(row.dataset.byteIndex)*8+Number(bit))));
  assert.deepEqual(await shownPositions(),expectedPositions.slice(0,16),'desktop first page shows the exact left-to-right, MSB-first differing indices');
  await page.locator('.atlas-bsc-pair').screenshot({path:'/tmp/palimpsest-atlas-bsc-bit-differences-desktop.png',animations:'disabled'});
  const nextBits=page.getByRole('button',{name:'Next 16 positions',exact:true});await nextBits.focus();await nextBits.press('Enter');assert.match(await page.locator('.atlas-bsc-difference-summary').textContent(),/positions 17–32/);assert.deepEqual(await shownPositions(),expectedPositions.slice(16,32),'keyboard paging advances exactly 16 positions and preserves exact byte grouping');
  await page.setViewportSize({width:390,height:844});await page.getByRole('button',{name:'Details',exact:true}).click();await page.locator('.atlas-bsc-pair').waitFor();assert((await page.locator('.atlas-bsc-pair').evaluate(element=>element.scrollWidth<=element.clientWidth)),'mobile pair details fit their viewport without horizontal overflow');assert((await projectionDisclosure.evaluate(element=>element.scrollWidth<=element.clientWidth)),'mobile projection disclosure fits its viewport');
  await page.locator('.atlas-bsc-pair').screenshot({path:'/tmp/palimpsest-atlas-bsc-bit-differences-mobile.png',animations:'disabled'});await projectionDisclosure.screenshot({path:'/tmp/palimpsest-atlas-projection-membership-mobile.png',animations:'disabled'});await page.setViewportSize({width:1440,height:1000});


  const distributionPanel=page.locator('.atlas-bsc-distance-distribution');await distributionPanel.waitFor();
  const expectedBins=Array(5).fill(0),expectedByBin=Array.from({length:5},()=>[]);
  for(const [id,peerVector] of encoded){if(id===selectedId)continue;const bits=dist(vector,peerVector),bin=Math.min(4,Math.floor(bits/8192*5));expectedBins[bin]++;expectedByBin[bin].push(id)}
  const distanceRows=distributionPanel.locator('.atlas-bsc-distance-table-scroll tbody tr');
  assert.equal(await distributionPanel.locator('.atlas-bsc-distance-count').innerText(),`Compared ${encoded.size-1} loaded encoded peers; selected memory excluded · ${encoded.size} retained vectors · client cap 512.`);
  assert.deepEqual(await distanceRows.locator('td:nth-child(2)').allTextContents(),expectedBins.map(String),'all bin counts equal exact loaded-vector Hamming calculations');
  assert.equal(expectedBins.reduce((sum,count)=>sum+count,0),encoded.size-1,'selected vector is excluded and counts sum to compared peers');
  markPhase('distance bin preview');const nonemptyBin=expectedBins.findIndex(count=>count>0);assert(nonemptyBin>=0);
  await drainResponseReads();const representationCountBeforeBinPreview=representations.length;
  await distributionPanel.locator(`[data-bsc-distance-bin="${nonemptyBin}"]`).focus();await page.keyboard.press('Enter');
  const binMembers=distributionPanel.locator('.atlas-bsc-distance-preview li code');await binMembers.first().waitFor();
  assert.deepEqual((await binMembers.allTextContents()).sort(),expectedByBin[nonemptyBin].sort(),'bin preview lists exact memory IDs from retained vectors');
  await drainResponseReads();assert.equal(representations.length,representationCountBeforeBinPreview,'preview performs no representation read');
  result=await command('stats');assert.equal(result.stats.search_hybrid,0);assert.equal(result.stats.search,0,'bin preview does not submit retrieval');
  await page.screenshot({path:'/tmp/palimpsest-atlas-bsc-distance-distribution-desktop.png',fullPage:true,animations:'disabled'});
  await page.setViewportSize({width:390,height:844});await page.getByRole('button',{name:'Details',exact:true}).click();
  assert(await distributionPanel.isVisible(),'distance distribution remains in the mobile Details pane');
  await distributionPanel.locator(`[data-bsc-distance-bin="${nonemptyBin}"]`).focus();await page.keyboard.press('Enter');
  assert.equal(await distributionPanel.locator('.atlas-bsc-distance-preview li code').count(),expectedByBin[nonemptyBin].length,'mobile bin preview preserves exact members');
  assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),'distance table and preview fit the mobile viewport');
  await page.screenshot({path:'/tmp/palimpsest-atlas-bsc-distance-distribution-mobile.png',fullPage:true,animations:'disabled'});
  await page.getByRole('button',{name:'Map',exact:true}).click();await page.setViewportSize({width:1440,height:1000});

  markPhase('mutation resync and manual refresh');await drainResponseReads();const beforeRefresh=representations.length;
  await page.evaluate(()=>{window.__bscCaptureState.allowInvalidatedBscAbort=true});
  const mutation=await command('mutate');assert(mutation.mutated);assert(mutation.new_id_active,'correction successor is in authoritative inventory');assert(mutation.membership_added_active,'membership fixture adds a new authorized memory');
  const newMemoryOption=id=>[...document.querySelectorAll('option')].some(option=>option.value===id);
  await page.waitForFunction(id=>[...document.querySelectorAll('option')].some(option=>option.value===id),opaqueId(mutation.new_id),{timeout:20000});
  await page.waitForFunction(id=>[...document.querySelectorAll('option')].some(option=>option.value===id),opaqueId(mutation.membership_added_id),{timeout:20000});
  // With auto-refresh disabled, this new ID can only arrive from the
  // mutation-triggered whole-inventory stream resync. Wait for its BSC
  // projection and the resulting authorized snapshot load to finish first.
  await page.waitForFunction(()=>document.querySelector('.whole-stage canvas')?.dataset.bscEncoded==='9'&&document.querySelector('.atlas-representation-panel')?.dataset.bscStatus==='ready',undefined,{timeout:20000});
  await page.waitForFunction(()=>{
    const live=document.querySelector('.whole-live-status strong')?.textContent?.trim()==='Live recorded activity · whole authorized collection';
    const statuses=[...document.querySelectorAll('.whole-atlas [role="status"]')].map(node=>node.textContent.trim());
    const loading=statuses.some(text=>text==='Loading authorized source knowledge…'||text==='Reading the current collection…'||text.startsWith('Stitching memories:'));
    return live&&!loading;
  },undefined,{timeout:20000});
  await page.evaluate(()=>{window.__bscCaptureState.allowInvalidatedBscAbort=false});

  // DOM readiness alone cannot prove the stream has observed both writes.
  // Require a fresh, non-resync poll before emitting the one real search.
  assert.equal((await command('await-stable-poll')).stable,true,'live subscription settles after refresh');
  await page.waitForFunction(()=>document.querySelector('.whole-toolbar button')?.disabled===false&&
    document.querySelector('.whole-stage canvas')?.dataset.bscEncoded==='9'&&
    document.querySelector('.atlas-representation-panel')?.dataset.bscStatus==='ready');
  // Keep the explicit refresh assertion after the stream-driven update.
  const refreshCollection=page.getByRole('button',{name:'Refresh collection',exact:true});
  // Finish every in-page clone and explicitly acknowledge its Node-side capture before routing changes.
  await drainResponseReads();
  let releaseRefresh;
  const refreshHeld=new Promise(resolve=>{releaseRefresh=resolve});
  const refreshRoute=async route=>{
    if(route.request().postDataJSON()?.refresh===true){await refreshHeld;await route.continue();return}
    await route.continue();
  };
  await page.route('**/api/overview',refreshRoute);
  let refreshRequest,refreshResponse;
  try{
    const refreshBody=await freshResponseJSON(page,{path:'/api/overview',body:{refresh:true}},async()=>{
      const requestWait=page.waitForRequest(request=>request.url().endsWith('/api/overview')&&request.postDataJSON()?.refresh===true);
      const responseWait=page.waitForResponse(response=>response.url().endsWith('/api/overview')&&response.request().postDataJSON()?.refresh===true);
      const metadataRead=Promise.all([requestWait,responseWait]);
      const refreshAction=(async()=>{const[request]=await Promise.all([requestWait,refreshCollection.click()]);await page.waitForFunction(()=>document.querySelector('.whole-toolbar button')?.disabled===true,undefined,{timeout:3000});releaseRefresh();return request})();
      const [[request,response]]=await Promise.all([metadataRead,refreshAction]);refreshRequest=request;refreshResponse=response;
    },20000);
    assert.equal(refreshRequest.postDataJSON()?.refresh,true,'refresh request uses the explicit refresh action');
    assert.equal(refreshResponse.status(),200,'explicit collection refresh completes successfully');
    assert.equal(refreshBody.inventory.total_active,9,'completed refresh response reflects the updated authorized inventory');
    await page.waitForFunction(()=>document.querySelector('.whole-toolbar button')?.disabled===false,undefined,{timeout:20000});
    await page.waitForFunction(newMemoryOption,opaqueId(mutation.new_id),{timeout:20000});
    await page.waitForFunction(()=>document.querySelector('.whole-stage canvas')?.dataset.bscEncoded==='9'&&document.querySelector('.atlas-representation-panel')?.dataset.bscStatus==='ready',undefined,{timeout:20000});
    await page.waitForFunction(()=>{
      const live=document.querySelector('.whole-live-status strong')?.textContent?.trim()==='Live recorded activity · whole authorized collection';
      const statuses=[...document.querySelectorAll('.whole-atlas [role="status"]')].map(node=>node.textContent.trim());
      const loading=statuses.some(text=>text==='Loading authorized source knowledge…'||text==='Reading the current collection…'||text.startsWith('Stitching memories:'));
      return live&&!loading;
    },undefined,{timeout:20000});
    // Finish all completed API payload checks before removing interception.
    await drainResponseReads();
  }finally{
    releaseRefresh();
    await page.unroute('**/api/overview',refreshRoute);
  }
  markPhase('receipt overlay and recall');await page.screenshot({path:'/tmp/palimpsest-atlas-refresh-success.png',fullPage:true,animations:'disabled'});
  assert.deepEqual(await projectionDisclosure.locator('dd').allTextContents(),['FastMap v1 · normalized Hamming','9','0'],'adding a current encoded memory changes the disclosed projection membership count');assert.equal(await canvas.getAttribute('data-bsc-encoded'),'9','projection receives the changed encoded set');
  const refreshed=representations.slice(beforeRefresh).flatMap(r=>r.items||[]);assert(refreshed.some(i=>i.memory_id===mutation.new_id&&i.status==='encoded'),'refresh computes a vector for the corrected current content');
  assert(refreshed.some(i=>i.memory_id===mutation.membership_added_id&&i.status==='encoded'),'refresh computes a vector for the newly added current member');
  assert(!refreshed.some(i=>i.memory_id===Object.keys(f.expected)[0]),'superseded content vector is invalidated');
  assert(!refreshed.some(i=>i.memory_id===f.foreign_id),'refresh never reveals another scope');
  await selector.selectOption(opaqueId(mutation.new_id));await page.locator('[data-bsc-neighbor]').first().waitFor();

  assert.equal(await selector.inputValue(),opaqueId(mutation.new_id),'the corrected memory is selected before the pulse');
  await page.screenshot({path:'/tmp/palimpsest-bsc-memory-space-1440.png',fullPage:true,animations:'disabled'});
  await page.getByRole('button',{name:'Zoom in',exact:true}).click();
  assert(await canvas.getAttribute('data-camera'),'camera state is available for preservation assertions');
  const pulse=await command('pulse');assert(pulse.results>0,'fixture pulse performs a real Service search with cited results');
  await page.waitForFunction(()=>Number(document.querySelector('.whole-stage canvas')?.dataset.receiptHighlights||0)>0,{timeout:12000});
  assert.equal(await canvas.getAttribute('data-sphere-view'),'bsc','recorded receipts overlay the BSC sphere');
  const pulseCount=Number(await canvas.getAttribute('data-receipt-highlights'));assert(pulseCount>0,'real search receipt is drawn on BSC');
  await drainResponseReads();const pulseStats=await command('stats'),pulseStreams=streamRequests,pulseRepresentations=representations.length;
  await liveToggle.uncheck();await page.waitForFunction(()=>document.querySelector('.whole-stage canvas')?.dataset.liveActivity==='false');
  assert.equal(await canvas.getAttribute('data-receipt-highlights'),'0','hiding live activity hides current receipt highlights');
  assert.equal(await liveUpdatesToggle.isChecked(),true,'overlay toggle leaves live updates enabled');
  await liveToggle.check();await page.waitForFunction(()=>document.querySelector('.whole-stage canvas')?.dataset.liveActivity==='true'&&Number(document.querySelector('.whole-stage canvas')?.dataset.receiptHighlights||0)>0);
  assert.equal(await canvas.getAttribute('data-receipt-highlights'),String(pulseCount),'reenabling live activity restores the same current receipt');
  assert.equal(streamRequests,pulseStreams,'live activity overlay does not reconnect SSE');
  await drainResponseReads();assert.equal(representations.length,pulseRepresentations,'live activity overlay does not refetch representations');
  assert.deepEqual((await command('stats')).stats,pulseStats.stats,'live activity overlay does not issue another query');
  await drainResponseReads();const selectedBeforeToggles=await selector.inputValue(),cameraBeforeToggles=await canvas.getAttribute('data-camera'),representationCountBeforeToggles=representations.length,neighborsBeforeToggles=await neighbors.evaluateAll(nodes=>nodes.map(n=>n.getAttribute('data-bsc-neighbor')));
  assert.equal(await canvas.getAttribute('data-selected-node'),selectedBeforeToggles);
  await storedToggle.uncheck();await page.waitForFunction(()=>document.querySelector('.whole-stage canvas')?.dataset.storedConnections==='false');
  assert.equal(await canvas.getAttribute('data-receipt-highlights'),String(pulseCount),'hiding stored links preserves receipt overlay');
  assert.equal(await canvas.getAttribute('data-recorded-context'),'0','stored context is independently hidden');
  assert.equal(await canvas.getAttribute('data-camera'),cameraBeforeToggles,'stored toggle preserves camera');
  assert.equal(await selector.inputValue(),selectedBeforeToggles,'stored toggle preserves selection');
  assert.equal(await canvas.getAttribute('data-selected-node'),selectedBeforeToggles);assert.deepEqual(await neighbors.evaluateAll(nodes=>nodes.map(n=>n.getAttribute('data-bsc-neighbor'))),neighborsBeforeToggles,'BSC nearest neighbors remain visible with stored links off');
  assert.equal(await liveToggle.isChecked(),true,'stored toggle does not change the receipt overlay');
  assert.equal(await liveUpdatesToggle.isChecked(),true,'stored toggle does not change the live stream');
  await drainResponseReads();assert.equal(representations.length,representationCountBeforeToggles,'stored toggle does not refetch BSC');
  await storedToggle.check();await page.waitForFunction(()=>document.querySelector('.whole-stage canvas')?.dataset.storedConnections==='true');
  assert.equal(await canvas.getAttribute('data-receipt-highlights'),String(pulseCount));assert.equal(await canvas.getAttribute('data-recorded-context')>0,true,'stored recorded context overlays with links enabled');assert.equal(await canvas.getAttribute('data-camera'),cameraBeforeToggles);

  const memorySelection=opaqueId(mutation.new_id);
  await page.getByRole('button',{name:'Clear selection',exact:true}).click();
  const entityEntry=page.locator('.atlas-entry-list button').first();await entityEntry.waitFor();await entityEntry.click();
  const entitySelection=await canvas.getAttribute('data-selected-node');assert(entitySelection?.startsWith('entity:'),'entry list selects a non-BSC entity');
  const isolateToggle=page.getByLabel('Isolate selected neighborhood',{exact:true});await isolateToggle.check();await storedToggle.uncheck();
  await page.waitForFunction(()=>document.querySelector('.whole-stage canvas')?.dataset.visibleNodes==='1');
  assert.equal(await canvas.getAttribute('data-selected-node'),entitySelection,'isolating with stored links off retains the selected entity');
  await storedToggle.check();await isolateToggle.uncheck();
  await page.getByRole('button',{name:'Clear selection',exact:true}).click();await selector.selectOption(memorySelection);await neighbors.first().waitFor();
  assert.equal(await canvas.getAttribute('data-selected-node'),memorySelection,'memory selection is restored after the entity isolation regression');

  await page.getByLabel('Recall query',{exact:true}).fill('blue cedar release checklist');await page.getByRole('button',{name:'Run recall',exact:true}).click();
  await page.locator('[data-recall-result]').first().waitFor();
  await drainResponseReads();
  assert.equal(await view.inputValue(),'bsc','recall results overlay without leaving BSC view');
  assert.deepEqual(await neighbors.evaluateAll(nodes=>nodes.map(n=>n.getAttribute('data-bsc-neighbor'))),neighborsBeforeToggles,'BSC nearest neighbors remain visible alongside recall results');
  const resultIds=await page.locator('[data-recall-result]').evaluateAll(nodes=>nodes.map(n=>n.getAttribute('data-recall-result')));
  await drainResponseReads();assert(resultIds.length>0&&searchResponses.length>0);const ranked=searchResponses.at(-1).results;
  assert.deepEqual(resultIds,ranked.map(r=>r.id),'Recall results preserve actual engine-returned ordering');
  const ranks=await page.locator('[data-recall-result] [data-recall-rank]').evaluateAll(nodes=>nodes.map(n=>Number(n.getAttribute('data-recall-rank'))));assert.deepEqual(ranks,ranked.map((r,i)=>r.rank??i+1),'rendered recall rank matches the actual engine response');
  const components=['score','lex_score','holo_score','entity_score','bsc_similarity'];
  for(let i=0;i<ranked.length;i++)for(const field of components){const value=ranked[i][field],shown=page.locator(`[data-recall-result="${ranked[i].id}"] [data-score-component="${field}"]`);if(typeof value==='number')assert.equal(await shown.textContent(),value.toFixed(4),`${field} displays returned engine score`);else assert.equal(await shown.textContent(),'not reported',`${field} is not fabricated when absent`)}
  const evidence={version:'atlas-bsc-browser-evidence-v1',vectors:Object.fromEntries([...encoded].map(([id,vector])=>[id,crypto.createHash('sha256').update(vector).digest('hex')])),selected_node_id:selectedNodeId,neighbors:actual,recall:ranked.map((row,index)=>({memory_id:row.id,rank:row.rank??index+1,score:row.score??null,lex_score:row.lex_score??null,holo_score:row.holo_score??null,entity_score:row.entity_score??null,bsc_similarity:row.bsc_similarity??null}))};
  fs.writeFileSync('/tmp/palimpsest-atlas-bsc-recall-score-evidence.json',JSON.stringify(evidence,null,2));
  await page.screenshot({path:'/tmp/palimpsest-atlas-recall-results-1440.png',fullPage:true,animations:'disabled'});
  await drainResponseReads();assert.equal(representations.length,representationCountBeforeToggles,'recall search does not refetch BSC representations');
  const rankedRingCount=Number(await canvas.getAttribute('data-recall-rings'));assert(rankedRingCount>0,'real engine ranks draw gold rings on BSC nodes');
  await drainResponseReads();const cameraWithRanks=await canvas.getAttribute('data-camera'),selectedWithRanks=await selector.inputValue(),requestsWithRanks=representations.length;
  await recallToggle.uncheck();await page.waitForFunction(()=>document.querySelector('.whole-stage canvas')?.dataset.recallResults==='false');
  assert.equal(await canvas.getAttribute('data-returned-results'),String(ranked.length),'hiding rings keeps engine results');
  assert.equal(await canvas.getAttribute('data-recall-rings'),'0','rank rings can be hidden independently');
  assert.equal(await storedToggle.isChecked(),true,'stored connections remain independently enabled');
  assert.equal(await canvas.getAttribute('data-camera'),cameraWithRanks);assert.equal(await selector.inputValue(),selectedWithRanks);
  assert.equal(await canvas.getAttribute('data-selected-node'),selectedWithRanks);assert.equal(await liveToggle.isChecked(),true);assert.equal(await liveUpdatesToggle.isChecked(),true);
  await recallToggle.check();await page.waitForFunction(()=>Number(document.querySelector('.whole-stage canvas')?.dataset.recallRings||0)>0);
  await storedToggle.uncheck();await page.waitForFunction(()=>document.querySelector('.whole-stage canvas')?.dataset.storedConnections==='false');
  assert.equal(await canvas.getAttribute('data-recall-rings'),String(rankedRingCount),'rank overlay stays visible with stored links hidden');
  await storedToggle.check();await page.waitForFunction(()=>document.querySelector('.whole-stage canvas')?.dataset.storedConnections==='true');
  assert.equal(await canvas.getAttribute('data-camera'),cameraWithRanks,'overlay toggles preserve camera');assert.equal(await selector.inputValue(),selectedWithRanks,'overlay toggles preserve selection');
  await drainResponseReads();assert.equal(representations.length,requestsWithRanks,'overlay toggles never refetch BSC representations');
  result=await command('stats');assert(result.stats.search_hybrid+result.stats.search>0,'explicit recall performs actual engine retrieval');

  await page.setViewportSize({width:390,height:844});await page.getByRole('button',{name:'Details',exact:true}).click();
  const exploration=page.locator('.whole-exploration');assert.equal(await exploration.getAttribute('data-mobile-pane'),'details','mobile Details pane is explicitly selected before receipt expiry');
  assert(await frameDiagnostic.isVisible(),'the opt-in diagnostic is available in the mobile Details pane');
  await frameDiagnostic.getByRole('button',{name:/Start (?:another )?5-second sample/}).click();await page.waitForFunction(()=>document.querySelector('.atlas-frame-diagnostic')?.dataset.frameDiagnosticStatus==='running');await frameDiagnostic.getByRole('button',{name:'Stop sample',exact:true}).click();await frameDiagnostic.locator('.atlas-frame-diagnostic-result').waitFor();await frameDiagnostic.locator('.atlas-frame-diagnostic-warning').scrollIntoViewIfNeeded();assert(await frameDiagnostic.locator('.atlas-frame-diagnostic-warning').isVisible(),'the browser/server boundary remains visible in the mobile sample result');await frameDiagnostic.screenshot({path:'/tmp/palimpsest-frame-diagnostic-mobile.png'});
  const cameraBeforeExpiry=await canvas.getAttribute('data-camera'),selectionBeforeExpiry=await canvas.getAttribute('data-selected-node');
  await liveToggle.uncheck();assert.equal(await liveToggle.isChecked(),false,'Details control disables the live activity overlay');
  await drainResponseReads();const expiryStats=await command('stats'),expiryStreams=streamRequests,expiryRepresentations=representations.length;
  await new Promise(resolve=>setTimeout(resolve,11000));
  assert.equal(await exploration.getAttribute('data-mobile-pane'),'details','background receipt expiry leaves the user on mobile Details');
  assert.equal(await canvas.getAttribute('data-camera'),cameraBeforeExpiry,'background receipt expiry preserves camera');
  assert.equal(await canvas.getAttribute('data-selected-node'),selectionBeforeExpiry,'background receipt expiry preserves selection');
  await page.getByRole('button',{name:'Map',exact:true}).click();
  await page.waitForFunction(()=>document.querySelector('.whole-stage canvas')?.dataset.liveActivity==='false'&&document.querySelector('.whole-stage canvas')?.dataset.receiptHighlights==='0');
  await liveToggle.check();await page.waitForFunction(()=>document.querySelector('.whole-stage canvas')?.dataset.liveActivity==='true'&&document.querySelector('.whole-stage canvas')?.dataset.receiptHighlights==='0');
  assert.equal(await exploration.getAttribute('data-mobile-pane'),'map','the explicit Map action changes panes after expiry verification');
  assert.equal(streamRequests,expiryStreams,'expired receipt restoration does not reconnect SSE');
  await drainResponseReads();assert.equal(representations.length,expiryRepresentations,'expired receipt restoration does not refetch BSC');
  assert.deepEqual((await command('stats')).stats,expiryStats.stats,'expired receipt restoration does not replay a search');

  markPhase('expiry and mobile checks');await page.setViewportSize({width:390,height:844});assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),'mobile layout has no horizontal overflow');await page.screenshot({path:'/tmp/palimpsest-atlas-recall-results-390.png',fullPage:true,animations:'disabled'});await page.getByRole('button',{name:'Details',exact:true}).click();
  await selector.selectOption(opaqueId(mutation.new_id));await page.locator('[data-bsc-neighbor]').first().waitFor();
  await view.selectOption('stored');await page.locator('.atlas-stored-placement-disclosure').waitFor();assert.match(await page.locator('.atlas-stored-placement-disclosure').innerText(),/separate from the FastMap BSC projection/);assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),'stored placement disclosure fits the mobile layout');
  await view.selectOption('bsc');await frameDiagnostic.waitFor();
  await drainResponseReads();assert.deepEqual(errors,[],'no browser errors during active assertions');
  await frameDiagnostic.getByRole('button',{name:/Start (?:another )?5-second sample/}).click();await page.waitForFunction(()=>document.querySelector('.atlas-frame-diagnostic')?.dataset.frameDiagnosticStatus==='running','',{timeout:5000});
  markPhase('logout and final capture drain');await page.evaluate(()=>{window.__bscCaptureState.withdrawing=true});
  await page.getByRole('button',{name:'Sign out',exact:true}).click();await page.getByLabel('Local login code').waitFor();await page.waitForTimeout(50);assert.equal(await page.locator('.atlas-representation-panel').count(),0,'logout clears the representation panel and silently cancels the local sample');assert.deepEqual(errors,[]);
  await drainResponseReads();
  };
  const watchdog=new Promise((_,reject)=>{watchdogTimer=setTimeout(()=>reject(new Error(`BSC scenario watchdog expired during phase: ${phase}`)),watchdogMs)});
  await Promise.race([scenario(),watchdog]);
 }catch(error){if(!primaryError)primaryError=error;console.error('BSC browser test failed during phase:',phase,primaryError?.stack||primaryError)}finally{
  clearTimeout(watchdogTimer);
  async function bounded(promise,milliseconds,label){let timer;try{return await Promise.race([promise,new Promise((_,reject)=>{timer=setTimeout(()=>reject(new Error(`${label} timed out after ${milliseconds}ms`)),milliseconds)})])}finally{clearTimeout(timer)}}
  async function stopOwnedProcess(processHandle,label){if(!processHandle||processHandle.exitCode!==null||processHandle.signalCode!==null)return;const terminated=new Promise(resolve=>processHandle.once('exit',resolve));processHandle.kill('SIGTERM');try{await bounded(terminated,1500,label+' SIGTERM');return}catch{}if(processHandle.exitCode===null&&processHandle.signalCode===null)processHandle.kill('SIGKILL');await bounded(terminated,1500,label+' SIGKILL')}
  if(browser){try{await bounded(browser.close(),5000,'Playwright browser disconnect')}catch(error){cleanupErrors.push(error.stack||String(error));try{await stopOwnedProcess(browserServer?.process(),'owned Chromium process')}catch(killError){cleanupErrors.push(killError.stack||String(killError))}}}
  if(browserServer){try{await bounded(browserServer.close(),5000,'owned Chromium server close')}catch(error){cleanupErrors.push(error.stack||String(error));try{await stopOwnedProcess(browserServer.process(),'owned Chromium process')}catch(killError){cleanupErrors.push(killError.stack||String(killError))}}}
  try{child.stdin.end('stop\n')}catch(error){cleanupErrors.push('fixture stdin close: '+(error.stack||String(error)))}
  let fixtureCode;try{fixtureCode=await bounded(exited,7000,'fixture process exit')}catch(error){cleanupErrors.push(error.stack||String(error));try{await stopOwnedProcess(child,'owned Python fixture')}catch(killError){cleanupErrors.push(killError.stack||String(killError))}}
  if(fixtureCode!==undefined&&fixtureCode!==0)cleanupErrors.push(`fixture exited with code ${fixtureCode}: ${stderr}`);
 }
 if(cleanupErrors.length)console.error('BSC browser cleanup issues:',cleanupErrors.join('\n'));
 if(primaryError||cleanupErrors.length)process.exitCode=1;
 else console.log('PASS real engine BSC vectors, exact Hamming neighbors, real streamed search receipts, independent stored/rank overlays, mobile and logout');
})().catch(e=>{console.error(e);process.exitCode=1});
