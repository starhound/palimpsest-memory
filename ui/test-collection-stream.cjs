// Actual disposable engine/viewer and a second process; no mocked activity.
const {chromium}=require('playwright'),{spawn}=require('node:child_process');
const path=require('node:path'),assert=require('node:assert/strict'),readline=require('node:readline');
(async()=>{
 const child=spawn(process.env.PALIMPSEST_TEST_PYTHON||'python',['-u','-m','tests.brain_browser_fixture'],{cwd:path.resolve(__dirname,'..'),stdio:['pipe','pipe','pipe']});
 let stderr='';child.stderr.on('data',d=>stderr+=d);const exited=new Promise(resolve=>child.on('exit',code=>resolve(code)));
 const lines=readline.createInterface({input:child.stdout});
 function next(){return new Promise((resolve,reject)=>{const t=setTimeout(()=>reject(new Error('fixture timeout '+stderr)),15000);lines.once('line',s=>{clearTimeout(t);resolve(JSON.parse(s))})})}
 async function command(s){const p=next();child.stdin.write(s+'\n');return p}
 let browser;
 try{
  const f=await next();browser=await chromium.launch({headless:true,args:['--no-sandbox'],...(process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE?{executablePath:process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE}:{})});
  const page=await browser.newPage({viewport:{width:1440,height:1000}});page.setDefaultTimeout(5000);const errors=[];page.on('pageerror',e=>errors.push(e.message));
  await page.goto(f.origin);await page.getByLabel('Local login code').fill(f.code);await page.getByRole('button',{name:'Unlock dashboard'}).click();await page.getByRole('button',{name:'Brain map',exact:true}).click();await page.getByText(/memories loaded · no graph pages/).waitFor();await page.getByRole('button',{name:'Memory overview (2D)',exact:true}).click();
  await page.getByRole('group',{name:'Memory evidence graph',exact:true}).waitFor();
  await page.getByLabel('Cross-client live stream',{exact:true}).check();
  try{await page.getByText('Cross-client stream connected',{exact:false}).waitFor()}catch(e){console.error('STREAM_CONNECTION_DIAGNOSTIC',JSON.stringify({bars:await page.locator('.brain-overview-bar').allTextContents(),errors:await page.locator('.brain-overview .error').allTextContents(),visibility:await page.evaluate(()=>document.visibilityState),fixture:stderr.slice(-3000)}));throw e}
  assert.equal(await page.locator('[data-observed-pulse]').count(),0,'opening an event stream invents no access');
  await command('cross-search');
  await page.waitForFunction(()=>document.querySelectorAll('[data-observed-pulse]').length>0,{},{timeout:5000});
  await page.emulateMedia({reducedMotion:'reduce'});await page.waitForFunction(()=>document.querySelectorAll('[data-observed-pulse]').length===0);
  await command('overview-add');await page.waitForFunction(()=>document.querySelectorAll('[data-brain-node][data-type="memory"]').length===2,{},{timeout:6000});
  await command('forget');await page.waitForFunction(()=>document.querySelectorAll('[data-brain-node][data-type="memory"]').length===1,{},{timeout:6000});
  await command('revoke');await page.getByLabel('Local login code').waitFor({timeout:6000});assert.equal(await page.locator('[data-brain-node]').count(),0);
  await require('./workspace-navigation.cjs').assertSafeRouteStorage(page);  assert.deepEqual(errors,[]);assert.deepEqual(await page.evaluate(()=>[Object.keys(localStorage),Object.keys(sessionStorage).filter(key=>key!=='palimpsest-view').length]),[[],0]);
  console.log('PASS cross-process Service search → private journal → authenticated HTTP SSE → real browser pulses; new links, forget, revoke, reduced motion, no persistence');
 }finally{
  if(browser)await browser.close();child.stdin.end('stop\n');const code=await Promise.race([exited,new Promise(r=>setTimeout(()=>r(null),7000))]);if(code===null){child.kill('SIGKILL');throw new Error('fixture cleanup timeout')}assert.equal(code,0,stderr);
 }
})().catch(e=>{console.error(e);process.exitCode=1});
