import React,{useEffect,useRef,useState} from 'react';
import {ATLAS_FRAME_DIAGNOSTIC_DURATION_MS,startAtlasFrameSample} from './atlas-frame-diagnostic.mjs';

const ms=value=>Number.isFinite(value)?`${value.toFixed(1)} ms`:'Not available';

export default function AtlasFrameTimeDiagnostic({counts={points:0,edges:0}}){
  const [sample,setSample]=useState({status:'idle',result:null});
  const controller=useRef(null),countsRef=useRef(counts),mounted=useRef(true);
  countsRef.current=counts;
  useEffect(()=>()=>{mounted.current=false;controller.current?.cancel();controller.current=null},[]);
  function start(){
    if(controller.current?.active)return;
    setSample({status:'running',result:null});
    controller.current=startAtlasFrameSample({
      getCounts:()=>countsRef.current,
      onComplete:result=>{if(mounted.current)setSample({status:result.reason==='stopped'?'stopped':'complete',result})},
    });
  }
  function stop(){controller.current?.stop();controller.current=null}
  const result=sample.result;
  return <section className="atlas-frame-diagnostic" aria-label="Browser frame-time diagnostic" data-frame-diagnostic-status={sample.status} data-max-duration-ms={ATLAS_FRAME_DIAGNOSTIC_DURATION_MS}>
    <p className="atlas-frame-diagnostic-kicker">OPT IN · LOCAL BROWSER SAMPLE</p>
    <h4>Frame-time diagnostic</h4>
    <p>Optional five-second sample for the visible atlas; no server request.</p>
    <div className="atlas-frame-diagnostic-actions">
      <button type="button" onClick={start} disabled={sample.status==='running'}>{sample.status==='complete'||sample.status==='stopped'?'Start another 5-second sample':'Start 5-second sample'}</button>
      {sample.status==='running'&&<button type="button" onClick={stop}>Stop sample</button>}
    </div>
    {sample.status==='running'&&<p className="atlas-frame-diagnostic-status" role="status" aria-live="polite">Sampling browser frame intervals · stops within 5 seconds.</p>}
    {result&&<div className="atlas-frame-diagnostic-result" role="status" aria-live="polite" data-frame-sample-count={result.sampleCount}>
      {result.sampleCount>0?<p><strong>p50 {ms(result.p50Ms)} · p95 {ms(result.p95Ms)}</strong></p>:<p>p50 and p95 unavailable · no frame intervals were captured.</p>}
      <p>{result.sampleCount.toLocaleString()} frame intervals · {result.points.toLocaleString()} points · {result.edges.toLocaleString()} edges currently rendered</p>
      {result.reason==='stopped'&&<p>Sample stopped after {ms(result.durationMs)}.</p>}
      {result.reason==='sample_limit'&&<p>Stopped at the local sample-count cap.</p>}
      <p className="atlas-frame-diagnostic-warning">Browser rendering measurement, not engine or server health.</p>
    </div>}
  </section>;
}
