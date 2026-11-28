import{GRAPH_DATA_BUDGET}from'./graph-data-budget.mjs';
import{isDirectedStoredEdge}from'./atlas-exploration-controls.mjs';
export const ATLAS_RENDER_BUDGET=Object.freeze({
 nodesPerFrame:GRAPH_DATA_BUDGET.pointsPerFrame,
 edgesPerFrame:GRAPH_DATA_BUDGET.edgesPerFrame,
 edgeCandidatesPerFrame:GRAPH_DATA_BUDGET.edgeCandidatesPerFrame,
 canvasPixelsPerSurface:GRAPH_DATA_BUDGET.canvasPixelsPerSurface,
});

function windowByPosition(items,limit,sample){
 if(items.length<=limit)return items;
 const start=(Math.max(0,sample)*limit)%items.length;
 const selected=[];
 for(let i=0;i<limit;i++)selected.push(items[(start+Math.floor(i*items.length/limit))%items.length]);
 return selected;
}

export function boundedRenderPoints(points,{limit=ATLAS_RENDER_BUDGET.nodesPerFrame,sample=0,priorityIds=[]}={}){
 const safeLimit=Math.max(0,Math.min(ATLAS_RENDER_BUDGET.nodesPerFrame,Math.floor(limit)));
 const byId=new Map(points.map(point=>[point.node.id,point]));
 const priority=[];for(const id of priorityIds){const point=byId.get(id);if(point&&!priority.some(item=>item.node.id===id))priority.push(point)}
 const priorityIdsSet=new Set(priority.slice(0,safeLimit).map(point=>point.node.id));
 const remaining=points.filter(point=>!priorityIdsSet.has(point.node.id));
 const selected=[...priority.slice(0,safeLimit),...windowByPosition(remaining,Math.max(0,safeLimit-priority.length),sample)];
 return {points:selected,candidates:points.length,omitted:Math.max(0,points.length-selected.length)};
}

export function boundedRenderEdges(edges,{limit=ATLAS_RENDER_BUDGET.edgesPerFrame,sample=0,visibleIds=null,focusIds=[]}={}){
 const safeLimit=Math.max(0,Math.min(ATLAS_RENDER_BUDGET.edgesPerFrame,Math.floor(limit)));
 const sourceLimit=ATLAS_RENDER_BUDGET.edgeCandidatesPerFrame;
 const source=edges.length<=sourceLimit?edges:windowByPosition(edges,sourceLimit,sample);
 const eligible=source.filter(edge=>!visibleIds||visibleIds.has(edge.source)&&visibleIds.has(edge.target));
 const byId=new Set(focusIds.filter(id=>typeof id==='string'));
 const priority=eligible.filter(edge=>byId.has(edge.source)||byId.has(edge.target));
 const remaining=eligible.filter(edge=>!byId.has(edge.source)&&!byId.has(edge.target));
 const selected=[...priority.slice(0,safeLimit),...windowByPosition(remaining,Math.max(0,safeLimit-priority.length),sample)];
 return {edges:selected,candidates:eligible.length,sourceCandidates:edges.length,considered:source.length,omitted:Math.max(0,edges.length-selected.length)};
}

// Return an arrowhead in screen coordinates, clipped to the visible span
// between node surfaces. Direction comes only from the recorded source/target.
export function recordedEdgeArrow(edge,source,target,sourceRadius,targetRadius){
 if(!isDirectedStoredEdge(edge)||!source||!target||![source.x,source.y,target.x,target.y,sourceRadius,targetRadius].every(Number.isFinite))return null;
 const dx=target.x-source.x,dy=target.y-source.y,length=Math.hypot(dx,dy);
 const visible=length-Math.max(0,sourceRadius)-Math.max(0,targetRadius)-2;
 if(visible<5)return null;
 const ux=dx/length,uy=dy/length,arrowLength=Math.min(8.5,visible),halfWidth=Math.min(4.3,arrowLength*.52);
 const tipDistance=length-Math.max(0,targetRadius)-1;
 const tip={x:source.x+ux*tipDistance,y:source.y+uy*tipDistance};
 const base={x:tip.x-ux*arrowLength,y:tip.y-uy*arrowLength};
 return Object.freeze({tip:Object.freeze(tip),left:Object.freeze({x:base.x-uy*halfWidth,y:base.y+ux*halfWidth}),right:Object.freeze({x:base.x+uy*halfWidth,y:base.y-ux*halfWidth})});
}

export function canvasPixelRatio(width,height,devicePixelRatio=1){
 if(!Number.isFinite(width)||!Number.isFinite(height)||width<=0||height<=0)return 0;
 const requested=Number.isFinite(devicePixelRatio)&&devicePixelRatio>0?Math.min(devicePixelRatio,2):1;
 return Math.min(requested,Math.sqrt(ATLAS_RENDER_BUDGET.canvasPixelsPerSurface/(width*height)));
}
