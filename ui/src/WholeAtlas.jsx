import{selectTraceEdges,tracePhase,traceSegment,paintTrace}from'./atlas-traces.mjs';
import{wholeEvidence,receiptVisuals,stitchDraft,retainReceiptTimeline,selectReceiptTimeline,RECEIPT_TIMELINE_RANGES}from'./whole-atlas-live.mjs';
import{readCollectionStream}from'./collection-stream.mjs';
import React,{useState,useRef,useEffect,useCallback,useMemo}from'react';
import{ATLAS_LIMITS,loadWholeAtlas,project3D}from'./whole-atlas.mjs';
import{GRAPH_DATA_BUDGET}from'./graph-data-budget.mjs';
import './whole-atlas.css';
import {nodeAppearance,linkAppearance,MAX_ATLAS_AURAS} from './atlas-appearance.mjs';
import {knowledgePreviewStatus,mergeAtlasKnowledge} from './atlas-knowledge.mjs';
import {groupParallelRecordedEdges,opposingRecordedEndpointPairs} from './atlas-parallel-edges.mjs';
import AtlasSourceInspector from './AtlasSourceInspector.jsx';
import AtlasTypeLegend from './AtlasTypeLegend.jsx';
import AtlasConnections from './AtlasConnections.jsx';
import {indexAtlas,selectAtlasView} from './atlas-exploration.mjs';
import {nodeRadius,paintNodeSurface} from './atlas-node-surface.mjs';
import {useAtlasBsc} from './use-atlas-bsc.jsx';
import {bscNeighbors,compareBscRepresentations} from './atlas-bsc-space.mjs';
import AtlasRepresentationPanel from './AtlasRepresentationPanel.jsx';
import {ATLAS_LENS_FIELDS,ATLAS_LENS_MEMBER_LIMIT,ATLAS_LENS_STEP,atlasMetadataGroups,visibleLensMembers} from './atlas-metadata-lens.mjs';
import {ATLAS_RENDER_BUDGET,boundedRenderEdges,boundedRenderPoints,canvasPixelRatio,recordedEdgeArrow} from './atlas-render-budget.mjs';
import {CAMERA_PRESETS,activeVisualFilters,appendSelectionTrail,exactMemoryNode,filterAtlasViewEdges,graphStructure,isDirectedStoredEdge,moveSelectionTrail,parseAtlasFilterRecipe,placementForNode,pinnedMemoryPair,reconcilePinnedMemoryPair,reconcileSelectionTrail,serializeAtlasFilterRecipe,unavailableRepresentationRows} from './atlas-exploration-controls.mjs';
import {compareRecallSnapshots,recallComparisonRows,retainRecallSnapshot,toggleRecallComparison} from './atlas-recall-review.mjs';
import {orderedOverlapCandidates} from './atlas-overlap-picker.mjs';
import {createViewBookmark,uniqueViewBookmarkName,validateViewBookmark,viewBookmarksForScope,setViewBookmarksForScope,VIEW_BOOKMARK_LIMIT,VIEW_BOOKMARK_NAME_LIMIT} from './atlas-view-bookmarks.mjs';
import {createAtlasViewLink,parseAtlasViewLocation} from './atlas-view-link.mjs';
import {ATLAS_EXPORT_LIMITS,createAtlasExportPlan,renderAtlasExport} from './atlas-export-preview.mjs';
const HOME=CAMERA_PRESETS.home;
export default function WholeAtlas({api,inspect,authError,onHeadingChange,selectionIntent,onSelectionIntentResult,refreshKey,opaqueSurfaces=false,onOpaqueSurfacesChange=()=>{}}){
 const[data,setData]=useState(null),[busy,setBusy]=useState(false),[error,setError]=useState(''),[collectionLoadFailed,setCollectionLoadFailed]=useState(false),[knowledgeLayerAvailable,setKnowledgeLayerAvailable]=useState(false),[progress,setProgress]=useState(null),[query,setQuery]=useState(''),[matches,setMatches]=useState(null),[selected,setSelected]=useState(null),[camera,setCamera]=useState(HOME),[hover,setHover]=useState(null),[flat,setFlat]=useState(false),[showCitations,setShowCitations]=useState(false),[autoRefresh,setAutoRefresh]=useState(false),[panMode,setPanMode]=useState(false),[streaming,setStreaming]=useState(true),[streamStatus,setStreamStatus]=useState(''),[receiptStatus,setReceiptStatus]=useState('No search receipts observed yet'),[activity,setActivity]=useState(null),[streamReady,setStreamReady]=useState(false),[reduced,setReduced]=useState(matchMedia('(prefers-reduced-motion: reduce)').matches),[paused,setPaused]=useState(false),[traceFlow,setTraceFlow]=useState(true),[tabVisible,setTabVisible]=useState(!document.hidden);
 const [receiptTimeline,setReceiptTimeline]=useState({scopeKey:null,events:[],gap:false,dropped:0,source:'authenticated-viewer-receipt'}),[replaySnapshot,setReplaySnapshot]=useState(null),[activityMode,setActivityMode]=useState('live'),[timelineRange,setTimelineRange]=useState(5),[timelinePlayhead,setTimelinePlayhead]=useState(0),[timelinePlaying,setTimelinePlaying]=useState(false),[timelineClock,setTimelineClock]=useState(Date.now()/1000),[pausedActivity,setPausedActivity]=useState(null);
 const [colorMode,setColorMode]=useState('spectrum'),[atlasPalette,setAtlasPalette]=useState('default'),[depthFade,setDepthFade]=useState(true),[auras,setAuras]=useState(true);
 const [connectionMode,setConnectionMode]=useState('overview'),[isolate,setIsolate]=useState(false),[depthSlice,setDepthSlice]=useState('whole');
 const [showStoredConnections,setShowStoredConnections]=useState(true),[showRecallResults,setShowRecallResults]=useState(true),[showLiveActivity,setShowLiveActivity]=useState(true);
 const [sphereView,setSphereView]=useState('bsc'),[recallQuery,setRecallQuery]=useState(''),[recallState,setRecallState]=useState({graph:null,results:null,busy:false,error:'',query:''}),[recallHistory,setRecallHistory]=useState([]),[activeRecallId,setActiveRecallId]=useState(null),[compareRecallId,setCompareRecallId]=useState(''),[compareRecallIds,setCompareRecallIds]=useState([]);
 const [lensField,setLensField]=useState('type'),[lensGroupId,setLensGroupId]=useState(null),[lensFilterOnly,setLensFilterOnly]=useState(false),[lensFilter,setLensFilter]=useState(''),[lensExpansion,setLensExpansion]=useState({}),[lensPage,setLensPage]=useState({}),[lensGroupLimit,setLensGroupLimit]=useState(24),[renderSample,setRenderSample]=useState(0),[componentFilter,setComponentFilter]=useState('all'),[mobilePane,setMobilePane]=useState('map'),[selectionTrail,setSelectionTrail]=useState({ids:[],cursor:-1}),[selectedRelations,setSelectedRelations]=useState(()=>new Set()),[comparisonMemoryId,setComparisonMemoryId]=useState(''),[pinnedPair,setPinnedPair]=useState(null),[pinnedPairStatus,setPinnedPairStatus]=useState(''),[nearestLimit,setNearestLimit]=useState(8),[nearestSort,setNearestSort]=useState('most');
 const [renderStats,setRenderStats]=useState({nodes:0,nodeCandidates:0,omittedNodes:0,links:0,omittedLinks:0,pixels:0}),[accessibleRenderNodes,setAccessibleRenderNodes]=useState([]),[overlapPicker,setOverlapPicker]=useState(null);
 const [viewBookmarks,setViewBookmarks]=useState([]),[viewBookmarkScope,setViewBookmarkScope]=useState(null),[viewBookmarkName,setViewBookmarkName]=useState(''),[viewBookmarkEdit,setViewBookmarkEdit]=useState(null),[viewBookmarkEditName,setViewBookmarkEditName]=useState(''),[viewBookmarkStatus,setViewBookmarkStatus]=useState('');
 const [filterRecipeText,setFilterRecipeText]=useState(''),[filterRecipeStatus,setFilterRecipeStatus]=useState('');
 const [exportPreview,setExportPreview]=useState(null),[exportStatus,setExportStatus]=useState(''),[exportBusy,setExportBusy]=useState(false);
 const initialViewLink=useRef(null);if(!initialViewLink.current)initialViewLink.current=parseAtlasViewLocation(globalThis.location?.href||'https://atlas.invalid/');
 const [viewLinkPreview,setViewLinkPreview]=useState(()=>initialViewLink.current.status!=='absent'),[viewLinkStatus,setViewLinkStatus]=useState('');
 const viewLinkApplied=useRef(false);
 const recallRequest=useRef(null),recallSerial=useRef(0),recallSnapshotSerial=useRef(0),receiptTimelineRef=useRef(receiptTimeline),timelinePlayheadRef=useRef(timelinePlayhead),timelinePlayingRef=useRef(timelinePlaying),timelineOwner=useRef(null),selectionIntentHandled=useRef(null),lastRefreshKey=useRef(refreshKey),accessibleNodeIds=useRef(''),exportableRenderNodes=useRef([]),overlapList=useRef(null),overlapPanel=useRef(null);
 if(!timelineOwner.current)timelineOwner.current=globalThis.crypto?.randomUUID?.()||`${Date.now()}-${Math.random()}`;
 timelinePlayheadRef.current=timelinePlayhead;timelinePlayingRef.current=timelinePlaying;
 const representation=useAtlasBsc(data,sphereView!=='stored',api,authError),space=representation.space;
 const collectionKey=data?.scope&&data?.snapshot?JSON.stringify([data.scope.namespace,data.scope.workspace,data.snapshot]):null;
 useEffect(()=>{exportableRenderNodes.current=[];setExportPreview(null);setExportStatus('')},[collectionKey]);
 const bookmarkScopeKey=data?.complete===true&&data.scope?.namespace&&data.scope?.workspace?JSON.stringify([data.scope.namespace,data.scope.workspace]):null;
 const pinnedPairScopeKey=data?.scope?.namespace&&data.scope?.workspace?JSON.stringify([data.scope.namespace,data.scope.workspace]):null;
 const currentPinnedPair=useMemo(()=>reconcilePinnedMemoryPair(pinnedPair,data?.nodes,pinnedPairScopeKey),[pinnedPair,data?.nodes,pinnedPairScopeKey]);
 useEffect(()=>{if(pinnedPair&&!currentPinnedPair){setPinnedPair(null);setPinnedPairStatus(pinnedPair.scopeKey===pinnedPairScopeKey?'Pair cleared. A member is no longer in the current authorized set.':'Pair cleared because the authorized scope changed or is unavailable.')}} ,[pinnedPair,currentPinnedPair,pinnedPairScopeKey]);
 useEffect(()=>{
  if(viewLinkApplied.current)return;
  const incoming=initialViewLink.current;
  if(incoming.status==='absent'){viewLinkApplied.current=true;return}
  if(incoming.status==='invalid'){viewLinkApplied.current=true;setViewLinkStatus(`View link refused. ${incoming.error} Current camera, filters, selection and scope were left unchanged.`);return}
  if(!data?.complete||data.revalidating)return;
  const {camera:nextCamera,filters:f}=incoming.state;
  setCamera(nextCamera);setSphereView(f.sphereView);setColorMode(f.colorMode);setAtlasPalette(f.atlasPalette);setConnectionMode(f.connectionMode);setDepthSlice(f.depthSlice);setFlat(f.flat);setShowCitations(f.showCitations);setDepthFade(f.depthFade);setAuras(f.auras);setShowStoredConnections(f.showStoredConnections);setShowRecallResults(f.showRecallResults);setShowLiveActivity(f.showLiveActivity);
  setSelected(null);setSelectionTrail({ids:[],cursor:-1});setIsolate(false);setSelectedRelations(new Set());setLensGroupId(null);setLensFilterOnly(false);setComparisonMemoryId('');setPinnedPair(null);setRenderSample(0);setComponentFilter('all');
  viewLinkApplied.current=true;setViewLinkPreview(true);setViewLinkStatus('Shared camera and visual filters applied to the current authorized collection. Scope and records were not changed.');
 },[data?.complete,data?.revalidating]);
 useEffect(()=>{if(!bookmarkScopeKey)return;setViewBookmarks(viewBookmarksForScope(bookmarkScopeKey));setViewBookmarkScope(bookmarkScopeKey);setViewBookmarkStatus('')},[bookmarkScopeKey]);
 const visibleViewBookmarks=viewBookmarkScope===bookmarkScopeKey?viewBookmarks:[];
 const overlapViewKey=JSON.stringify([collectionKey,data?.complete===true,sphereView,depthSlice,isolate,componentFilter,lensGroupId,lensFilterOnly,renderSample,showCitations,camera]);
 const recall=recallState.graph===data?recallState:{results:null,busy:false,error:''};
 const activeRecallSnapshot=recallHistory.find(item=>item.id===activeRecallId&&item.collectionKey===collectionKey)||null;
 const displayedRecall=activeRecallSnapshot?{graph:data,results:activeRecallSnapshot.results,busy:false,error:''}:recall;
 const comparisonRecall=recallHistory.find(item=>item.id===compareRecallId&&item.collectionKey===collectionKey)||null;
 const recallHistoryDiff=activeRecallSnapshot&&comparisonRecall?compareRecallSnapshots(activeRecallSnapshot,comparisonRecall):null;
 const overlapAmbiguousIds=useMemo(()=>{
  if(!overlapPicker)return new Set();
  const counts=new Map();for(const candidate of overlapPicker.candidates){const key=JSON.stringify([candidate.type,candidate.label]);counts.set(key,(counts.get(key)||0)+1)}
  return new Set(overlapPicker.candidates.filter(candidate=>counts.get(JSON.stringify([candidate.type,candidate.label]))>1).map(candidate=>candidate.id));
 },[overlapPicker?.candidates]);
 const bscNearest=useMemo(()=>space?bscNeighbors(space,selected||hover,8):[],[space,selected,hover]);
 const bscCandidates=useMemo(()=>space?bscNeighbors(space,selected||hover,512):[],[space,selected,hover]);
 const bscPairComparison=useMemo(()=>space&&selected&&comparisonMemoryId?compareBscRepresentations(space,selected,comparisonMemoryId):null,[space,selected,comparisonMemoryId]);
 const pinnedPairComparison=useMemo(()=>space&&currentPinnedPair?compareBscRepresentations(space,currentPinnedPair.leftId,currentPinnedPair.rightId):null,[space,currentPinnedPair]);
 const computedNeighborIds=useMemo(()=>new Set([selected||hover,...bscNearest.map(row=>row.nodeId)]),[selected,hover,bscNearest]);
 const recallRanks=useMemo(()=>new Map((displayedRecall.results||[]).map((row,index)=>[row.nodeId,index+1]).filter(([id])=>id)),[displayedRecall.results]);
 const displayNodes=useMemo(()=>data?.nodes.map(node=>{if(!space||node.type!=='memory')return node;const position=space.positions.get(node.id);if(position)return {...node,...position};const length=Math.hypot(node.x,node.y,node.z)||1;return {...node,x:node.x/length*440,y:node.y/length*440,z:node.z/length*440}})||[],[data,space]);
 const lensGroups=useMemo(()=>atlasMetadataGroups(data?.nodes||[],lensField),[data,lensField]);
 const lensGroup=lensGroups.find(group=>group.id===lensGroupId)||null;
 const lensMemberIds=useMemo(()=>new Set(lensGroup?.memberIds||[]),[lensGroup]);
 const filteredLensGroups=useMemo(()=>lensGroups.filter(group=>!lensFilter||group.label.toLocaleLowerCase().includes(lensFilter.toLocaleLowerCase())),[lensGroups,lensFilter]);
 const graphIndex=useMemo(()=>data?indexAtlas(data):null,[data]);
 const structure=useMemo(()=>graphIndex?graphStructure(graphIndex,{complete:data?.complete===true&&knowledgeLayerAvailable&&data?.knowledge?.truncated===false,showCitations}):{complete:false,nodeCount:0,edgeCount:0,isolatedIds:[],components:[],smallComponentIds:[]},[graphIndex,data,knowledgeLayerAvailable,showCitations]);
 const componentMemberIds=useMemo(()=>!structure.complete||componentFilter==='all'?null:componentFilter==='isolated'?new Set(structure.isolatedIds):componentFilter==='small'?new Set(structure.smallComponentIds):null,[componentFilter,structure]);
 const visualFilters=activeVisualFilters({lensGroup,lensFilterOnly,depthSlice,isolate,componentFilter,renderSample,selectedRelations});
 const filterRecipe=useMemo(()=>serializeAtlasFilterRecipe({depthSlice,componentFilter,selectedRelations,renderSample,isolate,lensFilterOnly}),[depthSlice,componentFilter,selectedRelations,renderSample,isolate,lensFilterOnly]);
 const shareViewState=useMemo(()=>({camera:{yaw:camera.yaw,pitch:camera.pitch,zoom:camera.zoom,panX:camera.panX,panY:camera.panY},filters:{sphereView,colorMode,atlasPalette,connectionMode,depthSlice,flat,showCitations,depthFade,auras,showStoredConnections,showRecallResults,showLiveActivity}}),[camera,sphereView,colorMode,atlasPalette,connectionMode,depthSlice,flat,showCitations,depthFade,auras,showStoredConnections,showRecallResults,showLiveActivity]);
 const shareViewLink=useMemo(()=>{try{return {ok:true,href:createAtlasViewLink(globalThis.location?.href||'https://atlas.invalid/#/atlas',shareViewState),error:null}}catch(error){return {ok:false,href:'',error:error.message}}},[shareViewState]);
 useEffect(()=>setFilterRecipeText(filterRecipe.text),[filterRecipe.text]);
 const placement=placementForNode(data?.nodes.find(item=>item.id===selected),representation,representation.statusByMemoryId);
 const unavailableRows=useMemo(()=>unavailableRepresentationRows(data?.nodes.filter(item=>item.type==='memory')||[],representation.statusByMemoryId),[data,representation.statusByMemoryId]);
 const atlasView=useMemo(()=>graphIndex?filterAtlasViewEdges(selectAtlasView(graphIndex,{focus:selected||hover,mode:connectionMode,showCitations,isolate}),selectedRelations):null,[graphIndex,selected,hover,connectionMode,showCitations,isolate,selectedRelations]);
 const [knowledgeStatus,setKnowledgeStatus]=useState(''),[sourceDetail,setSourceDetail]=useState(null);
 const layerPreviewStatus=useMemo(()=>knowledgePreviewStatus(knowledgeLayerAvailable,data?.knowledge),[knowledgeLayerAvailable,data?.knowledge]);
 useEffect(()=>{if(data?.complete)onHeadingChange?.({title:'Explore your knowledge sphere.',subtitle:`${data.memories.toLocaleString()} memories · ${data.nodes.filter(n=>n.type==='entity').length.toLocaleString()} entities · ${data.knowledge?.points||0} source/document points`})},[data,onHeadingChange]);
 const streamEnabled=useRef(false),resyncAttempts=useRef(0),alive=useRef(true),pendingResync=useRef(false),leaseFingerprint=useRef(null),dataRef=useRef(null),refreshRef=useRef(null),streamFrame=useRef(null),snapshot=useRef(null),canvas=useRef(null),load=useRef(null),serial=useRef(0),hit=useRef([]),drag=useRef(null),highlight=useRef(0),searchRequest=useRef(null);
 const timelineScopeKey=graph=>graph?.complete&&!graph.revalidating&&graph.scope&&typeof graph.snapshot==='string'?JSON.stringify([timelineOwner.current,graph.scope.namespace,graph.scope.workspace,graph.snapshot]):null;
 const clearReceiptTimeline=()=>{const empty={scopeKey:null,events:[],gap:false,dropped:0,source:'authenticated-viewer-receipt'};receiptTimelineRef.current=empty;setReceiptTimeline(empty);setReplaySnapshot(null);setActivityMode('live');setTimelinePlaying(false);setTimelinePlayhead(0);setPausedActivity(null)};
 const rememberReceiptActivity=(graph,batch)=>{const scopeKey=timelineScopeKey(graph);if(!scopeKey)return;const next=retainReceiptTimeline(receiptTimelineRef.current,graph,batch,Date.now()/1000,scopeKey);receiptTimelineRef.current=next;setReceiptTimeline(next)};
 const timelineNow=Math.max(timelineClock,Date.now()/1000),timelineScope=timelineScopeKey(data),timelinePosition=activityMode==='replay'?timelinePlayhead:timelineNow,timelineView=activityMode==='replay'&&replaySnapshot?replaySnapshot:receiptTimeline,currentTimeline=selectReceiptTimeline(data,timelineView,timelineNow,timelineRange,timelinePosition,timelineScope);
 function selectSphereNode(id){
  setOverlapPicker(null);
  if(!id){setSelected(null);setSelectionTrail({ids:[],cursor:-1});return}
  setSelected(id);setSelectionTrail(trail=>appendSelectionTrail(trail,id));
 }
 function navigateSelectionTrail(offset){
  const move=moveSelectionTrail(selectionTrail,offset);
  if(move.moved){setSelectionTrail(move.trail);setSelected(move.selectedId)}
 }
 function frameNode(target){
  if(!target)return;
  const point=displayNodes.find(value=>value.id===target.id)||target;
  setDepthSlice('whole');
  setCamera({...HOME,yaw:Math.atan2(point.x,-point.z),pitch:Math.max(-1.5,Math.min(1.5,-Math.atan2(point.y,Math.hypot(point.x,point.z)))),zoom:1.35});
 }
 function saveViewBookmark(event){
  event?.preventDefault();
  if(!bookmarkScopeKey||bookmarkScopeKey!==viewBookmarkScope){setViewBookmarkStatus('The authorized scope is still loading; no view was saved.');return}
  if(visibleViewBookmarks.length>=VIEW_BOOKMARK_LIMIT){setViewBookmarkStatus(`This session already has ${VIEW_BOOKMARK_LIMIT} view bookmarks. Remove one before saving another.`);return}
  const result=createViewBookmark(viewBookmarkName,{camera,filters:{sphereView,colorMode,atlasPalette,connectionMode,depthSlice,flat,showCitations,depthFade,auras,showStoredConnections,showRecallResults,showLiveActivity}},visibleViewBookmarks);
  if(!result.ok){setViewBookmarkStatus(result.reason);return}
  const next=[...visibleViewBookmarks,result.bookmark];setViewBookmarksForScope(bookmarkScopeKey,next);setViewBookmarks(next);setViewBookmarkName('');setViewBookmarkStatus(`Saved “${result.bookmark.name}” for this session. Selection, data and stored records were not changed.`);
 }
 function restoreViewBookmark(bookmark){
  const result=validateViewBookmark(bookmark);
  if(!result.ok){setViewBookmarkStatus('Saved camera values are unavailable or invalid; the current view was left unchanged.');return}
  setCamera(result.camera);
  const f=result.filters;
  if(f.sphereView)setSphereView(f.sphereView);if(f.colorMode)setColorMode(f.colorMode);if(f.atlasPalette)setAtlasPalette(f.atlasPalette);if(f.connectionMode)setConnectionMode(f.connectionMode);if(f.depthSlice)setDepthSlice(f.depthSlice);
  for(const [key,setter] of [['flat',setFlat],['showCitations',setShowCitations],['depthFade',setDepthFade],['auras',setAuras],['showStoredConnections',setShowStoredConnections],['showRecallResults',setShowRecallResults],['showLiveActivity',setShowLiveActivity]])if(typeof f[key]==='boolean')setter(f[key]);
  setViewBookmarkStatus(result.unavailable.length?`Restored camera and supported filters. Unavailable saved filters were skipped: ${result.unavailable.join(', ')}. Selection and data stayed unchanged.`:`Restored “${bookmark.name}”. Camera and filters changed; selection, data, stored links and BSC vectors stayed unchanged.`);
 }
 function previewAtlasExport(){
  if(!data||data.revalidating){setExportStatus('The authorized snapshot is changing; no preview was created.');return}
  const plan=createAtlasExportPlan(exportableRenderNodes.current,showStoredConnections?atlasView?.edges:[],data.scope);
  if(!plan.points.length){setExportStatus('No currently drawn points are available to preview. No file was created.');return}
  setExportPreview({plan,camera:{...camera},flat,palette:atlasPalette,sphereView,complete:data.complete===true,loaded:data.nodes.length});setExportStatus('');
 }
 async function confirmAtlasExport(){
  if(!exportPreview||exportBusy)return;
  setExportBusy(true);setExportStatus('');
  try{
   const canvas=document.createElement('canvas'),{plan}=exportPreview;
   renderAtlasExport(canvas,plan,point=>project3D(exportPreview.flat?{...point,z:0}:point,exportPreview.camera,ATLAS_EXPORT_LIMITS.width,ATLAS_EXPORT_LIMITS.height),exportPreview.palette);
   const blob=await new Promise(resolve=>canvas.toBlob(resolve,'image/png'));
   if(!blob||blob.size>ATLAS_EXPORT_LIMITS.bytes)throw new Error(`The rendered PNG exceeds the ${Math.round(ATLAS_EXPORT_LIMITS.bytes/1024/1024)} MiB file limit. No file was created.`);
   const href=URL.createObjectURL(blob),anchor=document.createElement('a');anchor.href=href;anchor.download='atlas-view.png';anchor.hidden=true;document.body.append(anchor);anchor.click();anchor.remove();setTimeout(()=>URL.revokeObjectURL(href),1000);
   setExportPreview(null);setExportStatus(`Download requested: atlas-view.png · ${plan.points.length} labeled points · ${plan.edges.length} stored connections. No record IDs or content were included.`);
  }catch(error){setExportStatus(error?.message||'Export could not be created. No file was downloaded.')}
  finally{setExportBusy(false)}
 }
 function renameViewBookmark(id){
  const result=uniqueViewBookmarkName(viewBookmarkEditName,id,visibleViewBookmarks);if(!result.ok){setViewBookmarkStatus(result.reason);return}
  const next=visibleViewBookmarks.map(bookmark=>bookmark.id===id?{...bookmark,name:result.name}:bookmark);setViewBookmarksForScope(bookmarkScopeKey,next);setViewBookmarks(next);setViewBookmarkEdit(null);setViewBookmarkEditName('');setViewBookmarkStatus(`Renamed view to “${result.name}”.`);
 }
 function removeViewBookmark(id){const next=visibleViewBookmarks.filter(bookmark=>bookmark.id!==id);setViewBookmarksForScope(bookmarkScopeKey,next);setViewBookmarks(next);if(viewBookmarkEdit===id)setViewBookmarkEdit(null);setViewBookmarkStatus('View bookmark removed from this session.');}
 const clear=()=>{setOverlapPicker(null);setPinnedPair(null);setPinnedPairStatus('Pinned pair cleared because the authorized collection was reset.');recallSerial.current++;recallRequest.current?.abort();setRecallState({graph:null,results:null,busy:false,error:'',query:''});setRecallHistory([]);setActiveRecallId(null);setCompareRecallId('');setCompareRecallIds([]);setSourceDetail(null);setIsolate(false);highlight.current++;searchRequest.current?.abort();searchRequest.current=null;setMatches(null);setActivity(null);setReceiptStatus('No current receipt highlights — waiting for new searches');clearReceiptTimeline();setSelected(null);setSelectionTrail({ids:[],cursor:-1});setSelectedRelations(new Set());setHover(null);setLensGroupId(null);setLensFilterOnly(false);setLensFilter('');setLensExpansion({});setLensPage({});setLensGroupLimit(24);setRenderSample(0);setComponentFilter('all');setComparisonMemoryId('');setKnowledgeLayerAvailable(false)};
 useEffect(()=>{if(activityMode==='live')return;const timer=setInterval(()=>setTimelineClock(Date.now()/1000),250);return()=>clearInterval(timer)},[activityMode]);
 useEffect(()=>{if(activityMode!=='replay'||!timelinePlaying)return;const timer=setInterval(()=>{const now=Date.now()/1000,next=Math.min(now,timelinePlayheadRef.current+.75);setTimelinePlayhead(next);if(next>=now)setTimelinePlaying(false)},250);return()=>clearInterval(timer)},[activityMode,timelinePlaying]);
 useEffect(()=>{if(!receiptTimeline.events.length&&!receiptTimeline.gap&&!replaySnapshot&&!pausedActivity||!dataRef.current)return;const timer=setInterval(()=>{const graph=dataRef.current,key=timelineScopeKey(graph),now=Date.now()/1000;if(!key)return;const batch={version:'graph-subscription-v1',evidence_paths:true,evidence_semantics:'returned_citation_not_traversal',retrieval_paths:false,events:[]},next=retainReceiptTimeline(receiptTimelineRef.current,graph,batch,now,key);if(next.events.length!==receiptTimelineRef.current.events.length||next.gap!==receiptTimelineRef.current.gap||next.dropped!==receiptTimelineRef.current.dropped){receiptTimelineRef.current=next;setReceiptTimeline(next)}if(replaySnapshot){const pruned=retainReceiptTimeline(replaySnapshot,graph,batch,now,key);if(pruned.events.length!==replaySnapshot.events.length||pruned.gap!==replaySnapshot.gap)setReplaySnapshot(pruned)}if(pausedActivity){const valid=new Set(wholeEvidence(graph,pausedActivity,now).map(event=>event.id)),events=pausedActivity.events.filter(event=>valid.has(event.id));if(events.length!==pausedActivity.events.length)setPausedActivity(events.length?{...pausedActivity,events}:null)}},250);return()=>clearInterval(timer)},[receiptTimeline.events.length,receiptTimeline.gap,replaySnapshot,pausedActivity,data]);
 streamEnabled.current=streaming;
 const refresh=useCallback(async(options={})=>{
  const preserveState=options===true||options?.preserve===true;
  if(!alive.current||load.current)return;
  pendingResync.current=false;const n=++serial.current,controller=new AbortController(),prior=dataRef.current;load.current=controller;setBusy(true);setCollectionLoadFailed(false);setKnowledgeLayerAvailable(false);setError('');setKnowledgeStatus('Loading authorized source knowledge…');setSourceDetail(null);if(!preserveState)clear();
  try{let g=await loadWholeAtlas(api,controller.signal,p=>{if(n===serial.current)setProgress(p)},{onChunk:async draft=>{if(n===serial.current){const value=stitchDraft(prior,draft);dataRef.current=value;setData(value)}}});
   try{const layer=await api('knowledge',{operation:'source_graph',args:{}},{signal:controller.signal});g=await mergeAtlasKnowledge(g,layer);if(n===serial.current){setKnowledgeLayerAvailable(true);setKnowledgeStatus(g.knowledge.truncated===true?'Source knowledge preview reached its display limit':g.knowledge.truncated===false?`${g.knowledge.points} authorized source and document points`:'Source preview completeness was not reported')}}catch(e){if(e.status===401||e.name==='AbortError')throw e;if(n===serial.current){setKnowledgeLayerAvailable(false);setKnowledgeStatus('Source knowledge unavailable; refresh to retry')}}
   if(n===serial.current){resyncAttempts.current=0;setCollectionLoadFailed(false);if(g.streaming_available===false){streamEnabled.current=false;setStreaming(false);setStreamReady(false);setStreamStatus('Live activity is not configured; showing the authorized inventory snapshot')}const admitted=streamEnabled.current&&!leaseFingerprint.current?{...g,complete:false,revalidating:true}:g;dataRef.current=admitted;setData(admitted);setStreamReady(g.streaming_available!==false);snapshot.current=g.snapshot;setProgress(null);if(preserveState){const validIds=new Set(g.nodes.map(node=>node.id));setSelectionTrail(trail=>reconcileSelectionTrail(trail,validIds));setComparisonMemoryId(id=>validIds.has(id)?id:'');if(selected&&!validIds.has(selected)){setSelected(null);setIsolate(false)}}}
  }catch(e){if(n!==serial.current||e.name==='AbortError')return;if(e.code==='collection_changed'&&streamEnabled.current&&resyncAttempts.current++<3){pendingResync.current=true;if(dataRef.current){const ghost={...dataRef.current,nodes:[],edges:[],memories:0,complete:false,revalidating:true};dataRef.current=ghost;setData(ghost)}return}pendingResync.current=false;setCollectionLoadFailed(true);dataRef.current=null;snapshot.current=null;clear();setAutoRefresh(false);setStreaming(false);setData(null);setError(e.message);if(e.status===401)authError(e)}finally{if(n===serial.current){load.current=null;setBusy(false);if(pendingResync.current){pendingResync.current=false;setTimeout(()=>refreshRef.current(),100)}}}
 },[api,authError,selected]);refreshRef.current=refresh;
 useEffect(()=>{if(lastRefreshKey.current===refreshKey)return;lastRefreshKey.current=refreshKey;refreshRef.current?.({preserve:true})},[refreshKey]);
 useEffect(()=>{setRecallHistory([]);setActiveRecallId(null);setCompareRecallId('');setCompareRecallIds([]);setRecallState({graph:null,results:null,busy:false,error:''})},[collectionKey]);
 useEffect(()=>{const intent=selectionIntent;if(!intent||typeof intent.memoryId!=='string'||!intent.memoryId||intent.nonce==null||selectionIntentHandled.current===intent.nonce)return;if(collectionLoadFailed){selectionIntentHandled.current=intent.nonce;onSelectionIntentResult?.({nonce:intent.nonce,status:'load_failed'});return}if(busy||!data?.complete||data.revalidating||intent.frame===true&&sphereView==='bsc'&&representation.status==='loading')return;const match=exactMemoryNode(data.nodes,intent.memoryId);selectionIntentHandled.current=intent.nonce;if(!match){onSelectionIntentResult?.({nonce:intent.nonce,status:'not_found_in_snapshot'});return}selectSphereNode(match.id);setHover(null);if(intent.frame===true)frameNode(match);onSelectionIntentResult?.({nonce:intent.nonce,status:'selected',nodeId:match.id})},[selectionIntent?.nonce,selectionIntent?.memoryId,selectionIntent?.frame,collectionLoadFailed,busy,data,sphereView,representation.status,onSelectionIntentResult]);
 useEffect(()=>{
  if(!activity)return;const current=wholeEvidence(dataRef.current,activity,Date.now()/1000);if(!current.length)return;
  const timer=setTimeout(()=>setReceiptStatus('Receipt window expired — waiting for new searches'),Math.max(0,(Math.max(...current.map(p=>p.expires_at))-Date.now()/1000)*1000)+10);return()=>clearTimeout(timer);
 },[activity]);
 useEffect(()=>{const fn=()=>setTabVisible(!document.hidden);document.addEventListener('visibilitychange',fn);return()=>document.removeEventListener('visibilitychange',fn)},[]);
 useEffect(()=>{const q=matchMedia('(prefers-reduced-motion: reduce)'),fn=()=>setReduced(q.matches);q.addEventListener('change',fn);return()=>q.removeEventListener('change',fn)},[]);
 streamFrame.current=value=>{
  if(value.kind==='revoked'){const e=new Error('Session revoked');e.status=401;throw e}if(value.kind==='error')throw new Error('Live stream unavailable; reconnect explicitly');
  if(value.population!=='whole-authorized-inventory')throw new Error('Whole-collection stream unsupported');
  if(typeof value.inventory_fingerprint!=='string'||!/^[a-f0-9]{64}$/.test(value.inventory_fingerprint))throw new Error('Invalid inventory lease');
  const changed=value.inventory_fingerprint!==leaseFingerprint.current;leaseFingerprint.current=value.inventory_fingerprint;
  if(value.inventory_resync||changed){
   setActivity(null);clear();pendingResync.current=true;
   if(dataRef.current){const ghost={...dataRef.current,nodes:dataRef.current.nodes.map(n=>({id:n.id,type:n.type,x:n.x,y:n.y,z:n.z,label:''})),complete:false,revalidating:true};dataRef.current=ghost;setData(ghost)}
   if(load.current)load.current.abort();else refreshRef.current();
  }
  if(value.activity&&!load.current){const delivered={...value.activity,gap:value.gap===true,dropped_events:value.gap?(Number.isSafeInteger(value.dropped_events)?value.dropped_events:1):0};rememberReceiptActivity(dataRef.current,delivered);if(value.activity.events?.length){setActivity(delivered);const count=wholeEvidence(dataRef.current,delivered,Date.now()/1000).length;setReceiptStatus(count?`Last search returned ${count} eligible citation receipt${count===1?'':'s'}`:'Observed search has no eligible receipt in this chart')}}

  setStreamStatus('Live recorded activity · whole authorized collection');
 };
 useEffect(()=>{
  if(!streaming||!streamReady)return;
  let active=true,timer,controller;
  async function connect(){if(!active||document.hidden)return;controller=new AbortController();try{setStreamStatus('Connecting live activity…');await readCollectionStream(0,controller.signal,v=>{if(active)streamFrame.current(v)});if(active)timer=setTimeout(connect,750)}catch(e){if(!active||e.name==='AbortError')return;setStreamStatus('Live activity stopped');setStreaming(false);setStreamReady(false);setActivity(null);clearReceiptTimeline();setReceiptStatus('Stream stopped — reconnect to observe new searches');setError(e.message);serial.current++;load.current?.abort();load.current=null;highlight.current++;searchRequest.current?.abort();dataRef.current=null;setData(null);setMatches(null);setAutoRefresh(false);setBusy(false);if(e.status===401)authError(e)}}
  const visibility=()=>{clearTimeout(timer);controller?.abort();setActivity(null);if(!document.hidden)connect();else setStreamStatus('Live activity suspended in hidden tab')};document.addEventListener('visibilitychange',visibility);connect();
  return()=>{active=false;clearTimeout(timer);controller?.abort();document.removeEventListener('visibilitychange',visibility)};
 },[streaming,streamReady]);
 useEffect(()=>{if(!autoRefresh)return;const timer=setInterval(()=>{if(!document.hidden&&!load.current)refresh(true)},15000);return()=>clearInterval(timer)},[autoRefresh,refresh]);
 useEffect(()=>{refresh();return()=>{alive.current=false;pendingResync.current=false;serial.current++;highlight.current++;searchRequest.current?.abort();load.current?.abort()}},[]);
 useEffect(()=>{if(!data||!canvas.current)return;const el=canvas.current;const wheel=e=>{e.preventDefault();setCamera(c=>({...c,zoom:Math.max(.2,Math.min(6,c.zoom*Math.exp(-e.deltaY*.001)))}))};el.addEventListener('wheel',wheel,{passive:false});return()=>el.removeEventListener('wheel',wheel)},[data]);
 useEffect(()=>{recallSerial.current++;recallRequest.current?.abort();setRecallState({graph:null,results:null,busy:false,error:''});return()=>{recallSerial.current++;recallRequest.current?.abort()}},[data]);
 async function runRecall(e){
  e.preventDefault();const q=recallQuery.trim();if(!q||!data?.complete)return;
  const graph=data,n=++recallSerial.current;recallRequest.current?.abort();const controller=new AbortController();recallRequest.current=controller;
  setActiveRecallId(null);setCompareRecallIds([]);setCompareRecallId('');setRecallState({graph,results:null,busy:true,error:'',query:q});setMatches(null);setShowRecallResults(true);
  try{const response=await api('search',{query:q},{signal:controller.signal});if(controller.signal.aborted||n!==recallSerial.current||dataRef.current!==graph)return;
   if(!Array.isArray(response?.results)||response.results.length>20)throw new Error('Invalid recall response');
   const byMemory=new Map(graph.nodes.filter(node=>node.memory_id&&node.type==='memory').map(node=>[node.memory_id,node]));
   const results=response.results.map(row=>({...row,nodeId:byMemory.get(row.id)?.id||null}));setRecallState({graph,results,busy:false,error:'',query:q});const id=`recall-${++recallSnapshotSerial.current}`;setRecallHistory(history=>retainRecallSnapshot(history,{id,collectionKey,query:q,retrievalMethod:typeof response.retrieval_method==='string'?response.retrieval_method:null,results}));setActiveRecallId(id);
  }catch(error){if(n===recallSerial.current&&error.name!=='AbortError'){setRecallState({graph,results:null,busy:false,error:'Recall unavailable. Retry your query.',query:q});if(error.status===401)authError(error)}}
 }
 const node=data?.nodes.find(n=>n.id===selected),memories=data?.nodes.filter(n=>n.type==='memory'&&n.memory_id)||[],knowledgePoints=data?.nodes.filter(n=>['source','repository','document'].includes(n.type)&&(n.source_id||n.document_id))||[];
 async function search(e){e.preventDefault();const q=query.trim(),n=++highlight.current;searchRequest.current?.abort();const controller=new AbortController();searchRequest.current=controller;setMatches(null);setError('');if(!q)return;try{const r=await api('brain-observe',{query:q},{signal:controller.signal});if(n!==highlight.current)return;const ids=new Set(r.graph.nodes.filter(x=>x.type==='memory').map(x=>x.memory_id));setMatches(ids);rememberReceiptActivity(dataRef.current,r.activity);setActivity(r.activity);const count=wholeEvidence(dataRef.current,r.activity,Date.now()/1000).length;setReceiptStatus(count?`Last search returned ${count} eligible citation receipt${count===1?'':'s'}`:'Search returned no eligible citation receipts; no pulse fabricated')}catch(e){if(n===highlight.current&&e.name!=='AbortError'){setError(e.message);if(e.status===401){snapshot.current=null;setAutoRefresh(false);clear();setData(null);authError(e)}}}}
 useEffect(()=>{
  if(!data||!canvas.current){hit.current=[];return}
  const el=canvas.current;let frame=null,expiryTimer=null,base=null,layout=null;
  function paintBase(){
   const renderStarted=performance.now();
   const rect=el.getBoundingClientRect(),width=rect.width,height=rect.height,dpr=canvasPixelRatio(rect.width,rect.height,devicePixelRatio||1);
   if(!el.isConnected||Math.round(width*dpr)<1||Math.round(height*dpr)<1){base=null;layout=null;hit.current=[];return}
   el.width=Math.floor(width*dpr);el.height=Math.floor(height*dpr);base=document.createElement('canvas');base.width=el.width;base.height=el.height;const ctx=base.getContext('2d');if(!ctx){setError('Canvas unavailable; use the complete memory selector below');return}ctx.setTransform(dpr,0,0,dpr,0,0);ctx.clearRect(0,0,width,height);
   const byId=new Map(),points=[],depthIds=new Set();
   const relevant=new Set();if(matches){for(const n of data.nodes)if(n.memory_id&&matches.has(n.memory_id))relevant.add(n.id);for(const e of data.edges)if(relevant.has(e.source))relevant.add(e.target)}
   const focus=selected||hover;const connected=new Set(sphereView==='bsc'&&space?.representations.has(focus)?computedNeighborIds:[]);if(focus)connected.add(focus);if(showStoredConnections)for(const id of atlasView.neighborIds)connected.add(id);
   for(const n of displayNodes){const p=project3D(flat?{...n,z:0}:n,camera,width,height);p.node=n;byId.set(n.id,p);const inDepth=depthSlice==='whole'||(depthSlice==='near'?p.depth<=0:p.depth>=0),inComponent=!componentMemberIds||componentMemberIds.has(n.id);if(inDepth&&inComponent){depthIds.add(n.id);if((showCitations||n.type!=='citation')&&(!isolate||!focus||connected.has(n.id))&&(!lensFilterOnly||!lensGroup||lensMemberIds.has(n.id))&&p.x>=-30&&p.x<=width+30&&p.y>=-30&&p.y<=height+30)points.push(p)}}
   const nodeBudget=boundedRenderPoints(points,{sample:renderSample,priorityIds:[selected,hover]});
   const drawnPoints=nodeBudget.points;
   exportableRenderNodes.current=drawnPoints.map(point=>point.node);
   const accessibleIds=drawnPoints.map(point=>point.node.id).sort().join('\u0000');if(accessibleIds!==accessibleNodeIds.current){accessibleNodeIds.current=accessibleIds;setAccessibleRenderNodes(drawnPoints.map(point=>point.node).sort((a,b)=>String(a.label||'').localeCompare(String(b.label||''))||a.id.localeCompare(b.id)))}
   const visibleIds=new Set(drawnPoints.map(p=>p.node.id));
   const edgeBudget=boundedRenderEdges(showStoredConnections?atlasView.edges:[],{sample:renderSample,visibleIds,focusIds:focus?[focus]:[]});
   const bundles=[],visibleEdges=[];let drawnEdgeCount=0,drawnNodeCount=0,recallRingCount=0;
   for(const edge of edgeBudget.edges){const a=byId.get(edge.source),b=byId.get(edge.target);if(!a||!b||!visibleIds.has(edge.source)||!visibleIds.has(edge.target)||!showCitations&&(a.node.type==='citation'||b.node.type==='citation'))continue;if(Math.max(a.x,b.x)<0||Math.min(a.x,b.x)>width||Math.max(a.y,b.y)<0||Math.min(a.y,b.y)>height)continue;const active=!!focus&&(edge.source===focus||edge.target===focus),match=(!matches||relevant.has(edge.source)&&relevant.has(edge.target))&&(!lensGroup||lensMemberIds.has(edge.source)&&lensMemberIds.has(edge.target)),style=linkAppearance(a,b,{mode:colorMode,depthFade,focus:!!focus,active,match,opacity:connectionMode==='all'?1:focus?.75:.42});bundles.push({edge,a,b,style,active,match});drawnEdgeCount++;}
   const edgeGroups=groupParallelRecordedEdges(bundles.map(item=>item.edge));
   const groupByEdge=new Map();for(const bundle of edgeGroups)for(const edge of bundle.edges)groupByEdge.set(edge,bundle);
   const renderedBundles=[],seenBundles=new Set();for(const item of bundles){const group=groupByEdge.get(item.edge);if(!group||seenBundles.has(group))continue;seenBundles.add(group);renderedBundles.push({...item,count:group.count,grouped:group.grouped,source:group.source,target:group.target,edges:group.edges});}
   const reversePairs=opposingRecordedEndpointPairs(edgeGroups.flatMap(group=>group.edges));
   const offsetFor=bundle=>{const key=JSON.stringify([bundle.source,bundle.target].sort());if(bundle.source===bundle.target||!reversePairs.has(key))return 0;return bundle.source<bundle.target?-3:3};
   const offsetPoint=(point,other,offset)=>{if(!offset)return point;const dx=other.x-point.x,dy=other.y-point.y,length=Math.hypot(dx,dy)||1;return {...point,x:point.x-(dy/length)*offset,y:point.y+(dx/length)*offset}};
   const batches=new Map();for(const bundle of renderedBundles){const side=offsetFor(bundle);bundle.drawA=offsetPoint(bundle.a,bundle.b,side);bundle.drawB=offsetPoint(bundle.b,bundle.a,-side);let batch=batches.get(bundle.style.key);if(!batch){batch={style:bundle.style,links:[],badges:[]};batches.set(bundle.style.key,batch)}batch.links.push(bundle);if(bundle.grouped)batch.badges.push(bundle);if(bundle.match&&(!focus||bundle.active))visibleEdges.push({source:bundle.source,target:bundle.target,a:bundle.drawA,b:bundle.drawB,edge:bundle.edge});}
   for(const {style,links,badges}of [...batches.values()].sort((a,b)=>Number(a.style.active)-Number(b.style.active))){ctx.save();ctx.strokeStyle=style.color;ctx.lineWidth=style.width;if(style.active&&auras&&links.length<=64){ctx.shadowColor=style.color;ctx.shadowBlur=7}ctx.beginPath();for(const bundle of links){ctx.moveTo(bundle.drawA.x,bundle.drawA.y);ctx.lineTo(bundle.drawB.x,bundle.drawB.y)}ctx.stroke();ctx.restore();for(const bundle of badges){const mx=(bundle.drawA.x+bundle.drawB.x)/2,my=(bundle.drawA.y+bundle.drawB.y)/2,label=`${bundle.count} recorded`,theme=getComputedStyle(el);ctx.save();ctx.font='600 10px Inter, system-ui';const w=ctx.measureText(label).width+12;ctx.fillStyle=theme.getPropertyValue('--ws-subtle').trim()||'#14251f';ctx.strokeStyle=theme.getPropertyValue('--ws-mint').trim()||'#90e6c3';ctx.lineWidth=1;ctx.beginPath();ctx.roundRect(mx-w/2,my-9,w,18,7);ctx.fill();ctx.stroke();ctx.fillStyle=theme.getPropertyValue('--ws-mint').trim()||'#90e6c3';ctx.textAlign='center';ctx.textBaseline='middle';ctx.fillText(label,mx,my);ctx.restore()}}
   let directionGlyphCount=0;
   for(const bundle of renderedBundles){const edge=bundle.edges.find(isDirectedStoredEdge);if(!edge)continue;const marker=recordedEdgeArrow(edge,bundle.drawA,bundle.drawB,nodeRadius(bundle.a.node,bundle.a.scale,{active:bundle.a.node.id===focus}),nodeRadius(bundle.b.node,bundle.b.scale,{active:bundle.b.node.id===focus}));if(!marker)continue;ctx.save();ctx.beginPath();ctx.moveTo(marker.tip.x,marker.tip.y);ctx.lineTo(marker.left.x,marker.left.y);ctx.lineTo(marker.right.x,marker.right.y);ctx.closePath();ctx.fillStyle=bundle.active?'#f4fffb':bundle.match?'#e0eef0':'#71828b';ctx.strokeStyle='#09131d';ctx.lineWidth=.75;ctx.lineJoin='round';ctx.fill();ctx.stroke();ctx.restore();directionGlyphCount++}
   let computedLinks=0;
   if(sphereView==='bsc'&&focus){const a=byId.get(focus);for(const neighbor of bscNearest){const b=byId.get(neighbor.nodeId);if(!a||!b||!visibleIds.has(focus)||!visibleIds.has(neighbor.nodeId))continue;ctx.save();ctx.strokeStyle='rgba(183,155,255,.66)';ctx.lineWidth=1.5;ctx.setLineDash([4,4]);ctx.beginPath();ctx.moveTo(a.x,a.y);ctx.lineTo(b.x,b.y);ctx.stroke();ctx.restore();computedLinks++}}
   drawnPoints.sort((a,b)=>b.depth-a.depth);hit.current=[];
   const haloIds=new Set();if(auras){for(let i=drawnPoints.length-1;i>=0&&haloIds.size<MAX_ATLAS_AURAS;i--){const p=drawnPoints[i];if(p.node.type==='citation'||!showCitations&&p.node.type==='citation')continue;const active=p.node.id===selected||p.node.id===hover,match=!matches||relevant.has(p.node.id),v=nodeAppearance(p.node,{mode:colorMode,palette:atlasPalette,depth:p.depth,depthFade,focus:!!focus,connected:connected.has(p.node.id),active,match});if((active||focus&&connected.has(p.node.id))&&v.auraEligible&&v.alpha>.3)haloIds.add(p.node.id)}}
   for(const p of drawnPoints){const n=p.node;if(!showCitations&&n.type==='citation')continue;if(p.x<-20||p.x>width+20||p.y<-20||p.y>height+20)continue;const active=n.id===selected||n.id===hover,match=(!matches||relevant.has(n.id))&&(!lensGroup||lensMemberIds.has(n.id)),visual=nodeAppearance(n,{mode:colorMode,palette:atlasPalette,depth:p.depth,depthFade,focus:!!focus,connected:connected.has(n.id),active,match});const radius=nodeRadius(n,p.scale,{active});
    if(haloIds.has(n.id)){const spread=active?radius*5:radius*3.2,glow=ctx.createRadialGradient(p.x,p.y,0,p.x,p.y,spread);glow.addColorStop(0,visual.aura);glow.addColorStop(1,'transparent');ctx.globalAlpha=visual.alpha;ctx.fillStyle=glow;ctx.beginPath();ctx.arc(p.x,p.y,spread,0,Math.PI*2);ctx.fill()}
    paintNodeSurface(ctx,{x:p.x,y:p.y,radius,node:n,visual,active});drawnNodeCount++;
    if(showRecallResults&&recallRanks.has(n.id)){recallRingCount++;ctx.save();ctx.globalAlpha=1;ctx.strokeStyle='#f4ce86';ctx.lineWidth=2;ctx.beginPath();ctx.arc(p.x,p.y,radius+4,0,Math.PI*2);ctx.stroke();ctx.fillStyle='#f4ce86';ctx.font='bold 11px Inter, system-ui';ctx.fillText(String(recallRanks.get(n.id)),p.x+radius+6,p.y-4);ctx.restore()}
    if(active){ctx.globalAlpha=1;ctx.strokeStyle='#e1fff6';ctx.lineWidth=1.3;ctx.beginPath();ctx.arc(p.x,p.y,radius+5,0,Math.PI*2);ctx.stroke();const label=n.label.slice(0,65);ctx.font='12px Inter, system-ui';const w=ctx.measureText(label).width;ctx.fillStyle='#0a1524';ctx.fillRect(Math.min(p.x+12,width-w-14),p.y-22,w+12,23);ctx.fillStyle='#e2efec';ctx.fillText(label,Math.min(p.x+18,width-w-8),p.y-6)}hit.current.push({id:n.id,type:n.type,label:n.label||n.category||n.provenance||n.id,x:p.x,y:p.y,radius:Math.max(radius+6,10)})}
   el.dataset.sphereView=sphereView;el.dataset.palette=atlasPalette;el.dataset.bscEncoded=String(space?.encodedCount||0);el.dataset.computedLinks=String(computedLinks);el.dataset.returnedResults=String(recallRanks.size);el.dataset.recallRings=String(recallRingCount);el.dataset.storedConnections=String(showStoredConnections);el.dataset.recallResults=String(showRecallResults);
   el.dataset.visibleLinks=String(drawnEdgeCount);el.dataset.visibleParallelBundles=String(renderedBundles.filter(bundle=>bundle.grouped).length);el.dataset.availableLinks=String(atlasView.totalEdges);el.dataset.omittedRenderLinks=String(edgeBudget.omitted);el.dataset.directedEdgeGlyphs=String(directionGlyphCount);el.dataset.visibleNodes=String(drawnNodeCount);el.dataset.candidateRenderNodes=String(nodeBudget.candidates);el.dataset.omittedRenderNodes=String(nodeBudget.omitted);el.dataset.canvasPixels=String(el.width*el.height);el.dataset.renderSample=String(renderSample);el.dataset.lensFilter=String(lensFilterOnly&&!!lensGroup);el.dataset.connectionMode=connectionMode;el.dataset.surface='shaded-3d';el.dataset.renderMs=(performance.now()-renderStarted).toFixed(3);
   const stats={nodes:drawnNodeCount,nodeCandidates:nodeBudget.candidates,omittedNodes:nodeBudget.omitted,links:drawnEdgeCount,omittedLinks:edgeBudget.omitted,pixels:el.width*el.height};setRenderStats(old=>Object.keys(stats).every(key=>old[key]===stats[key])?old:stats);
   layout={byId,visibleIds,depthIds,width,height,dpr,traces:selectTraceEdges(visibleEdges)};
  }
  function draw(){
   const frameStarted=performance.now();
   if(!el.isConnected){hit.current=[];return}
   if(!base)paintBase();if(!layout||!base?.width||!base?.height)return;
   const{byId,visibleIds,depthIds,width,height,dpr,traces}=layout,ctx=el.getContext('2d');if(!ctx)return;
   ctx.setTransform(dpr,0,0,dpr,0,0);ctx.clearRect(0,0,width,height);ctx.drawImage(base,0,0,width,height);
   const now=Date.now()/1000,scopeKey=timelineScopeKey(data),replaySelection=activityMode==='replay'?selectReceiptTimeline(data,replaySnapshot||receiptTimelineRef.current,now,timelineRange,timelinePlayheadRef.current,scopeKey):null;
   const visibleActivity=activityMode==='replay'?replaySelection.batch:activityMode==='paused'?pausedActivity:activity,activityNow=activityMode==='replay'?timelinePlayheadRef.current:now;
   const {pulses:allReceipts,context:allContext}=receiptVisuals(data,visibleActivity,activityNow),animate=!paused&&!reduced&&tabVisible,animateReceipts=(activityMode==='live'||activityMode==='replay'&&timelinePlayingRef.current)&&animate;
   const receipts=(showLiveActivity?allReceipts:[]).filter(p=>depthIds.has(p.source)&&depthIds.has(p.target)&&(!isolate||!selected&&!hover||visibleIds.has(p.source)||visibleIds.has(p.target)));
   const context=(showLiveActivity&&showStoredConnections?allContext:[]).filter(e=>visibleIds.has(e.source)&&visibleIds.has(e.target));
   const flowing=traceFlow&&animate&&data.complete&&!data.revalidating&&traces.length>0;
   el.dataset.illustrativeTraces=String(flowing?traces.length:0);
   el.dataset.tracePhase=flowing?tracePhase(traces[0],performance.now()/1000).toFixed(4):'0';
   if(flowing)for(const edge of traces)paintTrace(ctx,traceSegment(edge.a,edge.b,tracePhase(edge,performance.now()/1000)));
   el.dataset.recordedPulses=String(animateReceipts?receipts.length:0);el.dataset.activityMode=activityMode;el.dataset.replayEvents=String(replaySelection?.events.length||0);el.dataset.replayOmitted=String(replaySelection?.omitted||0);el.dataset.replaySource=activityMode==='replay'?'client-buffered-authorized-receipts':'';el.dataset.replayPlaying=String(activityMode==='replay'&&timelinePlayingRef.current);
   el.dataset.receiptHighlights=String(receipts.length);el.dataset.recordedContext=String(context.length);el.dataset.liveActivity=String(showLiveActivity);
   // Entity links are static contextual emphasis, never an inferred animated path.
   for(const edge of context){const a=byId.get(edge.source),b=byId.get(edge.target);if(!a||!b)continue;ctx.strokeStyle='rgba(165,184,255,.5)';ctx.lineWidth=1.3;ctx.beginPath();ctx.moveTo(a.x,a.y);ctx.lineTo(b.x,b.y);ctx.stroke();ctx.fillStyle='#c2ceff';ctx.beginPath();ctx.arc(b.x,b.y,5.5,0,Math.PI*2);ctx.fill()}
   for(const pulse of receipts){
    const a=byId.get(pulse.source),b=byId.get(pulse.target);if(!a||!b)continue;
    const elapsed=Math.max(0,activityNow-pulse.occurred_at),u=animateReceipts?activityMode==='replay'?Math.min(1,elapsed/1.6):(elapsed/1.6)%1:0;
    ctx.save();ctx.globalAlpha=1;ctx.strokeStyle='rgba(182,255,240,.4)';ctx.lineWidth=1.4;
    // Exact receipt path/endpoints remain visible with ordinary provenance hidden.
    ctx.beginPath();ctx.moveTo(a.x,a.y);ctx.lineTo(b.x,b.y);ctx.stroke();ctx.fillStyle='#e5fff6';
    for(const p of [a,b]){ctx.beginPath();ctx.arc(p.x,p.y,4,0,Math.PI*2);ctx.fill()}
    if(animateReceipts)paintTrace(ctx,traceSegment(a,b,u),{recorded:true});
    ctx.restore();
   }
   el.dataset.frameWorkMs=(performance.now()-frameStarted).toFixed(3);
   // Bounded by original server expiry; camera/hover never extends or replays a receipt.
   if(flowing||receipts.length&&animateReceipts||activityMode==='replay'&&timelinePlayingRef.current)frame=requestAnimationFrame(draw);else if(receipts.length)expiryTimer=setTimeout(draw,Math.max(1,(Math.min(...receipts.map(p=>p.expires_at))-now)*1000+5));

  }
  const schedule=()=>{cancelAnimationFrame(frame);clearTimeout(expiryTimer);base=null;layout=null;frame=requestAnimationFrame(draw)};schedule();const observer=new ResizeObserver(schedule);observer.observe(el);return()=>{cancelAnimationFrame(frame);clearTimeout(expiryTimer);observer.disconnect()};
 },[data,camera,selected,hover,matches,flat,showCitations,activity,activityMode,receiptTimeline,replaySnapshot,pausedActivity,timelineRange,timelinePlaying,reduced,paused,colorMode,atlasPalette,depthFade,auras,traceFlow,tabVisible,atlasView,connectionMode,isolate,depthSlice,sphereView,space,displayNodes,bscNearest,computedNeighborIds,recallRanks,showStoredConnections,showRecallResults,showLiveActivity,lensGroup,lensMemberIds,lensFilterOnly,componentMemberIds,renderSample]);
 function at(e){const rect=canvas.current.getBoundingClientRect(),x=e.clientX-rect.left,y=e.clientY-rect.top;return [...hit.current].reverse().find(n=>Math.hypot(n.x-x,n.y-y)<n.radius)?.id||null}
 function hitsAt(e){
  const rect=canvas.current.getBoundingClientRect(),x=e.clientX-rect.left,y=e.clientY-rect.top;
  return orderedOverlapCandidates(hit.current.filter(point=>Math.hypot(point.x-x,point.y-y)<point.radius));
 }
 function openOverlapPicker(candidates,e){
  const stage=canvas.current?.parentElement;if(!stage||!candidates.length)return;
  const rect=stage.getBoundingClientRect(),width=stage.clientWidth,height=stage.clientHeight;
  const pickerWidth=Math.min(500,Math.max(0,width-24)),pickerHeight=Math.min(360,Math.max(0,height-24));
  const x=e.clientX-rect.left+12,y=e.clientY-rect.top+12;
  const left=Math.max(12,Math.min(x,width-pickerWidth-12)),top=Math.max(12,Math.min(y,height-pickerHeight-12));
  setHover(null);setOverlapPicker({candidates,left,top,activeIndex:0,viewKey:overlapViewKey,selectionAtOpen:selected});
 }
 function closeOverlapPicker({restoreFocus=true}={}){
  setOverlapPicker(null);
  if(restoreFocus)requestAnimationFrame(()=>canvas.current?.focus({preventScroll:true}));
 }
 async function copyFilterRecipe(){
  try{
   if(!navigator.clipboard?.writeText)throw new Error('Clipboard unavailable');
   await navigator.clipboard.writeText(filterRecipe.text);
   const omissions=filterRecipe.omitted.length?` Selection-dependent filters omitted: ${filterRecipe.omitted.map(item=>item==='metadata_group'?'metadata-group value':item==='unknown_relationships'?'unsupported relationship values':'selected-neighborhood filter').join(', ')}.`:'';
   setFilterRecipeStatus(`Canonical filter recipe copied.${omissions}`);
  }catch{
   const field=document.getElementById('whole-filter-recipe-text');field?.focus();field?.select();
   setFilterRecipeStatus('Clipboard access is unavailable. The canonical recipe is selected so you can copy it manually.');
  }
 }
 async function copyAtlasViewLink(){
  if(!viewLinkPreview){setViewLinkStatus('Preview the current camera and visual filters before copying.');return}
  if(!shareViewLink.ok){setViewLinkStatus(`A safe view link could not be created. ${shareViewLink.error}`);return}
  try{if(!navigator.clipboard?.writeText)throw new Error('Clipboard unavailable');await navigator.clipboard.writeText(shareViewLink.href);setViewLinkStatus('View link copied. It contains camera and visual filters only; scope and records were not shared.')}catch{const field=document.getElementById('whole-view-link-text');field?.focus();field?.select();setViewLinkStatus('Clipboard access is unavailable. The identifier-free link is selected for manual copy.')}
 }
 function applyFilterRecipe(){
  const parsed=parseAtlasFilterRecipe(filterRecipeText);
  if(!parsed.ok){setFilterRecipeStatus(`Recipe not applied. ${parsed.error} Current filters are unchanged.`);return}
  if(parsed.filters.component!=='all'&&!structure.complete){setFilterRecipeStatus('Recipe not applied. Component filters need a complete authorized graph and source/document layer. Current filters are unchanged.');return}
  setDepthSlice(parsed.filters.depth);
  setComponentFilter(parsed.filters.component);
  setSelectedRelations(new Set(parsed.filters.relations));
  setRenderSample(parsed.filters.sample);
  const omissionText=parsed.omitted.length?` Selection and metadata-group filters were not changed (${parsed.omitted.join(', ')} are not part of recipes).`:'';
  setFilterRecipeStatus(`Canonical filters applied.${omissionText}`);
 }
 function chooseOverlapCandidate(candidate){
  if(!candidate)return;
  selectSphereNode(candidate.id);setHover(null);closeOverlapPicker();
 }
 function overlapPickerKey(e){
  if(!overlapPicker)return;
  if(e.key==='Escape'){e.preventDefault();e.stopPropagation();closeOverlapPicker();return}
  // Keep listbox navigation scoped to the listbox. Buttons inside the dialog
  // must retain their native Enter/Space activation (especially Cancel).
  if(e.target.closest?.('button')||e.currentTarget!==overlapList.current)return;
  if(e.key==='ArrowDown'||e.key==='ArrowUp'||e.key==='Home'||e.key==='End'){
   e.preventDefault();e.stopPropagation();
   setOverlapPicker(current=>{
    if(!current)return current;
    const last=current.candidates.length-1;
    const activeIndex=e.key==='Home'?0:e.key==='End'?last:e.key==='ArrowDown'?Math.min(last,current.activeIndex+1):Math.max(0,current.activeIndex-1);
    return {...current,activeIndex};
   });
   return;
  }
  if(e.key==='Enter'||e.key===' '){e.preventDefault();e.stopPropagation();chooseOverlapCandidate(overlapPicker.candidates[overlapPicker.activeIndex])}
 }
 useEffect(()=>{
  if(!overlapPicker)return;
  const list=overlapList.current;
  const frame=requestAnimationFrame(()=>{
   if(list&&!overlapPanel.current?.contains(document.activeElement))list.focus({preventScroll:true});
   const activeOption=list?.querySelector(`#whole-overlap-option-${overlapPicker.activeIndex}`);
   if(list&&activeOption){
    const optionTop=activeOption.offsetTop-list.offsetTop,optionBottom=optionTop+activeOption.offsetHeight;
    if(optionTop<list.scrollTop)list.scrollTop=optionTop;
    else if(optionBottom>list.scrollTop+list.clientHeight)list.scrollTop=optionBottom-list.clientHeight;
   }
   const panel=overlapPanel.current,stage=canvas.current?.parentElement;
   if(!panel||!stage)return;
   const panelRect=panel.getBoundingClientRect(),stageWidth=stage.clientWidth,stageHeight=stage.clientHeight;
   const left=Math.max(12,Math.min(overlapPicker.left,stageWidth-panelRect.width-12));
   const top=Math.max(12,Math.min(overlapPicker.top,stageHeight-panelRect.height-12));
   if(Math.abs(left-overlapPicker.left)>1||Math.abs(top-overlapPicker.top)>1)setOverlapPicker(current=>current?{...current,left,top}:current);
  });
  return()=>cancelAnimationFrame(frame);
 },[overlapPicker]);
 useEffect(()=>{
  if(!overlapPicker)return;
  const stage=canvas.current?.parentElement,panel=overlapPanel.current;if(!stage||!panel)return;
  const observer=new ResizeObserver(()=>{
   const rect=panel.getBoundingClientRect(),width=stage.clientWidth,height=stage.clientHeight;
   setOverlapPicker(current=>{
    if(!current)return current;
    const left=Math.max(12,Math.min(current.left,width-rect.width-12)),top=Math.max(12,Math.min(current.top,height-rect.height-12));
    return Math.abs(left-current.left)>1||Math.abs(top-current.top)>1?{...current,left,top}:current;
   });
  });
  observer.observe(stage);observer.observe(panel);return()=>observer.disconnect();
 },[!!overlapPicker]);
 useEffect(()=>{
  if(!overlapPicker)return;
  const currentIds=new Set((data?.nodes||[]).map(node=>node.id));
  const missing=overlapPicker.candidates.some(candidate=>!currentIds.has(candidate.id));
  if(overlapPicker.viewKey===overlapViewKey&&overlapPicker.selectionAtOpen===selected&&!missing)return;
  const restoreFocus=!!document.activeElement?.closest?.('.whole-overlap-picker');
  setOverlapPicker(null);
  if(restoreFocus)requestAnimationFrame(()=>canvas.current?.focus({preventScroll:true}));
 },[overlapPicker,overlapViewKey,selected,data?.nodes]);
 function move(e){if(drag.current){const d=drag.current,dx=e.clientX-d.x,dy=e.clientY-d.y;d.moved=d.moved||Math.hypot(dx,dy)>3;setCamera(c=>d.pan?{...c,panX:d.camera.panX+dx,panY:d.camera.panY+dy}:{...c,yaw:d.camera.yaw+dx*.006,pitch:Math.max(-1.5,Math.min(1.5,d.camera.pitch+dy*.006))})}else setHover(at(e))}
 function key(e){const steps={ArrowLeft:c=>({...c,yaw:c.yaw-.12}),ArrowRight:c=>({...c,yaw:c.yaw+.12}),ArrowUp:c=>({...c,pitch:Math.max(-1.5,c.pitch-.12)}),ArrowDown:c=>({...c,pitch:Math.min(1.5,c.pitch+.12)}),'+':c=>({...c,zoom:Math.min(6,c.zoom*1.15)}),'=':c=>({...c,zoom:Math.min(6,c.zoom*1.15)}),'-':c=>({...c,zoom:Math.max(.2,c.zoom/1.15)}),Home:()=>HOME};if(e.key==='Escape'){e.preventDefault();if(overlapPicker){closeOverlapPicker();return}selectSphereNode(null);setHover(null);setIsolate(false)}else if(steps[e.key]){e.preventDefault();setCamera(steps[e.key])}}

 return <section className="whole-atlas" aria-label="Whole collection 3D workspace">
 <div className="whole-toolbar"><div><p className="eyebrow">ONE COLLECTION · ONE CANVAS</p><h2>Explore your memory</h2><p>{data?`${data.memories.toLocaleString()} memories · ${data.nodes.filter(n=>n.type==='entity').length.toLocaleString()} entities · ${data.edges.length.toLocaleString()} stored links`:'Loading the entire authorized inventory…'}</p></div><button onClick={()=>refresh(false)} disabled={busy}>Refresh collection</button></div>
 <section className="whole-surface-preference" aria-label="Inspector surfaces"><p>Keep selected evidence easy to read over a busy sphere.</p><div role="group" aria-label="Inspector surface preference"><button type="button" aria-pressed={!opaqueSurfaces} onClick={()=>onOpaqueSurfacesChange(false)}>Ambient surface</button><button type="button" aria-pressed={opaqueSurfaces} onClick={()=>onOpaqueSurfacesChange(true)}>Opaque surface</button></div><p className="whole-surface-note">{opaqueSurfaces?'No background bleed-through.':'Reading panels keep their ambient translucency.'} Selection and graph depth cues remain unchanged.</p><p className="whole-surface-session">This browser session · resets at sign-out</p></section>
 <form className="whole-query" onSubmit={search}><label>Highlight evidence<input value={query} onChange={e=>setQuery(e.target.value)} placeholder="Search without losing the surrounding collection" maxLength={200}/></label><button disabled={!data||busy||!data.complete}>Highlight</button><button type="button" disabled={!matches} onClick={()=>{highlight.current++;searchRequest.current?.abort();setMatches(null);setQuery('')}}>Clear</button></form>
 <div className="whole-live-status" role="status"><strong>{streaming?(streamStatus||'Live activity starts after the collection loads'):data?.streaming_available===false?'Live activity is not configured; showing the authorized inventory snapshot':'Live activity off — enable it to observe other clients'}</strong><span>{receiptStatus} · {!showLiveActivity?'Live recall overlay hidden':reduced?'Reduced motion: static receipt highlights':paused?'Pulses paused: static receipt highlights':'Mint signals show recorded recall receipts · blue flow illustrates stored connections'}</span></div>
 <section className="whole-receipt-timeline" aria-label="Recorded activity timeline" data-activity-mode={activityMode}>
  <div className="whole-receipt-controls"><strong>{activityMode==='replay'?'Historical replay':activityMode==='paused'?'Paused receipts':'Live receipts'}</strong><label>Activity time range<select aria-label="Activity time range" value={timelineRange} onChange={e=>setTimelineRange(Number(e.target.value))}>{RECEIPT_TIMELINE_RANGES.map(seconds=><option key={seconds} value={seconds}>{seconds} seconds</option>)}</select></label><button type="button" aria-pressed={activityMode==='live'} onClick={()=>{setTimelinePlaying(false);setReplaySnapshot(null);setPausedActivity(null);setActivityMode('live')}}>Live receipts</button><button type="button" aria-pressed={activityMode==='paused'} onClick={()=>{setPausedActivity(currentTimeline.batch);setTimelinePlaying(false);setReplaySnapshot(null);setActivityMode('paused')}}>Pause timeline</button><button type="button" disabled={!currentTimeline.events.length} aria-pressed={activityMode==='replay'} onClick={()=>{const now=Date.now()/1000,buffer={...receiptTimelineRef.current,events:[...receiptTimelineRef.current.events]};setPausedActivity(null);setReplaySnapshot(buffer);setTimelinePlayhead(now);setTimelinePlaying(false);setTimelineClock(now);setActivityMode('replay')}}>Replay retained receipts</button>{activityMode==='replay'&&!timelinePlaying&&<button type="button" disabled={!currentTimeline.events.length} onClick={()=>{const now=Date.now()/1000;setTimelinePlayhead(Math.max(0,now-timelineRange));setTimelinePlaying(true)}}>Play replay</button>}</div>
  <label className="whole-receipt-scrubber">Replay position<input aria-label="Replay timeline position" type="range" min={Math.max(timelineNow-timelineRange,currentTimeline.events[0]?.occurred_at||timelineNow)} max={Math.max(timelineNow,timelinePlayhead)} step="0.1" value={Math.min(Math.max(timelinePlayhead,timelineNow-timelineRange),timelineNow)} disabled={activityMode!=='replay'||!currentTimeline.events.length} onChange={e=>{setTimelinePlaying(false);setTimelinePlayhead(Number(e.target.value))}}/><span>{activityMode==='replay'&&timelinePlayhead?new Date(timelinePlayhead*1000).toISOString():'Choose Replay retained receipts to scrub the buffered window.'}</span></label>
  <p role="status">{activityMode==='live'?'Live mode shows the latest authenticated receipt batch.':activityMode==='paused'?'Paused mode freezes this already received receipt sample.':'Historical mode replays the already received, currently unexpired sample.'} {activityMode==='replay'?'Play replay advances at 3× to fit the original receipt lifetime. ':''}{currentTimeline.eligible.toLocaleString()} eligible receipts in this {currentTimeline.rangeSeconds}s window; showing {currentTimeline.events.length} of at most 16 per replay ({currentTimeline.omitted} omitted). {currentTimeline.gap?'The sample has a delivery gap and is incomplete.':'History is incomplete; no earlier events are inferred.'} Buffer: up to 64 receipts / 32 KiB, removed at original expiry (maximum ten seconds). Replay uses only this authenticated session’s current authorized collection; it sends no query, retrieval or provider request.</p>
  <ol aria-label="Visible recorded receipts">{currentTimeline.events.map(event=><li key={event.id} data-replay-event={event.id} data-source={event.source} data-target={event.target}><time dateTime={new Date(event.occurred_at*1000).toISOString()}>{new Date(event.occurred_at*1000).toISOString()}</time> · returned citation receipt · <code>{event.id}</code></li>)}</ol>
 </section>
 {knowledgeStatus&&<p className="whole-knowledge-status" role="status">{knowledgeStatus}</p>}{busy&&<p role="status">{progress?`Stitching memories: ${progress.loaded} of ${progress.total} — partial, still validating…`:'Reading the current collection…'}</p>}{error&&<p role="alert" className="error">{error}</p>}{!streaming&&data?.streaming_available!==false&&<button className="whole-reconnect" disabled={busy} onClick={()=>{setError('');setStreaming(true);if(dataRef.current?.complete)setStreamReady(true);else refreshRef.current()}}>Reconnect live activity</button>}
 {data&&<><details className="whole-appearance"><summary>Map appearance</summary><div><label>Point colors<select value={colorMode} onChange={e=>setColorMode(e.target.value)}><option value="spectrum">Stable hue spectrum</option><option value="category">Recorded category</option></select></label><label><input type="checkbox" checked={depthFade} onChange={e=>setDepthFade(e.target.checked)}/> Depth translucency</label><label><input type="checkbox" checked={auras} onChange={e=>setAuras(e.target.checked)}/> Soft point auras</label><section className="whole-palette" aria-label="Atlas palette preference"><p className="whole-palette-title">Atlas palette <span>· session only</span></p><p>Preview categorical colors without changing records, layout or edges.</p><div className="whole-palette-options" role="group" aria-label="Atlas palette"><button type="button" aria-pressed={atlasPalette==='default'} onClick={()=>setAtlasPalette('default')}>Default</button><button type="button" aria-pressed={atlasPalette==='blue-orange'} onClick={()=>setAtlasPalette('blue-orange')}>Blue / orange</button></div><div className="whole-palette-legend" aria-label="Palette preview legend" aria-live="polite"><span><i className="whole-palette-swatch whole-palette-memory" data-palette={atlasPalette} aria-hidden="true">●</i>Memory · {atlasPalette==='blue-orange'?'orange':'stable hue'} + round</span><span><i className="whole-palette-swatch whole-palette-entity" data-palette={atlasPalette} aria-hidden="true">●</i>Entity · {atlasPalette==='blue-orange'?'blue':'stable hue'} + round</span><span><i className="whole-palette-selected" aria-hidden="true">◌</i>Selected · mint outline</span></div><p className="whole-palette-note">Type labels and selected outlines remain. Color is not the sole channel; stored and live overlays keep their own signals.</p><button type="button" className="whole-palette-reset" disabled={atlasPalette==='default'} onClick={()=>setAtlasPalette('default')}>Reset to default</button><span className="whole-palette-status" role="status" aria-live="polite">{atlasPalette==='default'?'Default hues restored. Category labels and selected outlines remain.':'Blue / orange palette preview active. No record, edge or retrieval changes.'}</span></section><p>Hues and auras help orientation. Hover or select a point to reveal its recorded connections.</p></div></details><div className="whole-controls" aria-label="3D view controls"><div className="whole-camera-presets" role="group" aria-label="Camera orientation presets">{[['home','Home'],['front','Front'],['side','Side'],['top','Top']].map(([preset,label])=><button key={preset} type="button" aria-label={`Camera preset ${label}`} data-camera-preset={preset} onClick={()=>setCamera(CAMERA_PRESETS[preset])}>{label}</button>)}</div><button aria-label="Zoom in" onClick={()=>setCamera(c=>({...c,zoom:Math.min(6,c.zoom*1.25)}))}>＋</button><button aria-label="Zoom out" onClick={()=>setCamera(c=>({...c,zoom:Math.max(.2,c.zoom/1.25)}))}>−</button><label><input type="checkbox" checked={flat} onChange={e=>setFlat(e.target.checked)}/> Flat view</label><label><input type="checkbox" checked={showCitations} onChange={e=>setShowCitations(e.target.checked)}/> Provenance nodes</label><label><input type="checkbox" checked={panMode} onChange={e=>setPanMode(e.target.checked)}/> Pan mode</label><label><input type="checkbox" checked={autoRefresh} onChange={e=>setAutoRefresh(e.target.checked)}/> Refresh every 15 seconds</label><label><input type="checkbox" checked={streaming} disabled={data?.streaming_available===false} onChange={e=>{setStreaming(e.target.checked);setActivity(null);setReceiptStatus('No current receipt highlights — waiting for new searches')}}/> Live updates</label><label><input aria-label="Illustrative trace flow" type="checkbox" checked={traceFlow} disabled={reduced||!showStoredConnections} onChange={e=>setTraceFlow(e.target.checked)}/> Illustrative trace flow</label><button disabled={reduced} onClick={()=>setPaused(x=>!x)}>{paused?'Resume pulses':'Pause pulses'}</button><span>● Stored facts / memories (core)　● Entities (shell)　<span className="whole-muted">◌ Legacy / unreviewed</span></span></div>
  <section className="whole-view-link" aria-label="Share camera and visual filters"><p className="whole-view-link-kicker">OPT IN · VIEW SETTINGS ONLY</p><h4>Share view state</h4><p>Create a link that reproduces this camera and supported visual filters on the recipient’s current authorized collection.</p><p className="whole-view-link-exclusions">Memory IDs · content · scope identifiers are excluded. Selection-dependent neighborhood, metadata lens and render-sample filters are not shared.</p><button type="button" onClick={()=>{setViewLinkPreview(true);setViewLinkStatus(shareViewLink.ok?'Preview ready. Copying is a separate action.':`Preview unavailable. ${shareViewLink.error}`)}}>Preview view link</button>{viewLinkPreview&&<><label htmlFor="whole-view-link-text">Preview · camera and visual filters only</label><textarea id="whole-view-link-text" aria-label="Shareable view link" readOnly rows={3} maxLength={1600} value={shareViewLink.ok?shareViewLink.href:''}/><button type="button" disabled={!shareViewLink.ok} onClick={copyAtlasViewLink}>Copy view link</button></>}<p className="whole-view-link-status" role="status" aria-live="polite">{viewLinkStatus||'No link is copied or shared until you choose Copy view link.'}</p></section>
 <section className="whole-view-bookmarks" aria-labelledby="whole-view-bookmarks-title" data-bookmark-count={visibleViewBookmarks.length}>
  <div className="whole-view-bookmarks-heading"><div><p className="whole-view-bookmarks-kicker">CAMERA + VISUAL FILTERS · IN MEMORY</p><h3 id="whole-view-bookmarks-title">Session view bookmarks</h3><p>Save this camera and supported visual filters for the current session. Selection, lens membership, records, graph snapshots and BSC vector data are not included.</p></div><span className="whole-view-bookmarks-count">{visibleViewBookmarks.length} / {VIEW_BOOKMARK_LIMIT}</span></div>
  <form className="whole-view-bookmark-save" onSubmit={saveViewBookmark}><label htmlFor="whole-view-bookmark-name">Bookmark name</label><div><input id="whole-view-bookmark-name" value={viewBookmarkName} maxLength={VIEW_BOOKMARK_NAME_LIMIT} onChange={event=>setViewBookmarkName(event.target.value)} aria-describedby="whole-view-bookmark-limits" placeholder="Name this view" disabled={!bookmarkScopeKey||visibleViewBookmarks.length>=VIEW_BOOKMARK_LIMIT}/><button type="submit" disabled={!bookmarkScopeKey||visibleViewBookmarks.length>=VIEW_BOOKMARK_LIMIT||!viewBookmarkName.trim()}>Save view</button></div><small id="whole-view-bookmark-limits">Up to {VIEW_BOOKMARK_NAME_LIMIT} characters · duplicates are saved with a numbered suffix · cleared when scope changes or you sign out.</small></form>
  {!bookmarkScopeKey?<p className="whole-view-bookmarks-empty">Saved views are unavailable until the current authorized scope is fully loaded.</p>:viewBookmarkScope!==bookmarkScopeKey?<p className="whole-view-bookmarks-empty" role="status">Loading session view bookmarks for this authorized scope…</p>:visibleViewBookmarks.length?<ul className="whole-view-bookmark-list">{visibleViewBookmarks.map(bookmark=>{const filterLabels=[];if(bookmark.filters.sphereView==='stored')filterLabels.push('stored layout');else if(bookmark.filters.sphereView==='bsc')filterLabels.push('BSC memory space');if(bookmark.filters.depthSlice&&bookmark.filters.depthSlice!=='whole')filterLabels.push(`${bookmark.filters.depthSlice} half`);if(bookmark.filters.connectionMode==='all')filterLabels.push('all stored connections');if(bookmark.filters.colorMode==='category')filterLabels.push('category colors');if(bookmark.filters.atlasPalette==='blue-orange')filterLabels.push('blue / orange palette');for(const [key,label] of [['showStoredConnections','stored links'],['showRecallResults','recall overlay'],['showLiveActivity','live activity']])if(bookmark.filters[key]===false)filterLabels.push(`${label} hidden`);return <li key={bookmark.id} data-view-bookmark-id={bookmark.id}>
   <div className="whole-view-bookmark-summary"><strong>{bookmark.name}</strong><code>Yaw {(bookmark.camera.yaw*180/Math.PI).toFixed(0)}° · Pitch {(bookmark.camera.pitch*180/Math.PI).toFixed(0)}° · Zoom {bookmark.camera.zoom.toFixed(2)}×</code><span>{filterLabels.length?filterLabels.join(' · '):'Default visual filters'} · {Object.keys(bookmark.filters).length} saved filter values</span></div>
   {viewBookmarkEdit===bookmark.id?<form className="whole-view-bookmark-rename" onSubmit={event=>{event.preventDefault();renameViewBookmark(bookmark.id)}}><label htmlFor={`whole-view-bookmark-rename-${bookmark.id}`}>New name</label><input id={`whole-view-bookmark-rename-${bookmark.id}`} value={viewBookmarkEditName} maxLength={VIEW_BOOKMARK_NAME_LIMIT} autoFocus onChange={event=>setViewBookmarkEditName(event.target.value)}/><button type="submit">Save name</button><button type="button" onClick={()=>setViewBookmarkEdit(null)}>Cancel rename</button></form>:<div className="whole-view-bookmark-actions"><button type="button" onClick={()=>restoreViewBookmark(bookmark)}>Restore</button><button type="button" onClick={()=>{setViewBookmarkEdit(bookmark.id);setViewBookmarkEditName(bookmark.name)}}>Rename</button><button type="button" onClick={()=>removeViewBookmark(bookmark.id)}>Remove</button></div>}
  </li>})}</ul>:<p className="whole-view-bookmarks-empty">No saved views in this session. Save a camera angle and supported appearance or overlay filters here.</p>}
  <p className="whole-view-bookmarks-boundary">Restoring keeps BSC positions and stored connections distinct from live receipt signals. A saved filter that is no longer supported is skipped and reported; it is never guessed.</p>
  {viewBookmarkStatus&&<p className="whole-view-bookmark-status" role="status" aria-live="polite">{viewBookmarkStatus}</p>}
 </section>
 <section className="whole-metadata-lens" aria-label="Sphere metadata lens" data-lens-field={lensField}>
  <div className="whole-lens-controls"><label>Group loaded records by<select aria-label="Group loaded records by" value={lensField} onChange={e=>{setLensField(e.target.value);setLensGroupId(null);setLensFilterOnly(false);setLensExpansion({});setLensPage({});setLensGroupLimit(24)}}>{Object.entries(ATLAS_LENS_FIELDS).map(([field,label])=><option key={field} value={field}>{label}</option>)}</select></label><label>Filter groups<input aria-label="Filter metadata groups" value={lensFilter} maxLength={160} onChange={e=>{setLensFilter(e.target.value);setLensGroupLimit(24)}} placeholder="Filter category, provider, status…"/></label><label className="whole-lens-only"><input type="checkbox" checked={lensFilterOnly} disabled={!lensGroup} onChange={e=>setLensFilterOnly(e.target.checked)}/> Filter sphere to selected group</label><button type="button" onClick={()=>{setLensGroupId(null);setLensFilterOnly(false);setLensFilter('');setLensExpansion({});setLensGroupLimit(24);setLensPage({})}}>Clear lens</button><button type="button" disabled={!data||displayNodes.length<=ATLAS_RENDER_BUDGET.nodesPerFrame&&atlasView.edges.length<=ATLAS_RENDER_BUDGET.edgesPerFrame} onClick={()=>setRenderSample(n=>n+1)}>Next bounded render sample</button></div>
  <p role="status" className="whole-lens-status">{data.complete?`Groups summarize all ${data.nodes.length.toLocaleString()} nodes in this authorized snapshot.`:`Groups summarize the ${data.nodes.length.toLocaleString()} nodes loaded so far; the inventory is partial.`} {lensGroup?`${lensGroup.label} · ${lensGroup.count.toLocaleString()} exact members.`:'Choose a metadata group to emphasize it in the existing sphere.'} Filtering dims or hides points without moving them. Missing values are grouped as Not reported by node type.</p>
  <ul className="whole-lens-groups">{filteredLensGroups.slice(0,lensGroupLimit).map(group=>{const count=lensExpansion[group.id]||ATLAS_LENS_STEP,start=lensPage[group.id]||0,members=visibleLensMembers(group,count,start);const active=lensGroupId===group.id;return <li key={group.id} data-metadata-group data-group-id={group.id} data-node-type={group.nodeType} data-group-value={group.value??''} data-member-count={group.count} data-member-ids={JSON.stringify(members)}>
   <button type="button" className="whole-lens-group" aria-pressed={active} onClick={()=>{setLensGroupId(active?null:group.id);setLensFilterOnly(false);setLensPage(old=>({...old,[group.id]:0}))}}>{group.label} · {group.count.toLocaleString()}</button>
   <details><summary>Membership · {members.length.toLocaleString()} shown of {group.count.toLocaleString()}</summary><ul>{members.map(id=>{const member=data.nodes.find(node=>node.id===id);return <li key={id}><button type="button" onClick={()=>{selectSphereNode(id);setHover(null)}}>{member?.type||'Record'} · {member?.label||member?.category||member?.provenance||id}</button></li>})}</ul><div><button type="button" disabled={count>=ATLAS_LENS_MEMBER_LIMIT||count>=group.count} onClick={()=>setLensExpansion(old=>({...old,[group.id]:Math.min(ATLAS_LENS_MEMBER_LIMIT,(old[group.id]||ATLAS_LENS_STEP)+ATLAS_LENS_STEP)}))}>Show up to {Math.min(ATLAS_LENS_STEP,group.count-count)} more</button>{count>ATLAS_LENS_STEP&&<button type="button" onClick={()=>{setLensExpansion(old=>({...old,[group.id]:ATLAS_LENS_STEP}));setLensPage(old=>({...old,[group.id]:0}))}}>Collapse to first {ATLAS_LENS_STEP}</button>}{group.count>count&&start+members.length<group.count&&<button type="button" onClick={()=>setLensPage(old=>({...old,[group.id]:Math.min(group.count-count,(old[group.id]||0)+count)}))}>Next member page</button>}{start>0&&<button type="button" onClick={()=>setLensPage(old=>({...old,[group.id]:Math.max(0,(old[group.id]||0)-count)}))}>Previous member page</button>}</div></details>
  </li>})}</ul>
  <p className="whole-lens-status">Showing {Math.min(filteredLensGroups.length,lensGroupLimit)} of {filteredLensGroups.length.toLocaleString()} matching groups · {lensFilterOnly&&lensGroup?'sphere filtered to this group':'all points retain their recorded positions'}.</p>
  {filteredLensGroups.length>lensGroupLimit&&<button type="button" onClick={()=>setLensGroupLimit(n=>Math.min(96,n+24))}>Show up to {Math.min(24,filteredLensGroups.length-lensGroupLimit)} more groups</button>}
 </section>
 <p className="whole-render-status" role="status">Viewport draw: {renderStats.nodes.toLocaleString()} / {renderStats.nodeCandidates.toLocaleString()} eligible nodes · {renderStats.omittedNodes.toLocaleString()} omitted by the {ATLAS_RENDER_BUDGET.nodesPerFrame.toLocaleString()} node frame cap · {renderStats.links.toLocaleString()} links drawn, {renderStats.omittedLinks.toLocaleString()} outside this bounded render sample · canvas {renderStats.pixels.toLocaleString()} pixels per surface (maximum {ATLAS_RENDER_BUDGET.canvasPixelsPerSurface.toLocaleString()}). Point positions remain the loaded BSC projection or stored coordinates; render sampling does not reflow the sphere.</p>
 <div className="whole-explore-tools" aria-label="Explore recorded connections"><label>Sphere view<select aria-label="Sphere view" value={sphereView} onChange={e=>setSphereView(e.target.value)}><option value="bsc">BSC memory space</option><option value="stored">Stored layout</option></select></label><div className="whole-overlay-controls" role="group" aria-label="Sphere overlays"><label><input type="checkbox" checked={showStoredConnections} onChange={e=>setShowStoredConnections(e.target.checked)}/> Stored connections</label><label><input type="checkbox" checked={showRecallResults} onChange={e=>setShowRecallResults(e.target.checked)}/> Recall results</label><label><input type="checkbox" checked={showLiveActivity} onChange={e=>setShowLiveActivity(e.target.checked)}/> Live activity</label></div><label>Connections<select aria-label="Connection detail" disabled={!showStoredConnections} value={connectionMode} onChange={e=>setConnectionMode(e.target.value)}><option value="overview">Overview · fewer lines</option><option value="all">All stored links</option></select></label><label>Depth slice<select aria-label="Depth slice" value={depthSlice} onChange={e=>setDepthSlice(e.target.value)}><option value="whole">Whole sphere</option><option value="near">Near half</option><option value="far">Far half</option></select></label><label><input type="checkbox" checked={isolate} disabled={!selected} onChange={e=>setIsolate(e.target.checked)}/> Isolate selected neighborhood</label><span>{showStoredConnections?`${atlasView.edges.length.toLocaleString()} of ${atlasView.totalEdges.toLocaleString()} eligible links · ${connectionMode==='all'&&!isolate?'all stored links':selected?'selected neighborhood':hover?'hover neighborhood':'overview'}${atlasView.truncated?' · representative subset':''}`:'Stored connections hidden'}{sphereView==='bsc'&&(space?` · ${space.encodedCount} BSC representations`:' · loading BSC representations') }</span></div>
 {data&&<section className="whole-export-preview" aria-labelledby="whole-export-title" data-export-state={exportPreview?'review':'closed'}>
  <div className="whole-export-heading"><div><p className="whole-export-kicker">REVIEW BEFORE EXPORT</p><h3 id="whole-export-title">Export preview</h3><p>Selection-scoped preview; no image file exists until confirmation.</p></div><span className="whole-export-size">1200 × 900 · 40 point max</span></div>
  {!exportPreview?<button type="button" className="whole-export-open" disabled={!accessibleRenderNodes.length||data.revalidating} onClick={previewAtlasExport}>Preview current view</button>:<>
   <p className="whole-export-summary">{exportPreview.complete?'Complete authorized snapshot':'Partial authorized snapshot'} · {exportPreview.loaded.toLocaleString()} loaded points · {exportPreview.plan.points.length} included labels{exportPreview.plan.omittedPoints?` · ${exportPreview.plan.omittedPoints} omitted by point cap`:''}</p>
   <ul className="whole-export-labels" aria-label="Included point labels">{exportPreview.plan.points.map(point=><li key={point.id}>{point.label}</li>)}</ul>
   <dl className="whole-export-details"><div><dt>Overlays</dt><dd>{exportPreview.plan.edges.length?`${exportPreview.plan.edges.length} stored connections · category palette`:'No stored connections · category palette'}</dd></div><div><dt>Scope</dt><dd>{exportPreview.plan.scope}</dd></div><div><dt>Excluded</dt><dd>Raw memory IDs · record content · credentials · hidden points · BSC proximity lines · live recall traces</dd></div><div><dt>File limit</dt><dd>2 MiB PNG · fixed 1200 × 900 pixels</dd></div></dl>
   <div className="whole-export-actions"><button type="button" onClick={()=>{setExportPreview(null);setExportStatus('Preview cleared. No export was created. Your canvas selection is unchanged.')}}>Cancel preview</button><button type="button" className="whole-export-confirm" disabled={exportBusy} onClick={confirmAtlasExport}>{exportBusy?'Preparing PNG…':'Confirm & export'}</button></div>
  </>}
  <p className="whole-export-status" role="status" aria-live="polite">{exportStatus||(!exportPreview?'A local preview uses only currently drawn points and recorded connections.':`Preview includes ${exportPreview.plan.points.length} labels and ${exportPreview.plan.edges.length} stored connections. Live signals, hidden nodes, record text and identifiers stay out.`)}</p>
 </section>}
 {data&&<aside className={`whole-knowledge-preview whole-knowledge-preview-${layerPreviewStatus.state}`} aria-label="Source and document preview status" role="status" data-preview-state={layerPreviewStatus.state}><strong>Sources &amp; documents · {layerPreviewStatus.title}</strong><span>{layerPreviewStatus.message}</span><small>{Number.isSafeInteger(data.knowledge?.points)?`${data.knowledge.points.toLocaleString()} source/document points returned in this snapshot.`:'Source/document point count not reported.'} {layerPreviewStatus.omitted}</small></aside>}
 <section className="whole-structure-controls" aria-label="Loaded graph structure">
  <div><h3>Recorded graph structure</h3><p role="status" data-structure-complete={structure.complete}>{structure.complete?`${structure.nodeCount.toLocaleString()} loaded points and ${structure.edgeCount.toLocaleString()} stored links · ${structure.isolatedIds.length.toLocaleString()} zero-degree points · ${structure.components.length.toLocaleString()} connected components in this authorized snapshot.`:`Partial structure sample · ${structure.nodeCount.toLocaleString()} points and ${structure.edgeCount.toLocaleString()} links so far. The component census is unknown until the authorized graph is complete.`}</p><p>“Disconnected” means no visible recorded edge in this loaded graph; it does not imply no real-world relationship. A representative or truncated source graph is never treated as a complete census.</p></div>
  <label>Filter graph points<select aria-label="Graph structure filter" value={componentFilter} disabled={!structure.complete} onChange={event=>setComponentFilter(event.target.value)}><option value="all">All graph points</option><option value="isolated" disabled={!structure.complete}>Isolated points · {structure.complete?structure.isolatedIds.length:'unknown'}</option><option value="small" disabled={!structure.complete}>Small components (2–5 points) · {structure.complete?structure.components.filter(component=>component.size>1&&component.size<=5).length:'unknown'}</option></select></label>
  {!structure.complete&&<p className="whole-structure-note">Structure filters are unavailable while the authorized graph or source/document layer is partial.{componentFilter!=='all'?' The previous component filter is suspended until a complete snapshot is available.':''}</p>}
 </section>
 <section className="whole-active-filters" aria-label="Active visual filters">
  <div><h3>Active visual filters</h3>{visualFilters.length?<ul>{visualFilters.map(filter=><li key={filter.key}><span>{filter.label}{filter.key==='component'&&!structure.complete?' · suspended while data is partial':''}</span><button type="button" aria-label={`Remove filter: ${filter.label}`} onClick={()=>{if(filter.key==='lens'){setLensFilterOnly(false);setLensGroupId(null)}else if(filter.key==='depth')setDepthSlice('whole');else if(filter.key==='isolate')setIsolate(false);else if(filter.key==='component')setComponentFilter('all');else if(filter.key==='relations')setSelectedRelations(new Set());else if(filter.key==='sample')setRenderSample(0)}}>Remove</button></li>)}</ul>:<p>No visual filters are active.</p>}</div>
  <button type="button" disabled={!visualFilters.length&& !lensFilter} onClick={()=>{setLensGroupId(null);setLensFilterOnly(false);setLensFilter('');setDepthSlice('whole');setIsolate(false);setComponentFilter('all');setSelectedRelations(new Set());setRenderSample(0)}}>Clear visual filters</button>
  <div className="whole-filter-recipe" aria-labelledby="whole-filter-recipe-title">
   <p className="whole-filter-recipe-kicker">VISUAL FILTERS ONLY · CANONICAL ORDER</p>
   <h3 id="whole-filter-recipe-title">Copy canonical filter recipe</h3>
   <p>Copy or apply depth, graph component, allowlisted relationship filters, and render sample. Camera, selection IDs, metadata-group values, memory content, and credential scope are excluded.</p>
   <label htmlFor="whole-filter-recipe-text">Filter recipe</label>
   <textarea id="whole-filter-recipe-text" aria-label="Filter recipe" spellCheck="false" autoCapitalize="off" autoComplete="off" maxLength={600} rows={6} value={filterRecipeText} onChange={event=>{setFilterRecipeText(event.target.value);setFilterRecipeStatus('')}} />
   <div className="whole-filter-recipe-actions"><button type="button" onClick={copyFilterRecipe}>Copy recipe</button><button type="button" onClick={applyFilterRecipe}>Apply recipe</button></div>
   <p className="whole-filter-recipe-boundary">Recipes never contain camera, node IDs, content or scope. Selection-dependent neighborhood and metadata-group values are reported as omitted.</p>
   <p className="whole-filter-recipe-status" role="status" aria-live="polite">{filterRecipeStatus||`Canonical recipe ready.${filterRecipe.omitted.length?` Omitted from this recipe: ${filterRecipe.omitted.join(', ')}.`:''}`}</p>
  </div>
 </section>
 <div className="whole-exploration" data-mobile-pane={mobilePane}><div className="whole-mobile-switch" role="group" aria-label="Sphere map and details"><button type="button" aria-pressed={mobilePane==='map'} onClick={()=>setMobilePane('map')}>Map</button><button type="button" aria-pressed={mobilePane==='details'} onClick={()=>setMobilePane('details')}>Details</button></div><div className="whole-stage"><canvas ref={canvas} data-camera-yaw={camera.yaw} data-camera-pitch={camera.pitch} data-camera={JSON.stringify(camera)} data-selected-node={selected||''} data-graph-data-bytes={data.graph_data_bytes||0} data-graph-data-budget-bytes={ATLAS_LIMITS.graphDataBytes} data-bsc-vector-count={space?.encodedCount||0} data-bsc-vector-hex-bytes={space?.encodedVectorHexBytes||0} tabIndex="0" role="img" aria-label="Orbitable 3D chart of all authorized stored memories" aria-describedby="whole-help" onKeyDown={key} onContextMenu={e=>e.preventDefault()} onPointerDown={e=>{canvas.current.setPointerCapture(e.pointerId);drag.current={x:e.clientX,y:e.clientY,pan:panMode||e.shiftKey||e.button===2,camera:{...camera},moved:false}}} onPointerMove={move} onPointerLeave={()=>{if(!drag.current)setHover(null)}} onPointerUp={e=>{if(drag.current&&!drag.current.moved){const candidates=hitsAt(e);if(candidates.length>1)openOverlapPicker(candidates,e);else{const id=candidates[0]?.id||null;selectSphereNode(id);if(!id)setIsolate(false)}}drag.current=null}} onPointerCancel={()=>{drag.current=null}}/>
 {overlapPicker&&<div ref={overlapPanel} className="whole-overlap-picker" role="dialog" aria-labelledby="whole-overlap-title" aria-describedby="whole-overlap-status whole-overlap-help" data-overlap-picker-count={overlapPicker.candidates.length} style={{left:overlapPicker.left,top:overlapPicker.top}} onKeyDown={overlapPickerKey} onPointerDown={e=>e.stopPropagation()} onPointerUp={e=>e.stopPropagation()} onClick={e=>e.stopPropagation()}>
  <div className="whole-overlap-heading"><div><p className="whole-overlap-eyebrow">{overlapPicker.candidates.length} RENDERED HITS AT THIS LOCATION</p><h3 id="whole-overlap-title">Choose a point</h3><p className="whole-overlap-summary">Select one exact record. Ordering is stable: type → label → ID.</p></div></div>
  <p id="whole-overlap-status" className="whole-overlap-status" role="status" aria-live="polite">{overlapPicker.candidates.length} points overlap. Choose one.</p>
  <div ref={overlapList} className="whole-overlap-list" role="listbox" tabIndex="0" aria-label="Overlapping rendered points" aria-activedescendant={`whole-overlap-option-${overlapPicker.activeIndex}`} onKeyDown={overlapPickerKey}>
   {overlapPicker.candidates.map((candidate,index)=>{const typeLabel=candidate.type==='memory'?'Memory':candidate.type==='entity'?'Entity':candidate.type==='source'?'Source':candidate.type==='repository'?'Repository':candidate.type==='document'?'Document':candidate.type==='citation'?'Citation':candidate.type.replace(/^./,letter=>letter.toUpperCase());const ambiguous=overlapAmbiguousIds.has(candidate.id),shortId=candidate.id.length>12?`…${candidate.id.slice(-8)}`:candidate.id;return <div key={candidate.id} id={`whole-overlap-option-${index}`} className="whole-overlap-option" role="option" aria-selected={index===overlapPicker.activeIndex} aria-label={`${typeLabel} · ${candidate.label}${ambiguous?` · ${shortId}`:''}`} data-node-id={candidate.id} data-active={index===overlapPicker.activeIndex?'true':'false'} onPointerMove={()=>setOverlapPicker(current=>current&&current.activeIndex!==index?{...current,activeIndex:index}:current)} onClick={()=>chooseOverlapCandidate(candidate)}><span className="whole-overlap-type">{typeLabel}</span><span className="whole-overlap-label">{candidate.label}</span>{(ambiguous||candidate.id.length>12)&&<code className="whole-overlap-id">ID · {shortId}</code>}</div>})}
  </div>
  <p id="whole-overlap-help" className="whole-overlap-help">↑ ↓ move · Home/End jump · Enter select · Escape close and keep current selection</p>
  <button type="button" className="whole-overlap-cancel" onClick={()=>closeOverlapPicker()}>Cancel</button>
 </div>}
 <div className="whole-scene-caption">{sphereView==='stored'?(flat?'FLAT VIEW':'3D ORBIT'):space?(flat?'BSC DISTANCE PROJECTION · FLAT':'BSC DISTANCE PROJECTION · 3D'):'STORED POSITIONS · BSC NOT READY'}<span>{data.complete?`${data.memories} / ${data.memories} memories loaded · no graph pages`:`${data.memories} visible · stitching ${progress?.loaded||0} of ${data.expected_memories} · partial`}</span></div>
 </div><AtlasConnections
  representationPanel={<AtlasRepresentationPanel
   view={sphereView} state={representation} graph={data} neighbors={bscCandidates} nearestLimit={nearestLimit} nearestSort={nearestSort}
   onNearestLimit={setNearestLimit} onNearestSort={setNearestSort} selected={node} selectedPlacement={placement}
   frameCounts={{points:renderStats.nodes,edges:renderStats.links}}
   memoryNodes={memories} statusByMemoryId={representation.statusByMemoryId} unavailableRows={unavailableRows}
   comparisonMemoryId={comparisonMemoryId} onComparisonMemoryId={setComparisonMemoryId} pairComparison={bscPairComparison}
   pinnedPair={currentPinnedPair} pinnedPairComparison={pinnedPairComparison} pinnedPairStatus={pinnedPairStatus} onPinPair={ids=>{const next=pinnedMemoryPair(ids.leftId,ids.rightId,memories,pinnedPairScopeKey);if(next){setPinnedPair(next);setPinnedPairStatus('')}}} onClearPinnedPair={()=>{setPinnedPair(null);setPinnedPairStatus('Pinned pair cleared.')}} canPinPair={data.complete===true&&!data.revalidating&&!!pinnedPairScopeKey}
   recall={displayedRecall} recallQuery={activeRecallSnapshot?.query||displayedRecall.query||recallQuery} recallHistory={recallHistory.filter(item=>item.collectionKey===collectionKey)}
   activeRecallId={activeRecallId} compareRecallId={compareRecallId} recallHistoryDiff={recallHistoryDiff}
   onRecallSnapshotChange={id=>{const item=recallHistory.find(row=>row.id===id);setActiveRecallId(id||null);setCompareRecallIds([]);setCompareRecallId('');if(item)setRecallQuery(item.query)}}
   onCompareRecallHistoryChange={setCompareRecallId} compareRecallIds={compareRecallIds}
   onToggleRecallComparison={id=>setCompareRecallIds(ids=>toggleRecallComparison(ids,id))}
   comparisonRows={recallComparisonRows(displayedRecall.results||[],compareRecallIds)}
   showRecallResults={showRecallResults}
   recallForm={<form className="atlas-recall-query" onSubmit={runRecall}><label>Recall query<input value={recallQuery} maxLength={200} onChange={e=>{setRecallQuery(e.target.value);setCompareRecallIds([]);recallSerial.current++;recallRequest.current?.abort();recallRequest.current=null;const latest=recallHistory.filter(item=>item.collectionKey===collectionKey).at(-1);if(latest)setActiveRecallId(latest.id);else{setActiveRecallId(null);setRecallState(state=>({...state,busy:false,error:''}))}setMatches(null)}} placeholder="Recall on this sphere"/></label><button disabled={!data?.complete||displayedRecall.busy||!recallQuery.trim()}>Run recall</button></form>}
   onSelect={id=>{selectSphereNode(id);setHover(null);setDepthSlice('whole')}}/>}
  index={graphIndex} view={atlasView} selected={node} ready={data.complete&&!data.revalidating} showCitations={showCitations} selectedRelations={selectedRelations} onSelectedRelationsChange={setSelectedRelations} onSelectPreservingView={id=>{selectSphereNode(id);setHover(null)}}
  selectionPlacement={placement} selectionTrail={selectionTrail} onNavigateTrail={navigateSelectionTrail}
  onSelect={id=>{selectSphereNode(id);setHover(null);setDepthSlice('whole')}}
  onClear={()=>{selectSphereNode(null);setHover(null);setIsolate(false)}} onInspect={inspect} onInspectSource={setSourceDetail} onFrame={()=>frameNode(node)}
 /></div>
 <p className="whole-trace-note">{sphereView==='bsc'?'Violet dashed lines · exact BSC comparisons. ':''}{showStoredConnections?'Stored connections · recorded links. ':''}Arrowheads mark recorded source → target only for known directed relations; undirected/unknown links have no arrow. {showRecallResults?'Gold rings · returned recall rank. ':''}Mint signals · recorded citation receipts, not internal traversal.{traceFlow&&showStoredConnections?' Blue flow · illustrative, not engine activity.':''}{traceFlow&&showStoredConnections&&(paused||reduced||!tabVisible)?' Motion suspended.':''}</p>
 <p id="whole-help" className="whole-help">Drag to orbit · Shift-drag/right-drag to pan · Scroll or ＋/− to zoom · Arrow keys rotate · Home resets · Select a node to explore its recorded neighbors; text details name exact stored endpoints and direction. Arrowheads are static direction markers on the existing stored line. Use a depth slice or isolate a selection to see inside. {sphereView==='stored'?'Positions are stable visual placement, not similarity or semantic clusters.':'Core positions approximate native BSC distances; exact comparisons use all 8,192 bits. The projection can distort proximity. Entities, sources and unprojected memories keep organizational positions.'}</p>
 {matches&&<p className="whole-help" role="status">{matches.size} returned memories highlighted; other nodes stay gray. Search results are bounded to the current retrieval response, not every lexical match.</p>}
 <AtlasTypeLegend data={data} palette={atlasPalette}/>
 <details className="whole-alternative"><summary>Accessible memory selector and collection details</summary>
  <p role="status">This table contains the same {accessibleRenderNodes.length.toLocaleString()} points drawn on the canvas after current depth, component, isolation, lens, viewport, and render-sample controls.</p>
  <div className="whole-accessible-table-scroll" role="region" aria-label="Currently drawn sphere points, scrollable" tabIndex="0"><table><caption>Points currently drawn on the sphere</caption><thead><tr><th scope="col">Type</th><th scope="col">Point</th><th scope="col">Placement</th><th scope="col">Select</th></tr></thead><tbody>{accessibleRenderNodes.map(point=>{const pointPlacement=placementForNode(point,representation,representation.statusByMemoryId);return <tr key={point.id} data-rendered-point={point.id}><td>{point.type}</td><th scope="row">{point.label||point.id}</th><td>{pointPlacement.label}{pointPlacement.status?` · ${pointPlacement.status}`:''}</td><td><button type="button" onClick={()=>selectSphereNode(point.id)} aria-pressed={selected===point.id}>Select point</button></td></tr>})}</tbody></table></div>
  <label>Select a memory from the complete collection<select disabled={!data.complete} aria-label="Select a memory in the complete collection" value={node?.type==='memory'?selected:''} onChange={event=>selectSphereNode(event.target.value||null)}><option value="">Choose from all {data.memories} memories</option>{memories.map(memory=>{const itemPlacement=placementForNode(memory,representation,representation.statusByMemoryId);return <option key={memory.id} value={memory.id}>{memory.label} · {itemPlacement.label}{itemPlacement.status?` · ${itemPlacement.status}`:''}</option>})}</select></label>
  {node?.memory_id&&<button disabled={!data.complete} onClick={()=>inspect(node.memory_id)}>Inspect selected memory</button>}
  {knowledgePoints.length>0&&<><label>Select an authorized source or document point<select disabled={!data.complete} aria-label="Select an authorized source or document point" value={node&&['source','repository','document'].includes(node.type)?selected:''} onChange={event=>selectSphereNode(event.target.value||null)}><option value="">Choose a source or document point</option>{knowledgePoints.map(point=><option key={point.id} value={point.id}>{point.type} · {point.type==='document'?(point.path||point.label):point.label} · Organizational position</option>)}</select></label>{node&&(node.source_id||node.document_id)&&<button disabled={!data.complete} onClick={()=>setSourceDetail(node)}>Inspect selected {node.document_id?'document':'source'}</button>}</>}
  {data&&<p className={`whole-knowledge-preview-inline whole-knowledge-preview-inline-${layerPreviewStatus.state}`} role="status" data-preview-state={layerPreviewStatus.state}><strong>Sources &amp; documents · {layerPreviewStatus.title}.</strong> {layerPreviewStatus.message} {Number.isSafeInteger(data.knowledge?.points)?`${data.knowledge.points.toLocaleString()} source/document points returned.`:'Source/document point count not reported.'} {layerPreviewStatus.omitted}</p>}
  <p>Admitted graph model: {(data.graph_data_bytes||0).toLocaleString()} of {GRAPH_DATA_BUDGET.wholeAtlasBytes.toLocaleString()} UTF-8 JSON bytes. This excludes browser heap amplification and separately bounded BSC vectors, activity receipts, and canvas work.</p><p>Active inventory in this credential scope (complete only when loading finishes), including records excluded from retrieval. Stored links and provenance records are not truth verification. Sampled {data.sampled_at}. No credentials or memory contents persist in browser storage.</p><p>Facts are stored memory records, entities surround them, and provenance sits outside. Bright mint signals show actual returned citation receipts, not internal reasoning. Entity links brighten as recorded context only, not retrieval steps. A quiet graph is not proof the connector is broken. Live activity stitches collection changes without resetting the camera. During partial updates only newly admitted records are interactive; failures withdraw the chart.</p>
 </details></>}
 {sourceDetail&&<AtlasSourceInspector node={sourceDetail} api={api} close={()=>setSourceDetail(null)} authError={authError} previewStatus={layerPreviewStatus} previewPointCount={data?.knowledge?.points}/>}
 </section>;
}
