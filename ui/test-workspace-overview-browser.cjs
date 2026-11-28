const assert=require('node:assert/strict');
const {spawn}=require('node:child_process');
const fs=require('node:fs');
const path=require('node:path');
const {chromium}=require('playwright');
const {freshResponseJSON}=require('./response-probe.cjs');

const ui=__dirname,repo=path.resolve(ui,'..'),reviewDir=path.join(ui,'reviews','workspace-shell');
fs.mkdirSync(reviewDir,{recursive:true});
function startFixture(){return new Promise((resolve,reject)=>{const child=spawn('python3',['-u','knowledge_workspace_browser_fixture.py'],{cwd:ui,env:{...process.env,PYTHONPATH:repo}});let out='',err='';child.stdout.on('data',b=>{out+=b.toString();try{resolve({child,config:JSON.parse(out.split('\n')[0])})}catch{}});child.stderr.on('data',b=>{err+=b.toString()});child.once('exit',code=>{if(code!==null&&code!==0)reject(new Error(`Fixture exited ${code}: ${err}`))});setTimeout(()=>reject(new Error(`Fixture start timed out: ${err}`)),10000)})}
async function main(){
 const {child,config}=await startFixture();let browser;
 try{
  browser=await chromium.launch({headless:true});const page=await browser.newPage({viewport:{width:1440,height:1280},reducedMotion:'reduce'});page.setDefaultTimeout(8000);
  const unexpected=[],errors=[];page.on('request',r=>{if(!r.url().startsWith(config.url))unexpected.push(r.url())});page.on('pageerror',e=>errors.push(e.message));
  await page.goto(config.url);await page.locator('input[type=password]').first().fill(fs.readFileSync(config.viewer_code_file,'utf8').trim());const overviewResponse=await freshResponseJSON(page,{path:'/api/overview',body:{}},()=>page.getByRole('button',{name:/Unlock dashboard|Sign in|Continue/i}).click(),8000);await page.getByRole('heading',{name:/Engine overview: Your workspace, at a glance\./}).waitFor();
  await page.getByRole('button',{name:'Quick find'}).waitFor();await page.waitForFunction(()=>document.fonts.check('16px Inter'));
  await page.waitForFunction(()=>document.querySelectorAll('.overview-summary').length===3);assert(overviewResponse,'overview uses a real backend response');
  const actual={active:String(overviewResponse.inventory.total_active),pending:String(overviewResponse.lifecycle.candidates?.pending??'—'),maintenance:String(overviewResponse.maintenance.actions.reduce((n,x)=>n+(Number(x.count)||0),0))};
  const cards=await page.locator('.overview-summary').allTextContents();assert.match(cards[0],new RegExp(actual.active));assert.match(cards[1],new RegExp(actual.pending));assert.match(cards[2],new RegExp(actual.maintenance));
  assert.equal(await page.locator('.overview-distribution').count(),2);if(Object.keys(overviewResponse.inventory.by_category||{}).length){await page.locator('.overview-count-table summary').first().click();await page.getByRole('table',{name:/By category/}).waitFor()}else await page.getByText('No current scoped active records.').first().waitFor();
  await page.screenshot({path:path.join(reviewDir,'overview-desktop.png'),fullPage:true});
  await page.keyboard.press('Control+k');await page.getByRole('dialog',{name:'Quick find'}).waitFor();await page.getByRole('combobox').press('Enter');await page.getByRole('heading',{name:/Evidence search:/}).waitFor();await page.getByRole('textbox',{name:'Search evidence'}).waitFor();await page.waitForFunction(()=>document.activeElement===document.querySelector('.search-form input'),undefined,{timeout:3000});assert.equal(await page.evaluate(()=>document.activeElement===document.querySelector('.search-form input')),true,'keyboard quick find focuses the real search field');
  await page.getByRole('button',{name:'Overview'}).click();await page.getByRole('heading',{name:/Engine overview/}).waitFor();
  await page.setViewportSize({width:390,height:1000});await page.waitForTimeout(100);const mobile=await page.evaluate(()=>({body:document.body.scrollWidth,viewport:document.documentElement.clientWidth,nav:getComputedStyle(document.querySelector('.mobile-nav')).display,scope:document.querySelector('.scope')?.getBoundingClientRect().toJSON()}));assert(mobile.body<=mobile.viewport,`mobile horizontal overflow: ${JSON.stringify(mobile)}`);assert.equal(mobile.nav,'flex');await page.screenshot({path:path.join(reviewDir,'overview-mobile.png'),fullPage:true});
  await page.locator('.mobile-more>summary').click();await page.locator('.mobile-more button').filter({hasText:'Settings'}).click();await page.getByRole('heading',{name:'Settings with clear boundaries.',exact:true}).waitFor();
  await page.locator('.mobile-more>summary').click();await page.locator('.mobile-more button').filter({hasText:'Lifecycle'}).click();
  await page.getByRole('heading',{name:'Lifecycle: Understand what needs review.',exact:true}).waitFor();
  const lifecycle=overviewResponse.lifecycle;
  const lifecycleCards=await page.locator('.lifecycle-summary-card').allTextContents();
  assert.match(lifecycleCards[0],new RegExp(String(lifecycle.counts.all)),'lifecycle population comes from the returned aggregate');
  const sourceFindings=lifecycle.maintenance?.stale_suppressed;
  if(Number.isSafeInteger(sourceFindings))assert.match(lifecycleCards[1],new RegExp(String(sourceFindings)));else assert.match(lifecycleCards[1],/Not reported/);
  assert.match(lifecycleCards[2],new RegExp(String(lifecycle.maintenance.unresolved_conflicts)),'explicit zero conflicts remain zero even when grouped labels are absent');
  assert.equal(await page.locator('.lifecycle-maintenance-row').count(),overviewResponse.maintenance.actions.length,'all returned maintenance action kinds remain visible');
  assert.doesNotMatch(await page.locator('.lifecycle-workspace').innerText(),/stale source count/i,'suppressed labels are not represented as stale-source counts');
  await page.locator('.lifecycle-event-details summary').click();
  for(const [key,value] of Object.entries(lifecycle.evidence||{}))assert.match(await page.locator('.lifecycle-event-details').innerText(),new RegExp(String(value)),`event count ${key} is the live aggregate`);
  await page.locator('.lifecycle-event-details summary').click();
  await page.screenshot({path:path.join(reviewDir,'lifecycle-mobile.png'),fullPage:true});
  await page.setViewportSize({width:1440,height:1280});
  await page.screenshot({path:path.join(reviewDir,'lifecycle-desktop.png'),fullPage:true});
  await page.getByRole('button',{name:'System'}).click();
  await page.getByRole('heading',{name:'System: Know which engine is serving you.',exact:true}).waitFor();
  const defaultHybrid=overviewResponse.health.native_hms?.default_hybrid;
  assert.equal(defaultHybrid,'lexical+bsc+entity','system screen exposes the real native HMS policy');
  await page.getByText(defaultHybrid,{exact:true}).waitFor();
  const configuredStore=overviewResponse.backend.configured_memory_backend;
  const storeLabel=configuredStore==='sqlite'?'SQLite':configuredStore||'Not reported';
  await page.getByText(storeLabel,{exact:true}).first().waitFor();
  await page.screenshot({path:path.join(reviewDir,'system-desktop.png'),fullPage:true});
  await page.locator('.system-operator-details summary').click();
  await page.getByRole('button',{name:'Reload capability checks'}).click();
  await page.waitForFunction(()=>{const button=[...document.querySelectorAll('button')].find(item=>item.textContent==='Reload capability checks');return button&&!button.disabled});
  await page.getByRole('button',{name:'Preview diagnostic JSON'}).click();const diagnostic=page.getByRole('dialog',{name:'Review diagnostic JSON'});await diagnostic.waitFor();const preview=await diagnostic.locator('pre').innerText();const downloadPromise=page.waitForEvent('download');await diagnostic.getByRole('button',{name:'Confirm diagnostic download'}).click();const diagnosticDownload=await downloadPromise;assert.match(diagnosticDownload.suggestedFilename(),/^palimpsest-diagnostic-\d{4}-/);assert.equal(fs.readFileSync(await diagnosticDownload.path(),'utf8'),preview);
  // Stress narrow-layout wrapping with long but non-secret identity values; the screen retains real engine data after this layout-only probe.
  await page.setViewportSize({width:390,height:1000});
  const identityProbe=await page.evaluate(()=>{const commit=document.querySelector('.system-runtime-grid .system-runtime-row:nth-child(2) dd'),scope=document.querySelector('.system-runtime-grid .system-runtime-row:nth-child(3) dd');const old=[commit?.textContent,scope?.textContent];if(commit)commit.textContent='0123456789abcdef0123456789abcdef01234567';if(scope)scope.textContent='namespace-with-a-long-unbroken-identifier / workspace-with-a-long-unbroken-identifier';const result={body:document.body.scrollWidth,viewport:document.documentElement.clientWidth,commit:commit?.textContent,scope:scope?.textContent};if(commit)commit.textContent=old[0];if(scope)scope.textContent=old[1];return result});
  assert.equal(identityProbe.commit.length,40,'mobile layout probe uses a full 40-character runtime commit');
  assert(identityProbe.body<=identityProbe.viewport,`mobile runtime identity wraps long commit and scope values without horizontal overflow: ${JSON.stringify(identityProbe)}`);
  await page.screenshot({path:path.join(reviewDir,'system-mobile.png'),fullPage:true});
  assert.deepEqual(unexpected,[]);assert.deepEqual(errors,[]);console.log(`PASS workspace overview, lifecycle and system: live aggregate counts (${JSON.stringify(actual)}), evidence disclosure, exact native HMS policy, diagnostic reload/download, desktop/mobile layouts, 40-character commit and long-scope overflow check. Screenshots: ${reviewDir}`);
 }finally{await browser?.close();child.stdin.end();await new Promise(resolve=>child.once('exit',resolve))}
}
main().catch(e=>{console.error(e);process.exitCode=1});
