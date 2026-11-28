const {chromium}=require('playwright');
const assert=require('node:assert/strict');
const http=require('node:http'),fs=require('node:fs'),path=require('node:path');
const site=path.resolve(__dirname,'../adapters');
const overview={health:{status:'ok',version:'0.14.7',namespace:'test-space',workspace:'default',database_identity:'test-db'},inventory:{total_active:0,by_category:{},by_provenance:{},by_creation_month:{},sampled_at:'2026-11-13T12:00:00Z'},lifecycle:{counts:{},provenance:{},stale:{},conflicts:{}},maintenance:{actions:[]},backend:{}};
let signedIn=true, mutatingCalls=0;const apiCalls=[];
const server=http.createServer((req,res)=>{
 const url=new URL(req.url,'http://localhost');
 if(req.method!=='POST'){
  if(url.pathname==='/auth/config'){res.writeHead(200,{'Content-Type':'application/json'});return res.end(JSON.stringify({sso:false}))}
  const file=path.join(site,url.pathname==='/'?'local_ui.html':url.pathname);
  if(!file.startsWith(site)||!fs.existsSync(file)){res.writeHead(404);return res.end()}
  res.setHeader('Content-Type',file.endsWith('.js')?'text/javascript':file.endsWith('.css')?'text/css':'text/html');return res.end(fs.readFileSync(file));
 }
 let raw='';req.on('data',chunk=>raw+=chunk);req.on('end',()=>{
  const reply=(status,data)=>{res.writeHead(status,{'Content-Type':'application/json'});res.end(JSON.stringify(data))};
  if(url.pathname.startsWith('/api/'))apiCalls.push(url.pathname);
  if(url.pathname==='/api/logout'){signedIn=false;return reply(200,{ok:true})}
  if(!signedIn)return reply(401,{error:'Sign in required'});
  if(url.pathname==='/api/overview')return reply(200,overview);
  if(url.pathname==='/api/memories'||url.pathname==='/api/search')return reply(200,{items:[],results:[],page:1,pages:0,total:0});
  if(url.pathname.startsWith('/api/'))mutatingCalls++;
  return reply(200,{});
 });
});
(async()=>{
 await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));let browser;
 try{
  browser=await chromium.launch({headless:true,args:['--no-sandbox']});
  const page=await browser.newPage({viewport:{width:1280,height:950}});page.setDefaultTimeout(7000);
  const errors=[];page.on('pageerror',error=>errors.push(error.message));
  const origin='http://127.0.0.1:'+server.address().port;await page.goto(origin);
  await page.getByRole('heading',{name:/Engine overview:/}).waitFor();
  await page.evaluate(()=>sessionStorage.clear());await page.reload();await page.getByRole('heading',{name:/Engine overview:/}).waitFor();
  const callsBeforeManager=apiCalls.length;await page.getByRole('button',{name:/Manage pinned destinations/}).click();
  let manager=page.locator('.pinned-destinations-page');await manager.waitFor();await page.getByRole('heading',{name:'Pinned destinations'}).waitFor();assert.equal(new URL(page.url()).hash,'#/overview','opening the manager keeps the canonical destination');assert(await page.locator('.view[hidden]').count(),'the parent view stays mounted but hidden while managing pins');assert.equal(apiCalls.length,callsBeforeManager,'opening the manager does not refetch the current view');
  const waitForPinOrder=async expected=>page.waitForFunction(slugs=>JSON.stringify([...document.querySelectorAll('.pinned-destination-list > li')].map(row=>row.dataset.pinnedSlug))===JSON.stringify(slugs),expected,{timeout:7000});
  const waitForFocus=async label=>{try{await page.waitForFunction(value=>document.activeElement?.getAttribute('aria-label')===value,label,{timeout:7000})}catch(error){throw new Error(`${error.message}; expected focus on ${label}, actual ${await page.evaluate(()=>document.activeElement?.getAttribute('aria-label'))}`)}};
  await manager.getByRole('button',{name:'Pin another view'}).click();await manager.getByLabel('Choose a workspace destination').selectOption('overview');await manager.getByRole('button',{name:'Add pinned destination'}).click();await waitForPinOrder(['overview']);await waitForFocus('Unpin Overview');
  await manager.getByRole('button',{name:'Pin another view'}).click();await manager.getByLabel('Choose a workspace destination').selectOption('search');await manager.getByRole('button',{name:'Add pinned destination'}).click();await waitForPinOrder(['overview','search']);await waitForFocus('Unpin Search');
  await manager.getByRole('button',{name:'Pin another view'}).click();await manager.getByLabel('Choose a workspace destination').selectOption('library');await manager.getByRole('button',{name:'Add pinned destination'}).click();await waitForPinOrder(['overview','search','library']);await waitForFocus('Unpin Library');
  assert.deepEqual(await page.evaluate(()=>JSON.parse(sessionStorage.getItem('palimpsest:pinned-destinations:v1'))),['overview','search','library']);
  if(process.env.PALIMPSEST_UI_EVIDENCE_DIR){fs.mkdirSync(process.env.PALIMPSEST_UI_EVIDENCE_DIR,{recursive:true});await manager.getByRole('button',{name:'Unpin Overview'}).focus();await page.locator('.shell').screenshot({path:path.join(process.env.PALIMPSEST_UI_EVIDENCE_DIR,'pinned-manager-desktop.png'),animations:'disabled'});}
  assert.equal(await page.locator('.sidebar .pinned-sidebar-nav button').count(),3);
  const beforeUrl=page.url(),beforeCalls=mutatingCalls;
  const moveUp=manager.getByRole('button',{name:'Move Search up'});await moveUp.focus();await waitForFocus('Move Search up');await page.keyboard.press('Enter');
  await waitForPinOrder(['search','overview','library']);
  assert.deepEqual(await page.evaluate(()=>JSON.parse(sessionStorage.getItem('palimpsest:pinned-destinations:v1'))),['search','overview','library']);
  assert.equal(page.url(),beforeUrl,'reordering does not navigate or modify URL');assert.equal(mutatingCalls,beforeCalls,'reordering makes no API call');await page.waitForFunction(()=>document.activeElement?.getAttribute('aria-label')==='Unpin Search');assert.match(await manager.getByRole('status').innerText(),/Search moved to 1 of 3/,'movement announces the new position');
  await manager.getByRole('button',{name:'Unpin Overview'}).click();await waitForPinOrder(['search','library']);await waitForFocus('Unpin Library');
  assert.deepEqual(await page.evaluate(()=>JSON.parse(sessionStorage.getItem('palimpsest:pinned-destinations:v1'))),['search','library']);assert.equal(new URL(page.url()).hash,'#/overview','removing the active view pin leaves it open');
  await page.getByRole('button',{name:/Return to current view/}).click();await page.getByRole('heading',{name:/Engine overview:/}).waitFor();
  await page.locator('.pinned-sidebar-nav').getByRole('button',{name:'Search',exact:true}).click();
  await page.getByRole('heading',{name:/Find context with a source/}).waitFor();assert.equal(new URL(page.url()).hash,'#/search');
  await page.getByRole('button',{name:/Manage pinned destinations/}).click();manager=page.locator('.pinned-destinations-page');
  await manager.getByRole('button',{name:'Unpin Search'}).click();await waitForPinOrder(['library']);await waitForFocus('Unpin Library');
  assert.equal(new URL(page.url()).hash,'#/search','unpinning the active destination retains the current view');
  await page.getByRole('button',{name:/Return to current view/}).click();await page.getByRole('heading',{name:/Find context with a source/}).waitFor();
  assert.deepEqual(await page.evaluate(()=>JSON.parse(sessionStorage.getItem('palimpsest:pinned-destinations:v1'))),['library']);
  await page.setViewportSize({width:390,height:844});await page.reload();await page.getByRole('heading',{name:/Find context with a source/}).waitFor();
  const more=page.getByLabel('More workspace sections',{exact:true});await more.click();
  const mobilePins=page.locator('.mobile-pinned-menu');assert.equal(await mobilePins.getByRole('button').count(),1);
  await mobilePins.getByRole('button',{name:'Library',exact:true}).click();
  await page.getByRole('heading',{name:/Memory library:/}).waitFor();assert.equal(new URL(page.url()).hash,'#/library');
  await more.click();await page.getByRole('button',{name:/Manage pinned destinations/}).click();manager=page.locator('.pinned-destinations-page');
  const bounds=await manager.boundingBox();assert(bounds.width<=390&&bounds.x>=0,'mobile manager uses the full workspace width');assert(await page.getByRole('heading',{name:'Pinned destinations'}).isVisible());assert(await page.locator('.view[hidden]').count(),'mobile current view remains mounted and hidden');
  const mobileLabels={overview:'Overview',search:'Search',atlas:'Memory space',review:'Review inbox',projects:'Projects'};const mobileOrder=['library'];for(const slug of ['overview','search','atlas','review','projects']){await manager.getByRole('button',{name:'Pin another view'}).click();await manager.getByLabel('Choose a workspace destination').selectOption(slug);await manager.getByRole('button',{name:'Add pinned destination'}).click();mobileOrder.push(slug);await waitForPinOrder(mobileOrder);await waitForFocus(`Unpin ${mobileLabels[slug]}`)}
  assert.match(await manager.getByRole('heading',{name:/Pinned this session/}).innerText(),/6 \/ 6/);assert(await manager.getByRole('button',{name:'Pin another view'}).isDisabled());await manager.locator('.pinned-limit-note').getByText(/Six views are pinned/).waitFor();
  if(process.env.PALIMPSEST_UI_EVIDENCE_DIR){fs.mkdirSync(process.env.PALIMPSEST_UI_EVIDENCE_DIR,{recursive:true});const focused=manager.getByRole('button',{name:'Unpin Library'});await focused.focus();assert.equal(await focused.evaluate(node=>node===document.activeElement),true,'mobile evidence retains focus on a manager action');await page.locator('.shell').screenshot({path:path.join(process.env.PALIMPSEST_UI_EVIDENCE_DIR,'pinned-manager-mobile.png'),animations:'disabled'});}
  const touchSizes=await manager.locator('button,select').evaluateAll(nodes=>nodes.map(node=>{const r=node.getBoundingClientRect();return [r.width,r.height]}));assert(touchSizes.every(([w,h])=>w>=44&&h>=44),'mobile actions meet 44px touch target');
  await page.getByLabel('Account and session controls').click();await page.getByRole('button',{name:'Sign out',exact:true}).click();await page.getByRole('heading',{name:'Welcome to Palimpsest'}).waitFor();
  assert.equal(await page.evaluate(()=>sessionStorage.getItem('palimpsest:pinned-destinations:v1')),null,'sign-out clears session pins');
  assert.deepEqual(errors,[]);console.log('PASS #663 full-workspace desktop/mobile pin manager, retained hidden parent, allowlisted session data, keyboard order announcement, unchanged navigation/API calls, active-view unpin, 44px touch targets and sign-out clearing');
 }finally{await browser?.close();await new Promise(resolve=>server.close(resolve))}
})().catch(error=>{console.error(error.stack);process.exitCode=1});
