import React,{useEffect,useLayoutEffect,useRef,useState} from 'react';
import {LifecycleBadges} from './LifecycleLabels.jsx';
import {LIFECYCLE_LEGEND} from './lifecycle-model.mjs';
import {libraryStart,matchesLibraryOrigin} from './library-intent.mjs';
import {formatLibraryPageRange} from './library-range.mjs';

const PAGE_SIZES=[10,25,50,100];
const FACETS=[
  ['lifecycle_status','Lifecycle status'],
  ['provenance_status','Provenance status'],
  ['stale_status','Freshness'],
  ['conflict_status','Conflict'],
];
const shortLabel=value=>String(value).replaceAll('_',' ');
const requestKey=value=>JSON.stringify(value);
function previousFilterDescription(key) {
  try {
    const saved=JSON.parse(key);
    const value=(label,raw)=>`${label}: ${typeof raw==='string'&&raw?`“${raw}”`:'all'}`;
    return [value('Text',saved.query),value('Category',saved.category),value('Provenance',saved.provenance),
      ...FACETS.map(([facet,label])=>value(label,saved[facet])),`page ${saved.page} · ${saved.page_size} per page`].join(' · ');
  } catch { return 'Filter details unavailable'; }
}
const facetChoices=(key,counts)=>{
  if(key==='lifecycle_status')return counts?.active?['active']:[];
  const documented=[...new Set(LIFECYCLE_LEGEND.filter(item=>item.key===key).map(item=>item.state))];
  return counts?.unknown?[...documented,'unknown']:documented;
};

function Badge({children}){return <span className="badge">{children??'unknown'}</span>}

function CompareRecords({records,details,loading,error,onClose}) {
  if(records.length!==2)return null;
  const fields=[['Record ID','id'],['Full statement','content'],['Scope','scope'],['Visibility','visibility'],
    ['Record state','status'],['Provenance','provenance_status'],['Freshness','stale_status'],
    ['Conflict','conflict_status'],['Created','created_at']];
  const values=records.map((fallback,index)=>details[index]?.record||fallback);
  return <section className="library-compare" aria-label="Read-only record comparison">
    <header><h3>Compare records</h3><button type="button" onClick={onClose}>Close comparison</button></header>
    <p>Side-by-side stored values only. No record is ranked or selected as a winner.</p>
    {loading&&<p role="status">Loading the two selected records’ available details…</p>}{error&&<p role="alert">{error}</p>}
    <div className="library-compare-grid"><span aria-hidden="true" />{records.map(row=><code key={row.id}>{row.id}</code>)}
      {fields.map(([label,key])=><React.Fragment key={key}><b>{label}</b>{values.map((row,index)=><div key={row.id||records[index].id} className="library-compare-value">{row[key]===undefined||row[key]===null||row[key]===''?'Not available':String(row[key])}</div>)}</React.Fragment>)}
      <b>Provenance evidence</b>{records.map((row,index)=><div key={row.id} className="library-compare-value">{details[index]?.provenance?JSON.stringify(details[index].provenance,null,2):'Not available'}</div>)}
      <b>Correction history</b>{records.map((row,index)=>{const events=details[index]?.history?.events;return <div key={row.id} className="library-compare-value">{Array.isArray(events)?events.length?events.map((event,eventIndex)=>`${event.event||event.action||event.kind||'Event'} · ${event.created_at||event.timestamp||'time not reported'}`).join('\n'):'No correction events returned.':'History unavailable.'}</div>})}
    </div>
  </section>;
}

export default function MemoryLibrary({api,overview,inspect,authError,initialFilterIntent,onFilterIntentConsumed,sessionState,refreshKey=0,densityPreference='comfortable',onDensityPreferenceChange=()=>{}}) {
  const saved=sessionState?.current?.library||{};
  const initial=libraryStart(initialFilterIntent,saved),initialQuery=initial.query;
  const [page,setPage]=useState(()=>initialFilterIntent?1:Number.isSafeInteger(saved.page)&&saved.page>=1&&saved.page<=100000?saved.page:1),[pageSize,setPageSize]=useState(PAGE_SIZES.includes(saved.pageSize)?saved.pageSize:25);
  const [draft,setDraft]=useState(initialQuery),[category,setCategory]=useState(initial.category),[provenance,setProvenance]=useState(initial.provenance);
  const [facet,setFacet]=useState(initial.facet),[origin,setOrigin]=useState(initial.origin);
  const [query,setQuery]=useState(initialQuery),[data,setData]=useState(null),[dataKey,setDataKey]=useState('');
  const [loading,setLoading]=useState(false),[error,setError]=useState(''),[retryCount,setRetryCount]=useState(0),[dataStale,setDataStale]=useState(false);
  const [expanded,setExpanded]=useState(()=>new Set()),[compareIds,setCompareIds]=useState([]);
  const [compareDetails,setCompareDetails]=useState([]),[compareLoading,setCompareLoading]=useState(false),[compareError,setCompareError]=useState('');
  const appliedIntent=useRef(null),densityAnchor=useRef(null);
  const filters={page,page_size:pageSize,query,category,provenance,...facet};
  const activeKey=requestKey(filters);
  const facetOptions=overview?.inventory?.by_lifecycle||{};

  function changeDensity(next){
    if(next===densityPreference)return;
    const visible=[...document.querySelectorAll('#workspace-main .library-record')].find(row=>{const rect=row.getBoundingClientRect();return rect.bottom>0&&rect.top<window.innerHeight});
    densityAnchor.current=visible?{id:visible.dataset.record,top:visible.getBoundingClientRect().top}:null;
    onDensityPreferenceChange(next);
  }
  useLayoutEffect(()=>{
    const anchor=densityAnchor.current;densityAnchor.current=null;
    if(!anchor)return;
    const row=[...document.querySelectorAll('#workspace-main .library-record')].find(node=>node.dataset.record===anchor.id);
    if(row){const delta=row.getBoundingClientRect().top-anchor.top;if(Math.abs(delta)>.5)window.scrollBy(0,delta)}
  },[densityPreference]);

  useEffect(()=>{
    if(sessionState?.current)sessionState.current.library={page,pageSize,draft,category,provenance,facet,query,origin};
  },[sessionState,page,pageSize,draft,category,provenance,facet,query,origin]);

  useEffect(()=>{
    if(!initialFilterIntent||!initialFilterIntent.nonce||appliedIntent.current===initialFilterIntent.nonce)return;
    appliedIntent.current=initialFilterIntent.nonce;
    const next=libraryStart(initialFilterIntent);
    setDraft(next.query);setQuery(next.query);setCategory(next.category);setProvenance(next.provenance);setFacet(next.facet);setOrigin(next.origin);
    setPage(1);setExpanded(new Set());setCompareIds([]);
    onFilterIntentConsumed?.(initialFilterIntent.nonce);
  },[initialFilterIntent,onFilterIntentConsumed]);

  useEffect(()=>{
    let current=true;
    if(compareIds.length!==2){setCompareDetails([]);setCompareError('');setCompareLoading(false);return()=>{current=false}};
    setCompareLoading(true);setCompareError('');
    Promise.all(compareIds.map(id=>api('memory',{id}))).then(details=>{if(current)setCompareDetails(details)})
      .catch(reason=>{if(current){setCompareDetails([]);setCompareError(reason?.message||'Comparison details are unavailable.');if(reason?.status===401||reason?.status===403){setCompareIds([]);setData(null);setDataKey('');setDataStale(true);authError?.(reason)}}})
      .finally(()=>{if(current)setCompareLoading(false)});
    return()=>{current=false};
  },[compareIds,api,authError]);

  useEffect(()=>{
    let current=true;setLoading(true);setError('');setDataStale(true);
    api('memories',filters).then(result=>{if(current){setData(result);setDataKey(activeKey);setDataStale(false)}})
      .catch(reason=>{if(current){
        const message=String(reason?.message||'Collection request unavailable');setError(message);
        setDataStale(true);
        if(reason?.status===401||reason?.status===403){setData(null);setDataKey('');authError?.(reason)}
      }})
      .finally(()=>{if(current)setLoading(false)});
    return()=>{current=false};
  },[page,pageSize,query,category,provenance,facet.lifecycle_status,facet.provenance_status,facet.stale_status,facet.conflict_status,refreshKey,retryCount]);

  const clear=()=>{setOrigin(null);setDraft('');setQuery('');setCategory('');setProvenance('');setFacet({lifecycle_status:'',provenance_status:'',stale_status:'',conflict_status:''});setPage(1);setExpanded(new Set());setCompareIds([])};
  const removeFilter=key=>{
    if(key==='query'){setQuery('');setDraft('')}
    else if(key==='category')setCategory('')
    else if(key==='provenance')setProvenance('')
    else setFacet(current=>({...current,[key]:''}));
    setPage(1);
  };
  const toggleCompare=id=>setCompareIds(current=>current.includes(id)?current.filter(value=>value!==id):current.length<2?[...current,id]:current);
  const byId=new Map((data?.items||[]).map(row=>[row.id,row]));
  const compareRows=compareIds.map(id=>byId.get(id)).filter(Boolean);
  const currentResults=data&&dataKey===activeKey&&!dataStale;
  const filtered=Boolean(query||category||provenance||Object.values(facet).some(Boolean));
  const rangeExpectation=currentResults?{page,pageSize}:undefined;
  const responseRange=data?formatLibraryPageRange(data,rangeExpectation):null;
  const responseTime=data?.sampled_at||data?.snapshotTime;
  const activeChips=[['query','Text',query],['category','Category',category],['provenance','Provenance label',provenance],...FACETS.map(([key,label])=>[key,label,facet[key]])].filter(([, ,value])=>value);

  return <>
    {origin&&<section className="library-origin-note" aria-label="Library navigation context"><h2>{origin.source==='lifecycle'?'From Lifecycle':'From Search'}</h2>{origin.facet?<p>Originating facet: <b>{FACETS.find(([key])=>key===origin.facet.key)?.[1]} = {shortLabel(origin.facet.state)}</b>. Originating snapshot reported <strong>{origin.reportedCount===null?'Not reported':origin.reportedCount.toLocaleString()}</strong> matching active records. This is separate from the returned total and records per page below.</p>:origin.source==='search'&&!origin.unsupported&&!origin.general?<p>Text filter from Search: <q>{origin.query}</q>. This is an active-inventory text match; it does not reproduce recall eligibility, scores, or ranking.</p>:<p>{origin.unsupported?'The requested filter was unsupported. This is the general active library.':origin.source==='lifecycle'?'General active library. Historical maintenance findings are not applied as a filter.':'General active library. No recall query or eligibility filter was applied.'}</p>}{!matchesLibraryOrigin(origin,filters)&&!origin.unsupported&&<p>Current filters have changed. The originating context does not describe this result set.</p>}<p>Inventory is read-only and can span multiple pages; counts may change after the originating snapshot.</p><button type="button" onClick={()=>setOrigin(null)}>Dismiss navigation context</button></section>}
    <section className="library-density" aria-label="Reading density">
      <div className="library-density-heading"><h2>Reading density</h2><p>Fit more rows while keeping statements and metadata readable.</p><p className="library-density-compact-note">Compact rows · text size and control targets preserved</p></div>
      <div className="library-density-choices" role="group" aria-label="Reading density">
        <button type="button" aria-pressed={densityPreference==='comfortable'} onClick={()=>changeDensity('comfortable')}>Comfortable</button>
        <button type="button" aria-pressed={densityPreference==='compact'} onClick={()=>changeDensity('compact')}>Compact</button>
      </div>
      <button type="button" className="library-density-reset" onClick={()=>changeDensity('comfortable')}>Reset density</button>
      <p className="library-density-session-note">This browser session · resets at sign-out</p>
    </section>
    <form className="filters library-filters" onSubmit={event=>{event.preventDefault();setPage(1);setQuery(draft.trim());setExpanded(new Set());setCompareIds([])}}>
      <label>Filter text<input value={draft} onChange={event=>setDraft(event.target.value)} placeholder="Find text in stored records" maxLength={200}/></label>
      <label>Category<select value={category} onChange={event=>{setPage(1);setCategory(event.target.value);setCompareIds([])}}><option value="">All categories</option>{Object.keys(overview?.inventory?.by_category||{}).map(value=><option key={value} value={value}>{shortLabel(value)}</option>)}</select></label>
      <label>Provenance label<select value={provenance} onChange={event=>{setPage(1);setProvenance(event.target.value);setCompareIds([])}}><option value="">All provenance</option>{Object.keys(overview?.inventory?.by_provenance||{}).map(value=><option key={value} value={value}>{shortLabel(value)}</option>)}</select></label>
      {FACETS.map(([key,label])=><label key={key}>{label}<select value={facet[key]} onChange={event=>{setPage(1);setFacet(current=>({...current,[key]:event.target.value}));setCompareIds([])}}><option value="">All {label.toLowerCase()}</option>{facetChoices(key,facetOptions[key]).map(value=><option key={value} value={value}>{shortLabel(value)}</option>)}</select></label>)}
      <label>Records per page<select aria-label="Records per page" value={pageSize} onChange={event=>{setPageSize(Number(event.target.value));setPage(1)}}>{PAGE_SIZES.map(size=><option key={size} value={size}>{size}</option>)}</select></label>
      <button type="submit">Apply filters</button>
      {(draft||query||category||provenance||Object.values(facet).some(Boolean))&&<button type="button" onClick={clear}>Clear filters</button>}
    </form>
    <section className="library-filter-help" aria-labelledby="library-filter-help-title">
      <h2 id="library-filter-help-title">How text matching works</h2>
      <span className="library-filter-help-tag">Case-insensitive literal substring</span>
      <p>The filter is trimmed, case-folded, and matched as a substring of stored record content. It does not search source, location, or provenance fields.</p>
      <h3>Try this</h3>
      <p><code>rotation guard</code> matches “Rotation guard restores the lease.” The characters must appear together in the stored content.</p>
      <p><code>"rotation guard"</code> includes literal quotation marks; they are not phrase syntax. <code>route AND retry</code> searches those exact characters; AND is not an operator.</p>
      <p>Quotes, punctuation, and <code>*</code> are literal. OR, grouping, wildcards, and regular-expression operators are not supported. Empty or whitespace-only text adds no text filter.</p>
      <p className="library-filter-help-boundary">Text filtering applies to the current authorized active inventory before pagination. The total counts matching active records in that inventory; each page shows only its requested slice. The inventory read accepts at most 10,000 records and fails closed if the backend reports more. Counts can change when inventory refreshes.</p>
    </section>
    {activeChips.length>0&&<div className="library-filter-chips" aria-label="Applied filters" aria-live="polite">{activeChips.map(([key,label,value])=><span className="library-filter-chip" key={key}>{label}: {shortLabel(value)} <button type="button" aria-label={`Remove ${label} filter`} onClick={()=>removeFilter(key)}>×</button></span>)}</div>}
    {error&&<div role="alert" className="error">{error}</div>}
    {error&&<button type="button" className="library-retry" disabled={loading} onClick={()=>setRetryCount(count=>count+1)}>Retry this collection request</button>}
    {error&&data&&<p className="library-stale-notice" role="status">Showing the last successful collection response. Its filters may differ from the current selection; record actions are disabled until refresh succeeds. Previous successful filters: {previousFilterDescription(dataKey)}. The current controls show the failed request.</p>}
    {data&&<section className={'library-range-summary'+(!currentResults?' stale':'')} aria-label={currentResults?'Current collection page range':'Last successful collection page range'} aria-live="polite">
      <div><span className="library-range-status">{currentResults?`MATCHING RESPONSE · PAGE ${Number.isSafeInteger(data.page)?data.page:'not reported'}`:'LAST SUCCESSFUL RESPONSE · STALE'}</span><strong>{responseRange.range}</strong></div>
      <p>{!currentResults?`Last successful response ${responseTime||'time not reported'}`:responseRange.detail}</p>
      {!currentResults&&<><p>{responseRange.detail}</p><p className="library-range-explanation">The current page request has not succeeded. This range and the displayed rows remain from the prior matching response.</p></>}
    </section>}
    <div className="library-population"><b>{currentResults?`${data.total} active records`:data?'Previous collection response':error?'Collection unavailable':'Loading collection…'}</b><span role="status">{loading?'Updating…':currentResults?`${data.page_size??pageSize} per page · scoped inventory`:data?'Previous results are stale':error?'No count reported':'Scoped inventory'}</span></div>
    {!loading&&!error&&currentResults&&!data.items.length&&<div className="empty">{filtered?'No records match these filters.':'No active records are available in this inventory.'}</div>}
    {data&&<div className={'library-records '+(loading?'loading':'')}>
      {data.items.map(record=>{
        const isExpanded=expanded.has(record.id),long=record.content.length>420;
        const selected=compareIds.includes(record.id);
        return <article data-record={record.id} className="library-record" key={record.id}>
          <div className="library-record-main">
            <div className="library-record-status"><Badge>{record.provenance_status}</Badge><span>{record.category||'Category not reported'}</span></div>
            <p className="library-record-meta">{[record.source,record.location,record.created_at].filter(Boolean).join(' · ')||'Source, location, and time not reported'}</p>
            <p className={'library-record-content '+(isExpanded?'expanded':'')}>{isExpanded||!long?record.content:`${record.content.slice(0,420)}…`}</p>
            {long&&<button type="button" className="library-expand" aria-expanded={isExpanded} onClick={()=>setExpanded(current=>{const next=new Set(current);if(next.has(record.id))next.delete(record.id);else next.add(record.id);return next})}>{isExpanded?'Show less':'Show full record'}</button>}
            <LifecycleBadges record={record}/><code className="record-id">{record.id}</code>
          </div>
          <div className="library-record-actions">
            <label><input type="checkbox" checked={selected} disabled={!currentResults||(!selected&&compareIds.length>=2)} onChange={()=>toggleCompare(record.id)}/> Compare</label>
            <button className="library-inspect" disabled={!currentResults||loading} onClick={()=>inspect(record.id,{sequence:{kind:'library',ids:data.items.map(item=>item.id)}})} aria-label={'Inspect memory '+record.id}>Inspect record <span aria-hidden="true">↗</span></button>
          </div>
        </article>;
      })}
    </div>}
    {compareRows.length===2&&<CompareRecords records={compareRows} details={compareDetails} loading={compareLoading} error={compareError} onClose={()=>setCompareIds([])}/>}
    {currentResults&&<div className="pagination library-pagination"><button aria-label="Previous page" disabled={page<=1||loading} onClick={()=>{setCompareIds([]);setPage(value=>value-1)}}>← Previous</button><span>Page {page} of {Math.max(1,data.pages)}</span><button aria-label="Next page" disabled={page>=data.pages||loading} onClick={()=>{setCompareIds([]);setPage(value=>value+1)}}>Next →</button></div>}
  </>;
}
