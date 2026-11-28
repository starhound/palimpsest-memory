// Real disposable Store -> authenticated HTTP -> viewer -> Chromium, no positive mocks.
const {chromium}=require('playwright'),{spawn}=require('node:child_process');
const assert=require('node:assert/strict'),path=require('node:path'),readline=require('node:readline'),fs=require('node:fs');
(async()=>{
 const child=spawn(process.env.PALIMPSEST_TEST_PYTHON||'python',['-u','-m','tests.registration_confirmation_browser_fixture'],{cwd:path.resolve(__dirname,'..'),stdio:['pipe','pipe','pipe']});
 let stderr='';child.stderr.on('data',d=>stderr+=d);
 const exit=new Promise(resolve=>child.on('exit',(code,signal)=>resolve({code,signal})));
 const lines=readline.createInterface({input:child.stdout});
 function next(){return new Promise((resolve,reject)=>{const timer=setTimeout(()=>reject(Error('fixture timeout '+stderr)),15000);lines.once('line',line=>{clearTimeout(timer);try{resolve(JSON.parse(line))}catch(e){reject(e)}})})}
 async function control(cmd){const reply=next();child.stdin.write(cmd+'\n');return reply}
 let browser;
 try{
  const fixture=await next();
  browser=await chromium.launch({headless:true,args:['--no-sandbox'],...(process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE?{executablePath:process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE}:{})});
  const page=await browser.newPage();page.setDefaultTimeout(3000);const errors=[],writes=[];page.on('pageerror',e=>errors.push(e.message));
  page.on('request',r=>{if(r.url().endsWith('/api/project-register'))writes.push(r.postDataJSON())});
  await page.goto(fixture.origin);await page.getByLabel('Local login code').fill(fixture.code);await page.getByRole('button',{name:'Unlock dashboard'}).click();
  await page.getByRole('button',{name:'Settings',exact:true}).click();await page.getByLabel('Separate local admin login code').fill(fixture.admin_code);
  const enabled=page.waitForResponse(r=>r.url().endsWith('/api/settings')&&r.status()===200);await page.getByRole('button',{name:'Enable admin for this session'}).click();await enabled;
  await page.getByRole('button',{name:'Projects',exact:true}).click();
  await page.getByRole('button',{name:'Preview allowed repository',exact:true}).click();
  const dialog=page.getByTestId('repository-preview');await dialog.getByText(fixture.revision,{exact:true}).waitFor();
  const confirm=dialog.getByRole('checkbox',{name:'Confirm metadata-only registration for this alias and HEAD'});
  const register=dialog.getByRole('button',{name:'Register repository metadata',exact:true});
  assert.equal(await register.isDisabled(),true);assert.equal(writes.length,0);
  await confirm.check();assert.equal(await register.isEnabled(),true);
  await register.click();await dialog.getByText('Registered metadata only; not indexed.',{exact:true}).waitFor();
  assert.equal(writes.length,1);assert.deepEqual(Object.keys(writes[0]).sort(),['confirmed','expected_revision','project','request_id']);
  assert.equal(writes[0].project,'demo');assert.equal(writes[0].expected_revision,fixture.revision);assert.equal(writes[0].confirmed,true);assert.match(writes[0].request_id,/^[a-zA-Z0-9_-]{16,128}$/);
  assert.equal((await control('audit')).audits,1);assert.equal(await register.isDisabled(),true);
  for(const width of [1440,390]){await page.setViewportSize({width,height:900});await page.emulateMedia({reducedMotion:'reduce'});assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth));const dir=path.join(__dirname,'reviews/registration-confirmation');fs.mkdirSync(dir,{recursive:true});await page.screenshot({path:path.join(dir,width+'.png'),fullPage:true})}
  await dialog.getByRole('button',{name:'Close repository preview'}).click();
  assert.equal(await page.getByRole('button',{name:'Preview allowed repository',exact:true}).evaluate(n=>n===document.activeElement),true);
  await page.getByRole('button',{name:'Inspect project',exact:true}).click();await page.getByRole('alert').waitFor();assert.equal(writes.length,1,'metadata registration must not index source');
  // Real stale HEAD refusal: no audit, no source indexing, no automatic retry.
  await control('advance');await page.getByRole('button',{name:'Preview allowed repository',exact:true}).click();await dialog.getByRole('checkbox').waitFor();await control('advance');
  await dialog.getByRole('checkbox').check();await dialog.getByRole('button',{name:'Register repository metadata',exact:true}).click();
  await dialog.getByRole('alert').filter({hasText:'Registration refused.'}).waitFor();assert.equal((await control('audit')).audits,1);assert.equal(writes.length,2);
  await dialog.getByRole('button',{name:'Close repository preview'}).click();
  // Hold the real committed response. Two same-turn clicks and closing/reopening may not repeat a write.
  let release,entered;const held=new Promise(r=>release=r),atServer=new Promise(r=>entered=r);
  await page.route('**/api/project-register',async route=>{const response=await route.fetch();entered();await held;await route.fulfill({response})},{times:1});
  await page.getByRole('button',{name:'Preview allowed repository',exact:true}).click();await dialog.getByRole('checkbox').check();
  await dialog.getByRole('button',{name:'Register repository metadata',exact:true}).evaluate(button=>{button.click();button.click()});await atServer;
  await dialog.getByText('Registration pending.',{exact:false}).waitFor();assert.equal(writes.length,3);
  await page.keyboard.press('Escape');assert.equal(await dialog.count(),0);
  await page.getByRole('button',{name:'Preview allowed repository',exact:true}).click();await dialog.getByText('Registration pending.',{exact:false}).waitFor();assert.equal(await dialog.getByRole('button',{name:'Register repository metadata',exact:true}).isDisabled(),true);
  release();await page.waitForResponse(r=>r.url().endsWith('/api/project-register'));await dialog.getByRole('button',{name:'Close repository preview'}).click();
  await page.getByRole('button',{name:'Preview allowed repository',exact:true}).click();await dialog.getByText('Registered metadata only; not indexed.',{exact:true}).waitFor();assert.equal((await control('audit')).audits,2);assert.equal(writes.length,3);
  await dialog.getByRole('button',{name:'Close repository preview'}).click();await control('advance');
  // Deliberate transport fault AFTER a real commit, not a synthetic successful reply.
  await page.route('**/api/project-register',async route=>{await route.fetch();await route.abort('failed')},{times:1});
  await page.getByRole('button',{name:'Preview allowed repository',exact:true}).click();await dialog.getByRole('checkbox').check();await dialog.getByRole('button',{name:'Register repository metadata',exact:true}).click();
  await dialog.getByRole('alert').filter({hasText:'Registration outcome unknown.'}).waitFor();assert.equal((await control('audit')).audits,3);assert.equal(writes.length,4);
  await dialog.getByRole('button',{name:'Close repository preview'}).click();await page.getByRole('button',{name:'Preview allowed repository',exact:true}).click();
  await dialog.getByRole('alert').filter({hasText:'Registration outcome unknown.'}).waitFor();assert.equal(await dialog.getByRole('button',{name:'Register repository metadata',exact:true}).isDisabled(),true);assert.equal(writes.length,4);
  // Explicit fixture-only reconciliation replays the original ID, never a UI automatic retry.
  const replay=await page.request.post(fixture.origin+'/api/project-register',{headers:{'X-Palimpsest-UI':'1'},data:writes.at(-1)});assert.equal(replay.status(),200);assert.equal((await replay.json()).state,'registered_not_indexed');assert.equal((await control('audit')).audits,3);
  await dialog.getByRole('button',{name:'Close repository preview'}).click();await control('advance');
  await page.getByRole('button',{name:'Preview allowed repository',exact:true}).click();await dialog.getByRole('checkbox').check();await control('revoke');await dialog.getByRole('button',{name:'Register repository metadata',exact:true}).click();await dialog.getByRole('alert').filter({hasText:'Registration refused.'}).waitFor();assert.equal(await dialog.getByRole('checkbox').count(),0);assert.equal((await control('audit')).audits,3);
  await dialog.getByRole('button',{name:'Close repository preview'}).click();
  await page.getByRole('button',{name:'Sign out'}).click();await page.getByLabel('Local login code').waitFor();assert.equal(await dialog.count(),0);
  assert.deepEqual(errors,[]);console.log('PASS real authenticated registration confirmation; alias/HEAD payload; audit/replay; no ingestion; stale HEAD; pending double-submit/close; unknown commit; admin revocation; desktop/mobile; close/logout');
 }finally{if(browser)await browser.close();child.stdin.end('stop\n');const result=await Promise.race([exit,new Promise(resolve=>setTimeout(()=>resolve(null),7000))]);if(!result){child.kill('SIGKILL');throw Error('fixture cleanup timeout')}if(result.code!==0)throw Error('fixture failed '+stderr);lines.close()}
})().catch(e=>{console.error(e);process.exitCode=1});
