// Captures the actual default WholeAtlas renderer backed by disposable local
// source ingestion. No model or provider calls are made by this script.
const {chromium}=require('playwright');
const {spawn,spawnSync}=require('node:child_process');
const assert=require('node:assert/strict');
const crypto=require('node:crypto');
const fs=require('node:fs');
const path=require('node:path');
const readline=require('node:readline');

const root=path.resolve(__dirname,'..');
const output=process.env.PALIMPSEST_BRAINMAP_SCREENSHOT||'/tmp/palimpsest-repository-brainmap-v1.png';

// The frozen study protocol indexes six allowlisted files from a private-ancestry
// revision that the public snapshot does not ship. Use the pinned fixture when
// that revision is present; otherwise use the equivalent synthetic fixture that
// indexes the same allowlisted paths from the shipped working tree. Either way the
// repository brain-map browser coverage still runs; only the optional historical
// source of the file bodies changes.
function studyFixtureSpawn(){
 const python=process.env.PALIMPSEST_TEST_PYTHON||'python';
 let pinned=false;
 try{
  const probe=spawnSync(python,['-c','from evaluation.repository_brainmap_study import SOURCE_REVISION as r;print(r)'],{cwd:root,encoding:'utf8'});
  const revision=(probe.stdout||'').trim();
  pinned=!!revision&&spawnSync('git',['-C',root,'cat-file','-e',`${revision}^{commit}`],{encoding:'utf8'}).status===0;
 }catch{pinned=false}
 return pinned
  ?{command:python,args:['-u','-m','evaluation.repository_brainmap_fixture'],cwd:root,env:process.env,kind:'pinned-history'}
  :{command:python,args:['-u',path.join('ui','repository_brainmap_browser_fixture.py')],cwd:root,env:{...process.env,PYTHONPATH:root},kind:'synthetic-public-snapshot'};
}

async function main(){
 const fixtureSource=studyFixtureSpawn();
 const child=spawn(fixtureSource.command,fixtureSource.args,{cwd:fixtureSource.cwd,env:fixtureSource.env,stdio:['pipe','pipe','pipe']});
 let stderr='';child.stderr.on('data',value=>{stderr+=value});
 const lines=readline.createInterface({input:child.stdout});
 const exited=new Promise(resolve=>child.once('exit',(code,signal)=>resolve({code,signal})));
 let browser;
 try{
  const fixture=await new Promise((resolve,reject)=>{const timer=setTimeout(()=>reject(new Error('fixture startup timeout '+stderr)),20000);lines.once('line',line=>{clearTimeout(timer);try{resolve(JSON.parse(line))}catch(error){reject(error)}})});
  browser=await chromium.launch({headless:true,args:['--no-sandbox'],...(process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE?{executablePath:process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE}:{})});
  const page=await browser.newPage({viewport:{width:1440,height:1000},reducedMotion:'reduce'});
  const errors=[],external=[];
  page.on('pageerror',error=>errors.push(error.message));
  page.on('request',request=>{if(!request.url().startsWith(fixture.origin+'/'))external.push(new URL(request.url()).origin)});
  await page.goto(fixture.origin);
  await page.getByLabel('Local login code',{exact:true}).fill(fixture.code);
  await page.getByRole('button',{name:'Unlock dashboard',exact:true}).click();
  await page.getByRole('button',{name:'Brain map',exact:true}).click();
  const canvas=page.locator('.whole-stage canvas');
  await canvas.waitFor();
  await page.getByText('9 authorized source and document points',{exact:true}).waitFor({timeout:15000});
  await page.getByText('0 memories · 0 entities · 6 stored links',{exact:true}).waitFor();
  await page.getByLabel('Sphere view',{exact:true}).selectOption('bsc');
  await page.locator('.whole-alternative > summary').click();
  const selector=page.getByLabel('Select an authorized source or document point',{exact:true});
  const options=await selector.locator('option').allTextContents();
  for(const pathValue of ['evaluation/replay_harness.py','evaluation/test_replay_harness.py','palimpsest/improvements.py','tests/test_p1_memory_semantics.py','palimpsest/client.py','tests/test_global_server.py']){
   assert(options.some(option=>option.includes(pathValue)),`indexed document missing from accessible selector: ${pathValue}`);
  }
  await page.screenshot({path:output,fullPage:true,animations:'disabled'});
  const stat=fs.statSync(output),digest=crypto.createHash('sha256').update(fs.readFileSync(output)).digest('hex');
  assert(stat.size>10000,'captured screenshot is unexpectedly small');
  assert.deepEqual(errors,[],'browser has no runtime errors');
  assert.deepEqual(external,[],'fixture makes no external requests');
  console.log(JSON.stringify({screenshot:output,sha256:digest,bytes:stat.size,viewport:{width:1440,height:1000},source_points:9,memory_records:0,source_revision:fixture.source_revision,fixture_source:fixtureSource.kind}));
 }finally{
  await browser?.close();
  child.stdin.end('stop\n');
  const result=await Promise.race([exited,new Promise(resolve=>setTimeout(()=>resolve(null),7000))]);
  if(result===null){child.kill('SIGKILL');throw new Error('fixture cleanup timed out '+stderr)}
  assert.equal(result.code,0,stderr);
 }
}
main().catch(error=>{console.error(error);process.exitCode=1});
