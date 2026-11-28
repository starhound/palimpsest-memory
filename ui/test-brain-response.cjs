// Positive path uses actual authenticated disposable engine/viewer. Oversize response is synthetic.
const {chromium}=require('playwright'),{spawn}=require('node:child_process');
const path=require('node:path'),assert=require('node:assert/strict'),readline=require('node:readline'),fs=require('node:fs');
(async()=>{
 const child=spawn(process.env.PALIMPSEST_TEST_PYTHON||'python',['-u','-m','tests.brain_browser_fixture'],{cwd:path.resolve(__dirname,'..'),stdio:['pipe','pipe','pipe']});
 let stderr='';child.stderr.on('data',d=>stderr+=d);const exited=new Promise(resolve=>child.on('exit',(code,signal)=>resolve({code,signal})));
 const lines=readline.createInterface({input:child.stdout});
 function next(){return new Promise((resolve,reject)=>{const timer=setTimeout(()=>reject(new Error('fixture reply timeout: '+stderr)),15000);lines.once('line',line=>{clearTimeout(timer);try{resolve(JSON.parse(line))}catch(e){reject(e)}})})}
 async function command(value){const response=next();child.stdin.write(value+'\n');return response}
 let browser;
 try{
  const fixture=await next();browser=await chromium.launch({headless:true,args:['--no-sandbox'],...(process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE?{executablePath:process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE}:{})});
  const page=await browser.newPage(),errors=[],observations=[];page.setDefaultTimeout(3000);
  page.on('pageerror',e=>errors.push(e.message));
  await page.goto(fixture.origin);await page.getByLabel('Local login code').fill(fixture.code);await page.getByRole('button',{name:'Unlock dashboard'}).click();await page.getByRole('button',{name:'Brain map',exact:true}).click();await page.getByText(/memories loaded · no graph pages/).waitFor();await page.getByRole('button',{name:'Memory overview (2D)',exact:true}).click();await page.getByRole('button',{name:'Query snapshot',exact:true}).click();
  async function load(){await page.getByRole('button',{name:'Load brain map',exact:true}).click();await page.getByText('Loading scoped graph…',{exact:true}).waitFor({state:'hidden'})}
  const refusal=page.getByText('Graph response byte budget exceeded. No map displayed. Reload with a narrower query.',{exact:true});
  for(const width of [1440,390]){
   await page.setViewportSize({width,height:900});await page.getByLabel('Brain map query').fill('Cobalt');await load();await page.locator('[data-brain-node]').first().waitFor();
   const count=await page.locator('.brain-table tbody tr').count();assert(count>=2);
   await page.locator('.brain-table').getByRole('button',{name:'Inspect graph memory '+fixture.memory_id,exact:true}).focus();await page.keyboard.press('Enter');await page.getByRole('dialog').locator('.full-content').waitFor();assert.equal(await page.getByRole('dialog').locator('.full-content').textContent(),'Cobalt atlas reviewed project.');await page.keyboard.press('Escape');
   await page.route('**/api/brain-map',async route=>{const upstream=await route.fetch(),value=await upstream.json();value.transport_fault='synthetic-sensitive-canary'+'x'.repeat(262144);await route.fulfill({status:200,contentType:'application/json',body:JSON.stringify(value)})});
   console.log('Actual eligible graph/inspector passed; requiring pre-parse response-budget refusal',width);
   const start=performance.now();await load();await refusal.waitFor();const refusalMs=performance.now()-start;
   assert.equal(await page.locator('.brain-table').count(),0);assert.equal(await page.locator('[data-brain-node]').count(),0);assert.equal(await page.locator('.brain-packet').count(),0);assert(!(await page.locator('body').textContent()).includes('synthetic-sensitive-canary'));
   assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth));
   fs.mkdirSync(path.join(__dirname,'reviews/response-budget'),{recursive:true});await page.locator('.brain-experience').screenshot({path:path.join(__dirname,'reviews/response-budget',width===1440?'desktop.png':'mobile.png')});
   await page.unroute('**/api/brain-map');const recover=performance.now();await load();await page.locator('[data-brain-node]').first().waitFor();const recoveryMs=performance.now()-recover;assert.equal(await page.locator('.brain-table tbody tr').count(),count);assert.equal(await refusal.count(),0);
   observations.push({width,eligible_nodes:count,synthetic_oversize_refusal_ms:refusalMs,actual_authorized_recovery_ms:recoveryMs,inspector:true});
  }
  await command('revoke');await load();await page.getByLabel('Local login code').waitFor();assert.equal(await page.locator('.brain-table').count(),0);assert.equal(await page.locator('[data-brain-node]').count(),0);assert.deepEqual(errors,[]);
  fs.mkdirSync(path.join(__dirname,'../.palimpsest/evidence'),{recursive:true});fs.writeFileSync(path.join(__dirname,'../.palimpsest/evidence/response-browser-observations.json'),JSON.stringify({version:'brain-response-browser-v1',decoded_response_byte_cap:262144,observations,production:false,heap_bound:null,comparative_gain:null},null,2));
  console.log('PASS actual authenticated graph/keyboard inspector; synthetic oversize refusal/clearing; explicit real fresh-load recovery/revocation; desktop/mobile',JSON.stringify(observations));
 }finally{
  if(browser)await browser.close();child.stdin.end('stop\n');const result=await Promise.race([exited,new Promise(resolve=>setTimeout(()=>resolve(null),7000))]);if(!result){child.kill('SIGKILL');throw new Error('fixture cleanup timeout')}if(result.code!==0)throw new Error('fixture failed: '+stderr);
 }
})().catch(e=>{console.error(e);process.exitCode=1});
