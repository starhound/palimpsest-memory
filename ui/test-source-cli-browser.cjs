const assert=require('node:assert/strict');
const fs=require('node:fs');
const http=require('node:http');
const os=require('node:os');
const path=require('node:path');
const {execFileSync}=require('node:child_process');
const {chromium}=require('playwright');

const ui=__dirname;
const repo=path.resolve(ui,'..');
const adapters=path.join(repo,'adapters');
const buildDir=fs.mkdtempSync(path.join(os.tmpdir(),'palimpsest-cli-helper-ui-'));
const overview={health:{status:'ok',active_facts:0,namespace:'fixture',workspace:'cli-helper',version:'fixture',commit:'fixture',integrity_check:'ok',entities:0,episodes:0},inventory:{total_active:0,by_category:{},by_provenance:{},by_visibility:{},sampled_at:'2026-11-06T12:00:00Z'},lifecycle:{counts:{active:0,all:0},provenance:{},stale:{},conflicts:{},evidence:{},candidates:{pending:0}},maintenance:{actions:[]},backend:{configured_memory_backend:'fixture',components:{}},limitations:[]};
const events=[];
let adminMode='enabled';
let helperAvailable=true;
let authSerial=0;
let responseDelayMs=0;
let fixtureNow=Date.now();
let directNext=false;
let denyNext=false;
const authById=new Map();
function providerRows(){
 const providers=['google_drive','onedrive'].map(provider=>({provider,state:'available',reason:'Connect through the local browser helper.',authorization_method:'rclone-browser-helper',scopes:['read-only'],reason:helperAvailable?'Connect through the local browser helper.':'Install the engine’s local sign-in helper to enable provider authorization.',capabilities:adminMode==='enabled'?{can_authorize:helperAvailable,can_configure:true}:{}}));
 return providers;
}
function staticFile(urlPath){
 const assetPath=urlPath==='/'?'/local_ui.html':urlPath;
 const built=path.resolve(buildDir,'.'+assetPath);
 const fallback=path.resolve(adapters,'.'+assetPath);
 for(const candidate of [built,fallback])if(candidate.startsWith(path.resolve(candidate===built?buildDir:adapters)+path.sep)&&fs.existsSync(candidate))return candidate;
 return null;
}
const server=http.createServer((req,res)=>{
 const url=new URL(req.url,'http://localhost');
 if(req.method==='POST'&&url.pathname==='/__fixture/advance'){
  let body='';req.on('data',chunk=>body+=chunk);req.on('end',()=>{const ms=Number(JSON.parse(body||'{}').milliseconds);assert(Number.isSafeInteger(ms)&&ms>=0&&ms<=600000);fixtureNow+=ms;res.writeHead(200,{'content-type':'application/json'});res.end(JSON.stringify({now:fixtureNow}))});return;
 }
 if(req.method==='POST'&&url.pathname==='/__fixture/direct'){
  directNext=true;res.writeHead(200,{'content-type':'application/json'});res.end('{"ok":true}');return;
 }
 if(req.method==='POST'&&url.pathname==='/__fixture/deny'){
  directNext=true;denyNext=true;res.writeHead(200,{'content-type':'application/json'});res.end('{"ok":true}');return;
 }
 if(req.method==='POST'&&url.pathname.startsWith('/api/')){
  let body='';req.on('data',chunk=>body+=chunk);req.on('end',()=>{
   let input={};try{input=JSON.parse(body||'{}')}catch{}
   let response={},status=200;
   if(url.pathname==='/api/login'){response={ok:true}}
   else if(url.pathname==='/api/logout')response={ok:true}
   else if(url.pathname==='/api/overview')response=overview
   else if(url.pathname==='/api/knowledge'){
    const operation=input.operation,args=input.args||{};events.push({operation,args});
    if(operation==='knowledge_status')response={status:'ready',can_manage:adminMode==='enabled',admin_provisioned:true,management_authentication:'sso',management_login_url:'/auth/login',capabilities:{can_manage:adminMode==='enabled'}};
    else if(operation==='source_accounts')response={accounts:[...authById.values()].filter(row=>row.state==='connected').map(row=>({account_id:row.account_id,provider:row.provider,label:'fixture account',identity:{state:'verified',label:'fixture account'},state:'connected',capabilities:adminMode==='enabled'?{can_browse:true}:[]})),providers:providerRows()};
    else if(operation==='source_list')response={sources:[]};
    else if(operation==='source_graph')response={nodes:[],edges:[]};
    else if(operation==='source_memory_list')response={proposals:[]};
    else if(operation==='source_authorize'){
     const authorization_id=`auth-${++authSerial}`;const provider=args.provider;const pairingLifetimeMs=authSerial===2?5000:600000;
     const record={provider,authorization_id,state:'client_authorize_required',account_id:`account-${authSerial}`,expiresAt:fixtureNow+(directNext?7000:pairingLifetimeMs),direct:directNext,denied:denyNext,polls:0};authById.set(authorization_id,record);
     if(record.denied)denyNext=false;
     if(directNext){directNext=false;response={authorization_id,provider,state:'pending',authorization_method:'microsoft-device-code',user_code:'ABCD-EFGH',verification_uri:'https://microsoft.com/devicelogin',authorization_expires_in_ms:7000,interval:1,scopes:['Files.Read','offline_access']}}
     else response={authorization_id,provider,state:'client_authorize_required',authorization_method:'rclone-browser-helper',helper_command:`python -m palimpsest.source_connect_cli --dashboard https://memory.example.test --pairing-id ${authorization_id}`,standalone_helper_command:`python palimpsest-source-connect.py --dashboard https://memory.example.test --pairing-id ${authorization_id}`,helper_download_url:provider==='onedrive'?'https://attacker.example/helper.py':'/source-connect-helper.py',pairing_code:`pair-${authSerial}-synthetic`,pairing_expires_in:Math.ceil(pairingLifetimeMs/1000),pairing_expires_in_ms:pairingLifetimeMs,interval:1,scopes:['read-only']};
     if(authSerial===3)responseDelayMs=300;
    }else if(operation==='source_authorization'){
     const record=authById.get(args.authorization_id);assert(record,'poll uses known authorization ID only');record.polls=(record.polls||0)+1;
     if(fixtureNow>=record.expiresAt){record.state='expired';response={state:'expired',provider:record.provider,authorization_id:record.authorization_id}}
     else if(record.denied){record.state='denied';response={state:'denied',provider:record.provider,authorization_id:record.authorization_id}}
     else if(record.direct){record.polls++;response={state:'pending',provider:record.provider,authorization_id:record.authorization_id,authorization_expires_in_ms:record.expiresAt-fixtureNow,interval:1,...(record.polls<=3?{provider_slowdown:true}:{})}}
     else if(record.provider==='google_drive'&&record.polls>=2){record.state='connected';response={state:'connected',provider:record.provider,account_id:record.account_id}}
     else response={state:'client_authorize_required',authorization_id:record.authorization_id,authorization_method:'rclone-browser-helper',pairing_expires_in_ms:record.expiresAt-Date.now()};
    }else{status=400;response={error:'unsupported operation'}}
   }else{status=404;response={error:'not found'}}
   const send=()=>{if(res.destroyed)return;res.writeHead(status,{'content-type':'application/json'});res.end(JSON.stringify(response))};
   if(responseDelayMs){const delay=responseDelayMs;responseDelayMs=0;setTimeout(send,delay)}else send();
  });return;
 }
 const file=staticFile(url.pathname);if(!file){res.writeHead(404);return res.end('not found')}
 const type=file.endsWith('.js')?'text/javascript':file.endsWith('.css')?'text/css':file.endsWith('.woff2')?'font/woff2':file.endsWith('.svg')?'image/svg+xml':file.endsWith('.png')?'image/png':'text/html';res.writeHead(200,{'content-type':type});res.end(fs.readFileSync(file));
});
async function main(){
 execFileSync('npm',['run','build'],{cwd:ui,env:{...process.env,UI_BUILD_DIR:buildDir},stdio:'inherit'});
 await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
 let browser;
 try{
  browser=await chromium.launch({headless:true,args:['--no-sandbox',...(process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE?['--disable-dev-shm-usage']:[])],...(process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE?{executablePath:process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE}:{})});
  const context=await browser.newContext({viewport:{width:1440,height:1000}});await context.grantPermissions(['clipboard-read','clipboard-write']);
  const page=await context.newPage();page.setDefaultTimeout(8000);const pageErrors=[];page.on('pageerror',error=>pageErrors.push(error.message));
  await page.goto(`http://127.0.0.1:${server.address().port}`);await page.getByRole('heading',{name:/Engine overview/i}).waitFor();
  await page.getByRole('button',{name:'Integrations',exact:true}).click();await page.getByText('Ready to connect',{exact:true}).first().waitFor();
  await page.getByRole('button',{name:'Connect with local helper: Google Drive'}).click();assert.equal(await page.locator('.provider-setup-form').count(),0,'default helper method must not show app-registration forms');assert.equal(await page.getByRole('button',{name:'Connect with local sign-in helper'}).isEnabled(),true);await page.getByRole('button',{name:'Connect with local sign-in helper'}).click();
  await page.getByRole('heading',{name:'Finish sign-in with the local helper'}).waitFor();const command=page.getByLabel('Local sign-in command');const commandText=await command.inputValue();assert.match(commandText,/^python palimpsest-source-connect\.py --dashboard https:\/\/memory\.example\.test --pairing-id auth-1$/);assert.equal(await page.getByRole('link',{name:'Download local sign-in helper'}).getAttribute('href'),'/source-connect-helper.py');assert.equal(await page.getByRole('link',{name:'Download local sign-in helper'}).getAttribute('download'),'palimpsest-source-connect.py');assert.doesNotMatch(commandText,/pairing-code|pair-1-synthetic/);assert.equal(await page.locator('.device-auth-card input').count(),0,'no provider token or app-registration entry is requested');assert.equal(await page.getByText('pair-1-synthetic',{exact:true}).count(),1);assert.equal(await page.getByText(/not a provider token/).count(),1);
  await page.getByRole('button',{name:'Copy helper command'}).click();assert.equal(await page.evaluate(()=>navigator.clipboard.readText()),commandText);await page.getByText('Local sign-in command copied.',{exact:true}).waitFor();
  const copyCode=page.getByRole('button',{name:'Copy one-time pairing code'});await copyCode.focus();await page.keyboard.press('Enter');assert.equal(await page.evaluate(()=>navigator.clipboard.readText()),'pair-1-synthetic');await page.getByText('One-time pairing code copied.',{exact:true}).waitFor();
  await page.evaluate(()=>Object.defineProperty(navigator,'clipboard',{configurable:true,value:{writeText:async()=>{throw new Error('clipboard denied')}}}));await copyCode.click();await page.getByText('Clipboard access is unavailable. Select the displayed value and copy it manually.',{exact:true}).waitFor();
  await page.getByRole('region',{name:/review account identity/}).waitFor();await page.getByRole('checkbox',{name:'I confirm this provider identity for a new authorization session'}).check();await page.getByRole('button',{name:'Continue with this identity',exact:true}).click();
  await page.getByRole('heading',{name:'Select sources'}).waitFor({timeout:10000});assert(events.some(row=>row.operation==='source_authorization'&&row.args.authorization_id==='auth-1'));assert(!events.some(row=>row.operation==='source_authorize'&&('pairing_code'in row.args||'helper_command'in row.args)),'browser never sends pairing code/helper command back to server');
  await page.getByRole('button',{name:'Connect with local helper: Microsoft OneDrive'}).click();assert.equal(await page.locator('.provider-setup-form').count(),0,'advanced app registration is hidden by default for the helper path');await page.getByRole('button',{name:'Advanced: use existing Microsoft client'}).click();await page.getByRole('heading',{name:'Set up Microsoft OneDrive'}).waitFor();await page.getByRole('button',{name:'Cancel setup edits'}).click();await page.setViewportSize({width:390,height:844});await page.clock.install({time:new Date()});await page.getByRole('button',{name:'Connect with local sign-in helper'}).click();await page.getByRole('heading',{name:'Finish sign-in with the local helper'}).waitFor();assert.equal(await page.getByRole('link',{name:'Download local sign-in helper'}).count(),0,'untrusted backend URLs are never rendered as helper downloads');const expiry=page.getByTestId('pairing-expiry');await expiry.waitFor();const initialRemaining=Number(await expiry.getAttribute('data-remaining-seconds'));assert(initialRemaining>0&&initialRemaining<=5,`initial countdown must use the engine's short fixture deadline (${initialRemaining})`);await page.evaluate(async()=>fetch('/__fixture/advance',{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify({milliseconds:2000})}));await page.clock.fastForward(2000);const afterVisibleWait=Number(await expiry.getAttribute('data-remaining-seconds'));assert(afterVisibleWait<initialRemaining,'engine-provided countdown decreases using deterministic browser time');const background=await context.newPage();await background.goto('about:blank');await background.bringToFront();await page.evaluate(async()=>fetch('/__fixture/advance',{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify({milliseconds:4000})}));await page.clock.fastForward(4000);await page.bringToFront();await page.getByText('Local sign-in expired. The previous pairing code is no longer usable.',{exact:true}).waitFor();assert(events.some(row=>row.operation==='source_authorization'&&row.args.authorization_id==='auth-2'));await background.close();
  // Expiry requires a new, distinct pairing attempt; the retry action disables while the request is in flight.
  const retry=page.getByRole('button',{name:'Start a new sign-in'});await retry.click();const starting=page.getByRole('button',{name:'Starting new sign-in…'});await starting.waitFor();assert.equal(await starting.isDisabled(),true);await page.getByText('pair-3-synthetic',{exact:true}).waitFor();assert.equal(authSerial,3);const pollsBeforeProviderChange=events.filter(row=>row.operation==='source_authorization'&&row.args.authorization_id==='auth-3').length;await page.getByRole('button',{name:'Connect with local helper: Microsoft OneDrive'}).click();await page.getByRole('heading',{name:/Microsoft OneDrive authorization/}).waitFor();await page.clock.fastForward(1200);assert.equal(events.filter(row=>row.operation==='source_authorization'&&row.args.authorization_id==='auth-3').length,pollsBeforeProviderChange,'changing provider cleans up the previous polling timer');assert.equal(await page.getByRole('heading',{name:'Finish sign-in with the local helper'}).count(),0);await page.getByRole('button',{name:'Connect another account or reconnect: Google Drive'}).click();await page.getByText('pair-4-synthetic',{exact:true}).waitFor();const pollsBeforeBack=events.filter(row=>row.operation==='source_authorization'&&row.args.authorization_id==='auth-4').length;await page.getByRole('button',{name:'Back to integrations'}).click();await page.clock.fastForward(1200);assert.equal(events.filter(row=>row.operation==='source_authorization'&&row.args.authorization_id==='auth-4').length,pollsBeforeBack,'leaving integrations cleans up the polling timer');assert.equal(await page.getByRole('heading',{name:'Finish sign-in with the local helper'}).count(),0);
  assert.deepEqual(pageErrors,[]);
  await context.close();
  // A direct Microsoft device-code flow uses server-reported time and preserves
  // the provider's existing slowdown decision without another authorization call.
  const directContext=await browser.newContext({viewport:{width:390,height:844}});await directContext.grantPermissions(['clipboard-read','clipboard-write']);const direct=await directContext.newPage();direct.setDefaultTimeout(8000);await direct.clock.install({time:new Date()});await direct.goto(`http://127.0.0.1:${server.address().port}`);await direct.getByRole('heading',{name:/Engine overview/i}).waitFor();await direct.locator('.mobile-more>summary').click();await direct.getByRole('button',{name:'Integrations',exact:true}).click();await direct.evaluate(async()=>fetch('/__fixture/direct',{method:'POST'}));await direct.getByRole('button',{name:'Connect with local helper: Microsoft OneDrive'}).click();await direct.getByRole('button',{name:'Connect with local sign-in helper'}).click();await direct.getByText('ABCD-EFGH',{exact:true}).waitFor();const directExpiry=direct.getByTestId('authorization-expiry');await directExpiry.waitFor();assert.equal(Number(await directExpiry.getAttribute('data-remaining-seconds')),7);await direct.getByRole('button',{name:'Copy one-time code'}).focus();await direct.keyboard.press('Enter');assert.equal(await direct.evaluate(()=>navigator.clipboard.readText()),'ABCD-EFGH');await direct.getByText('One-time code copied.',{exact:true}).waitFor();const slowPoll=direct.waitForResponse(response=>response.url().includes('/api/knowledge')&&response.request().postData()?.includes('source_authorization'));await direct.clock.fastForward(1000);await slowPoll;await direct.getByText('Microsoft asked the engine to slow status checks.',{exact:false}).first().waitFor();const directPolls=events.filter(row=>row.operation==='source_authorization'&&row.args.authorization_id==='auth-5').length;assert(directPolls>=1);await direct.evaluate(async()=>fetch('/__fixture/advance',{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify({milliseconds:7000})}));await direct.clock.fastForward(7000);await direct.getByText('Provider sign-in expired. The previous code is no longer usable.',{exact:true}).waitFor();assert.equal(await direct.getByText('ABCD-EFGH',{exact:true}).count(),0,'expired one-time code is removed from the rendered flow');assert.equal(await direct.getByRole('button',{name:'Start a new sign-in'}).isEnabled(),true);
  await direct.evaluate(async()=>fetch('/__fixture/deny',{method:'POST'}));await direct.getByRole('button',{name:'Start a new sign-in'}).click();await direct.getByText('ABCD-EFGH',{exact:true}).waitFor();await direct.clock.fastForward(1000);await direct.getByText('Provider sign-in denied. The previous code is no longer usable.',{exact:true}).waitFor();assert.equal(await direct.getByText('ABCD-EFGH',{exact:true}).count(),0,'denied one-time code is removed and requires explicit retry');assert.equal(await direct.getByRole('button',{name:'Start a new sign-in'}).isEnabled(),true);await directContext.close();
  // A read-only SSO session keeps provider authorization locked even though metadata exists.
  adminMode='locked';const readonly=await browser.newPage();readonly.setDefaultTimeout(8000);await readonly.goto(`http://127.0.0.1:${server.address().port}`);await readonly.getByRole('heading',{name:/Engine overview/i}).waitFor();await readonly.getByRole('button',{name:'Integrations',exact:true}).click();await readonly.getByRole('link',{name:'Sign in with SSO to manage sources'}).waitFor();assert.equal(await readonly.locator('.provider-connect-action button').count(),0,'read-only session cannot start helper authorization');assert.equal(events.filter(row=>row.operation==='source_authorize').length,6);await readonly.close();
  authById.clear();authSerial=0;adminMode='enabled';helperAvailable=false;const missingHelper=await browser.newPage();missingHelper.setDefaultTimeout(8000);await missingHelper.goto(`http://127.0.0.1:${server.address().port}`);await missingHelper.getByRole('heading',{name:/Engine overview/i}).waitFor();await missingHelper.getByRole('button',{name:'Integrations',exact:true}).click();await missingHelper.getByText('Local helper unavailable',{exact:true}).first().waitFor();await missingHelper.getByRole('button',{name:'Check local helper: Google Drive'}).click();await missingHelper.getByText('Local sign-in helper unavailable.',{exact:true}).waitFor();assert.equal(await missingHelper.locator('.provider-setup-form').count(),0,'missing helper must not fall back to Google app-registration setup');await missingHelper.getByRole('button',{name:/Back to integrations/}).click();await missingHelper.getByRole('button',{name:'Check local helper: Microsoft OneDrive'}).click();await missingHelper.getByText('Local sign-in helper unavailable.',{exact:true}).waitFor();assert.equal(await missingHelper.locator('.provider-setup-form').count(),0,'missing helper must not fall back to Microsoft app registration');assert.equal(events.filter(row=>row.operation==='source_authorize').length,6,'missing-helper status never starts provider authorization');await missingHelper.close();
  console.log('PASS local helper command and pairing copies, connected/expired polling, fresh pairing, explicit optional app setup, SSO management lock, and missing-helper guidance; synthetic browser fixture only');
 }finally{if(browser)await browser.close();server.close();fs.rmSync(buildDir,{recursive:true,force:true})}
}
main().catch(error=>{console.error(error.stack||error.message);process.exitCode=1});
