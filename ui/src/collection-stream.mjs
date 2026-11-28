// Bounded SSE frames, no bearer, query, memory or event persistence.
export async function readCollectionStream(page,signal,onFrame){
 const r=await fetch('/api/brain-stream',{method:'POST',credentials:'same-origin',signal,headers:{'Content-Type':'application/json','X-Palimpsest-UI':'1'},body:JSON.stringify({overview_page:page})});
 if(!r.ok){const e=new Error('Collection stream unavailable');e.status=r.status;throw e}
 if(!r.headers.get('content-type')?.startsWith('text/event-stream')||!r.body)throw new Error('Unsupported collection stream');
 const reader=r.body.getReader(),decoder=new TextDecoder('utf-8',{fatal:true});let buffer='',bytes=0;
 try{
  while(!signal.aborted){
   let timer;
   const result=await Promise.race([reader.read(),new Promise((_,reject)=>{timer=setTimeout(()=>reject(new Error('Collection stream heartbeat timeout')),12000)})]).finally(()=>clearTimeout(timer));
   if(result.done)break;
   bytes+=result.value.byteLength;if(bytes>2097152)throw new Error('Collection stream session budget reached');
   buffer+=decoder.decode(result.value,{stream:true});
   let boundary;
   while((boundary=buffer.indexOf('\n\n'))>=0){
    const frame=buffer.slice(0,boundary);buffer=buffer.slice(boundary+2);
    if(new TextEncoder().encode(frame).length>96006||!frame.startsWith('data: '))throw new Error('Invalid collection frame');
    let value;try{value=JSON.parse(frame.slice(6))}catch{throw new Error('Invalid collection frame')}
    if(value?.version!=='collection-stream-v1'||!['snapshot','activity','heartbeat','revoked','error'].includes(value.kind))throw new Error('Unsupported collection frame');
    if(signal.aborted)return;
    onFrame(value);
   }
   if(new TextEncoder().encode(buffer).length>96006)throw new Error('Collection frame exceeds budget');
  }
 }finally{try{await reader.cancel()}finally{reader.releaseLock()}}
}
