import React from 'react';

export default function AtlasTypeLegend({data,palette='default'}){
 const known=Boolean(data.knowledge),partial=data.knowledge?.truncated===true;
 const entities=data.nodes.filter(n=>n.type==='entity').length;
 const repositories=data.nodes.filter(n=>n.type==='repository').length;
 const documents=data.nodes.filter(n=>n.type==='document').length;
 return <div className="whole-type-legend" aria-label="Knowledge point types">
  <span><i className="knowledge-marker marker-memory" data-palette={palette} aria-hidden="true">{palette==='default'&&<img src="/local_ui_assets/map/memory-marker.svg" alt=""/>}<b>M</b></i>{data.memories} {data.complete?'stored memories':'loaded memory points'}</span>
  <span><i className="knowledge-marker marker-entity" data-palette={palette} aria-hidden="true"><b>E</b></i>{entities} entities</span>
  <span><i className="knowledge-marker marker-repository" aria-hidden="true"><img src="/local_ui_assets/map/repository-marker.svg" alt=""/><b>R</b></i>{known?`${repositories} ${partial?'returned repositories':'repository points'}`:'Repositories not loaded'}</span>
  <span><i className="knowledge-marker marker-document" aria-hidden="true"><b>D</b></i>{known?`${documents} ${partial?'returned documents':'document points'}`:'Documents not loaded'}</span>
 </div>;
}
