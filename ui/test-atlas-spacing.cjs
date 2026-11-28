// Real authorized dense fixture; screenshot and bounding-box checks, not mocked API success.
const {chromium}=require('playwright'),{spawn}=require('node:child_process');
const path=require('node:path'),assert=require('node:assert/strict'),readline=require('node:readline'),fs=require('node:fs');
(async()=>{
 const child=spawn(process.env.PALIMPSEST_TEST_PYTHON||'python',['-u','-m','tests.brain_browser_fixture'],{cwd:path.resolve(__dirname,'..'),stdio:['pipe','pipe','pipe']});
 let stderr='';child.stderr.on('data',d=>stderr+=d);const exited=new Promise(r=>child.on('exit',r));const lines=readline.createInterface({input:child.stdout});
 function next(){return new Promise((resolve,reject)=>{const t=setTimeout(()=>reject(new Error('fixture reply timeout '+stderr)),15000);lines.once('line',x=>{clearTimeout(t);resolve(JSON.parse(x))})})}
 async function command(s){const p=next();child.stdin.write(s+'\n');return p}
 let browser;
 try{
  const f=await next();await command('dense');browser=await chromium.launch({headless:true,args:['--no-sandbox'],...(process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE?{executablePath:process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE}:{})});
  const page=await browser.newPage({viewport:{width:1440,height:1000}});page.setDefaultTimeout(5000);const errors=[];page.on('pageerror',e=>errors.push(e.message));
  await page.goto(f.origin);await page.getByLabel('Local login code').fill(f.code);await page.getByRole('button',{name:'Unlock dashboard'}).click();await page.getByRole('button',{name:'Brain map',exact:true}).click();await page.getByText(/memories loaded · no graph pages/).waitFor();await page.getByRole('button',{name:'Memory overview (2D)',exact:true}).click();
  const map=page.getByRole('group',{name:'Memory evidence graph',exact:true});await map.waitFor();
  await page.getByLabel('Live snapshot updates',{exact:true}).uncheck();
  assert(await page.getByLabel('Spacious layout',{exact:true}).isChecked(),'default atlas should use spaced layout');
  const positions=await page.locator('[data-brain-node]').evaluateAll(ns=>ns.map(n=>{const m=n.transform.baseVal.consolidate().matrix;return [m.e,m.f]}));assert(positions.length>=28);
  let min=Infinity;for(let i=0;i<positions.length;i++)for(let j=i+1;j<positions.length;j++)min=Math.min(min,Math.hypot(positions[i][0]-positions[j][0],positions[i][1]-positions[j][1]));assert(min>=69.9,'minimum center clearance '+min);
  const boxes=await page.locator('.brain-atlas-label').evaluateAll(ns=>ns.map(n=>{const r=n.getBoundingClientRect();return {x:r.x,y:r.y,right:r.right,bottom:r.bottom}}));
  for(let i=0;i<boxes.length;i++)for(const b of boxes.slice(i+1)){const a=boxes[i];assert(a.right<=b.x||b.right<=a.x||a.bottom<=b.y||b.bottom<=a.y,'visible label boxes overlap')}
  assert.equal(await page.locator('.brain-overview .brain-table').getAttribute('open'),null,'text alternative collapsed by default, not removed');
  const before=positions;await page.getByLabel('Highlight a query',{exact:true}).fill('Cobalt');await page.getByRole('button',{name:'Highlight evidence',exact:true}).click();await page.locator('.brain-highlight-key').waitFor();
  assert.deepEqual(await page.locator('[data-brain-node]').evaluateAll(ns=>ns.map(n=>{const m=n.transform.baseVal.consolidate().matrix;return [m.e,m.f]})),before);
  await page.getByLabel('Spacious layout',{exact:true}).uncheck();assert.equal(await page.locator('[data-brain-node]').count(),positions.length);await page.getByLabel('Spacious layout',{exact:true}).check();
  const dir=path.join(__dirname,'reviews/atlas-spacing');fs.mkdirSync(dir,{recursive:true});
  for(const width of [1440,390,320]){
   await page.setViewportSize({width,height:1000});assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),'no horizontal page overflow');
   await page.getByRole('group',{name:'Map navigation',exact:true}).scrollIntoViewIfNeeded();await page.waitForTimeout(100);await page.locator('.brain-overview').screenshot({path:path.join(dir,width+'.png')});
  }
  await page.getByText('Text alternative —',{exact:false}).click();assert(await page.getByRole('region',{name:'Overview node table',exact:true}).isVisible());
  await command('revoke');await page.getByRole('button',{name:'Refresh overview',exact:true}).click();await page.getByLabel('Local login code').waitFor();assert.equal(await page.locator('[data-brain-node]').count(),0);assert.deepEqual(errors,[]);
  console.log('PASS atlas spacing: actual dense fixture, min70 node clearance, nonoverlapping labels, unchanged query topology, compact/full-text access,1440/390/320px,revocation');
 }finally{if(browser)await browser.close();child.stdin.end('stop\n');const code=await Promise.race([exited,new Promise(r=>setTimeout(()=>r(null),7000))]);if(code===null){child.kill('SIGKILL');throw new Error('fixture cleanup timeout')}assert.equal(code,0,stderr)}
})().catch(e=>{console.error(e);process.exitCode=1});
