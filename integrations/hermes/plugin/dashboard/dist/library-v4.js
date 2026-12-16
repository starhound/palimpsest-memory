(() => {
  'use strict';
  const sdk = window.__HERMES_PLUGIN_SDK__, R = sdk.React, h = R.createElement;
  const api = '/api/plugins/palimpsest';
  const source = row => ({'hermes-builtin:memory':'Hermes memory','hermes-builtin:user':'User profile','hermes-native':'VM fact'})[row.source] || row.source || 'VM fact';
  class PageBoundary extends R.Component {
    constructor(props) { super(props); this.state = {failed:false}; }
    static getDerivedStateFromError() { return {failed:true}; }
    render() {
      if (!this.state.failed) return h(Page);
      return h('section',{className:'pm-shelf'},h('p',{role:'alert'},'Palimpsest could not render the memory library.'),
        h('button',{type:'button',onClick:()=>this.setState({failed:false})},'Retry'));
    }
  }
  const windows = {last_hour:'Last hour',last_24h:'Last 24 hours',since_start:'Since restart'};
  const ops = {prefetch:'Automatic recall',search:'Explicit search',browse:'Browse library',inspect:'Inspect memory',remember:'Remember',correct:'Correct',forget:'Forget'};
  function Usage() {
    const [report,setReport]=R.useState(null), [windowName,choose]=R.useState('last_hour');
    R.useEffect(()=>{let live=true; const load=()=>sdk.fetchJSON(`${api}/usage`).then(x=>{if(live)setReport(x);}).catch(()=>{if(live)setReport(false);}); load(); const timer=setInterval(load,30000); return ()=>{live=false;clearInterval(timer);};},[]);
    const rows=report?.windows?.[windowName];
    return h('details',{className:'pm-card pm-usage'},h('summary',null,'Engine usage'),h('div',{className:'pm-detail'},
      h('p',{className:'pm-muted'},'Measured at the VM memory API. Counts reset on restart. Automatic recall is not proof a memory influenced an answer.'),
      h('div',{className:'pm-controls'},Object.entries(windows).map(([k,v])=>h('button',{key:k,type:'button','aria-pressed':windowName===k,onClick:()=>choose(k)},v))),
      !rows?h('p',{'aria-live':'polite'},report===false?'Usage unavailable.':'Loading usage…'):h('div',{style:{overflowX:'auto'}},h('table',{style:{width:'100%',marginTop:'.5rem',textAlign:'left'}},
       h('thead',null,h('tr',null,['Operation','Calls','No matches','Errors','Avg. latency'].map(key=>h('th',{key,scope:'col',style:{padding:'.3rem'}},key)))),
       h('tbody',null,Object.entries(ops).map(([key,label])=>h('tr',{key},[label,rows[key]?.calls??0,rows[key]?.empty??0,rows[key]?.errors??0,rows[key]?.mean_ms==null?'—':`${rows[key].mean_ms} ms`].map((v,i)=>h('td',{key:i,style:{padding:'.3rem'}},v))))))),
      report?.started_at?h('small',null,`Collecting since ${new Date(report.started_at).toLocaleString()}. Rolling windows use five-minute buckets.`):null));
  }
  function Page() {
    const [query, setQuery] = R.useState('');
    const [view, setView] = R.useState({kind:'browse', rows:[], next:null, offset:0, pending:true});
    const [health, setHealth] = R.useState(null);
    const [cognition, setCognition] = R.useState(null);
    const request = R.useRef(0);
    async function load(kind='browse', offset=0, term='') {
      const id = ++request.current;
      setView({kind, rows:[], next:null, offset, pending:true, term});
      try {
        const controller = new AbortController();
        const timer = setTimeout(() => controller.abort(), 12000);
        try {
        const result = kind === 'browse'
          ? await sdk.fetchJSON(`${api}/library?offset=${offset}`, {signal:controller.signal})
          : await sdk.fetchJSON(`${api}/search`, {method:'POST',signal:controller.signal,headers:{'Content-Type':'application/json'},body:JSON.stringify({query:term})});
        if (id === request.current) setView({kind, rows:result.results || [], next:result.next_offset, offset, term});
        } finally { clearTimeout(timer); }
      } catch (_) {
        if (id === request.current) setView({kind,rows:[],next:null,offset,term,error:true});
      }
    }
    R.useEffect(() => { let live = true; load(); sdk.fetchJSON(`${api}/health`).then(x => {if(live) setHealth(x);}).catch(() => {if(live) setHealth(false);});
      sdk.fetchJSON(`${api}/cognition/status`).then(x => {if(live) setCognition(x?.state==='disabled'?'Disabled':'Needs configuration');}).catch(() => {if(live) setCognition('Unavailable');});
      return () => {live = false; ++request.current;}; }, []);
    return h('section',{className:'pm-shelf'},
      h('header',{className:'pm-head'},h('div',null,h('p',{className:'pm-label'},'MEMORY LIBRARY'),h('h1',null,'Palimpsest'),
        h('p',{className:'pm-muted'},'Browse and search the durable memories indexed for this Hermes VM.')),
        h('span',{className:'pm-badge'},health ? `OpenSearch · ${health.embedding_dimension}D` : health === false ? 'Backend unavailable' : 'Checking backend…')),
      h(Usage),
      h('p',{className:'pm-muted','aria-live':'polite'},`Cognition in Hermes: ${cognition || 'Checking…'}`),
      h('form',{className:'pm-controls',onSubmit:e=>{e.preventDefault();const q=query.trim(); if(q) load('search',0,q); else load();}},
        h('input',{'aria-label':'Search memories',placeholder:'Search memories by topic or meaning…',value:query,maxLength:512,onChange:e=>setQuery(e.target.value)}),
        h('button',{type:'submit'},'Search'), h('button',{type:'button',onClick:()=>{setQuery('');load();}},'Browse all')),
      h('div',{className:'pm-status','aria-live':'polite'},view.pending?'Loading memories…':view.error?'Could not load memories. Try again or check the backend.':view.kind==='search'?`${view.rows.length} matches`:'Newest active memories'),
      view.error?h('div',{className:'pm-controls'},h('button',{type:'button',onClick:()=>load(view.kind,view.offset,view.term)},'Retry')):null,
      !view.pending&&!view.error&&!view.rows.length ? h('p',{className:'pm-empty'},view.kind==='search'?'No supported matches. Try a different topic.':'No memories have been indexed yet.') : null,
      h('div',{className:'pm-grid'}, view.rows.map(row=>h('details',{key:row.id,className:'pm-card'},
        h('summary',null,h('span',{className:'pm-chip'},source(row)),h('span',{className:'pm-copy'},row.content),
          h('span',{className:'pm-meta'},[row.category, row.updated_at ? new Date(row.updated_at).toLocaleDateString() : null].filter(Boolean).join(' · '))),
        h('div',{className:'pm-detail'}, h('p',null,row.content),h('small',null,`Revision ${row.revision} · ${row.id}`),
          Array.isArray(row.entities)&&row.entities.length?h('p',{className:'pm-muted'},`Entities: ${row.entities.join(', ')}`):null,
          typeof row.embedding_score==='number'?h('small',null,`Vector ${row.embedding_score.toFixed(3)} · BSC ${(row.bsc_similarity || 0).toFixed(3)} · Entity ${(row.entity_score || 0).toFixed(3)}`):null)))),
      view.kind==='browse'&&!view.pending&&!view.error?h('nav',{className:'pm-controls','aria-label':'Memory pages'},
        h('button',{type:'button',disabled:!view.offset,onClick:()=>load('browse',Math.max(0,view.offset-20))},'Previous'),
        h('button',{type:'button',disabled:view.next==null,onClick:()=>load('browse',view.next)},'Next')):null,
      h('footer',{className:'pm-muted'},'Read-only view. Use the Hermes memory tool to update built-in entries. Entries withheld by the privacy filter are not shown.'));
  }
  window.__HERMES_PLUGINS__.register('palimpsest',PageBoundary);
})();
