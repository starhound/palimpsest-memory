// Bound application-retained decoded response bytes, not browser/network heap.
import{GRAPH_DATA_BUDGET}from'./graph-data-budget.mjs';
export const GRAPH_RESPONSE_BYTES=GRAPH_DATA_BUDGET.queryGraphBytes;
const BUDGET_ERROR='Graph response byte budget exceeded. No map displayed. Reload with a narrower query.';
export async function readGraphResponse(response){
 const reader=response.body?.getReader();
 let complete=false;
 try{
  if(!response.ok){const error=new Error('Graph request unavailable. No map displayed.');error.status=response.status;throw error}
  if(!reader)throw new Error('Graph response stream unavailable. No map displayed.');
  const length=response.headers.get('content-length');
  if(length!==null&&/^\d+$/.test(length)&&Number(length)>GRAPH_RESPONSE_BYTES)throw new Error(BUDGET_ERROR);
  const bytes=new Uint8Array(GRAPH_RESPONSE_BYTES);let total=0;
  while(true){
   let part;try{part=await reader.read()}catch{throw new Error('Graph response unavailable. No map displayed.')}
   const {done,value}=part;
   if(done){complete=true;break}
   if(value.byteLength>GRAPH_RESPONSE_BYTES-total)throw new Error(BUDGET_ERROR);
   bytes.set(value,total);total+=value.byteLength;
  }
  try{return JSON.parse(new TextDecoder('utf-8',{fatal:true}).decode(bytes.subarray(0,total)))}catch{throw new Error('Invalid graph response. No map displayed.')}
 }finally{
  if(reader&&!complete){try{await reader.cancel()}catch{ /* Do not replace the original refusal. */ }}
  reader?.releaseLock();
 }
}
