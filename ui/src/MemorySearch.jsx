import React,{useId,useRef,useState} from 'react';
import {LifecycleBadges} from './LifecycleLabels.jsx';
import {ANY_LOCAL_FILTER,LOCAL_SEARCH_FILTERS,emptyLocalSearchFilters,hasLocalSearchFilters,localSearchFilterOptions,visibleLocalSearchIndexes} from './local-search-filters.mjs';
import {buildSearchReceipt,searchReceiptPreview} from './search-receipt.mjs';

const SEARCH_QUERY_MAX_LENGTH=200,SEARCH_QUERY_NEAR_LIMIT=180,SEARCH_RESPONSE_CAP=20,RECENT_SEARCH_CAP=8;
function Badge({children}){return <span className="badge">{children??'unknown'}</span>}

function EffectiveSearchScope({scope,query}) {
  const valid=scope?.version==='effective-search-scope-v1';
  const complete=valid&&['namespace','workspace','workspace_coverage','visibility_mode'].every(key=>scope[key]!==undefined);
  const coverage=Array.isArray(scope?.workspace_coverage)?[
    scope.workspace_coverage.includes('authorized_workspace')&&scope.workspace,
    scope.workspace_coverage.includes('same_namespace_global')&&'Global (same namespace)',
  ].filter(Boolean).join(' · '):'';
  const visibility=scope?.visibility_mode==='global_workspace_and_current_principal_owned'
    ?'Global and workspace-visible records, plus agent/private records owned by the current principal'
    :undefined;
  const values=[
    ['Namespace',scope?.namespace],
    ['Workspace',scope?.workspace],
    ['Workspace coverage',coverage||undefined],
    ['Visibility mode',visibility],
  ];
  return <section className="search-effective-scope" aria-labelledby="search-effective-scope-heading">
    <div className="search-effective-scope-heading">
      <h2 id="search-effective-scope-heading">Effective authorized scope</h2>
      <span className={'search-effective-scope-status '+(complete?'reported':valid?'partial':'unreported')}>
        {complete?'SCOPE REPORTED':valid?'SCOPE PARTIALLY REPORTED':'SCOPE NOT REPORTED'}
      </span>
    </div>
    {valid?<dl className="search-effective-scope-fields">{values.map(([label,value])=><div key={label}><dt>{label}</dt><dd>{value||'Not reported'}</dd></div>)}</dl>
      :<p className="search-effective-scope-unreported" role="status">This search response did not report its effective scope. No workspace or visibility was inferred.</p>}
    <p className="search-effective-scope-caption">Scope reported for the successful “{query}” search response.</p>
  </section>;
}

export default function Search({api,inspect,authError,onOpenLibrary,recentSearches=[],onSearchSucceeded,onClearRecentSearches,sessionState}) {
  const savedQuery=sessionState?.current?.searchUi?.query;
  const [query,setQuery]=useState(typeof savedQuery==='string'?savedQuery.slice(0,SEARCH_QUERY_MAX_LENGTH):'');
  const [data,setData]=useState(null),[dataQuery,setDataQuery]=useState(''),[attemptQuery,setAttemptQuery]=useState('');
  const [localFilters,setLocalFilters]=useState(emptyLocalSearchFilters);
  const [receiptNotice,setReceiptNotice]=useState(''),[receiptFallback,setReceiptFallback]=useState('');
  const [busy,setBusy]=useState(false),[error,setError]=useState(''),[activeIndex,setActiveIndex]=useState(-1);
  const queryLimitDescriptionId=useId(),composing=useRef(false),queryInput=useRef(null),resultRefs=useRef([]);
  if(sessionState?.current)sessionState.current.searchUi={query};

  async function submit(event) {
    event.preventDefault();
    if(event.nativeEvent?.isComposing||composing.current)return;
    const submittedQuery=query.trim();if(!submittedQuery)return;
    setBusy(true);setError('');setAttemptQuery(submittedQuery);setActiveIndex(-1);
    try {
      const response=await api('search',{query:submittedQuery});
      setData(response);setDataQuery(submittedQuery);setReceiptNotice('');setReceiptFallback('');
      setLocalFilters(emptyLocalSearchFilters());
      const count=Array.isArray(response?.results)?response.results.length:0;
      setActiveIndex(count?0:-1);onSearchSucceeded?.(submittedQuery);
    } catch(reason) {
      if(reason.status===401||reason.status===403){setData(null);setDataQuery('');setLocalFilters(emptyLocalSearchFilters());setActiveIndex(-1);setReceiptNotice('');setReceiptFallback('');authError?.(reason)}
      setError(reason.message||'Search request unavailable');
    } finally {setBusy(false)}
  }

  function clearResults(){setData(null);setDataQuery('');setAttemptQuery('');setError('');setLocalFilters(emptyLocalSearchFilters());setActiveIndex(-1);setReceiptNotice('');setReceiptFallback('')}
  async function copyReceipt(){
    const receipt=buildSearchReceipt(dataQuery,data);
    setReceiptNotice('');setReceiptFallback('');
    try{
      if(!navigator.clipboard?.writeText)throw new Error('Clipboard unavailable');
      await navigator.clipboard.writeText(receipt);setReceiptNotice('Receipt copied. Query and returned IDs are included; statement text is excluded.');
    }catch{
      setReceiptFallback(receipt);setReceiptNotice('Clipboard access is unavailable. Select the bounded preview and copy it manually. Nothing was sent.');
    }
  }
  function rejectOverLimitPaste(event) {
    const input=event.currentTarget,clipboard=event.clipboardData;
    const text=clipboard?.getData('text/plain')??clipboard?.getData('text')??'';
    const start=input.selectionStart??input.value.length,end=input.selectionEnd??start;
    if(input.value.length-(end-start)+text.length>SEARCH_QUERY_MAX_LENGTH)event.preventDefault();
  }
  function moveResult(direction) {
    if(!visibleIndexes.length)return;
    const position=visibleIndexes.indexOf(activeIndex);
    const nextPosition=Math.max(0,Math.min(visibleIndexes.length-1,(position<0?0:position)+direction));
    const next=visibleIndexes[nextPosition];
    setActiveIndex(next);resultRefs.current[next]?.focus();
  }
  function handleResultKeyDown(event,index) {
    if(event.target!==event.currentTarget)return;
    if(event.key==='ArrowDown'||event.key==='ArrowUp'){
      event.preventDefault();setActiveIndex(index);moveResult(event.key==='ArrowDown'?1:-1);
    } else if(event.key==='Enter'){
      event.preventDefault();setActiveIndex(index);openInspector(index);
    }
  }
  function openInspector(index) {
    const row=data?.results?.[index];if(!row)return;
    const sequence=visibleIndexes.map(resultIndex=>data.results[resultIndex]);
    inspect(row.id,{sequence:{kind:'search',ids:sequence.map(item=>item.id)},returnContext:{kind:'search',query:dataQuery,index:visibleIndexes.indexOf(index)}});
  }
  const results=Array.isArray(data?.results)?data.results:[];
  const receiptPreview=searchReceiptPreview(dataQuery,data);
  const visibleIndexes=visibleLocalSearchIndexes(results,localFilters);
  const activeVisiblePosition=visibleIndexes.indexOf(activeIndex);
  function changeLocalFilter(key,value) {
    const next={...localFilters,[key]:value};
    const nextIndexes=visibleLocalSearchIndexes(results,next);
    setLocalFilters(next);
    if(!nextIndexes.includes(activeIndex))setActiveIndex(nextIndexes[0]??-1);
  }
  function clearLocalFilters() {
    const cleared=emptyLocalSearchFilters();
    const nextIndexes=visibleLocalSearchIndexes(results,cleared);
    setLocalFilters(cleared);setActiveIndex(nextIndexes[0]??-1);
  }
  const priorSearch=results.length?`Previous results for “${dataQuery}” remain visible.`:data?`The previous search for “${dataQuery}” returned no eligible results.`:'No earlier results are available.';
  const searchStatus=busy?`Retrieving results for “${attemptQuery}”. ${priorSearch}`:error?`Search for “${attemptQuery}” failed: ${error} ${results.length?`Showing previous results for “${dataQuery}”.`:data?`The previous search for “${dataQuery}” returned no eligible results.`:'There are no earlier results to show.'}`:data&&dataQuery!==query.trim()?(results.length?`Showing results for “${dataQuery}”. These results do not match the current search text.`:`The search for “${dataQuery}” returned no results. It does not match the current search text.`):'';
  const remaining=SEARCH_QUERY_MAX_LENGTH-query.length,remainingLabel=remaining===1?'character':'characters';
  const recent=Array.isArray(recentSearches)?recentSearches.slice(0,RECENT_SEARCH_CAP):[];
  const inventoryIntent=()=>onOpenLibrary?.({source:'search',query:dataQuery,nonce:`search-${Date.now()}-${Math.random().toString(36).slice(2,8)}`});

  return <div className="evidence-search">
    <form className="search-form" onSubmit={submit}>
      <label>Search evidence<input ref={queryInput} aria-label="Search evidence" required maxLength={SEARCH_QUERY_MAX_LENGTH} value={query} onChange={event=>setQuery(event.target.value)} onPaste={rejectOverLimitPaste} onCompositionStart={()=>{composing.current=true}} onCompositionEnd={()=>{composing.current=false}} onKeyDown={event=>{if(event.key==='Enter'&&(composing.current||event.nativeEvent.isComposing)){event.preventDefault();event.stopPropagation()}}} aria-describedby={queryLimitDescriptionId} placeholder="What do you want to recall?"/><span id={queryLimitDescriptionId} className="small">Maximum {SEARCH_QUERY_MAX_LENGTH} characters.</span></label>
      <button className="primary" disabled={busy||!query.trim()}>{error&&attemptQuery===query.trim()?'Retry search':'Run search'}</button>
    </form>
    <p id="search-query-count" className="small search-query-count" role="status" aria-live="polite" aria-atomic="true">{query.length>=SEARCH_QUERY_NEAR_LIMIT?(remaining===0?`Character limit reached (${SEARCH_QUERY_MAX_LENGTH} of ${SEARCH_QUERY_MAX_LENGTH}).`:`${remaining} ${remainingLabel} remaining (${query.length} of ${SEARCH_QUERY_MAX_LENGTH}).`):''}</p>
    {recent.length>0&&<details className="recent-searches"><summary>Recent searches in this session ({recent.length})</summary><div className="recent-search-list">{recent.map((item,index)=>{const value=typeof item==='string'?item:item?.query;return typeof value==='string'&&value.length>0?<button type="button" key={`${index}:${value}`} onClick={()=>{setQuery(value.slice(0,SEARCH_QUERY_MAX_LENGTH));queryInput.current?.focus()}}>{value}</button>:null})}</div><button type="button" className="clear-recent-searches" onClick={()=>onClearRecentSearches?.()}>Clear recent searches</button></details>}
    {searchStatus&&<p className="retained-search-status" role="status">{searchStatus}</p>}
    {(data||error)&&<button type="button" onClick={clearResults} disabled={busy}>Clear results</button>}
    {data&&<>
      <div className="search-summary" role="status" aria-live="polite" aria-atomic="true"><span>Results returned for {dataQuery}</span><Badge>{data.retrieval_method||data.strategy||'Engine-ranked results'}</Badge><span><b>{results.length}</b> returned · response cap {SEARCH_RESPONSE_CAP} · eligible recall evidence; stored inventory is a separate view, not a result total</span></div>
      <EffectiveSearchScope scope={data.effective_search_scope} query={dataQuery}/>
      <section className="search-receipt" aria-labelledby="search-receipt-heading">
        <div className="search-receipt-heading"><div><h2 id="search-receipt-heading">Search receipt</h2><p>Copies the query and metadata from this successful response, plus returned result IDs. Statement text is always excluded.</p></div><button type="button" onClick={copyReceipt}>Copy receipt</button></div>
        <dl className="search-receipt-preview"><div><dt>Query included</dt><dd>{receiptPreview.query}</dd></div><div><dt>Method</dt><dd>{receiptPreview.method}</dd></div><div><dt>Effective scope included</dt><dd>{receiptPreview.scope.join(' · ')||'Not reported by this response'}</dd></div><div><dt>Returned result IDs</dt><dd>{receiptPreview.ids.join(', ')||'None reported'}{receiptPreview.atResponseCap?' · at response cap; completeness not reported':''}</dd></div><div><dt>Search time</dt><dd>Not reported by this response</dd></div></dl>
        <p className="search-receipt-boundary">Review the query before copying. Search time, stale status, or truncation are included only when the response reports them; otherwise the receipt says not reported.</p>
        {receiptNotice&&<p className="search-receipt-status" role="status" aria-live="polite">{receiptNotice}</p>}
        {receiptFallback&&<label className="search-receipt-fallback">Selectable receipt preview<textarea readOnly value={receiptFallback} onFocus={event=>event.currentTarget.select()} rows={Math.min(12,receiptFallback.split('\n').length)} /></label>}
      </section>
      {results.length>0&&<section className="search-local-filters" aria-labelledby="search-local-filters-heading">
        <h2 id="search-local-filters-heading">Narrow these returned results</h2>
        <div className="search-local-filter-controls">{LOCAL_SEARCH_FILTERS.map(field=><label key={field.key}>{field.label}<select aria-label={field.label} value={localFilters[field.key]} onChange={event=>changeLocalFilter(field.key,event.target.value)}><option value={ANY_LOCAL_FILTER}>Any</option>{localSearchFilterOptions(results,field).map(option=><option key={option.value} value={option.value}>{option.label}</option>)}</select></label>)}</div>
        <p className="search-local-filter-help">Options come only from the {results.length} rows in the successful “{dataQuery}” response. Filtering stays local; search is not rerun.</p>
        <p className="search-local-filter-count" role="status" aria-live="polite" aria-atomic="true">{results.length} returned · {visibleIndexes.length} visible · original rank order retained</p>
        <button type="button" className="search-clear-local-filters" onClick={clearLocalFilters} disabled={!hasLocalSearchFilters(localFilters)}>Clear local filters</button>
      </section>}
      {visibleIndexes.length>0&&<p className="search-active-result" role="status" aria-live="polite">{activeVisiblePosition>=0?`Result ${activeVisiblePosition+1} of ${visibleIndexes.length} visible results active.`:'No result selected.'} Use Up and Down Arrow to move; Enter opens the record.</p>}
      {results.length>0&&<p className="search-lifecycle-boundary">Lifecycle labels below were returned with the successful “{dataQuery}” search. They describe stored metadata and do not establish recall eligibility.</p>}
      {visibleIndexes.length>0&&<div className="search-result-list" aria-label={`Visible returned search results for ${dataQuery}`}>{visibleIndexes.map(index=>{const row=results[index];return <article data-search-result data-result-index={index} ref={element=>{resultRefs.current[index]=element}} tabIndex={activeIndex===index?0:-1} aria-current={activeIndex===index?'true':undefined} onFocus={()=>setActiveIndex(index)} onKeyDown={event=>handleResultKeyDown(event,index)} className={'search-result '+(activeIndex===index?'active-result':'')} key={row.id}>
        <div className="search-result-heading"><div className="tags"><Badge>{row.category}</Badge>{row.retrieval_method&&<Badge>{row.retrieval_method}</Badge>}{row.provenance_status&&<Badge>{row.provenance_status}</Badge>}</div><span className="search-rank">{row.rank!=null?`Rank ${row.rank}`:''}</span></div>
        <div className="search-result-lifecycle" aria-label={`Lifecycle metadata returned with result ${index+1} for ${dataQuery}`}><span className="search-result-lifecycle-label">Stored lifecycle · reported fields</span><LifecycleBadges record={row}/></div>
        <section className="search-result-memory-statement" aria-label={`Stored memory statement, result ${index+1}`}><span>Memory statement</span><p className="search-result-content">{row.content}</p></section>
        <section className="search-result-passage-unavailable" aria-label={`Source passage context for result ${index+1}`}>
          <span className="search-result-passage-label">Passage context not returned</span>
          <p>No passage excerpt accompanied this result. The memory statement is not a substitute for source context.</p>
        </section>
        <div className="search-result-footer"><span>{[row.source,row.location,row.revision].filter(Boolean).join(' · ')||row.id}</span><button type="button" onClick={()=>{setActiveIndex(index);openInspector(index)}}>Inspect record <span aria-hidden="true">↗</span></button></div>
      </article>})}</div>}
      {results.length>0&&!visibleIndexes.length&&<div className="search-local-empty"><h3>No local matches</h3><p>0 visible · {results.length} returned. Clear one or more local filters to view the unchanged original response.</p></div>}
      {!results.length&&<div className="empty">No eligible evidence matched “{dataQuery}”. This does not mean the stored inventory is empty.</div>}
      <aside className="search-boundary"><div><h2>Stored inventory is different from eligible recall</h2><p>Recall results contain only evidence eligible in this workspace. The library lists active stored records and does not provide a recall result count.</p></div><div className="search-boundary-actions"><button type="button" onClick={()=>onOpenLibrary?.()}>Browse stored inventory <span aria-hidden="true">↗</span></button>{results.length>0&&<button type="button" onClick={inventoryIntent}>Filter inventory by this phrase</button>}</div></aside>
    </>}
    {!data&&!busy&&!error&&<div className="search-empty">Submit a query to search evidence currently eligible in this workspace.</div>}
  </div>;
}
