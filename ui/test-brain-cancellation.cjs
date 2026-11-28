// Actual authenticated disposable engine/viewer; only transport delay is synthetic.
const {chromium}=require('playwright'),{spawn}=require('node:child_process');
const path=require('node:path'),assert=require('node:assert/strict'),readline=require('node:readline'),fs=require('node:fs');
(async()=>{
 const child=spawn(process.env.PALIMPSEST_TEST_PYTHON||'python',['-u','-m','tests.brain_browser_fixture'],{cwd:path.resolve(__dirname,'..'),stdio:['pipe','pipe','pipe']});
 let stderr='';child.stderr.on('data',d=>stderr+=d);const exited=new Promise(resolve=>child.on('exit',(code,signal)=>resolve({code,signal})));
 const lines=readline.createInterface({input:child.stdout});
 function next(){return new Promise((resolve,reject)=>{const timer=setTimeout(()=>reject(new Error('fixture reply timeout: '+stderr)),15000);lines.once('line',line=>{clearTimeout(timer);try{resolve(JSON.parse(line))}catch(e){reject(e)}})})}
 async function command(value){const response=next();child.stdin.write(value+'\n');return response}
 let browser,releaseHeld;
 try{
  const fixture=await next();browser=await chromium.launch({headless:true,args:['--no-sandbox'],...(process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE?{executablePath:process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE}:{})});
  const page=await browser.newPage(),errors=[],observations=[];page.setDefaultTimeout(3000);
  page.on('pageerror',e=>errors.push(e.message));
  await page.goto(fixture.origin);await page.getByLabel('Local login code').fill(fixture.code);await page.getByRole('button',{name:'Unlock dashboard'}).click();await page.getByRole('button',{name:'Brain map',exact:true}).click();await page.getByText(/memories loaded · no graph pages/).waitFor();await page.getByRole('button',{name:'Memory overview (2D)',exact:true}).click();await page.getByRole('button',{name:'Query snapshot',exact:true}).click();
  async function load(){await page.getByRole('button',{name:'Load brain map',exact:true}).click();await page.getByText('Loading scoped graph…',{exact:true}).waitFor({state:'hidden'})}
  const failures=[];page.on('requestfailed',request=>{if(request.url().endsWith('/api/brain-map'))failures.push(request)});
  for(const width of [1440,390]){
   await page.setViewportSize({width,height:900});
   for(const action of ['query','bsc','server-mode','navigation','refresh','sign-out']){
    await page.getByLabel('Brain map query').fill('Cobalt');await load();await page.locator('[data-brain-node]').first().waitFor();
    const count=await page.locator('.brain-table tbody tr').count();assert(count>=2);
    await page.locator('.brain-table').getByRole('button',{name:'Inspect graph memory '+fixture.memory_id,exact:true}).focus();await page.keyboard.press('Enter');await page.getByRole('dialog').locator('.full-content').waitFor();assert.equal(await page.getByRole('dialog').locator('.full-content').textContent(),'Cobalt atlas reviewed project.');await page.keyboard.press('Escape');
    let entered,settleHeld;const started=new Promise(resolve=>entered=resolve),held=new Promise(resolve=>releaseHeld=resolve),handlerSettled=new Promise(resolve=>settleHeld=resolve);
    // Only the explicitly held query belongs to this cancellation experiment.
    // Refresh can mount an overview request before teardown; never intercept it
    // with the same lease or continue an already cancelled route at unroute.
    const holdRoute=async route=>{entered();await held;settleHeld()};
    await page.route('**/api/brain-map',holdRoute,{times:1});
    await page.getByRole('button',{name:'Load brain map',exact:true}).click();await started;
    console.log('Actual eligible graph/inspector passed; requiring network abort before held response release',width,action);
    const failed=page.waitForEvent('requestfailed',{predicate:r=>r.url().endsWith('/api/brain-map'),timeout:1500});
    const start=performance.now();
    if(action==='query')await page.getByLabel('Brain map query').fill('Amber');
    else if(action==='bsc')await page.getByLabel('Compute experimental Binary Spatter Codes').check();
    else if(action==='server-mode')await page.getByLabel('Load server neighborhoods').check();
    else if(action==='navigation')await page.getByRole('button',{name:'Overview',exact:true}).click();
    else if(action==='refresh')await page.getByRole('button',{name:'Refresh data',exact:true}).click();
    else await page.getByRole('button',{name:'Sign out',exact:true}).click();
    try{const request=await failed;assert.equal(request.failure().errorText,'net::ERR_ABORTED')}finally{releaseHeld()}
    observations.push({width,action,eligible_nodes:count,synthetic_held_transport_abort_ms:performance.now()-start});
    await handlerSettled;
    await page.unroute('**/api/brain-map',holdRoute);
    assert.equal(await page.locator('.brain-table').count(),0);assert.equal(await page.locator('[data-brain-node]').count(),0);assert.equal(await page.locator('.brain-packet').count(),0);assert.equal(await page.locator('.error').count(),0);
    if(action==='sign-out'){
     const {code}=await command('code');await page.getByLabel('Local login code').fill(code);await page.getByRole('button',{name:'Unlock dashboard'}).click();
    }
    if(action==='navigation'||action==='sign-out'){await page.getByRole('button',{name:'Brain map',exact:true}).click();await page.getByText(/memories loaded · no graph pages/).waitFor();await page.getByRole('button',{name:'Memory overview (2D)',exact:true}).click();await page.getByRole('button',{name:'Query snapshot',exact:true}).click();}
    if(action==='refresh')await page.getByRole('button',{name:'Query snapshot',exact:true}).click();
    if(action==='bsc')await page.getByLabel('Compute experimental Binary Spatter Codes').uncheck();
    if(action==='server-mode')await page.getByLabel('Load server neighborhoods').uncheck();
    await page.getByLabel('Brain map query').fill('Cobalt');await load();await page.locator('[data-brain-node]').first().waitFor();assert.equal(await page.locator('.brain-table tbody tr').count(),count);
   }
  }
  await command('revoke');await load();await page.getByLabel('Local login code').waitFor();assert.equal(await page.locator('.brain-table').count(),0);assert.equal(await page.locator('[data-brain-node]').count(),0);assert.deepEqual(errors,[]);
  fs.mkdirSync(path.join(__dirname,'../.palimpsest/evidence'),{recursive:true});fs.writeFileSync(path.join(__dirname,'../.palimpsest/evidence/cancellation-browser-observations.json'),JSON.stringify({version:'brain-request-cancellation-v1',cancelled_requests:failures.length,observations,production:false,heap_bound:null,comparative_gain:null},null,2));
  console.log('PASS actual authenticated graph/keyboard inspector; held transport cancellation/reset; real fresh-load recovery/revocation; desktop/mobile',JSON.stringify(observations));
 }finally{
  releaseHeld?.();if(browser)await browser.close();child.stdin.end('stop\n');const result=await Promise.race([exited,new Promise(resolve=>setTimeout(()=>resolve(null),7000))]);if(!result){child.kill('SIGKILL');throw new Error('fixture cleanup timeout')}if(result.code!==0)throw new Error('fixture failed: '+stderr);
 }
})().catch(e=>{console.error(e);process.exitCode=1});
