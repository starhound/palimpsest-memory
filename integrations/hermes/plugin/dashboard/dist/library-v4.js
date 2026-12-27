(() => {
  'use strict';
  const sdk = window.__HERMES_PLUGIN_SDK__, R = sdk.React, h = R.createElement;
  const api = '/api/plugins/palimpsest';
  const source = row => ({'hermes-builtin:memory':'Hermes memory','hermes-builtin:user':'User profile','hermes-native':'VM fact'})[row.source] || row.source || 'VM fact';
  const day = value => { const t = Date.parse(value); return Number.isNaN(t) ? null : new Date(t).toISOString().slice(0, 10) + ' UTC'; };
  const num = (value, digits = 3) => typeof value === 'number' ? value.toFixed(digits) : null;
  const windows = {last_hour:'Last hour',last_24h:'Last 24 hours',since_start:'Since restart'};
  const ops = {prefetch:'Automatic recall',search:'Explicit search',browse:'Browse library',inspect:'Inspect memory',remember:'Remember',correct:'Correct',forget:'Forget'};

  // Everything below is derived only from fields the authority returned for this request.
  function why(row) {
    const parts = [];
    if (Number.isInteger(row.lexical_rank)) parts.push(`keyword match, rank ${row.lexical_rank}`);
    if (Number.isInteger(row.semantic_rank)) parts.push(`meaning match, rank ${row.semantic_rank}`);
    if (typeof row.embedding_score === 'number' && row.embedding_score > 0) parts.push(`vector similarity ${num(row.embedding_score)}`);
    if (typeof row.bsc_similarity === 'number' && row.bsc_similarity > 0) parts.push(`structure similarity ${num(row.bsc_similarity)}`);
    if (typeof row.entity_score === 'number' && row.entity_score > 0) parts.push(`entity overlap ${num(row.entity_score)}${row.entities?.length ? ` (${row.entities.join(', ')})` : ''}`);
    return parts.length ? `Matched on: ${parts.join('; ')}.` : 'The authority returned no match signals for this result.';
  }
  function availability(view, health, usage) {
    if (view.pending) return {kind:'loading', text:'Loading memories…'};
    if (view.error) return {kind:'unavailable', text:'Unavailable: the memory authority did not answer, so nothing was loaded. This is not an empty library.'};
    if (!view.rows.length) return view.kind === 'search'
      ? {kind:'empty', text:`Empty: the search completed and returned no supported matches${view.reason ? ` (${String(view.reason).replace(/_/g, ' ')})` : ''}.`}
      : {kind:'empty', text:'Empty: the authority answered and this scope has no active memories.'};
    const missing = [];
    if (view.kind === 'search' && view.status && view.status !== 'supported') missing.push(`retrieval status “${view.status}”`);
    if (view.evidence?.truncated) missing.push('source evidence was truncated');
    if (health === false) missing.push('backend health');
    if (usage === false) missing.push('usage counters');
    return missing.length ? {kind:'partial', text:`Partial: results loaded, but ${missing.join(', ')} unavailable or incomplete.`}
      : {kind:'ok', text:view.kind === 'search' ? `${view.rows.length} matches` : 'Newest active memories'};
  }
  function nextStep(state, view) {
    if (state.kind === 'loading') return null;
    if (state.kind === 'unavailable') return {text:'Retry loading, or check the gateway and memory authority.', action:'retry', label:'Retry'};
    if (state.kind === 'empty') return view.kind === 'search'
      ? {text:'Widen the search by browsing the whole library.', action:'browse', label:'Browse all'}
      : {text:'Save a memory with the Hermes memory tool; this panel is read-only.'};
    if (state.kind === 'partial') return {text:'Retry to refresh the incomplete parts.', action:'retry', label:'Retry'};
    if (view.kind === 'search') return {text:'Open the top result to see its revisions.', action:'inspect', label:'Inspect top result'};
    if (view.next != null) return {text:'Review the next page of memories.', action:'next', label:'Next page'};
    return {text:'Search a topic to see why each memory matches.'};
  }
  function Usage({report}) {
    const [windowName, choose] = R.useState('last_hour');
    const rows = report?.windows?.[windowName];
    return h('details', {className:'pm-card pm-usage'}, h('summary', null, 'Engine usage'), h('div', {className:'pm-detail'},
      h('p', {className:'pm-muted'}, 'Measured at the VM memory API for this scope. Counts reset on restart. Automatic recall is not proof a memory influenced an answer.'),
      h('div', {className:'pm-controls'}, Object.entries(windows).map(([k, v]) => h('button', {key:k, type:'button', 'aria-pressed':windowName === k, onClick:() => choose(k)}, v))),
      !rows ? h('p', {'aria-live':'polite'}, report === false ? 'Usage unavailable.' : 'Loading usage…') : h('div', {style:{overflowX:'auto'}}, h('table', {style:{width:'100%', marginTop:'.5rem', textAlign:'left'}},
        h('thead', null, h('tr', null, ['Operation', 'Calls', 'No matches', 'Errors', 'Avg. latency'].map(key => h('th', {key, scope:'col', style:{padding:'.3rem'}}, key)))),
        h('tbody', null, Object.entries(ops).map(([key, label]) => h('tr', {key}, [label, rows[key]?.calls ?? 0, rows[key]?.empty ?? 0, rows[key]?.errors ?? 0, rows[key]?.mean_ms == null ? '—' : `${rows[key].mean_ms} ms`].map((v, i) => h('td', {key:i, style:{padding:'.3rem'}}, v))))))),
      report?.started_at ? h('small', null, `Collecting since ${day(report.started_at) || 'an unknown time'}. Rolling windows use five-minute buckets.`) : null));
  }
  function Revisions({entry}) {
    if (!entry) return null;
    if (entry.state === 'loading') return h('p', {'aria-live':'polite'}, 'Loading revisions…');
    if (entry.state === 'error') return h('p', {role:'alert'}, 'Could not read this memory. Use Inspect revisions to retry.');
    const record = entry.record, n = record.revisions.length;
    return h('div', {className:'pm-revisions', 'data-testid':'revisions'}, record.conflict ? h('p', {className:'pm-conflict'}, record.conflict) : null,
      h('p', {className:'pm-muted'}, n ? `${n} earlier revision${n === 1 ? '' : 's'} before revision ${record.revision ?? 'current'}.` : 'No earlier revisions are available to show.'),
      record.revisions_unreadable ? h('p', {className:'pm-muted'}, `${record.revisions_unreadable} earlier revision${record.revisions_unreadable === 1 ? ' was' : 's were'} not readable and omitted.`) : null,
      n ? h('ol', null, record.revisions.map(rev => h('li', {key:rev.revision}, `Revision ${rev.revision} · updated ${day(rev.updated_at)}`))) : null);
  }
  class PageBoundary extends R.Component {
    constructor(props) { super(props); this.state = {failed:false}; }
    static getDerivedStateFromError() { return {failed:true}; }
    render() {
      if (!this.state.failed) return h(Page);
      return h('section', {className:'pm-shelf'}, h('p', {role:'alert'}, 'Palimpsest could not render the memory library.'),
        h('button', {type:'button', onClick:() => this.setState({failed:false})}, 'Retry'));
    }
  }
  function Page() {
    const [query, setQuery] = R.useState('');
    const [view, setView] = R.useState({kind:'browse', rows:[], next:null, offset:0, pending:true});
    const [health, setHealth] = R.useState(null);
    const [cognition, setCognition] = R.useState(null);
    const [previewQuery, setPreviewQuery] = R.useState('');
    const [preview, setPreview] = R.useState({state:'idle', refs:[]});
    const previewRequest = R.useRef(0);
    const [usage, setUsage] = R.useState(null);
    const [inspected, setInspected] = R.useState({});
    const request = R.useRef(0);
    async function load(kind = 'browse', offset = 0, term = '') {
      ++previewRequest.current; setPreview({state:'idle', refs:[]});
      const id = ++request.current;
      setView({kind, rows:[], next:null, offset, pending:true, term});
      setInspected({});
      try {
        const controller = new AbortController();
        const timer = setTimeout(() => controller.abort(), 12000);
        try {
          const result = kind === 'browse'
            ? await sdk.fetchJSON(`${api}/library?offset=${offset}`, {signal:controller.signal})
            : await sdk.fetchJSON(`${api}/search`, {method:'POST', signal:controller.signal, headers:{'Content-Type':'application/json'}, body:JSON.stringify({query:term})});
          if (id === request.current) setView({kind, rows:result.results || [], next:result.next_offset, offset, term, status:result.retrieval_status,
            reason:result.abstention_reason, evidence:result.evidence});
        } finally { clearTimeout(timer); }
      } catch (_) {
        if (id === request.current) setView({kind, rows:[], next:null, offset, term, error:true});
      }
    }
    async function inspect(rowId) {
      setInspected(prev => ({...prev, [rowId]:{state:'loading'}}));
      try {
        const record = await sdk.fetchJSON(`${api}/inspect?id=${encodeURIComponent(rowId)}`);
        setInspected(prev => ({...prev, [rowId]:{state:'ok', record:{...record, revisions:Array.isArray(record.revisions) ? record.revisions : []}}}));
      } catch (_) { setInspected(prev => ({...prev, [rowId]:{state:'error'}})); }
    }
    async function runPreview(event) {
      event.preventDefault();
      const term = previewQuery.trim(), id = ++previewRequest.current;
      setPreview({state:'loading', refs:[]});
      if (!term || term.length > 512) { setPreview({state:'error', refs:[]}); return; }
      try {
        const result = await sdk.fetchJSON(`${api}/cognition/preview`, {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({query:term})});
        if (id !== previewRequest.current) return;
        if (!Array.isArray(result?.refs) || result.refs.length > 8 || !result.refs.every(x =>
          typeof x?.id === 'string' && /^[a-f0-9]{32,64}$/.test(x.id) &&
          typeof x.revision === 'string' && /^[a-f0-9]{64}$/.test(x.revision))) throw new Error('Invalid references');
        const refs = result.refs.map(({id, revision}) => ({id, revision}));
        setPreview({state:'ok', refs});
      } catch (_) { if (id === previewRequest.current) setPreview({state:'error', refs:[]}); }
    }
    R.useEffect(() => {
      let live = true; load();
      const fetchUsage = () => sdk.fetchJSON(`${api}/usage`).then(x => {if (live) setUsage(x);}).catch(() => {if (live) setUsage(false);});
      sdk.fetchJSON(`${api}/health`).then(x => {if (live) setHealth(x);}).catch(() => {if (live) setHealth(false);});
      sdk.fetchJSON(`${api}/cognition/status`).then(x => {if (live) setCognition(x?.state === 'available' ? 'Available' : x?.state === 'disabled' ? 'Disabled' : x?.state === 'needs_configuration' ? 'Needs configuration' : 'Unavailable');}).catch(() => {if (live) setCognition('Unavailable');});
      fetchUsage(); const timer = setInterval(fetchUsage, 30000);
      return () => {live = false; ++request.current; ++previewRequest.current; clearInterval(timer);};
    }, []);
    const state = availability(view, health, usage);
    const step = nextStep(state, view);
    const run = action => ({retry:() => load(view.kind, view.offset, view.term), browse:() => {setQuery(''); load();}, next:() => load('browse', view.next),
      inspect:() => view.rows[0] && inspect(view.rows[0].id)})[action]();
    const newest = view.rows.map(r => Date.parse(r.updated_at)).filter(t => !Number.isNaN(t)).sort((a, b) => b - a)[0];
    const method = view.rows.find(r => r.retrieval_method)?.retrieval_method;
    const searched = view.kind === 'search' && !view.pending && !view.error
      ? `Searched this profile’s active scope for “${view.term}”${method ? ` using ${method}` : ''}${view.status ? ` · status ${view.status}` : ''}.` : null;
    return h('section', {className:'pm-shelf'},
      h('header', {className:'pm-head'}, h('div', null, h('p', {className:'pm-label'}, 'MEMORY LIBRARY'), h('h1', null, 'Palimpsest'),
        h('p', {className:'pm-muted'}, 'Browse and search the durable memories indexed for this Hermes VM.')),
        h('span', {className:'pm-badge'}, health ? (health.status === 'ok' ? 'Authority available' : 'Authority status unavailable') : health === false ? 'Authority unavailable' : 'Checking authority…')),
      h(Usage, {report:usage}),
      h('p', {className:'pm-muted', 'aria-live':'polite'}, `Chat cognition: ${cognition || 'Checking…'}`),
      cognition === 'Disabled' ? null : h('section', {className:'pm-card', 'aria-label':'Cognition preview'},
        h('h2', null, 'Cognition preview'),
        h('p', {className:'pm-muted'}, 'Preview shows memory references only. It does not enable cognition in Hermes chat.'),
        h('form', {className:'pm-controls', onSubmit:runPreview},
          h('input', {'aria-label':'Cognition preview query', placeholder:'Enter a query to preview exact references', value:previewQuery, maxLength:512, onChange:e => {setPreviewQuery(e.target.value); ++previewRequest.current; setPreview({state:'idle', refs:[]});}}),
          h('button', {type:'submit', disabled:preview.state === 'loading'}, preview.state === 'loading' ? 'Previewing…' : 'Preview')),
        preview.state === 'error' ? h('p', {role:'status'}, 'Preview unavailable. No references were retained. Sign in again and check the selected profile. If preview is not enabled, ask the sign-in administrator to verify provider, user_id and org_id. Without those values, stop. The owner can run hermes palimpsest cognition grant-preview --confirm with verified identity JSON on stdin. This grants preview only, not chat access.') : null,
        preview.state === 'ok' ? h('ul', {'aria-live':'polite'}, preview.refs.length ? preview.refs.map(ref => h('li', {key:`${ref.id}:${ref.revision}`, style:{overflowWrap:'anywhere'}}, `${ref.id} · revision ${ref.revision}`)) : h('li', null, 'No exact references returned.')) : null),
      h('form', {className:'pm-controls', onSubmit:e => {e.preventDefault(); const q = query.trim(); if (q) load('search', 0, q); else load();}},
        h('input', {'aria-label':'Search memories', placeholder:'Search memories by topic or meaning…', value:query, maxLength:512, onChange:e => setQuery(e.target.value)}),
        h('button', {type:'submit'}, 'Search'), h('button', {type:'button', onClick:() => {setQuery(''); load();}}, 'Browse all')),
      h('div', {className:`pm-status pm-state-${state.kind}`, 'data-state':state.kind, 'aria-live':'polite'}, state.text),
      searched ? h('p', {className:'pm-muted', 'data-testid':'searched'}, searched) : null,
      !view.pending && !view.error && Number.isFinite(newest) ? h('p', {className:'pm-muted', 'data-testid':'freshness'}, `Freshness: newest memory shown was updated ${day(new Date(newest).toISOString())}.`) : null,
      step ? h('div', {className:'pm-controls', 'data-testid':'next-step'}, h('span', null, `Next step: ${step.text}`), step.action ? h('button', {type:'button', onClick:() => run(step.action)}, step.label) : null) : null,
      h('div', {className:'pm-grid'}, view.rows.map(row => {
        const records = view.evidence?.records?.[row.id];
        return h('details', {key:row.id, className:'pm-card'},
          h('summary', null, h('span', {className:'pm-chip'}, source(row)), h('span', {className:'pm-copy'}, row.content),
            h('span', {className:'pm-meta'}, [row.category, row.updated_at ? day(row.updated_at) : null].filter(Boolean).join(' · '))),
          h('div', {className:'pm-detail'}, h('p', null, row.content),
            h('small', null, `Source ${row.source || 'unknown'} · Revision ${row.revision ?? 'unknown'} · ${row.id}`),
            row.conflict ? h('p', {className:'pm-conflict'}, row.conflict) : null,
            Array.isArray(row.entities) && row.entities.length ? h('p', {className:'pm-muted'}, `Entities: ${row.entities.join(', ')}`) : null,
            view.kind === 'search' ? h('p', {className:'pm-why'}, why(row)) : null,
            records ? h('p', {className:'pm-muted'}, `Source evidence: ${records.map(e => `${e.stale_status || 'unknown'}, ${e.review_status || 'unreviewed'}`).join('; ')}.`) : null,
            h('button', {type:'button', onClick:() => inspect(row.id)}, 'Inspect revisions'),
            h(Revisions, {entry:inspected[row.id]})));
      })),
      view.kind === 'browse' && !view.pending && !view.error ? h('nav', {className:'pm-controls', 'aria-label':'Memory pages'},
        h('button', {type:'button', disabled:!view.offset, onClick:() => load('browse', Math.max(0, view.offset - 20))}, 'Previous'),
        h('button', {type:'button', disabled:view.next == null, onClick:() => load('browse', view.next)}, 'Next')) : null,
      h('footer', {className:'pm-muted'}, 'Read-only view. Use the Hermes memory tool to update built-in entries. Entries withheld by the privacy filter are not shown.'));
  }
  window.__HERMES_PLUGINS__.register('palimpsest', PageBoundary);
})();
