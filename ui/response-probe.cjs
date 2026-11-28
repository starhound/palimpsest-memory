// Test-only observer: clone the actual page response while it is still owned by
// fetch. Chromium's DevTools body cache can discard a completed streamed body.
async function freshResponseJSON(page,match,trigger,timeout=3000){
 await page.evaluate(match=>{
  if(window.__freshResponseProbe)throw new Error('response probe already active');
  const original=window.fetch,state={done:false};window.__freshResponseProbe=state;
  state.restore=()=>{if(window.fetch===observe)window.fetch=original};
  function observe(input,options){
   const url=new URL(typeof input==='string'?input:input.url,location.href);
   let body;try{body=JSON.parse(options?.body)}catch{}
   const selected=url.pathname===match.path&&Object.entries(match.body).every(([key,value])=>body?.[key]===value);
   const response=original.call(this,input,options);
   if(selected){
    state.restore();
    response.then(value=>value.clone().json()).then(value=>{state.value=value;state.done=true},error=>{state.error=error.message;state.done=true});
   }
   return response;
  }
  window.fetch=observe;
 },match);
 try{
  const result=(async()=>{await page.waitForFunction(()=>window.__freshResponseProbe?.done,null,{timeout});return page.evaluate(()=>{const state=window.__freshResponseProbe;if(state.error)throw new Error(state.error);return state.value})})();
  const[,value]=await Promise.all([Promise.resolve().then(trigger),result]);return value;
 }finally{await page.evaluate(()=>{window.__freshResponseProbe?.restore();delete window.__freshResponseProbe})}
}
module.exports={freshResponseJSON};
