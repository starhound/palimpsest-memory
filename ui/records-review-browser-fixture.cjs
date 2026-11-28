const fs=require('node:fs');
const http=require('node:http');
const path=require('node:path');

const repo=path.resolve(__dirname,'..');
const site=path.join(repo,'adapters');
const records=[
  {id:'record-1',content:'Release rollback begins after the health check.',category:'operations',provenance_status:'verified',status:'active',stale_status:'current',conflict_status:'none'},
  {id:'record-2',content:'The health check must pass before traffic returns.',category:'operations',provenance_status:'reviewed',status:'active',stale_status:'current',conflict_status:'none'},
  {id:'record-3',content:'Record the deployment observation after traffic returns. '+('Keep the passing check, observation time, rollback window, and source revision together. ').repeat(8),category:'operations',provenance_status:'reviewed',status:'active',stale_status:'current',conflict_status:'none'},
];
const overview={
  health:{status:'ok',active_facts:3,namespace:'fixture',workspace:'records',version:'test',commit:'fixture',integrity_check:'ok',entities:0,episodes:0,database_identity:'records-fixture'},
  inventory:{total_active:3,by_category:{operations:3},by_provenance:{verified:1,reviewed:2},by_visibility:{private:3},by_lifecycle:{lifecycle_status:{active:3},provenance_status:{verified:1,reviewed:2},stale_status:{current:3},conflict_status:{none:3}},lifecycle_filter_contract:'active-inventory-exact-v1',sampled_at:'2026-11-07T12:00:00Z'},
  lifecycle:{counts:{active:3,all:3},provenance:{verified:1,reviewed:2},stale:{current:3},conflicts:{none:3},candidates:{pending:0}},
  maintenance:{actions:[]},backend:{configured_memory_backend:'fixture',components:{vector:'disabled',core_store:'available'}},limitations:[],
};
const evidence=(sourceId,documentId,revisionId,chunkId)=>({
  chunk_id:chunkId,source_id:sourceId,document_id:documentId,revision_id:revisionId,
  content:`Exact passage ${chunkId} supporting the proposed statement.`,
  citation:{source_id:sourceId,document_id:documentId,revision:`label-${revisionId}`,revision_id:revisionId,title:`Runbook ${documentId}`,path:`docs/${documentId}.md`,lines:'10-14'},
});
const proposals=[
  {proposal_id:'proposal-a',statement:'Run the release health check.',state:'pending',evidence_hash:'hash-a',created_at:'2026-11-01T00:00:00Z',evidence:[evidence('source-1','document-1','revision-1','chunk-1'),evidence('source-1','document-1','revision-1','chunk-2')]},
  {proposal_id:'proposal-b',statement:'Wait for a healthy release.',state:'pending',evidence_hash:'hash-b',created_at:'2026-11-02T00:00:00Z',evidence:[evidence('source-1','document-1','revision-1','chunk-3')]},
  {proposal_id:'proposal-unbound',statement:'Keep this separate.',state:'pending',evidence_hash:'hash-c',evidence:[{content:'No authoritative IDs returned.',citation:{title:'Runbook document-1',revision:'label-revision-1'}}]},
];

function recordDetail(id,historyOverride=null){
  const record=records.find(row=>row.id===id);
  if(!record)return {record:null};
  const history=historyOverride||{event_count:0,truncated:false,events:[]};
  return {record:{...record,created_at:'2026-11-01T00:00:00Z'},provenance:{source_id:'source-1',document_id:'document-1',revision_id:'revision-1',revision:'release-7',path:'docs/runbook.md'},history};
}
function recordDetailSection(id,section,historyOverride=null){
  const full=recordDetail(id,historyOverride);
  if(!['record','provenance','history'].includes(section))return null;
  return {id,section,[section]:full[section]};
}

function startFixture(){
  const state={loggedIn:false,requests:[],searches:[],memoryReads:[],memorySectionReads:[],memorySectionDelays:{},memorySectionFailures:{},memorySectionDenials:{},memoryHistoryOverrides:{},memoryLists:[],inspections:[]};
  const server=http.createServer((req,res)=>{
    const url=new URL(req.url,'http://localhost');
    const send=(status,body)=>{res.writeHead(status,{'Content-Type':'application/json'});res.end(JSON.stringify(body));};
    if(req.method==='POST'){
      let raw='';req.on('data',part=>raw+=part);req.on('end',()=>{
        let body={};try{body=JSON.parse(raw||'{}')}catch{return send(400,{error:'invalid JSON'})}
        const route=url.pathname.slice('/api/'.length);
        state.requests.push({route,body});
        if(route==='login'){state.loggedIn=true;return send(200,{ok:true})}
        if(!state.loggedIn)return send(401,{error:'login required'});
        if(route==='logout'){state.loggedIn=false;return send(200,{ok:true})}
        if(route==='overview')return send(200,overview);
        if(route==='settings')return send(200,{settings:[],inventory:{},operator_only:[],can_update:false,dashboard_admin_provisioned:true});
        if(route==='memories'){
          state.memoryLists.push(body);
          const filtered=records.filter(row=>!body.query||row.content.toLowerCase().includes(String(body.query).toLowerCase()));
          return send(200,{items:filtered,total:filtered.length,pages:1,page:1,page_size:25,snapshot:'active-fixture'});
        }
        if(route==='search'){
          state.searches.push(body.query);
          return send(200,{results:records.slice(0,2).map((row,index)=>({...row,rank:index+1,source:'docs/runbook.md',location:`lines ${index+10}-${index+14}`,revision:'release-7'})),retrieval_method:'fixture-ranked'});
        }
        if(route==='memory'){
          if(typeof body.section==='string'){
            state.memorySectionReads.push({id:body.id,section:body.section});
            if(state.memorySectionDenials[body.section])return send(403,{error:'record section access refused'});
            if(state.memorySectionFailures[body.section])return send(503,{error:'record section unavailable'});
            const result=recordDetailSection(body.id,body.section,state.memoryHistoryOverrides[body.id]||null);
            if(!result)return send(400,{error:'unsupported record section'});
            if(body.section==='record')state.memoryReads.push(body.id);
            const delay=state.memorySectionDelays[body.section]||0;
            if(delay>0){res.writeHead(200,{'Content-Type':'application/json'});return setTimeout(()=>res.end(JSON.stringify(result)),delay)}
            return send(200,result);
          }
          state.memoryReads.push(body.id);return send(200,recordDetail(body.id,state.memoryHistoryOverrides[body.id]||null));
        }
        if(route==='knowledge'){
          if(body.operation==='knowledge_status')return send(200,{status:'ready',can_manage:true,capabilities:{can_review:true}});
          if(body.operation==='source_memory_list'){
            state.memoryLists.push(body);
            return send(200,{proposals,support_changes:[{change_id:'support-change-1',memory_id:'record-2',source_id:'source-1',document_id:'document-1',old_revision:'release-6',new_revision:'release-7',old_revision_id:'revision-0',new_revision_id:'revision-1',old_document_hash:'old-doc',new_document_hash:'new-doc',old_support_hash:'old-support',statement_sha256:'statement-hash',status:'source_revision_changed',created_at:'2026-11-06T00:00:00Z'}],support_changes_truncated:false,truncated:false});
          }
          return send(200,{});
        }
        if(route==='review'){
          const op=body.operation;
          if(op==='candidate_list')return send(200,{results:[]});
          if(op==='candidate_duplicate_groups')return send(200,{groups:[],rules_version:'fixture-v1'});
          if(op==='candidate_inspect'){state.inspections.push(body.args?.id);return send(200,{candidate:null})}
          return send(200,{});
        }
        return send(404,{error:'unknown fixture endpoint'});
      });
      return;
    }
    const target=path.resolve(site,url.pathname==='/'?'local_ui.html':`.${url.pathname}`);
    if(!target.startsWith(site)||!fs.existsSync(target)){res.writeHead(404);return res.end('not found')}
    const type=target.endsWith('.js')?'text/javascript':target.endsWith('.css')?'text/css':target.endsWith('.woff2')?'font/woff2':'text/html';
    res.writeHead(200,{'Content-Type':type});res.end(fs.readFileSync(target));
  });
  return new Promise(resolve=>server.listen(0,'127.0.0.1',()=>resolve({server,state,url:`http://127.0.0.1:${server.address().port}`})));
}

module.exports={startFixture,records,proposals};
