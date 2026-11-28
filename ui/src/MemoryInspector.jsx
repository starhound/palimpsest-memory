import React,{useCallback,useEffect,useMemo,useRef,useState} from 'react';
import { LifecycleBadges, LifecycleLegend } from './LifecycleLabels.jsx';
import './memory-inspector.css';

const TIMESTAMP_FIELDS=new Set(['created_at','updated_at','captured_at','timestamp','recorded_at','t_valid','t_invalid','valid_from','valid_to','expires_at']);
const URL_FIELDS=new Set(['url','source_url','web_url','document_url','citation_url','canonical_url','uri']);
const CITATION_FIELDS=['source_id','document_id','revision_id','revision','title','path','location','lines','page','url'];
const displayValue=value=>value===null||value===undefined||value===''?'Not reported':typeof value==='string'?value:JSON.stringify(value);

function readableRows(input,prefix='',depth=0) {
  let value=input;
  if(typeof value==='string'){try{value=JSON.parse(value)}catch{return [{key:prefix||'details',label:prefix||'Details',value}]}}
  if(value===null||value===undefined)return [{key:prefix||'details',label:prefix||'Details',value:'Not reported'}];
  if(Array.isArray(value)){
    return value.flatMap((item,index)=>readableRows(item,`${prefix||'Entry'} ${index+1}`,depth+1));
  }
  if(typeof value==='object'){
    const entries=Object.entries(value);
    if(!entries.length)return [{key:prefix||'details',label:prefix||'Details',value:'No additional details'}];
    return entries.flatMap(([key,item])=>{
      const label=(prefix?`${prefix} · `:'')+key.replaceAll('_',' ').replaceAll('.',' · ');
      if(item&&typeof item==='object')return readableRows(item,label,depth+1);
      if(typeof item==='boolean')return [{key,label,value:item?'Yes':'No'}];
      if(item===null||item===undefined||item==='')return [{key,label,value:'Not reported'}];
      return [{key,label,value:item}];
    });
  }
  return [{key:prefix||'details',label:prefix||'Details',value:String(value)}];
}

function timestampParts(value) {
  if(typeof value!=='string'||!value)return {kind:'missing'};
  const hasZone=/(?:Z|[+-]\d{2}:?\d{2})$/i.test(value);
  if(!hasZone)return {kind:'invalid'};
  const date=new Date(value);
  if(!Number.isFinite(date.getTime()))return {kind:'invalid'};
  try {
    const local=new Intl.DateTimeFormat(undefined,{year:'numeric',month:'short',day:'numeric',hour:'numeric',minute:'2-digit',second:'2-digit',timeZoneName:'short'}).format(date);
    return {kind:'valid',local,utc:date.toISOString()};
  } catch { return {kind:'invalid'}; }
}

function FieldValue({row}) {
  if(!TIMESTAMP_FIELDS.has(row.key))return <>{displayValue(row.value)}</>;
  const stamp=timestampParts(row.value);
  if(stamp.kind==='missing')return <>Not reported</>;
  if(stamp.kind!=='valid')return <><span>Unrecognized timestamp</span><details><summary>Original value</summary><code>{String(row.value)}</code></details></>;
  return <><time dateTime={row.value}>{stamp.local} · UTC {stamp.utc}</time><details><summary>Original value</summary><code>{row.value}</code></details></>;
}

function ReadableFields({data,rows:providedRows}) {
  const rows=providedRows||readableRows(data);
  return rows.length?<dl className="memory-inspector-fields">{rows.map((row,index)=><React.Fragment key={`${row.label}:${index}`}><dt>{row.label}</dt><dd><FieldValue row={row}/></dd></React.Fragment>)}</dl>:<p className="memory-inspector-empty">No matching fields.</p>;
}

function HistoryDiff({value}) {
  if(!value||typeof value!=='object')return <p className="memory-inspector-empty">Field diff unavailable in this history response.</p>;
  if(value.status!=='available')return <p className="memory-inspector-empty">The backend reports this correction diff as unavailable; old content was not reconstructed.</p>;
  const fields=value.fields&&typeof value.fields==='object'?Object.entries(value.fields):[];
  if(!fields.length)return <p className="memory-inspector-empty">The backend returned no changed fields for this event.</p>;
  return <div className="memory-history-diff">{fields.map(([name,change])=>{
    const truncated=change?.truncated===true;
    return <section key={name} aria-label={`${name.replaceAll('_',' ')} before and after`}>
      <h5>{name.replaceAll('_',' ')}</h5>
      <div><b>Before</b><p>{change?.old===undefined||change.old===null?'Not reported':String(change.old)}</p></div>
      <div><b>After</b><p>{change?.new===undefined||change.new===null?'Not reported':String(change.new)}</p></div>
      {truncated&&<small>Only the returned excerpt is shown. Omitted bytes: before {change.old_omitted_bytes??'not reported'}, after {change.new_omitted_bytes??'not reported'}.</small>}
    </section>;
  })}</div>;
}

function HistoryEvents({history,filterText,filterType}) {
  let items=history?.events;
  if(typeof items==='string'){try{items=JSON.parse(items)}catch{items=[{detail:items}]}}
  if(!Array.isArray(items))items=items&&typeof items==='object'?[items]:[];
  const typed=items.map((event,index)=>{
    const row=event&&typeof event==='object'?event:{detail:event};
    const eventName=row.event||row.action||row.kind||row.type||`History event ${index+1}`;
    const fields=Object.fromEntries(Object.entries(row).filter(([key])=>!['event','action','kind','type','created_at','timestamp','at','field_diff'].includes(key)));
    return {row,eventName:String(eventName),fields,index};
  });
  const query=filterText.trim().toLocaleLowerCase();
  const filtered=typed.filter(item=>(filterType==='all'||item.eventName===filterType)&&(!query||`${item.eventName} ${JSON.stringify(item.fields)} ${JSON.stringify(item.row.field_diff||{})}`.toLocaleLowerCase().includes(query)));
  const reportedTotal=Number.isSafeInteger(history?.event_count)&&history.event_count>=0?history.event_count:null;
  const newest=typed.at(-1)?.row;
  const newestType=[newest?.event,newest?.action,newest?.kind,newest?.type].find(value=>typeof value==='string'&&value.trim())||null;
  const newestId=typeof newest?.event_id==='string'&&newest.event_id?newest.event_id:null;
  const newestTime=newest?.created_at??newest?.timestamp??newest?.at;
  const newestStamp=timestampParts(newestTime);
  const newestBoundary=[
    newestType?newestType.replaceAll('_',' '):'event type not reported',
    newestId?`event ID ${newestId}`:'event ID not reported',
    newestStamp.kind==='valid'?`UTC ${newestStamp.utc}`:newestStamp.kind==='missing'?'timestamp not reported':'timestamp format not recognized',
  ].join(' · ');
  return <>
    <p className="memory-inspector-history-order">Events are returned in oldest-to-newest order for this authorized correction-history response.</p>
    <p className="memory-inspector-history-count" role="status">{filtered.length} visible · {typed.length} returned · {reportedTotal===null?'total event count not reported':`${reportedTotal} total events reported`}</p>
    {history?.truncated===true&&<div className="memory-inspector-history-boundary" role="status"><p className="memory-inspector-history-boundary-label">HISTORY RESPONSE TRUNCATED</p>{newest?<p>Newest returned event: {newestBoundary}. Later events were omitted; omitted count not reported.</p>:<p>No event was returned to identify the newest boundary. Later events were omitted; omitted count not reported.</p>}</div>}
    {history?.truncated===false&&<p className="memory-inspector-history-complete" role="status">The response reports no truncation.</p>}
    {history?.truncated!==true&&history?.truncated!==false&&<p className="memory-inspector-history-unknown" role="status">Truncation status not reported.</p>}
    {reportedTotal!==null&&typed.length>reportedTotal&&<p className="memory-inspector-history-unknown" role="alert">The returned event count exceeds the reported total. Review the response metadata as inconsistent.</p>}
    {filtered.length?<ol className="memory-inspector-history">{filtered.map(({row,eventName,fields,index})=>{
      const time=row.created_at??row.timestamp??row.at;
      const stamp=timestampParts(time);
      return <li key={row.event_id||index}><h4>{eventName.replaceAll('_',' ')} <span>{stamp.kind==='valid'?<time dateTime={time}>{stamp.local} · UTC {stamp.utc}</time>:stamp.kind==='missing'?'Not reported':'Unrecognized timestamp'}</span></h4>
        {time&&stamp.kind!=='valid'&&<details><summary>Original timestamp</summary><code>{String(time)}</code></details>}
        <ReadableFields data={fields}/>
        {row.field_diff!==undefined&&<div className="memory-history-diff-wrap"><h5>Returned field diff · {row.field_diff?.basis||'basis not reported'}</h5><HistoryDiff value={row.field_diff}/></div>}
      </li>;
    })}</ol>:<p className="memory-inspector-empty">{typed.length?'No correction events match these filters.':'No correction events were returned.'}</p>}
  </>;
}

function safeLocators(provenance) {
  const found=new Map();
  function visit(value,prefix='',depth=0) {
    if(depth>4||!value||typeof value!=='object')return;
    for(const [key,item] of Object.entries(value)){
      const label=prefix?`${prefix}.${key}`:key;
      if(URL_FIELDS.has(key)&&typeof item==='string'&&item.length<=2048){
        try{const parsed=new URL(item);if(['https:','http:'].includes(parsed.protocol)){const existing=found.get(parsed.href)||[];if(!existing.includes(label))existing.push(label);found.set(parsed.href,existing)}}catch{}
      } else if(item&&typeof item==='object')visit(item,label,depth+1);
    }
  }
  visit(provenance);
  return [...found.entries()].map(([href,labels])=>({href,labels}));
}

function citationText(selected,record,provenance) {
  const source=provenance?.citation&&typeof provenance.citation==='object'?provenance.citation:provenance||{};
  const citation={record_id:selected};
  for(const key of CITATION_FIELDS){const value=source[key]??record?.[key];if(value!==undefined&&value!==null&&value!=='')citation[key]=value}
  return `Palimpsest citation\n${JSON.stringify(citation,null,2)}`;
}

export default function MemoryInspector({selected,detail,detailError,detailErrorStatus,api,onRetryRecord,onClose,dialogRef,navigationContext,onNavigateRecord,onOpenSphere}) {
  const record=detail?.record;
  const [copyNotice,setCopyNotice]=useState(''),[provenanceQuery,setProvenanceQuery]=useState(''),[historyQuery,setHistoryQuery]=useState(''),[historyType,setHistoryType]=useState('all'),[sphereNotice,setSphereNotice]=useState('');
  const [provenanceRead,setProvenanceRead]=useState({status:'loading',data:null}),[historyRead,setHistoryRead]=useState({status:'loading',data:null});
  const [provenanceRetry,setProvenanceRetry]=useState(0),[historyRetry,setHistoryRetry]=useState(0),[accessDenied,setAccessDenied]=useState(false);
  const apiRef=useRef(api),accessDeniedRef=useRef(false),controllers=useRef(new Set());apiRef.current=api;
  const clearProtectedSections=useCallback(()=>{
    accessDeniedRef.current=true;controllers.current.forEach(controller=>controller.abort());controllers.current.clear();
    setAccessDenied(true);setProvenanceRead({status:'denied',data:null});setHistoryRead({status:'denied',data:null});
    setCopyNotice('');setProvenanceQuery('');setHistoryQuery('');setHistoryType('all');setSphereNotice('');
  },[]);
  useEffect(()=>{
    accessDeniedRef.current=false;setAccessDenied(false);setProvenanceQuery('');setHistoryQuery('');setHistoryType('all');setCopyNotice('');setSphereNotice('');
  },[selected]);
  useEffect(()=>{
    const denied=event=>{if(event.detail===401||event.detail===403)clearProtectedSections()};
    window.addEventListener('palimpsest-access-denied',denied);
    return()=>window.removeEventListener('palimpsest-access-denied',denied);
  },[clearProtectedSections]);
  useEffect(()=>{if(detailErrorStatus===403)clearProtectedSections()},[detailErrorStatus,clearProtectedSections]);
  const loadSection=useCallback((section,setState)=>{
    if(accessDeniedRef.current)return()=>{};
    let active=true;setState({status:'loading',data:null});
    const controller=new AbortController();controllers.current.add(controller);
    apiRef.current('memory',{id:selected,section},{signal:controller.signal}).then(response=>{
      if(response?.id!==selected||response?.section!==section||!Object.hasOwn(response,section))throw new Error('Section response identity could not be confirmed.');
      if(active&&!accessDeniedRef.current)setState({status:'loaded',data:response[section]});
    }).catch(error=>{
      if(!active||accessDeniedRef.current||error.name==='AbortError')return;
      if(error.status===401||error.status===403){clearProtectedSections();return}
      setState({status:'error',data:null});
    }).finally(()=>controllers.current.delete(controller));
    return()=>{active=false;controllers.current.delete(controller);controller.abort()};
  },[selected,clearProtectedSections]);
  useEffect(()=>loadSection('provenance',setProvenanceRead),[selected,provenanceRetry,loadSection]);
  useEffect(()=>loadSection('history',setHistoryRead),[selected,historyRetry,loadSection]);
  useEffect(()=>{if(accessDenied)dialogRef?.current?.querySelector('.memory-inspector-denied button')?.focus()},[accessDenied,dialogRef]);
  const provenance=provenanceRead.data,history=historyRead.data;
  const statementTitle=record?.title||(record?.content?`${record.content.split(/[.!?\n]/,1)[0].trim().slice(0,90)}${record.content.length>90?'…':''}`:'Saved memory');
  const provenanceRows=useMemo(()=>readableRows(provenance||{}),[provenance]);
  const normalizedProvenanceQuery=provenanceQuery.toLocaleLowerCase();
  const matchingProvenanceRows=provenanceRows.filter(row=>!normalizedProvenanceQuery||`${row.label} ${displayValue(row.value)}`.toLocaleLowerCase().includes(normalizedProvenanceQuery));
  let historyEvents=history?.events;
  if(typeof historyEvents==='string'){try{historyEvents=JSON.parse(historyEvents)}catch{historyEvents=[]}}
  const eventTypes=[...new Set((Array.isArray(historyEvents)?historyEvents:[]).map((event,index)=>String(event?.event||event?.action||event?.kind||event?.type||`History event ${index+1}`)))];
  const sourceLocators=safeLocators(provenance);
  const sequenceIds=Array.isArray(navigationContext?.ids)?navigationContext.ids.filter(value=>typeof value==='string'&&value.length>0):[];
  const selectedIndex=sequenceIds.indexOf(selected);
  const canNavigate=selectedIndex>=0&&sequenceIds.length>1&&typeof onNavigateRecord==='function';
  const detailGroups=record?[
    ['Identity and time',Object.entries(record).filter(([key])=>['id','title','memory_id','created_at','updated_at','captured_at','t_valid','t_invalid','parent_id','superseded_by'].includes(key))],
    ['Stored state labels',Object.entries(record).filter(([key])=>['status','provenance_status','stale_status','conflict_status','visibility'].includes(key))],
    ['Other returned fields',Object.entries(record).filter(([key])=>key!=='content'&&!['id','title','memory_id','created_at','updated_at','captured_at','t_valid','t_invalid','parent_id','superseded_by','status','provenance_status','stale_status','conflict_status','visibility'].includes(key))],
  ].filter(([,entries])=>entries.length):[];
  async function copyValue(value,label) {
    try{if(!navigator.clipboard?.writeText)throw new Error('Clipboard access is unavailable.');await navigator.clipboard.writeText(value);setCopyNotice(`${label} copied.`)}
    catch{setCopyNotice(`Could not copy ${label.toLocaleLowerCase()}. Clipboard access was denied or unavailable.`)}
  }

  if(accessDenied)return <div className="memory-inspector-backdrop">
    <section className="memory-inspector-drawer memory-inspector-denied" role="dialog" aria-modal="true" aria-labelledby="memory-inspector-title" ref={dialogRef}>
      <p className="memory-inspector-eyebrow">PALIMPSEST　/　RECORDS</p>
      <h2 id="memory-inspector-title">Record access ended</h2>
      <p className="memory-inspector-denied-subtitle">Protected memory data was cleared after the read was denied.</p>
      <span className="memory-inspector-access-label">ACCESS DENIED</span>
      <p>This record is no longer available in the current authorized scope. No protected details are shown.</p>
      <button type="button" className="memory-inspector-return" onClick={onClose}>Return to library</button>
    </section>
  </div>;

  return <div className="memory-inspector-backdrop" onClick={event=>{if(event.target===event.currentTarget)onClose?.()}}>
    <section className="memory-inspector-drawer" role="dialog" aria-modal="true" aria-labelledby="memory-inspector-title" ref={dialogRef}>
      <header className="memory-inspector-header"><div><p className="memory-inspector-eyebrow">RECORD INSPECTOR</p><h2 id="memory-inspector-title">Memory detail</h2></div><button type="button" className="memory-inspector-close" onClick={onClose} aria-label="Close memory detail">Close</button></header>
      <div className="memory-inspector-id-row"><code className="memory-inspector-id">{selected}</code><button type="button" onClick={()=>copyValue(String(selected),'Record ID')}>Copy record ID</button></div>
      {canNavigate&&<div className="memory-inspector-navigation" role="group" aria-label="Browse this returned result list"><button type="button" disabled={selectedIndex<=0} onClick={()=>onNavigateRecord(sequenceIds[selectedIndex-1])}>Previous record</button><span>Record {selectedIndex+1} of {sequenceIds.length}</span><button type="button" disabled={selectedIndex>=sequenceIds.length-1} onClick={()=>onNavigateRecord(sequenceIds[selectedIndex+1])}>Next record</button></div>}
      {!record&&!detailError&&<section className="memory-inspector-section" aria-busy="true"><h3>Record details</h3><p role="status" className="memory-inspector-loading">Loading record details…</p><div className="memory-inspector-skeleton" aria-hidden="true"><span/><span/></div></section>}
      {detailError&&<section className="memory-inspector-section" role="alert"><h3>Record details unavailable</h3><p className="memory-inspector-empty">Record details could not be retrieved. Other sections remain independent.</p><button type="button" onClick={onRetryRecord}>Retry record details</button></section>}
      {record&&<>
        <div className="memory-inspector-badges"><span className="memory-inspector-badge">{record.provenance_status||'Provenance not reported'}</span><span className="memory-inspector-badge">{record.status||'Status not reported'}</span></div>
        <h1 className="memory-inspector-statement-title">{statementTitle||'Saved memory'}</h1>
        <LifecycleBadges record={record}/>
        {record.source_revision_state==='stale'&&<div className="stale-source-warning" role="note"><b>Supporting source has changed.</b><p>This reviewed memory remains in retained review history and is excluded from current retrieval until its source evidence is reviewed again.</p></div>}
        <section className="memory-inspector-section"><h3>Full statement</h3><p className="memory-inspector-content full-content">{record.content??'Statement content was not returned.'}</p><button type="button" disabled={typeof record.content!=='string'} onClick={()=>copyValue(record.content,'Memory statement')}>Copy full statement</button></section>
        {typeof onOpenSphere==='function'&&typeof selected==='string'&&selected.length>0&&<button type="button" className="memory-inspector-atlas" onClick={()=>{setSphereNotice('Opening the atlas for this exact memory ID.');onOpenSphere(selected)}}>Show this record in the sphere</button>}{sphereNotice&&<p className="memory-inspector-copy-status" role="status">{sphereNotice}</p>}
      </>}
      <section className="memory-inspector-section" aria-busy={provenanceRead.status==='loading'}><h3>Provenance</h3>
          {provenanceRead.status==='loading'&&<><p className="memory-inspector-section-status caution" role="status">PROVENANCE · LOADING</p><p className="memory-inspector-empty">Record facts remain available while this section loads.</p><div className="memory-inspector-skeleton" aria-hidden="true"><span/><span/><span/></div></>}
          {provenanceRead.status==='error'&&<div className="memory-inspector-section-failure" role="alert"><p>Provenance could not be retrieved. Other record details remain available.</p><button type="button" onClick={()=>setProvenanceRetry(value=>value+1)}>Retry provenance</button></div>}
          {provenanceRead.status==='loaded'&&provenance&&Object.keys(provenance).length>0&&<>
            <form className="memory-inspector-local-search" onSubmit={event=>event.preventDefault()}><label>Search provenance fields<input value={provenanceQuery} onChange={event=>setProvenanceQuery(event.target.value.slice(0,120))} maxLength={120} placeholder="Search returned field names and values"/></label><span role="status">{matchingProvenanceRows.length} matching fields · {provenanceRows.length} returned</span>{provenanceQuery&&<button type="button" onClick={()=>setProvenanceQuery('')}>Clear search</button>}</form>
            <ReadableFields rows={matchingProvenanceRows}/>
            {!matchingProvenanceRows.length&&<p className="memory-inspector-empty">No provenance fields match this local filter.</p>}
            {sourceLocators.length>0&&<ul className="memory-inspector-source-links" aria-label="Returned source locators">{sourceLocators.map(item=><li key={item.href}><span>{item.labels.join(', ')}</span><a href={item.href} target="_blank" rel="noopener noreferrer">{item.href}</a></li>)}</ul>}
            <button type="button" onClick={()=>copyValue(citationText(selected,record,provenance),'Citation')}>Copy citation</button>
          </>}
          {provenanceRead.status==='loaded'&&(!provenance||Object.keys(provenance).length===0)&&<p className="memory-inspector-empty">No provenance details were reported.</p>}
      </section>
      {record&&<><section className="memory-inspector-section"><h3>Record details</h3>{detailGroups.map(([label,entries])=><details key={label} open><summary>{label} · {entries.length} fields</summary><ReadableFields rows={readableRows(Object.fromEntries(entries))}/></details>)}</section>
        <section className="memory-inspector-section"><h3>Lifecycle</h3><LifecycleLegend/></section>
        <p className="memory-inspector-note">Stored state labels are not independent truth verification.</p></>}
      <section className="memory-inspector-section" aria-busy={historyRead.status==='loading'}><h3>Correction history</h3>
          {historyRead.status==='loading'&&<><p className="memory-inspector-section-status caution" role="status">HISTORY · LOADING</p><p className="memory-inspector-loading">Loading correction history independently…</p><div className="memory-inspector-skeleton" aria-hidden="true"><span/><span/></div></>}
          {historyRead.status==='error'&&<div className="memory-inspector-section-failure" role="alert"><p>Correction history could not be retrieved. Record detail is still available.</p><button type="button" onClick={()=>setHistoryRetry(value=>value+1)}>Retry history</button></div>}
          {historyRead.status==='loaded'&&<><div className="memory-inspector-history-filters"><label>Event type<select value={historyType} onChange={event=>setHistoryType(event.target.value)}><option value="all">All events</option>{eventTypes.map(type=><option key={type} value={type}>{type.replaceAll('_',' ')}</option>)}</select></label><label>Search events<input value={historyQuery} onChange={event=>setHistoryQuery(event.target.value.slice(0,120))} maxLength={120}/></label>{(historyType!=='all'||historyQuery)&&<button type="button" onClick={()=>{setHistoryType('all');setHistoryQuery('')}}>Clear filters</button>}</div>
            <HistoryEvents history={history} filterText={historyQuery} filterType={historyType}/></>}
      </section>
      {copyNotice&&<p className="memory-inspector-copy-status" role="status" aria-live="polite">{copyNotice}</p>}
      <div className="memory-inspector-mobile-close"><button type="button" onClick={onClose}>Return to library</button></div>
    </section>
  </div>;
}
