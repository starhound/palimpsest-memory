const fs=require('node:fs');
const http=require('node:http');
const path=require('node:path');
const site=path.join(path.resolve(__dirname,'..'),'adapters');

const record={id:'late-memory',content:'PRIVATE_LATE_MEMORY_SECRET must not return after access refusal.',category:'test',status:'active',provenance_status:'verified',stale_status:'current',conflict_status:'none'};
const overview={health:{status:'ok',active_facts:1,namespace:'fixture',workspace:'denial',version:'test',commit:'fixture',integrity_check:'ok',entities:0,episodes:0,database_identity:'denial-fixture'},inventory:{total_active:1,by_category:{test:1},by_provenance:{verified:1},by_visibility:{private:1},sampled_at:'2026-11-07T00:00:00Z'},lifecycle:{counts:{active:1,all:1}},maintenance:{actions:[]},backend:{configured_memory_backend:'fixture',components:{vector:'disabled'}},limitations:[]};
const detail={record,provenance:{source_id:'source-1',document_id:'document-1',revision_id:'revision-1',note:'PRIVATE_LATE_PROVENANCE_SECRET'},history:{fact_id:record.id,event_count:1,truncated:false,events:[{event:'metadata_changed',note:'PRIVATE_LATE_HISTORY_SECRET'}]}};

function deferred(){let resolve;const promise=new Promise(done=>{resolve=done});return{promise,resolve}}
function startFixture(){
 const state={loggedIn:false,requests:[],denyOverview:false,failNext:{},delayNext:{},gates:{},providerState:'connected'};
 function failNext(kind,status){state.failNext[kind]=status}
 function delayNext(kind){const started=deferred(),release=deferred();state.delayNext[kind]={started,release};return{started:started.promise,release:()=>release.resolve()}}
 const server=http.createServer((req,res)=>{
  const send=(status,payload)=>{res.writeHead(status,{'Content-Type':'application/json'});res.end(JSON.stringify(payload))};
  const url=new URL(req.url,'http://localhost');
  if(req.method==='POST'){
   let raw='';req.on('data',part=>raw+=part);req.on('end',()=>{void (async()=>{
    let body={};try{body=JSON.parse(raw||'{}')}catch{return send(400,{error:'invalid JSON'})}
    const route=url.pathname.slice('/api/'.length);state.requests.push({route,body});
    if(route==='login'){state.loggedIn=true;return send(200,{ok:true})}
    if(!state.loggedIn)return send(401,{error:'login required'});
    if(route==='logout'){state.loggedIn=false;return send(200,{ok:true})}
    if(route==='overview'){if(state.denyOverview){state.denyOverview=false;return send(403,{error:'overview access refused'})}return send(200,overview)}
    if(route==='settings')return send(200,{settings:[],inventory:{},operator_only:[],can_update:false,dashboard_admin_provisioned:false});
    if(route==='memories')return send(200,{items:[record],total:1,pages:1,page:1,page_size:25,snapshot:'denial-fixture'});
    if(route==='memory'){
     const key=state.delayNext['memory:'+body.section]?'memory:'+body.section:'memory';
     const gate=state.delayNext[key];delete state.delayNext[key];
     if(gate){gate.started.resolve();await gate.release.promise}
     const failureKey='memory:'+body.section;
     const failure=state.failNext[failureKey];delete state.failNext[failureKey];
     if(failure)return send(failure,{error:'synthetic section refusal'});
     if(['record','provenance','history'].includes(body.section))return send(200,{id:record.id,section:body.section,[body.section]:detail[body.section]});
     return send(200,detail);
    }
    if(route==='knowledge'){
     const kind=body.operation==='source_accounts'?'accounts':'status';
     const gate=state.delayNext[kind];delete state.delayNext[kind];
     if(gate){gate.started.resolve();await gate.release.promise}
     const failure=state.failNext[kind];delete state.failNext[kind];
     if(failure)return send(failure,{error:`synthetic ${kind} ${failure}`});
     if(kind==='accounts')return send(200,{accounts:[],providers:[{provider:'github',state:state.providerState,authorization_method:'github-cli-device',capabilities:{can_browse:true}}]});
     return send(200,{status:'ready',can_manage:true,admin_provisioned:true});
    }
    return send(200,{});
   })()});return;
  }
  if(url.pathname==='/auth/config')return send(404,{});
  const target=path.resolve(site,url.pathname==='/'?'local_ui.html':'.'+url.pathname);
  if(!target.startsWith(site)||!fs.existsSync(target)){res.writeHead(404);return res.end('not found')}
  const type=target.endsWith('.js')?'text/javascript':target.endsWith('.css')?'text/css':target.endsWith('.woff2')?'font/woff2':'text/html';
  res.writeHead(200,{'Content-Type':type});res.end(fs.readFileSync(target));
 });
 return new Promise(resolve=>server.listen(0,'127.0.0.1',()=>resolve({server,state,url:`http://127.0.0.1:${server.address().port}`,failNext,delayNext})));
}
module.exports={startFixture};
