const assert=require('node:assert/strict');
const fs=require('node:fs/promises');
const {chromium}=require('playwright');
const {startFixture}=require('./session-denial-browser-fixture.cjs');

async function main(){
 const fixture=await startFixture();let browser;
 try{
  browser=await chromium.launch({headless:true,args:['--no-sandbox',...(process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE?['--disable-dev-shm-usage']:[])],...(process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE?{executablePath:process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE}:{})});
  const page=await browser.newPage({viewport:{width:1440,height:1000},acceptDownloads:true});page.setDefaultTimeout(6000);const pageErrors=[],downloads=[];page.on('pageerror',error=>pageErrors.push(error.message));page.on('download',download=>downloads.push(download.suggestedFilename()));
  await page.goto(fixture.url);await page.getByLabel('Local login code').fill('synthetic');await page.getByRole('button',{name:'Unlock dashboard'}).click();await page.getByRole('heading',{name:/Engine overview:/}).waitFor();
  const denyOverview=async()=>page.evaluate(async()=>{const response=await fetch('/api/overview',{method:'POST',credentials:'same-origin',headers:{'Content-Type':'application/json','X-Palimpsest-UI':'1'},body:'{}'});if(response.status===403)window.dispatchEvent(new CustomEvent('palimpsest-access-denied',{detail:403}));return response.status});
  const navigate=async name=>{await page.getByRole('button',{name,exact:true}).click();await page.getByRole('heading',{name:new RegExp(name==='All memories'?'Memory library':name==='System'?'System:':'^'+name)}).waitFor()};

  // A detail read that began before the global overview denial must not repaint protected text.
  await navigate('All memories');const detailGate=fixture.delayNext('memory');await page.getByRole('button',{name:'Inspect memory late-memory'}).click();await page.getByRole('dialog').waitFor();await detailGate.started;
  fixture.state.denyOverview=true;assert.equal(await denyOverview(),403);await page.getByRole('heading',{name:'Record access ended',exact:true}).waitFor();
  await detailGate.release();await page.waitForTimeout(250);const inspector=page.getByRole('dialog');assert.equal(await inspector.count(),1,'the selected record remains available as an explicit refusal state');assert.equal(await inspector.getByText('PRIVATE_LATE_MEMORY_SECRET',{exact:false}).count(),0,'late successful detail response must stay withdrawn');assert.equal(await inspector.getByText('This record is no longer available in the current authorized scope. No protected details are shown.',{exact:true}).count(),1);
  await page.keyboard.press('Escape');

  // A queued section retry and a global refusal may be committed in one React
  // batch. The retry must not reset the denial latch or start a fresh read.
  await page.reload();
  await navigate('All memories');fixture.failNext('memory:provenance',503);
  await page.getByRole('button',{name:'Inspect memory late-memory'}).click();
  await page.getByRole('button',{name:'Retry provenance',exact:true}).waitFor();
  const readsBeforeRefusedRetry=fixture.state.requests.filter(row=>row.route==='memory').length;
  fixture.state.denyOverview=true;
  const refusal=await page.evaluate(async()=>{
   const response=await fetch('/api/overview',{method:'POST',credentials:'same-origin',headers:{'Content-Type':'application/json','X-Palimpsest-UI':'1'},body:'{}'});
   if(response.status===403){
    [...document.querySelectorAll('button')].find(button=>button.textContent.trim()==='Retry provenance').click();
    window.dispatchEvent(new CustomEvent('palimpsest-access-denied',{detail:403}));
   }
   return response.status;
  });
  assert.equal(refusal,403);await page.waitForTimeout(200);
  assert.equal(fixture.state.requests.filter(row=>row.route==='memory').length,readsBeforeRefusedRetry,'a queued retry cannot initiate any section read after global denial');
  await page.getByRole('heading',{name:'Record access ended',exact:true}).waitFor();
  for(const secret of ['PRIVATE_LATE_MEMORY_SECRET','PRIVATE_LATE_PROVENANCE_SECRET','PRIVATE_LATE_HISTORY_SECRET'])assert.equal(await page.getByRole('dialog').getByText(secret,{exact:false}).count(),0,'all protected inspector sections remain withdrawn');
  await page.keyboard.press('Escape');

  // A diagnostic preview loses its authority on global denial. Two explicit fresh
  // reads are required before a new preview can be opened; its download stays exact.
  await navigate('System');await page.getByText('connected',{exact:true}).waitFor();await page.getByText('ready',{exact:true}).waitFor();await page.locator('.system-operator-details > summary').click();
  const previewButton=page.getByRole('button',{name:'Preview diagnostic JSON'});await previewButton.click();let diagnostic=page.getByRole('dialog',{name:'Review diagnostic JSON'});await diagnostic.waitFor();assert.match(await diagnostic.locator('pre').innerText(),/"state": "connected"/);
  fixture.state.denyOverview=true;assert.equal(await denyOverview(),403);await page.getByText('Capability access changed. Previous check data was withdrawn. Retry after permissions are restored.',{exact:true}).waitFor();await diagnostic.waitFor({state:'detached'});assert.equal(await page.getByRole('button',{name:'Confirm diagnostic download'}).count(),0);assert.equal(await previewButton.isDisabled(),true,'old capability data cannot be previewed after global denial');assert.equal(await page.evaluate(()=>document.activeElement?.textContent?.trim()),'Reload capability checks','revocation moves focus to a usable recovery action');
  const afterGlobal={...fixture.state.requests.reduce((counts,row)=>{if(row.route==='knowledge')counts[row.body.operation]=(counts[row.body.operation]||0)+1;return counts},{})};await page.waitForTimeout(200);assert.deepEqual(fixture.state.requests.reduce((counts,row)=>{if(row.route==='knowledge')counts[row.body.operation]=(counts[row.body.operation]||0)+1;return counts},{}),afterGlobal,'global denial does not automatically refresh capabilities');
  fixture.state.providerState='disconnected';await page.getByRole('button',{name:'Retry source service check'}).click();await page.getByText('ready',{exact:true}).waitFor();assert.equal(await previewButton.isDisabled(),true,'one fresh capability read does not restore diagnostic authority');await page.getByRole('button',{name:'Retry provider accounts check'}).click();await page.getByText('disconnected',{exact:true}).waitFor();assert.equal(await previewButton.isDisabled(),false,'both fresh explicit capability reads restore diagnostic authority');
  await previewButton.click();diagnostic=page.getByRole('dialog',{name:'Review diagnostic JSON'});await diagnostic.waitFor();const reviewedBytes=await diagnostic.locator('pre').innerText();assert.match(reviewedBytes,/"state": "disconnected"/);assert.doesNotMatch(reviewedBytes,/"state": "connected"/);await diagnostic.getByRole('button',{name:'Cancel diagnostic'}).click();await diagnostic.waitFor({state:'detached'});assert.equal(await page.evaluate(()=>document.activeElement?.textContent?.trim()),'Preview diagnostic JSON','cancel restores focus to the preview control');
  await previewButton.click();diagnostic=page.getByRole('dialog',{name:'Review diagnostic JSON'});const exactBytes=await diagnostic.locator('pre').innerText();const downloadPromise=page.waitForEvent('download');await diagnostic.getByRole('button',{name:'Confirm diagnostic download'}).click();const download=await downloadPromise;const downloaded=await fs.readFile(await download.path(),'utf8');assert.equal(downloaded,exactBytes,'download contains the exact reviewed preview bytes');await diagnostic.waitFor({state:'detached'});

  // Own capability denial revokes an already-open preview too.
  await previewButton.click();diagnostic=page.getByRole('dialog',{name:'Review diagnostic JSON'});await diagnostic.waitFor();fixture.failNext('accounts',403);await page.getByRole('button',{name:'Retry provider accounts check'}).evaluate(button=>button.click());await page.getByRole('region',{name:'Provider accounts check'}).getByText('Access refused. Previous capability data was withdrawn.',{exact:true}).waitFor();await diagnostic.waitFor({state:'detached'});assert.equal(await previewButton.isDisabled(),true,'own 403 revokes preview authority');assert.equal(await page.evaluate(()=>document.activeElement?.textContent?.trim()),'Reload capability checks','own refusal leaves focus on a usable recovery action');
  await page.getByRole('button',{name:'Retry source service check'}).click();await page.getByText('ready',{exact:true}).waitFor();await page.getByRole('button',{name:'Retry provider accounts check'}).click();await page.getByText('disconnected',{exact:true}).waitFor();assert.equal(await previewButton.isDisabled(),false,'fresh explicit reads recover after own 403');fixture.state.providerState='connected';await page.getByRole('button',{name:'Retry provider accounts check'}).click();await page.getByText('connected',{exact:true}).waitFor();

  // System capability reads retain stale state on 503, withdraw it on own 403, and do not retry themselves.
  const accountsBefore=fixture.state.requests.filter(row=>row.route==='knowledge'&&row.body.operation==='source_accounts').length;
  fixture.failNext('accounts',503);await previewButton.click();diagnostic=page.getByRole('dialog',{name:'Review diagnostic JSON'});await diagnostic.waitFor();await page.getByRole('button',{name:'Retry provider accounts check'}).evaluate(button=>button.click());await page.getByText('Unavailable. Previous result retained as stale.',{exact:true}).waitFor();assert.equal(await page.getByText('connected',{exact:true}).count(),1,'503 keeps successful capability data explicitly stale');assert.equal(await diagnostic.isVisible(),true,'503 does not invalidate the reviewed diagnostic');await diagnostic.getByRole('button',{name:'Cancel diagnostic'}).click();
  fixture.failNext('accounts',403);await page.getByRole('button',{name:'Retry provider accounts check'}).click();const accountsCheck=page.getByRole('region',{name:'Provider accounts check'});await accountsCheck.getByText('Access refused. Previous capability data was withdrawn.',{exact:true}).waitFor();assert.equal(await page.getByText('connected',{exact:true}).count(),0,'403 removes previously successful provider data');
  await page.getByRole('button',{name:'Retry source service check'}).click();await page.getByText('ready',{exact:true}).waitFor();fixture.failNext('status',403);await page.getByRole('button',{name:'Retry source service check'}).click();const statusCheck=page.getByRole('region',{name:'Source service check'});await statusCheck.getByText('Access refused. Previous capability data was withdrawn.',{exact:true}).waitFor();assert.equal(await page.getByText('ready',{exact:true}).count(),0,'403 removes previously successful service data');
  const accountsAfter=fixture.state.requests.filter(row=>row.route==='knowledge'&&row.body.operation==='source_accounts').length;await page.waitForTimeout(250);assert.equal(fixture.state.requests.filter(row=>row.route==='knowledge'&&row.body.operation==='source_accounts').length,accountsAfter,'denial does not start a retry loop');assert.equal(accountsAfter,accountsBefore+2,'only the two explicit account retries ran');

  // A delayed successful System response cannot repopulate data after a session-wide denial.
  await page.getByRole('button',{name:'Retry provider accounts check'}).click();await page.getByText('connected',{exact:true}).waitFor();
  const delayed=fixture.delayNext('accounts');await page.getByRole('button',{name:'Retry provider accounts check'}).click();await delayed.started;fixture.state.denyOverview=true;assert.equal(await denyOverview(),403);await page.getByText('Capability access changed. Previous check data was withdrawn. Retry after permissions are restored.',{exact:true}).waitFor();
  await delayed.release();await page.waitForTimeout(250);assert.equal(await page.getByText('connected',{exact:true}).count(),0,'late System success cannot restore withdrawn provider data');assert.equal(await page.getByText('ready',{exact:true}).count(),0,'session denial clears the other capability section too');
  const finalAccounts=fixture.state.requests.filter(row=>row.route==='knowledge'&&row.body.operation==='source_accounts').length;const finalStatus=fixture.state.requests.filter(row=>row.route==='knowledge'&&row.body.operation==='knowledge_status').length;await page.waitForTimeout(250);assert.equal(fixture.state.requests.filter(row=>row.route==='knowledge'&&row.body.operation==='source_accounts').length,finalAccounts);assert.equal(fixture.state.requests.filter(row=>row.route==='knowledge'&&row.body.operation==='knowledge_status').length,finalStatus);

  // A capability read that receives its own 401 must revoke the open diagnostic,
  // return to login, and not trigger capability retries or a download.
  await page.getByRole('button',{name:'Retry source service check'}).click();await page.getByText('ready',{exact:true}).waitFor();
  await page.getByRole('button',{name:'Retry provider accounts check'}).click();await page.getByText('connected',{exact:true}).waitFor();
  await previewButton.click();diagnostic=page.getByRole('dialog',{name:'Review diagnostic JSON'});await diagnostic.waitFor();assert.match(await diagnostic.locator('pre').innerText(),/"state": "connected"/);
  const knowledgeBefore401=fixture.state.requests.filter(row=>row.route==='knowledge').length,accountsBefore401=fixture.state.requests.filter(row=>row.route==='knowledge'&&row.body.operation==='source_accounts').length,statusBefore401=fixture.state.requests.filter(row=>row.route==='knowledge'&&row.body.operation==='knowledge_status').length,downloadsBefore401=downloads.length;
  fixture.failNext('accounts',401);const explicit401=page.waitForResponse(response=>{if(new URL(response.url()).pathname!=='/api/knowledge'||response.status()!==401)return false;try{return response.request().postDataJSON()?.operation==='source_accounts'}catch{return false}});
  await page.getByRole('button',{name:'Retry provider accounts check'}).evaluate(button=>button.click());const deniedResponse=await explicit401;assert.equal(deniedResponse.status(),401);assert.equal(deniedResponse.request().postDataJSON().operation,'source_accounts','the observed 401 belongs to the explicit provider-account check');
  await page.getByLabel('Local login code').waitFor();await diagnostic.waitFor({state:'detached'});assert.equal(await page.getByRole('button',{name:'Preview diagnostic JSON'}).count(),0,'401 returns to login and removes the capability preview control');assert.equal(await page.getByRole('button',{name:'Confirm diagnostic download'}).count(),0,'401 removes the reviewed download action');assert.equal(await page.getByText('connected',{exact:true}).count(),0,'401 withdraws the previously successful provider state');
  await page.waitForTimeout(250);const own401Knowledge=fixture.state.requests.filter(row=>row.route==='knowledge');assert.equal(own401Knowledge.length,knowledgeBefore401+1,'the explicit 401 is the only additional knowledge request');assert.equal(own401Knowledge.filter(row=>row.body.operation==='source_accounts').length,accountsBefore401+1,'no automatic provider capability retry follows 401');assert.equal(own401Knowledge.filter(row=>row.body.operation==='knowledge_status').length,statusBefore401,'no automatic service capability retry follows 401');assert.equal(downloads.length,downloadsBefore401,'the invalidated preview cannot be downloaded');assert.deepEqual(pageErrors,[]);
  console.log('Session-denial browser regressions passed (detail race, System 401/403/503, global-denial race, no retry loop).');
 }finally{await browser?.close();await new Promise(resolve=>fixture.server.close(resolve));}
}
main().catch(error=>{console.error(error);process.exitCode=1});
