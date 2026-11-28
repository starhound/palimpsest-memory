// Content-free tab-cadence observation, NOT browser preemption or a heap cap.
// Keep just one outstanding callback and O(1) state; no per-frame history/upload.
import{GRAPH_DATA_BUDGET}from'./graph-data-budget.mjs';
export const FRAME_BUDGET = Object.freeze({intervalMs:GRAPH_DATA_BUDGET.queryFrameIntervalMs, consecutiveSlow:GRAPH_DATA_BUDGET.queryConsecutiveSlowFrames});
export function monitorFrames(onExceeded, host=window, doc=document) {
 let last=null,slow=0,pending=null,active=true;
 function reset(){last=null;slow=0}
 function stop(){
  active=false;
  doc.removeEventListener('visibilitychange',reset);
  if(pending!==null)host.cancelAnimationFrame(pending);
  pending=null;
 }
 function frame(time){
  // A cancelled callback may already be queued. Never revive its observer.
  if(!active)return;
  pending=null;
  if(doc.visibilityState!=='visible'||!Number.isFinite(time))reset();
  else{
   if(last!==null&&time-last>FRAME_BUDGET.intervalMs)slow++;else slow=0;
   last=time;
  }
  if(slow>=FRAME_BUDGET.consecutiveSlow){stop();onExceeded();return}
  pending=host.requestAnimationFrame(frame);
 }
 doc.addEventListener('visibilitychange',reset);
 pending=host.requestAnimationFrame(frame);
 return stop;
}
