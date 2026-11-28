// View-only projection of an admitted bounded sample, never another retrieval.
export function viewportGraph(graph, view, width, selected=null) {
 const visible=graph.nodes.filter(n=>{const x=500+view.x+(n.x-500)*view.scale,y=350+view.y+(n.y-350)*view.scale;return x>=-64&&x<=1064&&y>=-64&&y<=764});
 const low=view.scale<.8, cell=Math.max(100,96000/width), bins=new Map(), nodes=[], clusters=[];
 for(const n of visible){
  if(!low||n.id===selected){nodes.push(n);continue}
  const x=500+view.x+(n.x-500)*view.scale,y=350+view.y+(n.y-350)*view.scale;
  const key=JSON.stringify([n.type,Math.floor(x/cell),Math.floor(y/cell)]);
  if(!bins.has(key))bins.set(key,[]);bins.get(key).push(n);
 }
 for(const [id,members] of bins){
  if(members.length===1){nodes.push(members[0]);continue}
  clusters.push({id,type:members[0].type,memberIds:members.map(n=>n.id).sort(),x:members.reduce((s,n)=>s+n.x,0)/members.length,y:members.reduce((s,n)=>s+n.y,0)/members.length});
 }
 const ids=new Set(nodes.map(n=>n.id));
 const edges=graph.edges.filter(e=>ids.has(e.source)&&ids.has(e.target));
 return {nodes,edges,clusters,culled:graph.nodes.length-visible.length,aggregated:visible.length-nodes.length,omittedEdges:graph.edges.length-edges.length,labels:!low&&width>=600,exhaustive:false};
}
