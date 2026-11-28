import WholeAtlas from './WholeAtlas.jsx';
import BscWorkspace from './BscWorkspace.jsx';
import './atlas-workspace-fidelity.css';
import {readCollectionStream} from './collection-stream.mjs';
import React,{useCallback,useEffect,useMemo,useRef,useState} from 'react';
import QueryBrainMap,{BrainScene,BrainRendererBoundary,useReducedMotion} from './BrainMap.jsx';
import {TYPE_LABELS,label,validateGraph} from './brain-model.mjs';
import {observedEvidence} from './brain-activity.mjs';

export default function BrainWorkspace(props){
 const[mode,setMode]=useState('collection');
 useEffect(()=>{props.onHeadingChange?.(mode==='bsc'?{title:'Make the representation tangible.',subtitle:'Educational BSC view · deterministic bit operations · synthetic operands'}:{title:'Explore your knowledge sphere.',subtitle:'Explore authorized memories and source evidence. Positions are a layout, not vector coordinates.'})},[mode,props.onHeadingChange]);
 useEffect(()=>()=>props.onHeadingChange?.(null),[props.onHeadingChange]);
 return <><nav className="brain-workspace-modes" aria-label="Brain map views"><button aria-pressed={mode==='collection'} onClick={()=>setMode('collection')}>Entire collection · 3D</button><button aria-pressed={mode==='overview'} onClick={()=>setMode('overview')}>Memory overview (2D)</button><button aria-pressed={mode==='query'} onClick={()=>setMode('query')}>Query snapshot</button><button aria-pressed={mode==='bsc'} onClick={()=>setMode('bsc')}>BSC lab</button></nav>{mode==='collection'?<WholeAtlas {...props}/>:mode==='overview'?<BrainOverview {...props}/>:mode==='bsc'?<BscWorkspace onOpenEvidence={()=>setMode('query')}/>:<QueryBrainMap key={props.refreshKey} {...props}/>}</>;
}

function BrainOverview({api,inspect,authError}){
 const[data,setData]=useState(null),[query,setQuery]=useState(''),[overlay,setOverlay]=useState(null),[activity,setActivity]=useState(null),[pulseActive,setPulseActive]=useState(false);
 const[history,setHistory]=useState([]),[streaming,setStreaming]=useState(false),[streamStatus,setStreamStatus]=useState(''),[visible,setVisible]=useState(!document.hidden);
 const streamFrame=useRef(null);
 const[page,setPage]=useState(1),[busy,setBusy]=useState(false),[highlighting,setHighlighting]=useState(false),[error,setError]=useState(''),[selected,setSelected]=useState(null),[live,setLive]=useState(true),[sampled,setSampled]=useState(null),[updated,setUpdated]=useState(0);
 const[view,setView]=useState({x:0,y:0,scale:1}),[showLabels,setShowLabels]=useState(true),[spacious,setSpacious]=useState(true),[frameStopped,setFrameStopped]=useState(false);
 const request=useRef(null),highlightRequest=useRef(null),generation=useRef(0),highlightGeneration=useRef(0),svg=useRef(null),table=useRef(null),drag=useRef(null),motionPreference=useReducedMotion(),snapshot=useRef('');
 const stopFlow=useCallback(()=>{setFrameStopped(true);setPulseActive(false)},[]);
 const clearEvidence=useCallback(()=>{highlightGeneration.current++;highlightRequest.current?.abort();highlightRequest.current=null;setOverlay(null);setActivity(null);setPulseActive(false);setHighlighting(false)},[]);
 const highlightIds=useMemo(()=>overlay?new Set(overlay.nodes.map(n=>n.id)):null,[overlay]);
 const paths=useMemo(()=>observedEvidence(data,activity,Date.now()/1000),[data,activity]);
 const selectedNode=data?.nodes.find(n=>n.id===selected);
 const outside=overlay?overlay.nodes.filter(n=>n.type==='memory'&&!data?.nodes.some(x=>x.id===n.id)).length:0;
 const applyOverview=useCallback(async(background=false)=>{
  if(background&&(document.hidden||request.current||streaming))return;
  const g=++generation.current,controller=new AbortController();request.current?.abort();request.current=controller;
  if(!background){clearEvidence();setBusy(true);setError('')}
  try{
   const value=validateGraph(await api('brain-map',{query:'',overview_page:page,include_bsc:false},{signal:controller.signal}));
   const overview=value.overview;
   if(!overview||overview.version!=='brain-overview-v1'||overview.page!==page||typeof overview.has_more!=='boolean'||!Number.isInteger(overview.source_count)||overview.source_count<0||overview.source_count>20||value.nodes.length>120||value.edges.length>240||!Number.isInteger(overview.shown_memories)||overview.shown_memories!==value.nodes.filter(n=>n.type==='memory').length||overview.has_more&&(!Number.isInteger(overview.next_page)||overview.next_page<=page||overview.next_page!==page+overview.source_count||overview.next_page>100000)||!Array.isArray(overview.omitted_records)||overview.omitted_records.length>20||overview.omitted_groups!==overview.omitted_records.length||overview.omitted_records.some(n=>!n||typeof n.memory_id!=='string'||n.memory_id.length<1||n.memory_id.length>128))throw new Error('Unsupported overview response. No map displayed.');
   if(g!==generation.current)return;
   // Background reads preserve an unchanged scene. Explicit reload is also
   // the user's recovery boundary for a stopped renderer, even with identical
   // authorized evidence; it never creates a retrieval/activity receipt.
   const fingerprint=JSON.stringify(value),changed=snapshot.current!==fingerprint;
   if(changed){clearEvidence();snapshot.current=fingerprint;setData(value)}
   if(changed||!background){setUpdated(n=>n+1);setFrameStopped(false)}
   setSelected(id=>value.nodes.some(n=>n.id===id)?id:null);setSampled(new Date().toISOString());setError('');
  }catch(e){if(g===generation.current&&e.name!=='AbortError'){setData(null);snapshot.current='';setSelected(null);clearEvidence();setLive(false);setError(e.message);if(e.status===401)authError(e)}}finally{if(request.current===controller)request.current=null;if(g===generation.current)setBusy(false)}
 },[api,page,authError,clearEvidence,streaming]);
 // Parent API/error callbacks may have new identities; only explicit page/lifecycle
 // changes own requests, not a parent render or a polling state update.
 const refreshRef=useRef(applyOverview);refreshRef.current=applyOverview;
 useEffect(()=>{snapshot.current='';refreshRef.current(false);return()=>{generation.current++;request.current?.abort();request.current=null}},[page]);
 useEffect(()=>{if(!live)return;const timer=setInterval(()=>refreshRef.current(true),5000);return()=>clearInterval(timer)},[live,page]);
 useEffect(()=>()=>{highlightGeneration.current++;highlightRequest.current?.abort()},[]);
 streamFrame.current=value=>{
  if(value.kind==='revoked'){const e=new Error('Session revoked');e.status=401;throw e}
  if(value.kind==='error')throw new Error('Collection stream ended; reconnect required');
  if(value.graph){
   const graph=validateGraph(value.graph);
   if(graph.overview?.version!=='brain-overview-v1'||graph.overview.page!==page||graph.nodes.length>120||graph.edges.length>240)throw new Error('Invalid collection snapshot');
   const fingerprint=JSON.stringify(graph);
   if(snapshot.current!==fingerprint){clearEvidence();snapshot.current=fingerprint;setData(graph);setUpdated(n=>n+1);setFrameStopped(false)}
   setSelected(id=>graph.nodes.some(n=>n.id===id)?id:null);setSampled(new Date().toISOString());
  }
  if(value.activity?.events?.length){setActivity(value.activity);setPulseActive(!frameStopped)}
  setStreamStatus('Cross-client stream connected · authorized current-window events · history incomplete');
 };
 useEffect(()=>{const fn=()=>setVisible(!document.hidden);document.addEventListener('visibilitychange',fn);return()=>document.removeEventListener('visibilitychange',fn)},[]);
 useEffect(()=>{
  if(!streaming||!visible)return;
  const controller=new AbortController();let timer,active=true;
  async function connect(){
   try{
    setStreamStatus('Connecting cross-client stream…');
    await readCollectionStream(page,controller.signal,value=>{if(active)streamFrame.current(value)});
    if(active)timer=setTimeout(connect,750); // bounded lease renewal, not mutation replay
   }catch(e){if(!active||e.name==='AbortError')return;clearEvidence();setData(null);snapshot.current='';setSelected(null);setStreaming(false);setLive(false);setStreamStatus('');setError(e.message);if(e.status===401)authError(e)}
  }
  connect();
  return()=>{active=false;clearTimeout(timer);controller.abort()};
 },[streaming,visible,page]);
 useEffect(()=>{if(!activity)return;const timer=setTimeout(()=>setPulseActive(false),3000);return()=>clearTimeout(timer)},[activity]);
 async function highlight(observe=false){
  highlightRequest.current?.abort();const controller=new AbortController();highlightRequest.current=controller;const g=++highlightGeneration.current;
  setOverlay(null);setActivity(null);setPulseActive(false);setError('');if(!query.trim()){setHighlighting(false);return}setHighlighting(true);
  try{
   const response=await api(observe?'brain-observe':'brain-map',observe?{query:query.trim()}:{query:query.trim(),include_bsc:false},{signal:controller.signal});
   if(observe&&(response?.version!=='brain-observation-v1'||response.activity?.version!=='graph-subscription-v1'))throw new Error('Unsupported search observation.');
   const graph=validateGraph(observe?response.graph:response);
   if(g===highlightGeneration.current){setOverlay(graph);setActivity(observe?response.activity:null);setPulseActive(observe&&!frameStopped)}
  }catch(e){if(g===highlightGeneration.current&&e.name!=='AbortError'){setOverlay(null);setActivity(null);setError(e.message);if(e.status===401)authError(e)}}finally{if(highlightRequest.current===controller)highlightRequest.current=null;if(g===highlightGeneration.current)setHighlighting(false)}
 }
 function editQuery(value){highlightGeneration.current++;highlightRequest.current?.abort();setQuery(value);setOverlay(null);setActivity(null);setPulseActive(false);setHighlighting(false)}
 function resetView(){setView({x:0,y:0,scale:1})}
 function zoom(factor){setView(v=>({...v,scale:Math.max(.5,Math.min(3,v.scale*factor))}))}
 function panKey(e){if(e.target!==e.currentTarget)return;const delta={ArrowLeft:[40,0],ArrowRight:[-40,0],ArrowUp:[0,40],ArrowDown:[0,-40]}[e.key];if(delta){e.preventDefault();setView(v=>({...v,x:Math.max(-1500,Math.min(1500,v.x+delta[0])),y:Math.max(-1050,Math.min(1050,v.y+delta[1]))}))}else if(e.key==='Home'){e.preventDefault();resetView()}else if(e.key==='+'||e.key==='='){e.preventDefault();zoom(1.2)}else if(e.key==='-'){e.preventDefault();zoom(1/1.2)}else if(e.key==='Escape'){setSelected(null)}}
 function pointerDown(e){if(e.target.closest('[data-brain-node],[data-brain-cluster]')||e.button!==0)return;drag.current={id:e.pointerId,x:e.clientX,y:e.clientY,vx:view.x,vy:view.y,ratio:1000/e.currentTarget.getBoundingClientRect().width};e.currentTarget.setPointerCapture(e.pointerId)}
 function pointerMove(e){const d=drag.current;if(!d||d.id!==e.pointerId)return;setView(v=>({...v,x:Math.max(-1500,Math.min(1500,d.vx+(e.clientX-d.x)*d.ratio)),y:Math.max(-1050,Math.min(1050,d.vy+(e.clientY-d.y)*d.ratio))}))}
 function focusBin(bin){const scale=1.25;setView({x:(500-bin.x)*scale,y:(350-bin.y)*scale,scale});requestAnimationFrame(()=>svg.current?.focus())}
 return <div className="brain-experience brain-overview">
  <div className="brain-heading"><div><p className="eyebrow">MEMORY WORKSPACE</p><h2>Memory atlas</h2><p className="intro">Explore recorded connections. Search to highlight evidence without losing the surrounding context.</p></div><span className="brain-readonly">READ ONLY</span></div>
  <form className="brain-query" onSubmit={e=>{e.preventDefault();highlight()}}><label>Highlight a query<input maxLength={200} value={query} onChange={e=>editQuery(e.target.value)} placeholder="Optional — highlight relevant evidence…"/></label><button type="submit" className="primary" disabled={highlighting||!query.trim()}>Highlight evidence</button><button type="button" disabled={highlighting||!query.trim()||!data} onClick={()=>highlight(true)}>Observe one search</button><button type="button" disabled={!query&&!overlay} onClick={()=>editQuery('')}>Clear highlight</button></form>
  <div className="brain-live-controls">
  <div className="brain-overview-bar"><label className="brain-check"><input type="checkbox" checked={live} onChange={e=>setLive(e.target.checked)}/> Live snapshot updates</label><span role="status">{streaming?'SSE events active; snapshot polling suspended':live?'Every 5 seconds · visible tab only':'Automatic refresh paused'}{sampled?` · Last checked ${new Date(sampled).toLocaleTimeString()}`:''}</span><button disabled={busy} onClick={()=>refreshRef.current(false)}>Refresh overview</button></div>
  <div className="brain-overview-bar"><label className="brain-check"><input type="checkbox" checked={streaming} onChange={e=>{clearEvidence();setStreaming(e.target.checked);setStreamStatus('')}}/> Cross-client live stream</label><span role="status">{streaming?(visible?streamStatus:'Stream suspended while tab is hidden'):'Opt-in · authenticated recorded activity'}</span></div>
  </div>
  {busy&&<p role="status">Loading authorized memory overview…</p>}{highlighting&&<p role="status">Finding relevant evidence without replacing the atlas…</p>}{error&&<p role="alert" className="error">{error}</p>}
  {data&&<section className="brain-map" aria-label="Memory collection overview">
   <div className="brain-summary"><div><h2 className="brain-sr-only">Memory collection</h2><p role="status">{data.overview.shown_memories} memories · {data.nodes.length} nodes · {data.edges.length} links in overview window {history.length+1}. {data.truncated?'Display limits reached; remaining complete groups continue in the next window.':''}</p></div><span className="brain-mode">{pulseActive&&!motionPreference?'RECORDED SEARCH RECEIPTS':'COLLECTION SNAPSHOT'}</span></div>
   <div className="brain-overview-legend" aria-label="Overview node legend">{['memory','entity','citation'].map(type=><span key={type} className={'brain-type '+type}><span className="brain-swatch" aria-hidden="true"/>{TYPE_LABELS[type]}</span>)}{overlay&&<span className="brain-highlight-key">Color: returned query evidence · Gray: other displayed evidence</span>}</div>
   <div className="brain-tools"><div role="group" aria-label="Map navigation"><button aria-label="Zoom in" disabled={view.scale>=3} onClick={()=>zoom(1.2)}>＋</button><output aria-label="Map zoom">{Math.round(view.scale*100)}%</output><button aria-label="Zoom out" disabled={view.scale<=.5} onClick={()=>zoom(1/1.2)}>−</button><button onClick={resetView}>Reset view</button></div><div className="brain-view-options"><label className="brain-check"><input type="checkbox" checked={spacious} onChange={e=>setSpacious(e.target.checked)}/> Spacious layout</label><label className="brain-check"><input type="checkbox" checked={showLabels} onChange={e=>setShowLabels(e.target.checked)}/> Labels</label></div></div>
   {overlay&&<p className="brain-highlight-status" role="status">{data.nodes.filter(n=>highlightIds.has(n.id)&&n.type==='memory').length} matching memories on this page. {outside} returned matches outside this page or display limits. {overlay.truncated?'Search response is capped; these are not all possible matches.':''} Gray does not mean false, unimportant or unauthorized.</p>}
   <BrainRendererBoundary resetToken={data} focusTable={()=>{const el=table.current;if(el){el.closest('details').open=true;el.focus()}}}><BrainScene spacious={spacious} key={updated+'-'+spacious} graph={data} data={data} grouped={false} {...{view,selected,svg,showLabels,panKey,pointerDown,pointerMove,drag,focusBin,stopFlow,motionPreference,pulseActive}} moving={false} illustrative={false} speed={1} open={node=>setSelected(node.id)} focusTable={()=>{const el=table.current;if(el){el.closest('details').open=true;el.focus()}}} observedPaths={paths} relevanceIds={highlightIds}/></BrainRendererBoundary>
   <p id="brain-pan-help" className="brain-help">Select a node to trace recorded neighbors. Drag or arrow keys to pan; + / − to zoom; Home resets the view, Escape clears selection. Coordinates are decorative.</p>
   {selectedNode&&<aside className="brain-node-card" aria-label="Selected overview node"><div><h3>{label(selectedNode)}</h3><button onClick={()=>setSelected(null)}>Clear selection</button></div><p>{TYPE_LABELS[selectedNode.type]} · {data.edges.filter(e=>e.source===selected||e.target===selected).length} recorded links in this snapshot.</p>{selectedNode.type==='memory'&&<button onClick={()=>inspect(selectedNode.memory_id,()=>setSelected(null))}>Inspect selected memory</button>}</aside>}
   {activity&&<section className="brain-motion" aria-label="Observed search evidence"><p role="status">{paths.length} currently authorized recorded citation paths on this overview page. Not internal traversal or live neural activity.</p><button disabled={!pulseActive||motionPreference} onClick={()=>setPulseActive(false)}>Stop recorded pulses</button><p>{motionPreference?'Reduced motion: no animated pulses.':'One-shot recorded pulses expire within three seconds.'} Event history is incomplete.</p></section>}
   {data.overview.omitted_records.length>0&&<section className="brain-highlight-status" aria-label="Oversized memory groups"><p>These individual groups exceed this window's graph budget; inspect their evidence directly:</p>{data.overview.omitted_records.map(n=><button key={n.memory_id} onClick={()=>inspect(n.memory_id)}>Inspect oversized memory</button>)}</section>}
   <div className="brain-overview-pagination"><button disabled={!history.length||busy} onClick={()=>{setPage(history[history.length-1]);setHistory(h=>h.slice(0,-1));snapshot.current='';clearEvidence();setData(null);setSelected(null);resetView()}}>Previous overview page</button><span>Window {history.length+1} · bounded authorized scan, not an exhaustive single canvas</span><button disabled={!data.overview.has_more||busy} onClick={()=>{setHistory(h=>[...h,page]);setPage(data.overview.next_page);snapshot.current='';clearEvidence();setData(null);setSelected(null);resetView()}}>Next overview page</button></div>
   <details className="brain-table"><summary>Text alternative — {data.nodes.length} displayed nodes</summary><div ref={table} className="brain-table-scroll" tabIndex={0} role="region" aria-label="Overview node table"><table><caption>Current authorized overview · query highlighting never removes rows</caption><thead><tr><th>Type</th><th>Evidence</th><th>Action</th></tr></thead><tbody>{data.nodes.map(n=><tr key={n.id} data-relevance={highlightIds?(highlightIds.has(n.id)?'match':'other'):'unfiltered'}><th scope="row">{TYPE_LABELS[n.type]}</th><td>{label(n)}{highlightIds&&<small>{highlightIds.has(n.id)?'Returned query evidence':'Other overview evidence'}</small>}</td><td><button onClick={()=>setSelected(n.id)}>Select node</button></td></tr>)}</tbody></table></div></details>
   <details className="brain-about"><summary>About this map</summary><p className="brain-boundary">Only current eligible memories in this credential scope are exposed, not private or hidden records. Browse pages for the rest; graph and response limits still apply. Snapshot polling is separate from the opt-in cross-client SSE stream. Stream receipts show returned evidence, not internal traversal. Recorded search pulses require Observe one search. No fabricated activity or automatic memory changes.</p></details>
  </section>}
 </div>;
}
