const {chromium}=require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const http=require('node:http'), fs=require('node:fs'), path=require('node:path');
const assert=require('node:assert/strict');
const server=http.createServer((req,res)=>{
  const files={'/':'index.html','/app.mjs':'app.mjs','/graph.mjs':'graph.mjs','/style.css':'style.css'};
  const name=files[req.url];
  if(!name){res.writeHead(404);res.end();return;}
  const file=path.join(__dirname,name);
  if(!fs.existsSync(file)){res.writeHead(404);res.end();return;}
  res.setHeader('Content-Type',name.endsWith('mjs')?'text/javascript':name.endsWith('css')?'text/css':'text/html');
  res.end(fs.readFileSync(file));
});
(async()=>{
  await new Promise(r=>server.listen(0,'127.0.0.1',r));
  let browser;
  try{
    browser=await chromium.launch({headless:true,executablePath:process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE});
    const page=await browser.newPage(); const errors=[],requests=[];
    page.on('pageerror',e=>errors.push(e.message));
    page.on('request',r=>requests.push(r.url()));
    await page.goto(`http://127.0.0.1:${server.address().port}/`);
    await page.getByRole('heading',{name:'Memory constellation'}).waitFor();
    assert.equal(await page.locator('svg .node').count(),10);
    assert.equal(await page.locator('svg .edge').count(),8);
    await page.getByRole('button',{name:'Inspect Prefer quiet mornings'}).click();
    assert.match(await page.locator('#detail').innerText(),/Synthetic turn A/);
    const before=await page.locator('#scene').getAttribute('transform');
    await page.getByRole('button',{name:'Zoom in'}).click();
    assert.notEqual(await page.locator('#scene').getAttribute('transform'),before);
    await page.getByRole('button',{name:'Pan right'}).click();
    await page.getByRole('button',{name:'Play illustrative pulses'}).click();
    assert.equal(await page.locator('#map').getAttribute('data-playing'),'true');
    await page.getByRole('button',{name:'Pause illustrative pulses'}).click();
    assert.equal(await page.locator('#map').getAttribute('data-playing'),'false');
    await page.emulateMedia({reducedMotion:'reduce'});
    await page.getByRole('button',{name:'Play illustrative pulses'}).click();
    assert.equal(await page.locator('#map').getAttribute('data-playing'),'false');
    await page.getByRole('button',{name:'Inspect Review plans on Friday'}).focus();
    await page.keyboard.press('Enter');
    assert.match(await page.locator('#detail').innerText(),/Synthetic turn B/);
    for(const [name,width,height] of [['desktop',1440,1000],['mobile',390,844]]){
      await page.setViewportSize({width,height});
      assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth));
      await page.screenshot({path:path.join(__dirname,`${name}.png`),fullPage:true});
    }
    assert.deepEqual(errors,[]);
    assert.ok(requests.every(u=>u.startsWith(`http://127.0.0.1:${server.address().port}/`)));
    console.log(JSON.stringify({result:'PASS',nodes:10,edges:8,viewports:[1440,390],externalRequests:0,scope:'synthetic fixture, not live API/auth/client acceptance'}));
  }finally{if(browser)await browser.close();await new Promise(r=>server.close(r));}
})().catch(e=>{console.error(e);process.exitCode=1;});
