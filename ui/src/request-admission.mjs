// Bound this browser's ordinary requests below the viewer's admission ceiling.
// Queued work is cancelable before dispatch; mutations are never retried.
export function createRequestAdmission({maxActive=2,maxQueued=32}={}){
 let active=0;const queue=[];
 const abortError=()=>new DOMException('Request canceled before dispatch','AbortError');
 function pump(){while(active<maxActive&&queue.length){const job=queue.shift();job.started=true;job.signal?.removeEventListener('abort',job.abort);if(job.signal?.aborted){job.reject(abortError());continue}active++;Promise.resolve().then(job.work).then(job.resolve,job.reject).finally(()=>{active--;pump()})}}
 return (work,signal)=>new Promise((resolve,reject)=>{
  if(signal?.aborted){reject(abortError());return}
  if(active>=maxActive&&queue.length>=maxQueued){const error=new Error('Dashboard request queue is full; wait for the current requests to finish');error.status=503;reject(error);return}
  const job={work,signal,resolve,reject,started:false};job.abort=()=>{if(job.started)return;const index=queue.indexOf(job);if(index>=0)queue.splice(index,1);signal.removeEventListener('abort',job.abort);reject(abortError())};signal?.addEventListener('abort',job.abort,{once:true});queue.push(job);pump();
 });
}
