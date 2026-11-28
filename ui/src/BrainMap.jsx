import React,{useCallback,useEffect,useMemo,useRef,useState} from 'react';
import {TYPE_LABELS,TYPES,VIEW_LIMITS,LAYOUT_DEADLINE,atlasLabels,bitPreview,label,layout,validateGraph,visibleGraph,xorBits} from './brain-model.mjs';
import './brain-map.css';
import {monitorFrames} from './brain-frame-budget.mjs';
import {viewportGraph} from './brain-viewport.mjs';
import {neighborhoodGraph,NEIGHBORHOOD_STEP} from './brain-neighborhood.mjs';
import {LifecycleBadges,LifecycleGlyphs,LifecycleLegend} from './LifecycleLabels.jsx';
import {graphLifecycle} from './lifecycle-model.mjs';
import {observedEvidence} from './brain-activity.mjs';
import {CLUSTER_FIELDS,CLUSTER_EXPANSION_STEP,CLUSTER_EXPANSION_LIMIT,clusterVisibleMembers,metadataClusters} from './brain-clusters.mjs';

const MOTION_KEY='palimpsest.brain.motion.v1';
function readMotion(){
 try{const p=JSON.parse(window.localStorage.getItem(MOTION_KEY));if(p&&p.version===1&&typeof p.enabled==='boolean'&&typeof p.paused==='boolean'&&[.5,1,2].includes(p.speed))return {version:1,enabled:p.enabled,paused:p.paused,speed:p.speed}}catch{}
 return {version:1,enabled:false,paused:false,speed:1};
}
function persistMotion(value){try{window.localStorage.setItem(MOTION_KEY,JSON.stringify(value))}catch{ /* Restricted storage must not disable graph inspection. */ }}
export function useReducedMotion(){
 const[reduced,setReduced]=useState(()=>window.matchMedia('(prefers-reduced-motion: reduce)').matches);
 useEffect(()=>{const m=window.matchMedia('(prefers-reduced-motion: reduce)'),change=()=>setReduced(m.matches);m.addEventListener('change',change);return()=>m.removeEventListener('change',change)},[]);
 return reduced;
}
function Shape({type,halo=false}){
 const props={className:halo?'brain-halo':'brain-shape'};
 if(type==='entity')return <path {...props} d="M0 -17 15 -8 15 8 0 17 -15 8 -15 -8Z"/>;
 if(type==='citation')return <rect {...props} x="-13" y="-15" width="26" height="30" rx="5"/>;
 if(type==='experimental_bsc')return <path {...props} d="M0 -20 20 0 0 20 -20 0Z"/>;
 return <circle {...props} r="23"/>;
}
function BscLab(){
 const[a,setA]=useState('10100101'),[b,setB]=useState('00111100');
 const valid=/^[01]{8}$/.test(a)&&/^[01]{8}$/.test(b),bound=valid?xorBits(a,b):null;
 return <details className="brain-lab"><summary>Explore BSC binding / unbinding</summary><p>Educational fixture: symbol A / role B, algorithm xor-bind-demo-v1, dimension 8. These are literal 8-bit operands, not live memory vectors; real memory IDs and text are refused. Production BSC representations use 8,192 bits. XOR binding is reversible; majority bundling is lossy. Neither is a trained neural model.</p><div className="brain-lab-inputs"><label>Operand A<input value={a} onChange={e=>setA(e.target.value)} maxLength={8} inputMode="numeric" spellCheck="false"/></label><label>Role B<input value={b} onChange={e=>setB(e.target.value)} maxLength={8} inputMode="numeric" spellCheck="false"/></label></div>{valid?<div className="brain-equations" role="status"><p><code>{a} ⊕ {b} = <b>{bound}</b></code> — bind</p><p><code>{bound} ⊕ {b} = <b>{xorBits(bound,b)}</b></code> — recover A</p></div>:<p role="status">Use exactly eight binary digits in each operand.</p>}</details>;
}

// Keep graphical calculations and React SVG rendering below a dedicated boundary.
// Failed graphics must never unmount the independently rendered authorized table.
function BrainRendererFallback({focusTable,frame=false}){return <div className="brain-renderer-fallback" role="alert"><p>{frame?'Map frame budget exceeded. Graphics and illustrative flow are stopped. The complete filtered returned sample remains in the table below. Reload the graph to try again.':'Map renderer unavailable. The complete filtered returned sample remains in the table below. Reload the graph to try again.'}</p><button onClick={focusTable}>Use graph table</button></div>}
export class BrainRendererBoundary extends React.Component {
 constructor(props){super(props);this.state={failed:false}}
 static getDerivedStateFromError(){return {failed:true}}
 componentDidUpdate(previous){if(this.state.failed&&previous.resetToken!==this.props.resetToken)this.setState({failed:false})}
 render(){return this.state.failed?<BrainRendererFallback focusTable={this.props.focusTable}/>:this.props.children}
}
export function BrainScene({graph,data,grouped,view,selected,svg,moving,illustrative,motionPreference,speed,showLabels,panKey,pointerDown,pointerMove,drag,open,focusBin,focusTable,stopFlow,observedPaths,pulseActive,relevanceIds=null,spacious=false}){
 const stage=useRef(null);
 const adjacent=useMemo(()=>{const ids=new Set(selected?[selected]:[]);for(const e of graph.edges){if(e.source===selected)ids.add(e.target);if(e.target===selected)ids.add(e.source)}return ids},[graph,selected]);
 const emphasis=id=>relevanceIds?(relevanceIds.has(id)?'match':'other'):selected?(adjacent.has(id)?'related':'other'):'none';
 const[viewportWidth,setViewportWidth]=useState(1000);
 useEffect(()=>{const el=stage.current;if(!el)return;const update=()=>setViewportWidth(Math.max(1,el.getBoundingClientRect().width));update();if(typeof ResizeObserver==='undefined')return;const observer=new ResizeObserver(update);observer.observe(el);return()=>observer.disconnect()},[stage]);
 const failedLayout=useRef(null);
 const[frameFailed,setFrameFailed]=useState(false);
 const nodes=useMemo(()=>{
  // Hard input capacity takes precedence over a prior deadline on this snapshot.
  if(graph.nodes.length>VIEW_LIMITS.nodes||graph.edges.length>VIEW_LIMITS.edges)return null;
  if(frameFailed||failedLayout.current===data)return LAYOUT_DEADLINE;
  const result=layout(graph,grouped,spacious);failedLayout.current=result===LAYOUT_DEADLINE?data:null;return result;
 },[graph,grouped,data,frameFailed,spacious]);
 useEffect(()=>{if(!Array.isArray(nodes)||!nodes.length)return;return monitorFrames(()=>{setFrameFailed(true);stopFlow()})},[nodes,stopFlow]);
 const rendered=useMemo(()=>Array.isArray(nodes)?viewportGraph({nodes,edges:graph.edges},view,viewportWidth,selected):null,[nodes,graph,view,viewportWidth,selected]);
 const readableLabels=useMemo(()=>spacious&&rendered?.labels?atlasLabels(rendered.nodes,selected,rendered.clusters):[],[spacious,rendered,selected]);
 const byId=useMemo(()=>new Map((Array.isArray(nodes)?nodes:[]).map(n=>[n.id,n])),[nodes]);
 useEffect(()=>{if(!svg.current)return;if(moving)svg.current.unpauseAnimations?.();else svg.current.pauseAnimations?.()},[moving,data,graph,grouped,speed,view,viewportWidth,svg]);
 return <>
 <div ref={stage} className={"brain-stage"+(spacious?" brain-stage-spacious":"")} data-motion={moving?'running':'paused'}>
 {!graph.nodes.length?<p className="brain-stage-empty">{!data.nodes.length?'No eligible graph nodes matched.':'All node types are hidden. Select a type above to expand it.'}</p>:nodes===LAYOUT_DEADLINE?<BrainRendererFallback focusTable={focusTable} frame={frameFailed}/>:nodes===null?<p className="brain-stage-empty">Map capacity reached: more than {VIEW_LIMITS.nodes} nodes or {VIEW_LIMITS.edges} edges. The complete returned sample remains in the table below. Narrow the query or hide a group.</p>:<svg ref={svg} viewBox="0 0 1000 700" role="group" tabIndex={0} aria-label="Memory evidence graph" aria-describedby="brain-pan-help" onKeyDown={panKey} onPointerDown={pointerDown} onPointerMove={pointerMove} onPointerUp={()=>{drag.current=null}} onPointerCancel={()=>{drag.current=null}}>
 <title>Admitted memory and recorded evidence links; layout is decorative</title><defs><radialGradient id="brain-core"><stop offset="0" stopColor="#4ee3bf" stopOpacity=".11"/><stop offset="1" stopColor="#4ee3bf" stopOpacity="0"/></radialGradient></defs>
 <ellipse cx="500" cy="350" rx="390" ry="285" fill="url(#brain-core)" className="brain-aura"/>
 <g transform={`translate(${500+view.x} ${350+view.y}) scale(${view.scale}) translate(-500 -350)`}>
 <ellipse cx="500" cy="350" rx="405" ry="278" className="brain-orbit"/><ellipse cx="500" cy="350" rx="315" ry="310" className="brain-orbit inner"/>
 {grouped&&[['Memories',330,110],['Entities',690,110],['Citations',330,650],['BSC representations',690,650]].map(([text,x,y])=><text key={text} x={x} y={y} textAnchor="middle" className="brain-cluster-label">{text} · type group</text>)}
 {rendered.edges.map((edge,i)=>{const a=byId.get(edge.source),b=byId.get(edge.target);if(!a||!b)return null;const path=`M ${a.x} ${a.y} Q ${(a.x+b.x)/2+(a.y-b.y)*.1} ${(a.y+b.y)/2+(b.x-a.x)*.1} ${b.x} ${b.y}`;return <g key={edge.source+edge.target+edge.relation} data-relevance={relevanceIds&&(!relevanceIds.has(edge.source)||!relevanceIds.has(edge.target))?'other':'match'} className={'brain-link '+(selected&&(selected===a.id||selected===b.id)?'active':'')}><path d={path} className={edge.basis==='computed_on_request'?'computed':''}><title>{edge.relation+' — '+edge.basis}</title></path>{pulseActive&&!motionPreference&&observedPaths.filter(event=>event.source===edge.source&&event.target===edge.target&&event.relation===edge.relation&&event.basis===edge.basis).map(event=><circle key={event.id} data-observed-pulse data-event-id={event.id} data-source={event.source} data-target={event.target} r="5" className="brain-packet brain-observed-packet" style={{offsetPath:`path("${path}")`,offsetAnchor:"0px 0px",offsetRotate:"0deg",animation:`brain-observed-travel ${1.5/speed}s linear 1 forwards`}} aria-hidden="true"/>)}{illustrative&&!motionPreference&&i<48&&<circle r="3" className="brain-packet" aria-hidden="true"><animateMotion path={path} dur={String((4+(i%5))/speed)+'s'} begin={String(-(i%5))+'s'} repeatCount="indefinite"/></circle>}</g>})}
 {rendered.nodes.map(node=><g key={node.id} data-brain-node data-relevance={emphasis(node.id)} data-type={node.type} className={'brain-node '+(selected===node.id?'selected':'')} transform={`translate(${node.x} ${node.y})`} role="button" tabIndex={0} aria-label={node.type==='memory'?'Inspect graph memory '+node.memory_id:'Select '+node.type+' '+label(node)} aria-pressed={selected===node.id} onClick={()=>open(node)} onKeyDown={e=>{if(e.key==='Enter'||e.key===' '){e.preventDefault();open(node)}}}>
 <title>{label(node)} · {node.type}{node.type==='memory'?' — open authenticated inspector':''}</title><Shape type={node.type} halo/><Shape type={node.type}/>{node.type==='memory'&&<LifecycleGlyphs record={graphLifecycle(node)}/>} {node.type==='memory'&&<circle r="4" className="brain-core-dot"/>}{!spacious&&showLabels&&rendered.labels&&<text y="43" textAnchor="middle">{label(node).slice(0,27)}{label(node).length>27?'…':''}</text>}
 </g>)}
 {spacious&&showLabels&&readableLabels.map(item=><text key={item.id} className="brain-atlas-label" data-relevance={emphasis(item.id)} x={item.x} y={item.y} textAnchor="middle" aria-hidden="true">{item.text}</text>)}
 {rendered.clusters.map(bin=><g key={bin.id} data-brain-cluster data-member-count={bin.memberIds.length} data-type={bin.type} className="brain-node brain-lod-bin" transform={`translate(${bin.x} ${bin.y})`} role="button" tabIndex={0} aria-label={`Expand ${bin.memberIds.length} ${TYPE_LABELS[bin.type]} in this presentation bin`} onClick={()=>focusBin(bin)} onKeyDown={e=>{if(e.key==='Enter'||e.key===' '){e.preventDefault();focusBin(bin)}}}><title>{bin.memberIds.length} returned {TYPE_LABELS[bin.type]} · spatial presentation bin, not semantic clustering. Expand without fetching records.</title><circle className="brain-shape" r="30"/><text textAnchor="middle" y="5">{bin.memberIds.length}</text></g>)}
 </g></svg>}
 <div className="brain-stage-footer"><span>Recorded associations / computed encodings</span><span>{graph.nodes.length} / {data.nodes.length} nodes in filtered returned sample</span></div>
 </div>{rendered&&<p className="brain-lod-status" role="status">Viewport: {rendered.nodes.length} individual nodes · {rendered.aggregated} nodes in {rendered.clusters.length} presentation bins · {rendered.culled} offscreen · {rendered.omittedEdges} edges not drawn. Expand a numbered bin to zoom locally; no extra records are fetched. The table retains the complete filtered sample, not an exhaustive store view.</p>}</>;
}

export default function BrainMap({api,inspect,authError}){
 const[query,setQuery]=useState(''),[bsc,setBsc]=useState(false),[data,setData]=useState(null),[busy,setBusy]=useState(false),[error,setError]=useState('');
 const[dataRevision,setDataRevision]=useState(0);
 const[frameStopped,setFrameStopped]=useState(false);
 const[selected,setSelected]=useState(null),[enabled,setEnabled]=useState(()=>new Set(TYPES)),[grouped,setGrouped]=useState(false),[showLabels,setShowLabels]=useState(true),[tableQuery,setTableQuery]=useState('');
 const[clusterField,setClusterField]=useState('type'),[clusterExpansion,setClusterExpansion]=useState({});
 const[serverNeighborhood,setServerNeighborhood]=useState(false);
 const[activity,setActivity]=useState(null),[pulseActive,setPulseActive]=useState(false);
 const[neighborhood,setNeighborhood]=useState(false),[anchor,setAnchor]=useState(null),[neighborhoodBudget,setNeighborhoodBudget]=useState(NEIGHBORHOOD_STEP);
 const[motionInitial]=useState(readMotion);
 const[view,setView]=useState({x:0,y:0,scale:1}),[illustrative,setIllustrative]=useState(motionInitial.enabled),[paused,setPaused]=useState(motionInitial.paused),[speed,setSpeed]=useState(motionInitial.speed);
 const request=useRef(null),generation=useRef(0),svg=useRef(null),table=useRef(null),drag=useRef(null),motionPreference=useReducedMotion();
 const moving=illustrative&&!paused&&!motionPreference;
 const stopFlow=useCallback(()=>{setFrameStopped(true);setIllustrative(false);setPaused(true);setPulseActive(false)},[]);
 useEffect(()=>()=>{generation.current++;request.current?.abort();request.current=null},[]);
 useEffect(()=>{if(motionPreference){setIllustrative(false);setPaused(true)}},[motionPreference]);
 const graph=useMemo(()=>data?visibleGraph(data,enabled):null,[data,enabled]);
 const clusters=useMemo(()=>metadataClusters(graph?.nodes||[],clusterField),[graph,clusterField]);
 const activeAnchor=graph?.nodes.some(n=>n.id===anchor)?anchor:graph?.nodes[0]?.id;
 const sceneGraph=useMemo(()=>!serverNeighborhood&&neighborhood&&graph?.nodes.length?neighborhoodGraph(graph,activeAnchor,neighborhoodBudget):graph,[graph,serverNeighborhood,neighborhood,activeAnchor,neighborhoodBudget]);
 const observedPaths=useMemo(()=>observedEvidence(sceneGraph,activity,Date.now()/1000),[sceneGraph,activity]);
 useEffect(()=>{if(!activity)return;const remaining=Math.min(3000,...activity.events.map(event=>Math.max(0,event.expires_at*1000-Date.now())));const timer=setTimeout(()=>setPulseActive(false),remaining);return()=>clearTimeout(timer)},[activity]);
 const selectedNode=data?.nodes.find(n=>n.id===selected);
 const connections=selectedNode?data.edges.filter(e=>e.source===selected||e.target===selected):[];
 const rows=(graph?.nodes||[]).filter(n=>(label(n)+' '+n.type+' '+(n.memory_id||'')).toLocaleLowerCase().includes(tableQuery.toLocaleLowerCase()));
 function changeMotion(patch){const p={version:1,enabled:illustrative,paused,speed,...patch};setIllustrative(p.enabled);setPaused(p.paused);setSpeed(p.speed);persistMotion(p)}
 function reset(){generation.current++;request.current?.abort();request.current=null;setData(null);setActivity(null);setPulseActive(false);setSelected(null);setError('');setBusy(false);setView({x:0,y:0,scale:1})}
 async function fetchGraph(nodeLimit=NEIGHBORHOOD_STEP,anchorNode=null,observe=false){
  const g=++generation.current;request.current?.abort();const controller=new AbortController();request.current=controller;setError('');setBusy(true);setActivity(null);setPulseActive(false);
  // An expansion is a new authorized snapshot, never permission to retain/merge old rows.
  if(serverNeighborhood||observe){setData(null);setSelected(null)}
  try{
   const args={query:query.trim(),include_bsc:bsc,...(serverNeighborhood?{neighborhood_nodes:nodeLimit,...(anchorNode?{anchor_node:anchorNode}:{})}:{})};
   const response=await api(observe?'brain-observe':'brain-map',observe?{query:query.trim()}:args,{signal:controller.signal});
   if(observe&&(response?.version!=='brain-observation-v1'||response.activity?.version!=='graph-subscription-v1'||response.activity.evidence_paths!==true||response.activity.evidence_semantics!=='returned_citation_not_traversal'||!Array.isArray(response.activity.events)||response.activity.events.length>16))throw new Error('Unsupported observed search response. No map displayed.');
   const value=validateGraph(observe?response.graph:response);
   if(serverNeighborhood){
    const n=value.neighborhood;
    if(!n||n.version!=='server-neighborhood-v1'||n.node_limit!==nodeLimit||n.edge_limit!==240||
     !Number.isInteger(n.source_nodes)||n.source_nodes<value.nodes.length||n.source_nodes>60||
     !Number.isInteger(n.source_edges)||n.source_edges<value.edges.length||n.source_edges>100||
     n.omitted_nodes!==n.source_nodes-value.nodes.length||n.omitted_edges!==n.source_edges-value.edges.length||
     typeof n.source_truncated!=='boolean'||value.nodes.length>nodeLimit||
     !(n.status==='available'&&value.nodes.some(row=>row.id===n.anchor)||n.status==='unavailable'&&n.anchor===null&&value.nodes.length===0&&value.edges.length===0))throw new Error('Unsupported server neighborhood response. No map displayed.');
   }
   if(g===generation.current){setFrameStopped(false);setDataRevision(n=>n+1);setData(value);setActivity(observe?response.activity:null);setPulseActive(observe);setAnchor(null);setNeighborhoodBudget(serverNeighborhood?nodeLimit:NEIGHBORHOOD_STEP);setSelected(id=>value.nodes.some(n=>n.id===id)?id:null)}
  }catch(e){if(g===generation.current){setData(null);setSelected(null);setIllustrative(false);setError(e.message);if(e.status===401)authError(e)}}finally{if(request.current===controller)request.current=null;if(g===generation.current)setBusy(false)}
 }
 async function load(e){e.preventDefault();await fetchGraph()}

 function open(node){setSelected(node.id);if(node.type==='memory')inspect(node.memory_id,()=>setSelected(null))}
 function toggle(type){setAnchor(null);setNeighborhoodBudget(NEIGHBORHOOD_STEP);setEnabled(old=>{const next=new Set(old);if(next.has(type))next.delete(type);else next.add(type);return next});setSelected(id=>data?.nodes.find(n=>n.id===id)?.type===type?null:id)}
 function zoom(factor){setView(v=>({...v,scale:Math.max(.5,Math.min(3,v.scale*factor))}))}
 function focusBin(bin){const scale=1.25;setView({x:(500-bin.x)*scale,y:(350-bin.y)*scale,scale});requestAnimationFrame(()=>svg.current?.focus())}
 function pointerDown(e){if(e.target.closest('[data-brain-node],[data-brain-cluster]')||e.button!==0)return;const rect=e.currentTarget.getBoundingClientRect();drag.current={id:e.pointerId,x:e.clientX,y:e.clientY,vx:view.x,vy:view.y,ratio:1000/rect.width};e.currentTarget.setPointerCapture(e.pointerId)}
 function pointerMove(e){const d=drag.current;if(!d||d.id!==e.pointerId)return;setView(v=>({...v,x:Math.max(-1500,Math.min(1500,d.vx+(e.clientX-d.x)*d.ratio)),y:Math.max(-1050,Math.min(1050,d.vy+(e.clientY-d.y)*d.ratio))}))}
 function panKey(e){if(e.target!==e.currentTarget)return;const delta={ArrowLeft:[40,0],ArrowRight:[-40,0],ArrowUp:[0,40],ArrowDown:[0,-40]}[e.key];if(delta){e.preventDefault();setView(v=>({...v,x:Math.max(-1500,Math.min(1500,v.x+delta[0])),y:Math.max(-1050,Math.min(1050,v.y+delta[1]))}))}}
 return <div className="brain-experience">
 <div className="brain-heading"><div><p className="eyebrow">PALIMPSEST / KNOWLEDGE TOPOLOGY</p><h2>Your memory, connected.</h2><p className="intro">Explore a bounded constellation of current query-supported memories, recorded entity links and provenance fingerprints. Distance is decorative—not similarity, authority or truth.</p></div><span className="brain-readonly">READ ONLY</span></div>
 <form className="brain-query" onSubmit={load}><label>Brain map query<input required maxLength={200} value={query} placeholder="Search a person, project, or idea…" onChange={e=>{reset();setQuery(e.target.value)}}/></label><label className="brain-check"><input type="checkbox" checked={bsc} onChange={e=>{reset();setBsc(e.target.checked)}}/> Compute experimental Binary Spatter Codes</label><label className="brain-check"><input type="checkbox" checked={serverNeighborhood} onChange={e=>{reset();setServerNeighborhood(e.target.checked)}}/> Load server neighborhoods</label><button className="primary" disabled={busy||!query.trim()}>Load brain map</button><button type="button" disabled={busy||!query.trim()||bsc||serverNeighborhood} onClick={()=>fetchGraph(NEIGHBORHOOD_STEP,null,true)}>Observe one search</button><p>Observe performs one deterministic query-only search and replaces the map with its current authorized evidence. No continuous monitoring; unavailable with experimental BSC or server-neighborhood mode.</p></form>
 {busy&&<p role="status">Loading scoped graph…</p>}{error&&<p role="alert" className="error">{error}</p>}
 {!data&&!busy&&!error&&<div className="brain-await"><span aria-hidden="true">✧</span><h3>Follow the connections.</h3><p>Search to reveal the evidence already admitted to your scope.<br/>No hidden neighbors, background ingestion, or automatic memory changes.</p></div>}
 {data&&<section className="brain-map" aria-label="Scoped memory constellation">
 <div className="brain-summary"><div><h2>Scoped memory constellation</h2><p role="status">{data.counts.nodes} nodes · {data.counts.edges} edges. {data.truncated?'Partial graph: server limits omitted whole groups.':'Bounded query sample, not exhaustive.'}</p></div><span className="brain-mode">{moving?'ILLUSTRATIVE FLOW':paused&&illustrative?'ILLUSTRATIVE FLOW · PAUSED':'STATIC EVIDENCE'}</span></div>
 <div className="brain-legend" aria-label="Graph node types">{TYPES.map(type=><button key={type} className={'brain-type '+type} aria-pressed={enabled.has(type)} onClick={()=>toggle(type)}><span className="brain-swatch" aria-hidden="true"/>{TYPE_LABELS[type]} <b>{data.nodes.filter(n=>n.type===type).length}</b></button>)}</div>
 <LifecycleLegend/>
 <div className="brain-tools"><div><button aria-label="Zoom in" onClick={()=>zoom(1.2)}>＋</button><output aria-label="Map zoom">{Math.round(view.scale*100)}%</output><button aria-label="Zoom out" onClick={()=>zoom(1/1.2)}>−</button><button onClick={()=>setView({x:0,y:0,scale:1})}>Reset view</button></div><label className="brain-check"><input type="checkbox" checked={grouped} onChange={e=>setGrouped(e.target.checked)}/> Arrange by node type</label><label className="brain-check"><input type="checkbox" checked={showLabels} onChange={e=>setShowLabels(e.target.checked)}/> Labels</label></div>
 <section className="brain-metadata-clusters" aria-label="Metadata clusters" data-cluster-field={clusterField}>
 <div><label>Cluster by returned metadata<select aria-label="Cluster by returned metadata" value={clusterField} onChange={e=>{setClusterField(e.target.value);setClusterExpansion({})}}>{Object.entries(CLUSTER_FIELDS).map(([field,name])=><option key={field} value={field}>{name}</option>)}</select></label><p>Exact membership in the currently type-filtered response. Grouping is for navigation only; records and BSC representations remain separate.</p></div>
 <ul>{clusters.map(group=>{const shown=clusterVisibleMembers(group,clusterExpansion[group.id]||CLUSTER_EXPANSION_STEP);return <li key={group.id} data-metadata-cluster data-cluster-id={group.id} data-member-ids={JSON.stringify(group.memberIds)} data-member-count={group.count}>
  <details><summary>{group.label} · {group.count} {group.count===1?'node':'nodes'}</summary><p>Returned members · {shown.length} shown, maximum {Math.min(group.count,CLUSTER_EXPANSION_LIMIT)} per cluster. Membership is presentation only.</p>
   {shown.length>0&&<ul>{shown.map(id=>{const node=graph.nodes.find(n=>n.id===id);return <li key={id}><button type="button" aria-pressed={selected===id} onClick={()=>setSelected(id)}>{node?`${TYPE_LABELS[node.type]} · ${label(node)}`:id}</button></li>})}</ul>}
   <div>{shown.length<Math.min(group.count,CLUSTER_EXPANSION_LIMIT)&&<button type="button" onClick={()=>setClusterExpansion(old=>({...old,[group.id]:Math.min(CLUSTER_EXPANSION_LIMIT,(old[group.id]||CLUSTER_EXPANSION_STEP)+CLUSTER_EXPANSION_STEP)}))}>{shown.length?'Show':'Show'} up to {Math.min(CLUSTER_EXPANSION_STEP,group.count-shown.length)} more</button>}{shown.length>CLUSTER_EXPANSION_STEP&&<button type="button" onClick={()=>setClusterExpansion(old=>({...old,[group.id]:CLUSTER_EXPANSION_STEP}))}>Collapse to first {CLUSTER_EXPANSION_STEP}</button>}</div>
  </details></li>})}</ul>
 </section>
 {serverNeighborhood?<div className="brain-neighborhood">
 <p className="brain-neighborhood-status" role="status">Server neighborhood: {data.nodes.length} nodes / {data.edges.length} original edges · allowance {data.neighborhood.node_limit} nodes · {data.neighborhood.omitted_nodes} nodes / {data.neighborhood.omitted_edges} edges omitted from the current bounded query sample. Source caps: 60 nodes / 100 edges / 12,000 JSON bytes; not exhaustive store paging or retrieval traversal.</p>
 {data.neighborhood.status==='unavailable'?<p role="status">Server anchor unavailable. Reload to select from current admitted evidence.</p>:<label>Server neighborhood anchor<select aria-label="Server neighborhood anchor" value={data.neighborhood.anchor} onChange={e=>fetchGraph(NEIGHBORHOOD_STEP,e.target.value)}>{data.nodes.map(n=><option key={n.id} value={n.id}>{TYPE_LABELS[n.type]} · {label(n).slice(0,50)}</option>)}</select></label>}
 <button disabled={busy||data.neighborhood.status!=='available'||!data.neighborhood.omitted_nodes||data.neighborhood.node_limit>=VIEW_LIMITS.nodes} onClick={()=>fetchGraph(Math.min(VIEW_LIMITS.nodes,data.neighborhood.node_limit+NEIGHBORHOOD_STEP),data.neighborhood.anchor)}>Load up to 24 more server nodes</button><button disabled={busy} onClick={()=>fetchGraph()}>Reset server neighborhood</button>
 <p>Each load replaces this snapshot after fresh server authorization. Omitted nodes may be disconnected or outside the source limits; a larger allowance cannot guarantee more results. Type filters and zoom stay local. No automatic background expansion.</p>
 </div>:<div className="brain-neighborhood"><label className="brain-check"><input type="checkbox" checked={neighborhood} disabled={!graph.nodes.length} onChange={e=>{setNeighborhood(e.target.checked);setAnchor(null);setNeighborhoodBudget(NEIGHBORHOOD_STEP)}}/> Explore returned neighborhoods</label>{neighborhood&&graph.nodes.length>0&&<><label>Neighborhood anchor<select aria-label="Neighborhood anchor" value={activeAnchor} onChange={e=>{setAnchor(e.target.value);setNeighborhoodBudget(NEIGHBORHOOD_STEP)}}>{graph.nodes.map(n=><option key={n.id} value={n.id}>{TYPE_LABELS[n.type]} · {label(n).slice(0,50)}</option>)}</select></label><button disabled={!sceneGraph.neighborhood.remaining||neighborhoodBudget>=VIEW_LIMITS.nodes} onClick={()=>setNeighborhoodBudget(n=>Math.min(VIEW_LIMITS.nodes,n+NEIGHBORHOOD_STEP))}>Reveal up to 24 more returned nodes</button><button onClick={()=>{setAnchor(null);setNeighborhoodBudget(NEIGHBORHOOD_STEP)}}>Reset neighborhood</button><p className="brain-neighborhood-status" role="status">Neighborhood: {sceneGraph.nodes.length} / {sceneGraph.neighborhood.reachable} connected returned nodes · {sceneGraph.neighborhood.remaining} connected nodes not drawn · {sceneGraph.neighborhood.outside} outside this component · {sceneGraph.neighborhood.omittedEdges} returned edges not drawn. Breadth-first local reveal only, not retrieval traversal. Maximum {VIEW_LIMITS.nodes} nodes / {VIEW_LIMITS.edges} edges; complete filtered sample stays in the table. No extra records fetched.</p></>}</div>}
 <BrainRendererBoundary resetToken={data} focusTable={()=>table.current?.focus()}><BrainScene key={dataRevision} stopFlow={stopFlow} graph={sceneGraph} focusTable={()=>table.current?.focus()} {...{data,grouped,view,selected,svg,moving,illustrative,motionPreference,speed,showLabels,panKey,pointerDown,pointerMove,drag,open,focusBin,observedPaths,pulseActive}}/></BrainRendererBoundary><p id="brain-pan-help" className="brain-help">Drag empty space to pan. Focus the map and use arrow keys to pan; use zoom buttons to scale. Tab to any node; Enter or Space inspects it. Grouping and coordinates are presentation only.</p>
 <div className="brain-motion"><label className="brain-check"><input type="checkbox" checked={illustrative} disabled={frameStopped||motionPreference||!sceneGraph?.nodes.length||sceneGraph.nodes.length>VIEW_LIMITS.nodes||sceneGraph.edges.length>VIEW_LIMITS.edges} onChange={e=>changeMotion({enabled:e.target.checked,paused:false})}/> Illustrative flow</label><button disabled={!illustrative||motionPreference} onClick={()=>changeMotion({paused:!paused})}>{paused?'Resume animation':'Pause animation'}</button><label>Animation speed<select aria-label="Animation speed" value={speed} onChange={e=>changeMotion({speed:Number(e.target.value)})}><option value={.5}>0.5×</option><option value={1}>1×</option><option value={2}>2×</option></select></label><p>{motionPreference?'Reduced motion is on: movement is disabled.':'Optional decorative pulses over returned links—not recorded retrieval, BSC execution, or live thinking.'}</p></div>
 {activity&&<section aria-label="Observed search evidence" className="brain-motion"><p role="status">{observedPaths.length?`${observedPaths.length} recorded citation path${observedPaths.length===1?'':'s'} · returned evidence, not internal retrieval traversal or BSC use.`:'No recorded citation paths in this observation.'}</p><button disabled={!pulseActive||motionPreference} onClick={()=>setPulseActive(false)}>Stop recorded pulses</button><p>{motionPreference?'Reduced motion: text evidence only.':'One-shot pulses stop within three seconds; Animation speed also applies. No replay or ongoing subscription.'} {activity.gap?'Incomplete observation: events were dropped.':'History is incomplete; absence of a receipt is not proof no activity occurred.'}</p><ul>{observedPaths.map(event=><li key={event.id}>Search returned a recorded memory → citation edge at <time dateTime={new Date(event.occurred_at*1000).toISOString()}>{new Date(event.occurred_at*1000).toISOString()}</time>. Receipt <code>{event.id}</code>.</li>)}</ul></section>}
 {selectedNode&&<aside className="brain-node-card" aria-label="Selected graph node"><div><h3>{label(selectedNode)}</h3><button aria-label="Clear graph selection" onClick={()=>setSelected(null)}>Clear selection</button></div><p>{selectedNode.type} · {connections.length} returned connections · labels describe the returned snapshot; inspect a memory for its current record.</p>{selectedNode.type==='memory'&&<LifecycleBadges record={graphLifecycle(selectedNode)}/>}{selectedNode.type==='experimental_bsc'&&<><p>{selectedNode.dimensions}-bit Binary Spatter Code · computed on request · retrieval_used=false. Showing the first 128 bits only, not a semantic projection.</p><div className="brain-bits" aria-label="First 128 bits of actual returned BSC representation">{bitPreview(selectedNode.vector_hex).map((bit,i)=><span key={i} data-bit={bit} title={'Bit '+i+': '+bit}/>)}</div></>}
 <ul>{connections.map((e,i)=><li key={i}><code>{e.relation}</code> · {e.basis} · {label(data.nodes.find(n=>n.id===(e.source===selected?e.target:e.source)))}</li>)}</ul></aside>}
 <details className="brain-table" open><summary>Keyboard and text alternative — {graph.nodes.length} nodes / {graph.edges.length} edges</summary><label>Filter returned nodes<input type="search" maxLength={200} value={tableQuery} onChange={e=>setTableQuery(e.target.value)} placeholder="Filter labels, types, or IDs"/></label><p>{rows.length} matching returned nodes. Type filters above also apply here. No extra records fetched.</p><div ref={table} className="brain-table-scroll" tabIndex={0} role="region" aria-label="Graph node table, scrollable"><table><caption>Returned authorized graph nodes — geometric layout adds no evidence</caption><thead><tr><th scope="col">Type</th><th scope="col">Label / evidence</th><th scope="col">Action</th></tr></thead><tbody>{rows.map(node=><tr key={node.id}><th scope="row">{TYPE_LABELS[node.type]}</th><td>{label(node)}{node.memory_id&&<small>{node.memory_id}</small>}{node.type==='memory'&&<LifecycleBadges record={graphLifecycle(node)}/>} {node.type==='experimental_bsc'&&<small>{node.dimensions}-bit computed representation; retrieval_used=false</small>}</td><td><button aria-label={node.type==='memory'?'Inspect graph memory '+node.memory_id:'Select table '+node.type+' '+label(node)} aria-pressed={selected===node.id} onClick={()=>open(node)}>{node.type==='memory'?'Inspect memory':'Select node'}</button></td></tr>)}</tbody></table></div><details><summary>Returned edge list — {graph.edges.length} recorded or computed associations</summary><ul className="brain-edge-list">{graph.edges.map((e,i)=><li key={i}>{label(data.nodes.find(n=>n.id===e.source))} → <b>{e.relation}</b> → {label(data.nodes.find(n=>n.id===e.target))} <small>({e.basis})</small></li>)}</ul></details></details>
 <BscLab/>
 <p className="brain-boundary">No continuous live event stream is connected. Observe one search displays only its actual returned-citation receipts; ordinary map loads do not record search paths. The map cannot show historical access, hidden neighbors, or the engine “thinking.” BSC encodings are experimental and opt-in; authenticated public retrieval does not always use them.</p>
 </section>}
 </div>;
}
