const assert=require('node:assert/strict');
const {chromium}=require('playwright');
const fs=require('node:fs'),path=require('node:path');
const {startFixture}=require('./records-review-browser-fixture.cjs');

async function navigate(page,name){
  const button=page.getByRole('button',{name,exact:true});
  if(!await button.isVisible())await page.getByLabel('More workspace sections',{exact:true}).click();
  await button.click();
}

(async()=>{
  const fixture=await startFixture();let browser;
  try{
    browser=await chromium.launch({headless:true,args:['--no-sandbox'],...(process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE?{executablePath:process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE}:{})});
    const page=await browser.newPage({viewport:{width:1440,height:980}}),errors=[];
    page.setDefaultTimeout(8000);page.on('pageerror',error=>errors.push(error.message));
    await page.goto(fixture.url);
    await page.getByLabel('Local login code').waitFor();
    await page.getByLabel('Local login code').fill('synthetic-records-workflows');
    await page.getByRole('button',{name:'Unlock dashboard'}).click();
    await page.getByRole('heading',{name:/Engine overview:/}).waitFor();await page.waitForFunction(()=>document.title==='Overview · Palimpsest');

    await navigate(page,'All memories');
    const textHelp=page.getByRole('region',{name:'How text matching works'});await textHelp.getByText('Case-insensitive literal substring',{exact:true}).waitFor();await textHelp.getByText('AND is not an operator',{exact:false}).waitFor();await textHelp.getByText('Empty or whitespace-only text adds no text filter.',{exact:false}).waitFor();await page.screenshot({path:'/tmp/ux3-741-library-filter-help-desktop.png',fullPage:true,animations:'disabled'});await page.setViewportSize({width:390,height:844});assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),'library filter semantics remain readable without horizontal overflow on mobile');await page.screenshot({path:'/tmp/ux3-741-library-filter-help-mobile.png',fullPage:true,animations:'disabled'});await page.setViewportSize({width:1440,height:980});
    await page.getByText('3 active records',{exact:true}).waitFor();await page.waitForFunction(()=>document.title==='Library · Palimpsest');const densityGroup=page.getByRole('group',{name:'Reading density'}),comfortableDensity=densityGroup.getByRole('button',{name:'Comfortable',exact:true}),compactDensity=densityGroup.getByRole('button',{name:'Compact',exact:true}),thirdLibraryRow=page.locator('.library-record').nth(2),anchorLibraryRow=page.locator('.library-record').nth(1);assert.equal(await comfortableDensity.getAttribute('aria-pressed'),'true','Comfortable is the default');assert.equal(await thirdLibraryRow.locator('.library-record-content').evaluate(node=>getComputedStyle(node).fontSize),'14px');await thirdLibraryRow.getByRole('button',{name:'Show full record',exact:true}).click();assert(await thirdLibraryRow.locator('.library-record-content').evaluate(node=>node.classList.contains('expanded')),'the long row can be expanded before density changes');const expandedStatement=await thirdLibraryRow.locator('.library-record-content').innerText();assert(expandedStatement.length>420);await page.evaluate(()=>document.body.style.paddingBottom='1000px');await thirdLibraryRow.scrollIntoViewIfNeeded();await page.evaluate(()=>window.scrollBy(0,document.querySelectorAll('.library-record')[2].getBoundingClientRect().top-140));const anchorTop=await anchorLibraryRow.evaluate(node=>node.getBoundingClientRect().top);const requestsBeforeDensity=fixture.state.requests.length;await page.evaluate(()=>document.querySelector('.library-density-choices button:nth-child(2)').click());await page.waitForFunction(()=>document.querySelector('#workspace-main')?.dataset.density==='compact');if(process.env.PALIMPSEST_UI_EVIDENCE_DIR){fs.mkdirSync(process.env.PALIMPSEST_UI_EVIDENCE_DIR,{recursive:true});await page.screenshot({path:path.join(process.env.PALIMPSEST_UI_EVIDENCE_DIR,'library-density-compact-desktop.png'),fullPage:true,animations:'disabled'})}const anchorAfter=await anchorLibraryRow.evaluate(node=>node.getBoundingClientRect().top);assert(Math.abs(anchorAfter-anchorTop)<1,`the first visible record stays at the same viewport position when density changes: ${anchorTop} -> ${anchorAfter}`);assert.equal(await thirdLibraryRow.locator('.library-record-content').innerText(),expandedStatement,'compact density retains the expanded full statement');assert(await thirdLibraryRow.locator('.library-record-content').evaluate(node=>node.classList.contains('expanded')));assert.equal(await thirdLibraryRow.locator('.library-record-content').evaluate(node=>getComputedStyle(node).fontSize),'14px','compact rows preserve text size');assert.equal(await thirdLibraryRow.locator('.library-record-actions button').evaluate(node=>node.getBoundingClientRect().height>=44),true,'compact controls keep a 44px target');assert.equal(fixture.state.requests.length,requestsBeforeDensity,'density changes send no engine request');await page.evaluate(()=>document.querySelector('.library-density-reset').click());await page.waitForFunction(()=>document.querySelector('#workspace-main')?.dataset.density==='comfortable');await page.evaluate(()=>{window.scrollTo(0,0);document.body.style.removeProperty('padding-bottom')});await compactDensity.focus();await page.keyboard.press('Enter');await page.waitForFunction(()=>document.querySelector('#workspace-main')?.dataset.density==='compact');assert(await compactDensity.evaluate(node=>node.matches(':focus-visible')),'density can change by keyboard with visible focus');await page.keyboard.press('Tab');assert(await page.getByRole('button',{name:'Reset density',exact:true}).evaluate(node=>node.matches(':focus-visible')),'reset remains keyboard reachable with visible focus');await page.keyboard.press('Enter');await page.waitForFunction(()=>document.querySelector('#workspace-main')?.dataset.density==='comfortable');
    await page.getByRole('button',{name:'Inspect memory record-1'}).click();
    let dialog=page.getByRole('dialog');await dialog.getByText('Record 1 of 3',{exact:true}).waitFor();assert.equal(await page.title(),'Library · Palimpsest');assert.doesNotMatch(await page.title(),/record-1|Release rollback/i);
    const previous=dialog.getByRole('button',{name:'Previous record',exact:true}),next=dialog.getByRole('button',{name:'Next record',exact:true});
    assert.equal(await previous.isDisabled(),true);assert.equal(await next.isDisabled(),false);
    await next.click();await dialog.locator('.memory-inspector-id').filter({hasText:'record-2'}).waitFor();await dialog.getByText('Record 2 of 3',{exact:true}).waitFor();
    assert.equal(await next.isDisabled(),false);assert.equal(await previous.isDisabled(),false);
    assert.equal(await next.evaluate(element=>element===document.activeElement),true,'the same sequence control retains keyboard focus as the inspected ID changes');
    await previous.click();await dialog.locator('.memory-inspector-id').filter({hasText:'record-1'}).waitFor();
    assert.deepEqual(fixture.state.memoryReads.slice(0,3),['record-1','record-2','record-1'],'library inspector follows only the current returned page order');
    await page.keyboard.press('Escape');assert.equal(await page.getByRole('dialog').count(),0);

    for(const width of [1440,390]){
      await page.setViewportSize({width,height:980});
      fixture.state.memorySectionDelays.provenance=width===390?220:420;
      fixture.state.memorySectionFailures.history=true;
      await page.getByRole('button',{name:'Inspect memory record-1'}).click();
      dialog=page.getByRole('dialog');
      await dialog.getByText('Release rollback begins after the health check.',{exact:true}).waitFor();
      await dialog.getByText('PROVENANCE · LOADING',{exact:true}).waitFor();
      const historyFailure=dialog.getByRole('alert').filter({hasText:'Correction history could not be retrieved. Record detail is still available.'});
      await historyFailure.waitFor();
      if(process.env.PALIMPSEST_UI_EVIDENCE_DIR){fs.mkdirSync(process.env.PALIMPSEST_UI_EVIDENCE_DIR,{recursive:true});await page.screenshot({path:path.join(process.env.PALIMPSEST_UI_EVIDENCE_DIR,`inspector-734-${width}-independent.png`),fullPage:true,animations:'disabled'})}
      const retryHistory=dialog.getByRole('button',{name:'Retry history',exact:true});
      const historyReads=fixture.state.memorySectionReads.filter(row=>row.id==='record-1'&&row.section==='history').length;
      for(let attempt=0;attempt<30;attempt++){
        if(await retryHistory.evaluate(element=>element===document.activeElement))break;
        await page.keyboard.press('Tab');
      }
      assert.equal(await retryHistory.evaluate(element=>element===document.activeElement),true);
      assert(await retryHistory.evaluate(element=>element.matches(':focus-visible')),'retry is keyboard reachable with visible focus');
      const isRecordHistoryRequest=request=>request.url().endsWith('/api/memory')&&request.postDataJSON()?.id==='record-1'&&request.postDataJSON()?.section==='history';
      const failedRetryRequest=page.waitForRequest(isRecordHistoryRequest);
      const failedRetryResponse=page.waitForResponse(response=>isRecordHistoryRequest(response.request())&&response.status()===503);
      await page.keyboard.press('Enter');
      const [rejectedRequest,rejectedResponse]=await Promise.all([failedRetryRequest,failedRetryResponse]);
      assert.equal(rejectedResponse.request(),rejectedRequest,'failed keyboard retry waits for its own completed 503 response');
      assert.equal(await rejectedResponse.finished(),null,'the rejected retry response body is fully received');
      await historyFailure.waitFor();await retryHistory.waitFor({state:'visible'});
      assert.equal(await retryHistory.isEnabled(),true,'failed retry has settled and remains available');
      assert.equal(fixture.state.memorySectionReads.filter(row=>row.id==='record-1'&&row.section==='history').length,historyReads+1,'history retry requests only the selected record history');
      fixture.state.memorySectionFailures.history=false;
      const successfulRetryRequest=page.waitForRequest(isRecordHistoryRequest);
      const successfulRetry=page.waitForResponse(response=>isRecordHistoryRequest(response.request())&&response.status()===200);
      await retryHistory.focus();await page.keyboard.press('Enter');
      const [acceptedRequest,acceptedResponse]=await Promise.all([successfulRetryRequest,successfulRetry]);
      assert.equal(acceptedResponse.request(),acceptedRequest,'successful keyboard retry waits for its own completed 200 response');
      assert.equal(await acceptedResponse.finished(),null,'the successful retry response body is fully received');
      await dialog.getByText('No correction events were returned.',{exact:true}).waitFor();
      await dialog.getByLabel('Search provenance fields').waitFor();
      assert(fixture.state.memorySectionReads.filter(row=>row.id==='record-1'&&['record','provenance','history'].includes(row.section)).length>=3);
      assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),'inspector remains within desktop/mobile viewport');
      await page.keyboard.press('Escape');assert.equal(await page.getByRole('dialog').count(),0);
      fixture.state.memorySectionDelays.provenance=0;

      fixture.state.memorySectionDenials.history=true;
      await page.getByRole('button',{name:'Inspect memory record-2'}).click();
      dialog=page.getByRole('dialog');
      await dialog.getByRole('heading',{name:'Record access ended',exact:true}).waitFor();
      assert.equal(await dialog.locator('.memory-inspector-id').count(),0,'denial removes the exact ID from the inspector');
      assert.equal(await dialog.getByText('The health check must pass before traffic returns.',{exact:true}).count(),0,'denial removes the protected statement');
      assert.equal(await dialog.getByText('release-7',{exact:true}).count(),0,'denial removes protected provenance too');
      if(process.env.PALIMPSEST_UI_EVIDENCE_DIR)await page.screenshot({path:path.join(process.env.PALIMPSEST_UI_EVIDENCE_DIR,`inspector-734-${width}-denied.png`),fullPage:true,animations:'disabled'});
      await dialog.getByRole('button',{name:'Return to library',exact:true}).click();
      assert.equal(await page.getByRole('dialog').count(),0,'Return to library closes the denied inspector');
      fixture.state.memorySectionDenials.history=false;
    }
    await page.setViewportSize({width:1440,height:980});

    for(const width of [1440,390]){
      await page.setViewportSize({width,height:980});
      fixture.state.memoryHistoryOverrides['record-1']={event_count:128,truncated:true,events:[
        {event_id:'evt-1',event:'correction_proposed',created_at:'2026-10-08T18:20:00Z'},
        {event_id:'evt-2',event:'record_revised',created_at:'2026-10-10T09:42:00Z'},
        {event_id:'evt-3',event:'correction_applied',created_at:'2026-10-12T14:03:00Z'},
      ]};
      await page.getByRole('button',{name:'Inspect memory record-1'}).click();
      dialog=page.getByRole('dialog');
      const boundary=dialog.locator('.memory-inspector-history-boundary');
      await boundary.getByText(/Newest returned event: correction applied · event ID evt-3 · UTC 2026-10-12T14:03:00.000Z/).waitFor();
      await boundary.getByText(/Later events were omitted; omitted count not reported\./).waitFor();
      await dialog.getByText('3 visible · 3 returned · 128 total events reported',{exact:true}).waitFor();
      assert.equal(await dialog.getByRole('button',{name:/load older|older events|next page/i}).count(),0,'truncated response does not invent an unavailable history cursor');
      assert.equal(await dialog.getByText(/28 omitted/).count(),0,'omitted count is not derived from the total and returned-array length');
      if(process.env.PALIMPSEST_UI_EVIDENCE_DIR){fs.mkdirSync(process.env.PALIMPSEST_UI_EVIDENCE_DIR,{recursive:true});await boundary.scrollIntoViewIfNeeded();await page.screenshot({path:path.join(process.env.PALIMPSEST_UI_EVIDENCE_DIR,`inspector-735-${width}-truncated.png`),fullPage:true,animations:'disabled'})}
      await page.keyboard.press('Escape');

      fixture.state.memoryHistoryOverrides['record-1']={events:[{event:'reviewed',event_id:'evt-unknown'}]};
      await page.getByRole('button',{name:'Inspect memory record-1'}).click();dialog=page.getByRole('dialog');
      await dialog.getByText('1 visible · 1 returned · total event count not reported',{exact:true}).waitFor();
      await dialog.getByText('Truncation status not reported.',{exact:true}).waitFor();
      assert.equal(await dialog.locator('.memory-inspector-history-boundary').count(),0,'missing truncation metadata is not treated as a complete or truncated history');
      await page.keyboard.press('Escape');

      fixture.state.memoryHistoryOverrides['record-1']={truncated:true,events:[{event_id:'evt-missing-boundary'}]};
      await page.getByRole('button',{name:'Inspect memory record-1'}).click();dialog=page.getByRole('dialog');
      await dialog.getByText('1 visible · 1 returned · total event count not reported',{exact:true}).waitFor();
      await dialog.locator('.memory-inspector-history-boundary').getByText(/event ID evt-missing-boundary · timestamp not reported/).waitFor();
      await dialog.locator('.memory-inspector-history-boundary').getByText(/omitted count not reported/).waitFor();
      await page.keyboard.press('Escape');

      fixture.state.memoryHistoryOverrides['record-1']={event_count:1,truncated:false,events:[{event_id:'evt-complete',event:'reviewed',created_at:'2026-10-13T01:00:00Z'}]};
      await page.getByRole('button',{name:'Inspect memory record-1'}).click();dialog=page.getByRole('dialog');
      await dialog.getByText('1 visible · 1 returned · 1 total events reported',{exact:true}).waitFor();
      await dialog.getByText('The response reports no truncation.',{exact:true}).waitFor();
      assert.equal(await dialog.locator('.memory-inspector-history-boundary').count(),0,'explicit non-truncated response has no omitted-event boundary');
      await page.keyboard.press('Escape');
      fixture.state.memoryHistoryOverrides['record-1']=null;
      assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),'history boundary states remain within desktop/mobile viewport');
    }
    await page.setViewportSize({width:1440,height:980});

    await navigate(page,'Search');await page.waitForFunction(()=>document.title==='Search · Palimpsest');
    const query=page.getByLabel('Search evidence');
    await query.fill('health check');await page.getByRole('button',{name:'Run search'}).click();
    await page.getByText('2 returned',{exact:false}).first().waitFor();
    await page.getByRole('button',{name:'Inspect record',exact:false}).first().click();
    dialog=page.getByRole('dialog');await dialog.getByText('Record 1 of 2',{exact:true}).waitFor();
    await dialog.getByRole('button',{name:'Next record',exact:true}).click();
    await dialog.locator('.memory-inspector-id').filter({hasText:'record-2'}).waitFor();await dialog.getByText('Record 2 of 2',{exact:true}).waitFor();
    await page.keyboard.press('Escape');
    await query.fill('release health');await page.getByRole('button',{name:'Run search'}).click();
    await page.getByRole('button',{name:'Inspect record',exact:false}).first().waitFor();
    const searchesBeforePicker=fixture.state.searches.length;
    await page.getByText('Recent searches in this session (2)',{exact:true}).click();
    await page.getByRole('button',{name:'health check',exact:true}).click();
    assert.equal(await query.inputValue(),'health check','selecting recent text fills the field');
    assert.equal(fixture.state.searches.length,searchesBeforePicker,'selecting a recent query does not submit it');
    await page.getByRole('button',{name:'Clear recent searches'}).click();
    assert.equal(await page.locator('.recent-searches').count(),0,'clearing recents removes the private session picker');

    await query.fill('health check');await page.getByRole('button',{name:'Run search'}).click();
    await page.getByRole('button',{name:'Filter inventory by this phrase',exact:true}).click();
    await page.getByRole('heading',{name:'From Search',exact:true}).waitFor();
    await page.getByText('Text filter from Search: health check',{exact:false}).waitFor();
    await page.getByLabel('Filter text').waitFor();assert.equal(await page.getByLabel('Filter text').inputValue(),'health check');
    assert.equal(fixture.state.memoryLists.at(-1).query,'health check','the inventory receives the exact successful query as a local filter');
    assert.equal(fixture.state.searches.filter(value=>value==='health check').length,2,'opening inventory does not rerun search');
    assert.equal(await page.locator('.library-filter-chip').filter({hasText:'Text: health check'}).count(),1,'carried phrase is labeled as an active inventory filter');const filteredRows=page.locator('.library-record'),firstCompare=filteredRows.first().getByRole('checkbox',{name:'Compare'}),secondCompare=filteredRows.nth(1).getByRole('checkbox',{name:'Compare'});await firstCompare.check();await secondCompare.check();await page.getByRole('region',{name:'Read-only record comparison'}).waitFor();const readsBeforeDensityToggle=fixture.state.requests.length;await page.getByRole('button',{name:'Compact',exact:true}).click();await page.waitForFunction(()=>document.querySelector('#workspace-main')?.dataset.density==='compact');assert.equal(await page.getByLabel('Filter text').inputValue(),'health check','density preserves the applied text filter');assert.equal(await page.locator('.library-filter-chip').filter({hasText:'Text: health check'}).count(),1,'density preserves active filter chips');assert(await filteredRows.first().getByRole('checkbox',{name:'Compare'}).isChecked());assert(await filteredRows.nth(1).getByRole('checkbox',{name:'Compare'}).isChecked());await page.getByRole('region',{name:'Read-only record comparison'}).waitFor();await page.getByRole('button',{name:'Reset density',exact:true}).click();await page.waitForFunction(()=>document.querySelector('#workspace-main')?.dataset.density==='comfortable');assert.equal(fixture.state.requests.length,readsBeforeDensityToggle,'density and reset do not fetch more records or details');

    await navigate(page,'Review inbox');
    await page.getByRole('heading',{name:/Pending review/}).waitFor();
    const groups=page.locator('.review-source-group');await groups.first().waitFor();
    assert.equal(await groups.count(),2,'complete ID binding groups together; missing identity remains a separate group');
    await groups.filter({hasText:'2 proposals in this exact source context'}).waitFor();
    await page.locator('.source-proposal-card').filter({hasText:'Run the release health check.'}).click();
    await page.locator('.review-memory-card blockquote').filter({hasText:'Run the release health check.'}).waitFor();
    assert.equal(fixture.state.requests.filter(row=>row.route==='knowledge'&&row.body.operation==='source_memory_review').length,0,'source grouping and inspection never decide a proposal');

    const support=page.locator('.support-change-card');await support.waitFor();await support.click();
    await page.getByRole('heading',{name:'Previously approved memory support changed'}).waitFor();
    await page.getByRole('button',{name:'Inspect affected memory',exact:true}).click();
    dialog=page.getByRole('dialog');await dialog.locator('.memory-inspector-id').filter({hasText:'record-2'}).waitFor();
    const writesBeforeClose=fixture.state.requests.filter(row=>['knowledge','review'].includes(row.route)&&/review|approve|reject|refresh|forget/i.test(row.body.operation||'')).length;
    await page.getByRole('button',{name:'Close memory detail'}).click();
    await page.getByRole('heading',{name:'Previously approved memory support changed'}).waitFor();
    await page.getByText('release-6',{exact:true}).waitFor();await page.getByText('release-7',{exact:true}).waitFor();
    assert.equal(await page.getByRole('button',{name:'Inspect affected memory',exact:true}).count(),1,'closing the exact memory read restores the selected support-change notice');
    const writesAfterClose=fixture.state.requests.filter(row=>['knowledge','review'].includes(row.route)&&/review|approve|reject|refresh|forget/i.test(row.body.operation||'')).length;
    assert.equal(writesAfterClose,writesBeforeClose,'inspector navigation and return do not mutate memory or refresh a source');
    assert.deepEqual(fixture.state.inspections,[]);
    const titleWritesBefore=fixture.state.requests.filter(row=>['candidate_approve','candidate_reject','source_memory_review','remember','correct','forget'].includes(row.body.operation)).length;await page.goto(fixture.url+'/#/search');await page.getByLabel('Search evidence').waitFor();await page.waitForFunction(()=>document.title==='Search · Palimpsest');await page.setViewportSize({width:390,height:844});await navigate(page,'All memories');await page.waitForFunction(()=>document.title==='Library · Palimpsest');const mobileDensity=page.getByRole('group',{name:'Reading density'}),mobileCompact=mobileDensity.getByRole('button',{name:'Compact',exact:true});assert.equal(await mobileDensity.getByRole('button',{name:'Comfortable',exact:true}).getAttribute('aria-pressed'),'true');const mobileRecord=page.locator('.library-record').first(),mobileFont=await mobileRecord.locator('.library-record-content').evaluate(node=>getComputedStyle(node).fontSize);await mobileCompact.click();await page.waitForFunction(()=>document.querySelector('#workspace-main')?.dataset.density==='compact');assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),'compact library rows fit mobile width');if(process.env.PALIMPSEST_UI_EVIDENCE_DIR){fs.mkdirSync(process.env.PALIMPSEST_UI_EVIDENCE_DIR,{recursive:true});await page.screenshot({path:path.join(process.env.PALIMPSEST_UI_EVIDENCE_DIR,'library-density-compact-mobile.png'),fullPage:true,animations:'disabled'})}assert.equal(await mobileRecord.locator('.library-record-content').evaluate(node=>getComputedStyle(node).fontSize),mobileFont,'mobile compact mode does not shrink text');assert(await mobileRecord.getByRole('button',{name:/Inspect memory/}).evaluate(node=>node.getBoundingClientRect().height>=44),'mobile record action target stays at least 44px');const projectTable=await page.evaluate(()=>{const main=document.querySelector('#workspace-main'),host=document.createElement('div');host.className='ps-page project-page';host.style.cssText='position:fixed;left:-10000px;top:0;width:330px';host.innerHTML='<div class="chart-table-scroll"><table><thead><tr><th>File</th><th>Line</th><th>Content SHA-256</th></tr></thead><tbody><tr data-project-citation><th>src/worker.js</th><td>42</td><td>abcdef123456</td></tr></tbody></table></div>';main.append(host);main.dataset.density='comfortable';const cell=host.querySelector('tbody th'),comfortable={height:cell.getBoundingClientRect().height,font:getComputedStyle(cell).fontSize};main.dataset.density='compact';const compact={height:cell.getBoundingClientRect().height,font:getComputedStyle(cell).fontSize};host.remove();return{comfortable,compact}});assert(projectTable.compact.height<projectTable.comfortable.height,'compact mode reduces project citation table row padding');assert.equal(projectTable.compact.font,projectTable.comfortable.font,'compact project table preserves text size');await page.getByRole('button',{name:'Reset density',exact:true}).click();await page.waitForFunction(()=>document.querySelector('#workspace-main')?.dataset.density==='comfortable');await navigate(page,'Search');await page.waitForFunction(()=>document.title==='Search · Palimpsest');const titleQuery=page.getByLabel('Search evidence');await titleQuery.fill('private query title canary');await page.getByRole('button',{name:'Run search'}).click();await page.locator('[data-search-result]').first().waitFor();assert.equal(await page.title(),'Search · Palimpsest');assert(!((await page.title()).includes('private query title canary')));await navigate(page,'All memories');await page.getByRole('button',{name:'Compact',exact:true}).click();await page.waitForFunction(()=>document.querySelector('#workspace-main')?.dataset.density==='compact');await page.setViewportSize({width:1440,height:980});await page.getByRole('button',{name:'Sign out'}).click();await page.getByLabel('Local login code').waitFor();assert.equal(await page.title(),'Sign in · Palimpsest');assert.equal(await page.evaluate(()=>document.querySelector('#workspace-main')?.dataset.density||null),null,'sign-out removes the scoped workspace');await page.getByLabel('Local login code').fill('synthetic-records-workflows');await page.getByRole('button',{name:'Unlock dashboard'}).click();await page.getByRole('heading',{name:/Engine overview:/}).waitFor();assert.equal(await page.locator('#workspace-main').getAttribute('data-density'),'comfortable','a new authenticated session returns to Comfortable density');assert.equal(fixture.state.requests.filter(row=>['candidate_approve','candidate_reject','source_memory_review','remember','correct','forget'].includes(row.body.operation)).length,titleWritesBefore);assert.deepEqual(errors,[]);
    console.log('PASS isolated record workflows: exact library/search sequences, session-only recent picker, explicit query transfer, exact source grouping, and support-change return context');
  }finally{
    if(browser)await browser.close();fixture.server.close();
  }
})().catch(error=>{console.error(error.stack||error.message);process.exitCode=1});
