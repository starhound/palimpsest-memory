const assert=require('node:assert/strict');
const {chromium}=require('playwright');
const {startFixture}=require('./records-review-browser-fixture.cjs');
const {navigate}=require('./workspace-navigation.cjs');

(async()=>{
  const fixture=await startFixture();let browser;
  try{
    browser=await chromium.launch({headless:true,args:['--no-sandbox'],...(process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE?{executablePath:process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE}:{})});
    const page=await browser.newPage({viewport:{width:1440,height:980}}),errors=[];page.setDefaultTimeout(8000);page.on('pageerror',error=>errors.push(error.message));
    await page.route('**/api/search',route=>{
      const query=route.request().postDataJSON()?.query;
      if(query==='Cedar')return route.fulfill({status:200,contentType:'application/json',body:JSON.stringify({results:[
        {id:'exact-active',content:'Returned current statement',status:'active',provenance_status:'verified',stale_status:'current',conflict_status:'none'},
        {id:'exact-unknown',content:'Returned legacy statement',provenance_status:'<img src=x onerror=alert(1)>',conflict_status:null},
      ]})});
      if(query==='Denied')return route.fulfill({status:403,contentType:'application/json',body:'{"error":"scope refused"}'});
      return route.fulfill({status:503,contentType:'application/json',body:'{"error":"temporary unavailable"}'});
    });
    await page.goto(fixture.url);await page.getByLabel('Local login code').fill('synthetic-records-workflows');await page.getByRole('button',{name:'Unlock dashboard'}).click();await page.getByRole('heading',{name:/Engine overview:/}).waitFor();
    await navigate(page,'Search');const query=page.getByLabel('Search evidence');await query.fill('Cedar');await page.getByRole('button',{name:'Run search'}).click();
    const rows=page.locator('[data-search-result]');await page.getByText(/Lifecycle labels below were returned with the successful “Cedar” search/).waitFor();await rows.nth(0).getByText('Active record',{exact:true}).waitFor();await rows.nth(0).getByText('Evidence bound',{exact:true}).waitFor();await rows.nth(0).getByText('Current policy label',{exact:true}).waitFor();await rows.nth(0).getByText('No recorded conflict',{exact:true}).waitFor();
    await rows.nth(1).getByText('Record state unknown',{exact:true}).waitFor();await rows.nth(1).getByText('Provenance unknown',{exact:true}).waitFor();await rows.nth(1).getByText('Freshness unknown',{exact:true}).waitFor();assert.equal(await rows.nth(1).locator('.lifecycle-badge[data-facet=conflict_status][data-state=none]').count(),1);assert.equal(await rows.nth(1).locator('img').count(),0,'unsupported returned values never become markup');
    await page.setViewportSize({width:390,height:844});assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),'mobile lifecycle fields fit the viewport');
    await rows.nth(0).focus();await page.keyboard.press('ArrowDown');assert.equal(await rows.nth(1).getAttribute('aria-current'),'true','keyboard result navigation preserves lifecycle labels on the selected exact row');
    await query.fill('Refresh attempt');await page.getByRole('button',{name:'Run search'}).click();await page.locator('.retained-search-status').waitFor();assert((await rows.nth(0).locator('.search-result-lifecycle').getAttribute('aria-label')).includes('for Cedar'),'retained labels stay bound to their producing query');assert.equal(await rows.nth(0).locator('.lifecycle-badge[data-facet=stale_status][data-state=current]').count(),1);
    await query.fill('Denied');await page.getByRole('button',{name:'Run search'}).click();await page.waitForFunction(()=>document.querySelectorAll('[data-search-result]').length===0,'permission loss clears protected search rows');
    assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth));assert.deepEqual(errors,[]);console.log('PASS #737 returned lifecycle labels: reported, missing, explicit null and unsupported states; retained query on refresh failure, permission-loss clearing, desktop/mobile');
  }finally{await browser?.close();await new Promise(resolve=>fixture.server.close(resolve))}
})().catch(error=>{console.error(error.stack);process.exitCode=1});
