const {navigate}=require('./workspace-navigation.cjs');
const assert=require('node:assert/strict');
module.exports=async function testInsights(page,overview){
 const inventory=overview.inventory;
 const names=['Current survivors by creation month','Current survivors by category','Current survivors by provenance'];
 const fields=['by_creation_month','by_category','by_provenance'];
 for(const width of [1440,390,320]){
  await page.setViewportSize({width,height:900});
  await navigate(page,'Overview');
  // Navigation focuses the heading on the next animation frame, even on the current view.
  await page.waitForFunction(()=>document.activeElement===document.querySelector('.page-heading h1'));
  const detailed=page.locator('.overview-inventory-details');if(!await detailed.evaluate(n=>n.open))await detailed.locator(':scope > summary').click();await page.getByText(/Current survivors only:/).waitFor();
  assert.equal(await page.locator('.inventory-chart svg').count(),3);
  for(let j=0;j<names.length;j++){
   const panel=page.getByRole('region',{name:names[j],exact:true});
   const image=panel.getByRole('img',{name:new RegExp(names[j]+': 56 current scoped survivors')});
   await image.waitFor();
   assert.equal(await image.locator('rect').count(),Object.keys(inventory[fields[j]]).length);
   const summary=panel.locator('summary');await summary.press('Enter');
   const table=panel.getByRole('table');await table.waitFor({state:'visible'});
   const rows=await table.locator('tbody tr').allTextContents();
   assert.deepEqual(rows,Object.entries(inventory[fields[j]]).map(([k,v])=>k+v));
   assert.equal(await table.locator('tfoot td').textContent(),'56');
   assert.equal(await table.locator('thead th[scope="col"]').count(),2);
   assert.equal(await table.locator('tbody th[scope="row"]').count(),rows.length);
   await summary.press('Enter');
   await table.waitFor({state:'hidden'});
  }
  assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),'insights must not overflow '+width);
 }
 const month=page.locator('.inventory-chart').first();
 assert.equal(await month.locator('svg text').filter({hasText:'2026-02'}).count(),0,'do not synthesize absent months');
 await page.emulateMedia({reducedMotion:'reduce'});
 assert.equal(await page.locator('.view').evaluate(n=>getComputedStyle(n).animationName),'none');
 assert.equal(await page.getByRole('button',{name:'Refresh data'}).evaluate(n=>getComputedStyle(n).transitionDuration),'0s');
 const original=structuredClone(inventory);
 try{
  inventory.total_active=0;for(const field of fields)inventory[field]={};
  await page.getByRole('button',{name:'Refresh data'}).click();
  await page.waitForFunction(()=>document.querySelectorAll('.inventory-chart svg').length===0);
  assert.equal(await page.locator('.inventory-chart').getByText('No current scoped active records.',{exact:true}).count(),3);
  Object.assign(inventory,original);
  const untrusted='<script>window.pwned=1</script>'+('long-label-'.repeat(12));
  inventory.by_category={[untrusted]:56};
  await page.getByRole('button',{name:'Refresh data'}).click();
  const category=page.getByRole('region',{name:names[1],exact:true});
  await category.locator('summary').click();
  await category.getByRole('rowheader',{name:untrusted,exact:true}).waitFor();
  assert.equal(await page.evaluate(()=>window.pwned),undefined);
  assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth));
 }finally{
  Object.assign(inventory,original);
  await page.getByRole('button',{name:'Refresh data'}).click();
  await page.getByRole('img',{name:/Current survivors by category: 56/}).waitFor();
 }
 console.log('PASS insights SVG accessible names, exact keyboard table alternatives, sparse/unknown months, empty state, untrusted long labels, 1440/390/320px overflow, computed reduced motion');
};
