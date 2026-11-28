// Rendered settings acceptance against disposable real Service + HTTP + viewer.
const {chromium}=require('playwright');
const {spawn}=require('node:child_process');
const path=require('node:path'),assert=require('node:assert/strict'),readline=require('node:readline');
(async()=>{
 const child=spawn(process.env.PALIMPSEST_TEST_PYTHON||'python3',['-u','-m','tests.settings_browser_fixture'],{cwd:path.resolve(__dirname,'..'),stdio:['pipe','pipe','pipe']});
 let stderr='';child.stderr.on('data',d=>stderr+=d);
 const exited=new Promise(resolve=>child.on('exit',(code,signal)=>resolve({code,signal})));
 let browser;
 try{
  const lines=readline.createInterface({input:child.stdout});
  const ready=new Promise((resolve,reject)=>{const timer=setTimeout(()=>reject(new Error('fixture readiness timeout')),15000);lines.once('line',line=>{clearTimeout(timer);try{resolve(JSON.parse(line))}catch(e){reject(e)}});child.once('exit',()=>{clearTimeout(timer);reject(new Error('fixture exited before ready: '+stderr))})});
  const fixture=await ready;
  browser=await chromium.launch({headless:true,args:['--no-sandbox'],...(process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE?{executablePath:process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE}:{})});
  const page=await browser.newPage();const errors=[];page.on('pageerror',e=>errors.push(e.message));
  await page.goto(fixture.origin);await page.getByLabel('Local login code').fill(fixture.viewer_code);await page.getByRole('button',{name:'Unlock dashboard'}).click();
  await page.getByRole('button',{name:'Settings',exact:true}).click();
  const timeout=page.locator('#embedding_timeout');
  await page.getByText('Separate admin required',{exact:true}).waitFor();
  assert.equal(await timeout.count(),0,'read-only viewers have no editable numeric control');assert(await page.getByRole('button',{name:'Apply numeric tuning'}).isDisabled());
  assert((await page.locator('body').textContent()).includes('Model/provider/vector deployment changes require an operator-managed restart.'));
  assert(!(await page.locator('body').textContent()).includes('synthetic-secret-never-rendered'));
  assert(!(await page.locator('body').textContent()).includes('synthetic-model'));
  const direct=await page.evaluate(async()=>{const r=await fetch('/api/settings-update',{method:'POST',headers:{'Content-Type':'application/json','X-Palimpsest-UI':'1'},body:JSON.stringify({expected_version:'anything',changes:{embedding_timeout:2}})});return r.status});assert.equal(direct,403);
  await page.getByLabel('Separate local admin login code').fill(fixture.admin_code);await page.getByRole('button',{name:'Enable admin for this session'}).click();
  await page.getByText('Separate admin capability active for this session.',{exact:true}).waitFor();assert(await timeout.isEnabled());
  const old=await page.evaluate(async()=>{const r=await fetch('/api/settings',{method:'POST',headers:{'Content-Type':'application/json','X-Palimpsest-UI':'1'},body:'{}'});return r.json()});
  await timeout.fill('2.5');await page.getByRole('button',{name:'Apply numeric tuning'}).click();
  await page.getByText('Applied and read back from this engine process. Restart restores operator configuration.',{exact:true}).waitFor();assert.equal(await timeout.inputValue(),'2.5');
  const stale=await page.evaluate(async(version)=>{const r=await fetch('/api/settings-update',{method:'POST',headers:{'Content-Type':'application/json','X-Palimpsest-UI':'1'},body:JSON.stringify({expected_version:version,changes:{embedding_timeout:6}})});return r.status},old.version);assert.equal(stale,409);
  await page.getByRole('button',{name:'Reload effective state'}).click();await page.waitForFunction(()=>document.querySelector('#embedding_timeout')?.value==='2.5');
  for(const width of [1440,390]){await page.setViewportSize({width,height:900});assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),'settings must not overflow')}
  await page.getByRole('button',{name:'Sign out'}).click();await page.getByLabel('Local login code').waitFor();assert.deepEqual(errors,[]);
  console.log('PASS rendered settings: real disposable Service/HTTP/viewer; read-only, explicit admin, applied/readback, stale 409, redaction, desktop/mobile, logout');
 }finally{
  if(browser)await browser.close();child.stdin.end('\n');
  const result=await Promise.race([exited,new Promise(resolve=>setTimeout(()=>resolve(null),7000))]);
  if(!result){child.kill('SIGKILL');throw new Error('fixture cleanup timeout')}
  if(result.code!==0)throw new Error('fixture failed: '+stderr);
 }
})().catch(e=>{console.error(e);process.exitCode=1});
