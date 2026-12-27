import {ROUTES_AREA,SIDEBAR_NAV_AREA} from '@hermes/plugin-sdk';
import {createElement as h,useEffect,useState,useRef} from 'react';
const day=v=>{const t=Date.parse(v);return Number.isNaN(t)?null:new Date(t).toISOString().slice(0,10)+' UTC';};
const fixed=v=>typeof v==='number'?v.toFixed(3):null;
// Explanations are built only from fields the authority returned for this request.
function why(row){
  const p=[];
  if(Number.isInteger(row.lexical_rank))p.push(`keyword match, rank ${row.lexical_rank}`);
  if(Number.isInteger(row.semantic_rank))p.push(`meaning match, rank ${row.semantic_rank}`);
  if(row.embedding_score>0)p.push(`vector similarity ${fixed(row.embedding_score)}`);
  if(row.bsc_similarity>0)p.push(`structure similarity ${fixed(row.bsc_similarity)}`);
  if(row.entity_score>0)p.push(`entity overlap ${fixed(row.entity_score)}${row.entities?.length?` (${row.entities.join(', ')})`:''}`);
  return p.length?`Matched on: ${p.join('; ')}.`:'The authority returned no match signals for this result.';
}
function availability(d){
  if(d.busy)return {kind:'loading',text:'Loading memories…'};
  if(d.error)return {kind:'unavailable',text:'Unavailable: the memory authority did not answer, so nothing was loaded. This is not an empty library.'};
  if(!d.rows?.length)return d.query?{kind:'empty',text:`Empty: the search completed and returned no supported matches${d.reason?` (${String(d.reason).replace(/_/g,' ')})`:''}.`}:{kind:'empty',text:'Empty: the authority answered and this scope has no active memories.'};
  const missing=[];
  if(d.query&&d.status&&d.status!=='supported')missing.push(`retrieval status “${d.status}”`);
  if(d.evidence?.truncated)missing.push('source evidence was truncated');
  if(missing.length)return {kind:'partial',text:`Partial: results loaded, but ${missing.join(', ')} incomplete.`};
  return {kind:'ok',text:`${d.rows.length} ${d.query?'matches':'memories'}`};
}
function nextStep(state,d){
  if(state.kind==='loading')return null;
  if(state.kind==='unavailable'||state.kind==='partial')return {text:state.kind==='partial'?'Retry to refresh the incomplete parts.':'Retry loading, or check the gateway and memory authority.',action:'retry',label:'Retry'};
  if(state.kind==='empty')return d.query?{text:'Widen the search by browsing the whole library.',action:'browse',label:'Browse all'}:{text:'Save a memory with the Hermes memory tool; this panel is read-only.'};
  if(d.query)return {text:'Open the top result to see its revisions.',action:'inspect',label:'Inspect top result'};
  if(d.next!=null)return {text:'Review the next page of memories.',action:'next',label:'Next page'};
  return {text:'Search a topic to see why each memory matches.'};
}
export default {id:'palimpsest',name:'Palimpsest',register(ctx){
  function Library(){
    const [text,setText]=useState(''),[data,update]=useState({busy:true}),[cognition,setCognition]=useState(null),[inspected,setInspected]=useState({}),seq=useRef(0);
    const [previewQuery,setPreviewQuery]=useState(''),[preview,setPreview]=useState({state:'idle',refs:[]}),previewRequest=useRef(0);
    async function runPreview(event) {
      event.preventDefault();
      const term = previewQuery.trim(), id = ++previewRequest.current;
      setPreview({state:'loading', refs:[]});
      if (!term || term.length > 512) { setPreview({state:'error', refs:[]}); return; }
      try {
        const result = await ctx.rest('/cognition/preview', {method:'POST', body:{query:term}});
        if (id !== previewRequest.current) return;
        if (!Array.isArray(result?.refs) || result.refs.length > 8 || !result.refs.every(x =>
          typeof x?.id === 'string' && /^[a-f0-9]{32,64}$/.test(x.id) &&
          typeof x.revision === 'string' && /^[a-f0-9]{64}$/.test(x.revision))) throw new Error('Invalid references');
        const refs = result.refs.map(({id, revision}) => ({id, revision}));
        setPreview({state:'ok', refs});
      } catch (_) { if (id === previewRequest.current) setPreview({state:'error', refs:[]}); }
    }
    async function load(query='',offset=0){
      ++previewRequest.current; setPreview({state:'idle',refs:[]});
      const n=++seq.current; update({busy:true}); setInspected({});
      try{
        const result=await (query?ctx.rest('/search',{method:'POST',body:{query}}):ctx.rest('/library?offset='+offset));
        if(n===seq.current) update({rows:result.results||[],offset,next:result.next_offset,query,status:result.retrieval_status,reason:result.abstention_reason,evidence:result.evidence});
      }catch(e){if(n===seq.current) update({error:true,query,offset});}
    }
    async function inspect(id){
      setInspected(p=>({...p,[id]:{state:'loading'}}));
      try{const record=await ctx.rest('/inspect?id='+encodeURIComponent(id));setInspected(p=>({...p,[id]:{state:'ok',record}}));}
      catch(e){setInspected(p=>({...p,[id]:{state:'error'}}));}
    }
    useEffect(()=>{let live=true;load();ctx.rest('/cognition/status').then(result=>{if(live)setCognition(result?.state==='available'?'Available':result?.state==='disabled'?'Disabled':result?.state==='needs_configuration'?'Needs configuration':'Unavailable');}).catch(()=>{if(live)setCognition('Unavailable');});return()=>{live=false;++seq.current;++previewRequest.current;};},[]);
    const button=(name,props={})=>h('button',{className:'rounded-md border px-3 py-1',type:'button',...props},name);
    const state=availability(data), step=nextStep(state,data);
    const run=a=>({retry:()=>load(data.query||'',data.offset||0),browse:()=>{setText('');load();},next:()=>load('',data.next),inspect:()=>data.rows?.[0]&&inspect(data.rows[0].id)})[a]();
    const newest=(data.rows||[]).map(r=>Date.parse(r.updated_at)).filter(t=>!Number.isNaN(t)).sort((a,b)=>b-a)[0];
    const method=(data.rows||[]).find(r=>r.retrieval_method)?.retrieval_method;
    const revisions=e=>!e?null:e.state==='loading'?h('p',null,'Loading revisions…'):e.state==='error'?h('p',{role:'alert'},'Could not read this memory. Use Inspect revisions to retry.'):
      h('div',{'data-testid':'revisions'},e.record.conflict?h('p',null,e.record.conflict):null,
        h('p',null,(e.record.revisions||[]).length?`${e.record.revisions.length} earlier revision${e.record.revisions.length===1?'':'s'} before revision ${e.record.revision??'current'}.`:'No earlier revisions are available to show.'),
        (e.record.revisions||[]).map(r=>h('p',{key:r.revision,className:'text-sm'},`Revision ${r.revision} · updated ${day(r.updated_at)}`)));
    return h('section',{className:'flex min-h-0 flex-1 flex-col gap-4 overflow-auto p-5'},
      h('div',null,h('h1',{className:'text-2xl font-semibold'},'Palimpsest'),h('p',null,'Memory library · read-only')),
      h('p',{'aria-live':'polite'},`Cognition in Hermes: ${cognition || 'Checking…'}`),
      cognition==='Disabled'?null:h('section', {className:'rounded-lg border p-3 space-y-2', 'aria-label':'Cognition preview'},
        h('h2', null, 'Cognition preview'),
        h('p', {className:'pm-muted'}, 'Preview shows memory references only. It does not enable cognition in Hermes chat.'),
        h('form', {className:'flex flex-wrap gap-2', onSubmit:runPreview},
          h('input', {className:'min-w-0 flex-1 rounded-md border bg-transparent px-3 py-1', 'aria-label':'Cognition preview query', placeholder:'Enter a query to preview exact references', value:previewQuery, maxLength:512, onChange:e => {setPreviewQuery(e.target.value); ++previewRequest.current; setPreview({state:'idle', refs:[]});}}),
          h('button', {className:'rounded-md border px-3 py-1', type:'submit', disabled:preview.state === 'loading'}, preview.state === 'loading' ? 'Previewing…' : 'Preview')),
        preview.state === 'error' ? h('p', {role:'status'}, 'Preview unavailable. No references were retained. Sign in again and check the selected profile. If preview is not enabled, ask the sign-in administrator to verify provider, user_id and org_id. Without those values, stop. The owner can run hermes palimpsest cognition grant-preview --confirm with verified identity JSON on stdin. This grants preview only, not chat access.') : null,
        preview.state === 'ok' ? h('ul', {'aria-live':'polite'}, preview.refs.length ? preview.refs.map(ref => h('li', {key:`${ref.id}:${ref.revision}`, style:{overflowWrap:'anywhere'}}, `${ref.id} · revision ${ref.revision}`)) : h('li', null, 'No exact references returned.')) : null),
      h('form',{className:'flex flex-wrap gap-2',onSubmit:e=>{e.preventDefault();load(text.trim());}},
        h('input',{'aria-label':'Search memories',className:'min-w-48 rounded-md border bg-transparent px-3 py-1',placeholder:'Search memories…',value:text,maxLength:512,onChange:e=>setText(e.target.value)}),button('Search',{type:'submit'}),button('Browse all',{onClick:()=>{setText('');load();}})),
      h('p',{'aria-live':'polite','data-state':state.kind},state.text),
      data.query&&!data.busy&&!data.error?h('p',{className:'text-sm','data-testid':'searched'},`Searched this profile’s scope for “${data.query}”${method?` using ${method}`:''}${data.status?` · status ${data.status}`:''}.`):null,
      !data.busy&&!data.error&&Number.isFinite(newest)?h('p',{className:'text-sm','data-testid':'freshness'},`Freshness: newest memory shown was updated ${day(new Date(newest).toISOString())}.`):null,
      step?h('div',{className:'flex flex-wrap items-center gap-2','data-testid':'next-step'},h('span',null,`Next step: ${step.text}`),step.action?button(step.label,{onClick:()=>run(step.action)}):null):null,
      ...(data.rows||[]).map(row=>{const ev=data.evidence?.records?.[row.id];return h('details',{key:row.id,className:'rounded-lg border p-3'},h('summary',{className:'cursor-pointer break-words'},row.content),
        h('p',{className:'mt-2 text-sm'},`Source ${row.source||'unknown'} · ${row.category||'uncategorized'} · revision ${row.revision??'unknown'}${row.updated_at?` · updated ${day(row.updated_at)}`:''}`),
        row.conflict?h('p',{className:'text-sm'},row.conflict):null,
        row.entities?.length?h('p',{className:'text-sm'},`Entities: ${row.entities.join(', ')}`):null,
        data.query?h('p',{className:'text-sm','data-testid':'why'},why(row)):null,
        ev?h('p',{className:'text-sm'},`Source evidence: ${ev.map(e=>`${e.stale_status||'unknown'}, ${e.review_status||'unreviewed'}`).join('; ')}.`):null,
        button('Inspect revisions',{onClick:()=>inspect(row.id)}),revisions(inspected[row.id]));}),
      data.rows&&!data.query?h('div',{className:'flex gap-2'},button('Previous',{disabled:!data.offset,onClick:()=>load('',Math.max(0,data.offset-20))}),button('Next',{disabled:data.next==null,onClick:()=>load('',data.next)})):null);
  }
  ctx.registerMany([{id:'page',area:ROUTES_AREA,data:{path:'/palimpsest'},render:()=>h(Library)},{id:'nav',area:SIDEBAR_NAV_AREA,data:{path:'/palimpsest',label:'Palimpsest',codicon:'database'}}]);
}};
