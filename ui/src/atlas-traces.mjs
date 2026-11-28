import{GRAPH_DATA_BUDGET}from'./graph-data-budget.mjs';
// Presentation over existing, visible edges. Never an engine activity receipt.
export const MAX_ATLAS_TRACES=GRAPH_DATA_BUDGET.atlasTraceEdges;
export function selectTraceEdges(edges){
 const count=Math.min(MAX_ATLAS_TRACES,edges.length);
 return Array.from({length:count},(_,i)=>edges[Math.floor(i*edges.length/count)]);
}
export function traceSegment(a,b,phase){
 const distance=Math.hypot(b.x-a.x,b.y-a.y);
 if(!Number.isFinite(distance)||distance<2||!Number.isFinite(phase))return null;
 const head=Math.max(0,Math.min(1,phase)),tail=Math.max(0,head-Math.min(28/distance,.22));
 return{head:{x:a.x+(b.x-a.x)*head,y:a.y+(b.y-a.y)*head},tail:{x:a.x+(b.x-a.x)*tail,y:a.y+(b.y-a.y)*tail}};
}
export function tracePhase(edge,seconds){
 let hash=2166136261;for(const c of `${edge.source}\0${edge.target}`){hash=Math.imul(hash^c.charCodeAt(0),16777619)>>>0}
 const duration=Math.max(2.8,Math.min(7,Math.hypot(edge.b.x-edge.a.x,edge.b.y-edge.a.y)/55));
 return(seconds/duration+hash/4294967296)%1;
}
export function paintTrace(ctx,segment,{recorded=false}={}){
 if(!segment)return;
 const{head,tail}=segment;
 if(Math.hypot(head.x-tail.x,head.y-tail.y)<.01)return;
 ctx.save();ctx.globalAlpha=1;ctx.lineCap='round';
 const gradient=ctx.createLinearGradient(tail.x,tail.y,head.x,head.y);
 gradient.addColorStop(0,recorded?'rgba(101,255,206,0)':'rgba(126,180,242,0)');
 gradient.addColorStop(1,recorded?'rgba(205,255,237,1)':'rgba(153,208,255,.85)');
 ctx.strokeStyle=gradient;ctx.lineWidth=recorded?3.5:1.8;
 ctx.beginPath();ctx.moveTo(tail.x,tail.y);ctx.lineTo(head.x,head.y);ctx.stroke();
 ctx.fillStyle=recorded?'#f1fff8':'#c4e5ff';ctx.beginPath();ctx.arc(head.x,head.y,recorded?3:1.6,0,Math.PI*2);ctx.fill();ctx.restore();
}
