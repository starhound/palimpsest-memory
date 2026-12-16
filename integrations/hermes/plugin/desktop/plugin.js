import {ROUTES_AREA,SIDEBAR_NAV_AREA} from '@hermes/plugin-sdk';
import {createElement as h,useEffect,useState,useRef} from 'react';
export default {id:'palimpsest',name:'Palimpsest',register(ctx){
  function Library(){
    const [text,setText]=useState(''),[data,update]=useState({busy:true}), seq=useRef(0);
    const [cognition,setCognition]=useState(null);
    async function load(query='',offset=0){
      const n=++seq.current; update({busy:true});
      try{
        const result=await (query?ctx.rest('/search',{method:'POST',body:{query}}):ctx.rest('/library?offset='+offset));
        if(n===seq.current) update({rows:result.results,offset,next:result.next_offset,query});
      }catch(e){if(n===seq.current) update({error:true});}
    }
    useEffect(()=>{let live=true;load();ctx.rest('/cognition/status').then(result=>{
      if(live)setCognition(result?.state==='disabled'?'Disabled':'Needs configuration');
    }).catch(()=>{if(live)setCognition('Unavailable');});return()=>{live=false;++seq.current;};},[]);
    const button=(name,props={})=>h('button',{className:'rounded-md border px-3 py-1',type:'button',...props},name);
    return h('section',{className:'flex min-h-0 flex-1 flex-col gap-4 overflow-auto p-5'},
      h('div',null,h('h1',{className:'text-2xl font-semibold'},'Palimpsest'),h('p',null,'OpenSearch memory library · VM scope · read-only')),
      h('p',{'aria-live':'polite'},`Cognition in Hermes: ${cognition || 'Checking…'}`),
      h('form',{className:'flex flex-wrap gap-2',onSubmit:e=>{e.preventDefault();load(text.trim());}},
        h('input',{'aria-label':'Search memories',className:'min-w-48 rounded-md border bg-transparent px-3 py-1',placeholder:'Search memories…',value:text,maxLength:512,onChange:e=>setText(e.target.value)}),button('Search',{type:'submit'}),button('Browse all',{onClick:()=>{setText('');load();}})),
      h('p',{'aria-live':'polite'},data.busy?'Loading memories…':data.error?'Unable to load memories. Check the gateway and try again.':data.rows?.length?`${data.rows.length} ${data.query?'matches':'memories'}`:'No memories found.'),
      ...(data.rows||[]).map(row=>h('details',{key:row.id,className:'rounded-lg border p-3'},h('summary',{className:'cursor-pointer break-words'},row.content),h('p',{className:'mt-2 text-sm'},`${row.source} · ${row.category} · revision ${row.revision}`),row.entities?.length?h('p',{className:'text-sm'},`Entities: ${row.entities.join(', ')}`):null,typeof row.embedding_score==='number'?h('p',{className:'text-sm'},`Vector ${row.embedding_score.toFixed(3)} · BSC ${(row.bsc_similarity||0).toFixed(3)} · Entity ${(row.entity_score||0).toFixed(3)}`):null)),
      data.rows&&!data.query?h('div',{className:'flex gap-2'},button('Previous',{disabled:!data.offset,onClick:()=>load('',Math.max(0,data.offset-20))}),button('Next',{disabled:data.next==null,onClick:()=>load('',data.next)})):null);
  }
  ctx.registerMany([{id:'page',area:ROUTES_AREA,data:{path:'/palimpsest'},render:()=>h(Library)},{id:'nav',area:SIDEBAR_NAV_AREA,data:{path:'/palimpsest',label:'Palimpsest',codicon:'database'}}]);
}};
