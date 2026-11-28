// Real disposable HTTP -> viewer -> browser. No positive route mocks.
const {chromium}=require('playwright'),{spawn}=require('node:child_process');
const assert=require('node:assert/strict'),path=require('node:path'),readline=require('node:readline'),fs=require('node:fs');
(async()=>{
 const child=spawn(process.env.PALIMPSEST_TEST_PYTHON||'python',['-u','-m','tests.registration_preview_browser_fixture'],{cwd:path.resolve(__dirname,'..'),stdio:['pipe','pipe','pipe']});
 let stderr='';child.stderr.on('data',d=>stderr+=d);
 const exit=new Promise(resolve=>child.on('exit',(code,signal)=>resolve({code,signal})));
 const lines=readline.createInterface({input:child.stdout});
 const ready=new Promise((resolve,reject)=>{const timer=setTimeout(()=>reject(Error('fixture timeout '+stderr)),15000);lines.once('line',line=>{clearTimeout(timer);try{resolve(JSON.parse(line))}catch(e){reject(e)}})});
 let browser;
 try{
  const fixture=await ready;
  browser=await chromium.launch({headless:true,args:['--no-sandbox'],...(process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE?{executablePath:process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE}:{})});
  const page=await browser.newPage();page.setDefaultTimeout(3000);await page.emulateMedia({reducedMotion:'reduce'});const errors=[],samples=[];page.on('pageerror',e=>errors.push(e.message));
  await page.goto(fixture.origin);await page.getByLabel('Local login code').fill(fixture.code);await page.getByRole('button',{name:'Unlock dashboard'}).click();
  await page.getByRole('button',{name:'Projects',exact:true}).click();
  await page.getByLabel('Project',{exact:true}).selectOption('demo');
  fs.mkdirSync(path.join(__dirname,'reviews/project-settings'),{recursive:true});
  await page.screenshot({path:path.join(__dirname,'reviews/project-settings/projects.png'),fullPage:true});
  await page.getByRole('button',{name:'Preview allowed repository',exact:true}).click();
  await page.getByRole('alert').filter({hasText:'separate admin session required'}).waitFor();
  await page.getByRole('button',{name:'Close repository preview'}).click();
  await page.getByRole('button',{name:'Settings',exact:true}).click();
  await page.getByRole('heading',{name:'Settings with clear boundaries.',exact:true}).waitFor();
  await page.screenshot({path:path.join(__dirname,'reviews/project-settings/settings-readonly.png'),fullPage:true});
  await page.getByLabel('Separate local admin login code').fill(fixture.admin_code);
  await page.getByRole('button',{name:'Enable admin for this session'}).click();
  await page.waitForResponse(r=>r.url().endsWith('/api/settings')&&r.status()===200);
  await page.getByRole('button',{name:'Projects',exact:true}).click();
  for(const width of [1440,390]){
   await page.setViewportSize({width,height:900});
   const start=performance.now();
   await page.getByRole('button',{name:'Preview allowed repository',exact:true}).click();
   await page.waitForResponse(r=>r.url().endsWith('/api/project-preview'));
   await page.getByRole('heading',{name:'demo',exact:true}).waitFor();
   const text=await page.getByTestId('repository-preview').innerText();
   assert(text.includes('demo'));assert(text.includes('Readable at preview time'));assert(text.includes('does not register or index'));
   assert(!text.includes('/repository'));assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth));
   await page.emulateMedia({reducedMotion:'reduce'});
   const dir=path.join(__dirname,'reviews/repository-preview');fs.mkdirSync(dir,{recursive:true});await page.screenshot({path:path.join(dir,width===1440?'desktop.png':'mobile.png')});
   await page.getByRole('button',{name:'Close repository preview'}).focus();await page.keyboard.press('Shift+Tab');assert.equal(await page.getByRole('button',{name:'Back to project'}).evaluate(n=>n===document.activeElement),true,'preview traps reverse Tab');await page.keyboard.press('Escape');assert.equal(await page.getByRole('button',{name:'Preview allowed repository',exact:true}).evaluate(n=>n===document.activeElement),true,'preview restores the launching control');
   samples.push({width,wall_ms:performance.now()-start});
  }
  assert.equal(await page.getByLabel('Repository path',{exact:true}).count(),0);
  await page.getByRole('button',{name:'Sign out'}).click();await page.getByLabel('Local login code').waitFor();assert.equal(await page.getByTestId('repository-preview').count(),0);
  assert.deepEqual(errors,[]);
  fs.mkdirSync(path.join(__dirname,'../.palimpsest/evidence'),{recursive:true});
  fs.writeFileSync(path.join(__dirname,'../.palimpsest/evidence/registration-preview-browser.json'),JSON.stringify({samples,scope:'two descriptive disposable loopback observations including screenshot; no tail/relay/task gain'},null,2));
  console.log('PASS actual authenticated HTTP/viewer/browser admin-only repository preview, no arbitrary path, desktop/mobile/reduced-motion/logout');
 }finally{
  if(browser)await browser.close();child.stdin.end('stop\n');const result=await Promise.race([exit,new Promise(resolve=>setTimeout(()=>resolve(null),7000))]);if(!result){child.kill('SIGKILL');throw Error('fixture cleanup timeout')}if(result.code!==0)throw Error('fixture failed '+stderr);lines.close();
 }
})().catch(e=>{console.error(e);process.exitCode=1});
