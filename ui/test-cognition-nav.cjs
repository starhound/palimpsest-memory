const assert=require('node:assert/strict');
const {spawn}=require('node:child_process');
const fs=require('node:fs');
const path=require('node:path');
const {chromium}=require('playwright');
const {freshResponseJSON}=require('./response-probe.cjs');

const ui=__dirname,repo=path.resolve(ui,'..');

function startFixture(){return new Promise((resolve,reject)=>{const child=spawn('python3',['-u','knowledge_workspace_browser_fixture.py'],{cwd:ui,env:{...process.env,PYTHONPATH:repo}});let out='',err='';child.stdout.on('data',b=>{out+=b.toString();try{resolve({child,config:JSON.parse(out.split('\n')[0])})}catch{}});child.stderr.on('data',b=>{err+=b.toString()});child.once('exit',code=>{if(code!==null&&code!==0)reject(new Error(`Fixture exited ${code}: ${err}`))});setTimeout(()=>reject(new Error(`Fixture start timed out: ${err}`)),10000).unref()})}
async function main(){
 const {child,config}=await startFixture();let browser;
 try{
  browser=await chromium.launch({headless:true,executablePath:process.env.CHROME_BIN});const page=await browser.newPage({viewport:{width:1440,height:1280},reducedMotion:'reduce'});page.setDefaultTimeout(8000);
  const unexpected=[],errors=[];page.on('request',r=>{if(!r.url().startsWith(config.url))unexpected.push(r.url())});page.on('pageerror',e=>errors.push(e.message));
  await page.route('**/api/overview',async route=>{
   const response=await route.fetch();const json=await response.json();
   if(json.maintenance) delete json.maintenance.actions;
   if(json.lifecycle) delete json.lifecycle.candidates;
   await route.fulfill({response,json});
  });
  await page.goto(config.url);await page.locator('input[type=password]').first().fill(fs.readFileSync(config.viewer_code_file,'utf8').trim());await freshResponseJSON(page,{path:'/api/overview',body:{}},()=>page.getByRole('button',{name:/Unlock dashboard|Sign in|Continue/i}).click(),8000);await page.getByRole('heading',{name:/Engine overview: Your workspace, at a glance\./}).waitFor();
  assert.equal(await page.getByText("Not reported",{exact:true}).count(),2);
  const link=page.getByRole('link',{name:'Cognition',exact:true});assert.equal(await link.count(),1,'Workspace needs Cognition navigation');await link.click();await page.locator('#state:not(:has-text("Checking"))').waitFor();await page.locator('#capabilities').waitFor();for(const width of [1440,390]){await page.setViewportSize({width,height:850});assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth));}assert.deepEqual(errors,[]);assert.deepEqual(unexpected,[]);console.log('Workspace → Cognition, status, phone and desktop passed');
 }finally{await browser?.close();child.kill()}}
main().catch(e=>{console.error(e);process.exit(1)})
