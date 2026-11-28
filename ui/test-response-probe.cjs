const test=require('node:test'),assert=require('node:assert/strict'),vm=require('node:vm');
const {freshResponseJSON}=require('./response-probe.cjs');
function fixture(fetch){
 const context=vm.createContext({URL,location:{href:'http://fixture.test/'},fetch});context.window=context;
 return {context,async evaluate(fn,arg){context.argument=arg;return vm.runInContext(`(${fn.toString()})(argument)`,context)},async waitForFunction(fn,_arg,{timeout}){const start=Date.now();while(!await this.evaluate(fn)){if(Date.now()-start>=timeout)throw new Error('fresh response timeout');await new Promise(resolve=>setTimeout(resolve,2))}}};
}
const match={path:'/api/brain-map',body:{query:''}},options={body:JSON.stringify({query:''})};
test('fresh probe clones the actual triggered response before the action completes',async()=>{
 let actionComplete=false,clones=0;
 const original=async()=>({clone(){clones++;assert.equal(actionComplete,false);return{json:async()=>({snapshot:'same'})}}});
 const page=fixture(original);
 const result=await freshResponseJSON(page,match,async()=>{
  await page.context.fetch('/api/memory',options);assert.equal(clones,0,'unrelated requests are not observed');
  await page.context.fetch('/api/brain-map',{body:JSON.stringify({query:'different'})});assert.equal(clones,0,'query reads are not overview reads');
  await page.context.fetch('/api/brain-map',options);await new Promise(resolve=>setImmediate(resolve));actionComplete=true;
 });assert.equal(result.snapshot,'same');assert.equal(clones,1);assert.equal(page.context.fetch,original);assert.equal(page.context.__freshResponseProbe,undefined);
});
test('fresh probe propagates actual body failure and restores fetch',async()=>{
 const original=async()=>({clone:()=>({json:async()=>{throw new Error('body lost')}})}),page=fixture(original);
 await assert.rejects(freshResponseJSON(page,match,()=>page.context.fetch('/api/brain-map',options)),/body lost/);assert.equal(page.context.fetch,original);assert.equal(page.context.__freshResponseProbe,undefined);
});
test('fresh probe refuses timeout and restores fetch',async()=>{
 const original=async()=>({}),page=fixture(original);
 await assert.rejects(freshResponseJSON(page,match,async()=>{},20),/fresh response timeout/);assert.equal(page.context.fetch,original);assert.equal(page.context.__freshResponseProbe,undefined);
});
test('fresh probe propagates transport aborts rather than accepting another response',async()=>{
 const original=async()=>{throw new Error('synthetic request aborted')},page=fixture(original);
 await assert.rejects(freshResponseJSON(page,match,()=>page.context.fetch('/api/brain-map',options).catch(()=>{})),/synthetic request aborted/);assert.equal(page.context.fetch,original);assert.equal(page.context.__freshResponseProbe,undefined);
});
