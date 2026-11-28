const {chromium}=require('playwright');
const {spawn}=require('node:child_process');
const path=require('node:path'),assert=require('node:assert/strict'),readline=require('node:readline');
(async()=>{
 const child=spawn(process.env.PALIMPSEST_TEST_PYTHON||'python',['-u','-m','tests.brain_browser_fixture'],{cwd:path.resolve(__dirname,'..'),stdio:['pipe','pipe','pipe']});
 let stderr='';child.stderr.on('data',data=>stderr+=data);const exited=new Promise(resolve=>child.once('exit',(code,signal)=>resolve({code,signal})));const lines=readline.createInterface({input:child.stdout});
 const next=()=>new Promise((resolve,reject)=>{const timer=setTimeout(()=>reject(new Error('fixture response timeout: '+stderr)),15000);lines.once('line',line=>{clearTimeout(timer);try{resolve(JSON.parse(line))}catch(error){reject(error)}})});
 const command=async value=>{const response=next();child.stdin.write(value+'\n');return response};let browser;
 try{
  const fixture=await next();browser=await chromium.launch({headless:true,args:['--no-sandbox'],...(process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE?{executablePath:process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE}:{})});
  const page=await browser.newPage(),errors=[];page.setDefaultTimeout(5000);page.on('pageerror',error=>errors.push(error.message));
  await page.goto(fixture.origin);await page.getByLabel('Local login code').waitFor();await page.getByLabel('Local login code').fill(fixture.code);await page.getByRole('button',{name:'Unlock dashboard'}).click();
  await page.getByRole('button',{name:'Brain map',exact:true}).click();await page.getByText(/memories loaded · no graph pages/).waitFor();await page.getByRole('button',{name:'Memory overview (2D)',exact:true}).click();await page.getByRole('button',{name:'Query snapshot',exact:true}).click();
  await page.getByLabel('Brain map query').fill('Cobalt');await page.getByRole('button',{name:'Load brain map'}).click();await page.locator('[data-brain-node][data-type="memory"]').waitFor();assert(!(await page.locator('body').innerText()).includes('hidden private'));
  const nodes=Array.from({length:70},(_,index)=>({id:`memory:${String(index).padStart(64,'0')}`,type:'memory',memory_id:`fixture-${index}`,preview:`Synthetic cluster record ${index}`,lifecycle:{version:'memory-lifecycle-labels-v1',status:'active',provenance_status:'verified',stale_status:'current',conflict_status:null},fixture_owner:index<35?'workspace-a':'workspace-b'}));
  nodes.push({id:'entity:missing',type:'entity',label:'Missing lifecycle'}, {id:'citation:missing',type:'citation',content_sha256:null}, {id:'experimental_bsc:separate',type:'experimental_bsc',encoding:'bsc-encode-text-v1',dimensions:8192,vector_hex:'0'.repeat(2048),content_sha256:'d'.repeat(64),basis:'computed_on_request',retrieval_used:false});
  const graph={version:'brain-map-v1',nodes,edges:[],counts:{nodes:nodes.length,edges:0},truncated:false,live_activity:false,exhaustive:false,representations:{experimental_bsc:'unavailable'}};
  let graphResponse=graph;
  await page.route('**/api/brain-map',route=>route.fulfill({status:200,contentType:'application/json',body:JSON.stringify(graphResponse)}));
  await page.getByLabel('Brain map query').fill('cluster-fixture');await page.getByRole('button',{name:'Load brain map'}).click();await page.getByRole('alert').getByText('Invalid graph node.',{exact:true}).waitFor();assert(!(await page.locator('body').innerText()).includes('workspace-a'));assert(!(await page.locator('body').innerText()).includes('workspace-b'));
  graphResponse={...graph,nodes:nodes.map(({fixture_owner,...node})=>node)};
  await page.getByRole('button',{name:'Load brain map'}).click();await page.getByText('73 nodes · 0 edges.',{exact:false}).waitFor();
  await page.getByLabel('Cluster by returned metadata').selectOption('status');
  const active=page.locator('[data-metadata-cluster]').filter({hasText:'Memories · memory status: active'}).first();assert.equal(await active.getAttribute('data-member-count'),'70');assert.equal(JSON.parse(await active.getAttribute('data-member-ids')).length,70);
  await active.locator('summary').click();assert.equal(await active.locator('details>ul>li').count(),12);await active.getByRole('button',{name:'Show up to 12 more'}).click();assert.equal(await active.locator('details>ul>li').count(),24);
  await active.getByRole('button',{name:'Collapse to first 12'}).click();assert.equal(await active.locator('details>ul>li').count(),12);
  for(let count=12;count<48;count+=12)await active.getByRole('button',{name:'Show up to 12 more'}).click();assert.equal(await active.locator('details>ul>li').count(),48);assert.equal(await active.getByRole('button',{name:/Show up to/}).count(),0);
  const first=active.locator('details>ul>li button').first();await first.click();assert.equal(await page.locator('[data-metadata-cluster] button[aria-pressed=true]').count(),1);await page.getByRole('button',{name:'Zoom in'}).click();const zoom=await page.getByLabel('Map zoom').textContent();
  await page.getByLabel('Cluster by returned metadata').selectOption('provenance_status');assert.equal(await page.getByLabel('Map zoom').textContent(),zoom);assert.equal(await page.locator('[data-metadata-cluster] button[aria-pressed=true]').count(),1);
  await page.getByRole('button',{name:/^Entities /}).click();assert.equal(await page.locator('[data-metadata-cluster]').filter({hasText:'Entities'}).count(),0);await page.getByRole('button',{name:/^Entities /}).click();
  await page.getByLabel('Cluster by returned metadata').selectOption('type');assert.equal(await page.locator('[data-metadata-cluster]').filter({hasText:'BSC representations · 1 node'}).count(),1);assert(!(await page.locator('body').innerText()).includes('workspace-a'),'owner metadata is never rendered');assert(!(await page.locator('body').innerText()).includes('workspace-b'));
  assert.deepEqual(errors,[]);console.log('PASS metadata clusters in Chromium: authenticated graph + synthetic 70-member group; exact membership, bounded expansion/collapse, stable selection/camera, filtering, missing metadata, BSC separation');
 }finally{
  if(browser)await browser.close();child.stdin.end('stop\n');const result=await Promise.race([exited,new Promise(resolve=>setTimeout(()=>resolve(null),7000))]);if(!result){child.kill('SIGKILL');throw new Error('fixture cleanup timed out')}if(result.code!==0)throw new Error('fixture failed: '+stderr);
 }
})().catch(error=>{console.error(error);process.exitCode=1});
