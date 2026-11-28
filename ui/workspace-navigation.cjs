// Exercise the visible desktop navigation or the mobile More menu.
async function navigate(page,name){const button=page.getByRole('button',{name,exact:true});if(!await button.isVisible())await page.getByLabel('More workspace sections',{exact:true}).click();await button.click()}
module.exports={navigate};
// Whole-view routing may persist one non-sensitive allowlisted slug. All other
// session storage remains forbidden in these privacy fixtures.
async function assertSafeRouteStorage(page){const assert=require('node:assert/strict');const entries=await page.evaluate(()=>Object.entries(sessionStorage));for(const[key,value]of entries){assert.equal(key,'palimpsest-view','no private session payload may be persisted');assert.match(value,/^#\/(overview|library|search|atlas|review|projects|integrations|lifecycle|system|settings|help)$/,'only a top-level view slug may be persisted')}}
module.exports.assertSafeRouteStorage=assertSafeRouteStorage;
