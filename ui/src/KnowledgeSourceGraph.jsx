import React from 'react';
import KnowledgePassage from './KnowledgePassage.jsx';

const rows=value=>Array.isArray(value)?value:[];
const display=(value,fallback='Not reported')=>value===null||value===undefined||value===''?fallback:String(value);

export default function KnowledgeSourceGraph({graph,selectedNode,onSelect,onOpenDocument,onOpenSource,onCopyCitation,onCopyPassage,onOpenCitation}){
 const nodes=rows(graph?.nodes),byId=new Map(nodes.map(node=>[node.id,node]));
 return <section className="panel source-graph-panel" aria-label="Authorized source graph">
  <div className="panel-heading"><div><h2>Source graph</h2><p className="muted small">Only source and document points returned for the current identity are shown.</p></div><span className="badge">{nodes.length} nodes returned</span></div>
  <p className="source-graph-semantics"><strong>Recorded relations:</strong> “contains” connects an indexed source to one of its documents. “supports” records an active approved memory’s source evidence. These edges do not represent proposals or semantic similarity.</p>
  {!nodes.length?<p className="muted small">No authorized source or document graph points were returned.</p>:<div className="source-graph-nodes">{nodes.map((node,index)=><button type="button" key={node.id||index} className={selectedNode?.id===node.id?'selected':''} aria-pressed={selectedNode?.id===node.id} onClick={()=>onSelect?.(node)}><span aria-hidden="true">{node.type==='document'?'▤':node.type==='memory'?'●':'◈'}</span><b>{display(node.label||node.path,node.type)}</b><small>{node.type} · exact ID {display(node.id)}{node.revision_id?` · indexed revision ID ${node.revision_id}`:''}</small></button>)}</div>}
  {rows(graph?.edges).length>0&&<div className="source-graph-edges"><h3>Recorded relationships</h3><ul>{graph.edges.map((edge,index)=>{const from=byId.get(edge.source),to=byId.get(edge.target);return <li key={edge.id||`${edge.source}:${edge.target}:${edge.type}:${index}`}><span>{display(from?.label||from?.path||edge.source)}</span><b>— {display(edge.type,'recorded relation')} →</b><span>{display(to?.label||to?.path||edge.target)}</span></li>})}</ul></div>}
  {selectedNode&&<article className="source-graph-inspector" aria-live="polite"><div className="panel-heading"><div><p className="eyebrow">SOURCE GRAPH INSPECTOR · {display(selectedNode.type)}</p><h3>{display(selectedNode.label||selectedNode.path)}</h3></div></div><dl className="source-facts"><dt>Exact authorized node</dt><dd><code>{display(selectedNode.id)}</code></dd>{selectedNode.source_id&&<><dt>Source ID</dt><dd><code>{selectedNode.source_id}</code></dd></>}{selectedNode.document_id&&<><dt>Document ID</dt><dd><code>{selectedNode.document_id}</code></dd></>}{selectedNode.revision_id&&<><dt>Indexed revision ID</dt><dd><code>{selectedNode.revision_id}</code></dd></>}</dl>
   {selectedNode.state==='loading'&&<p role="status">Loading this exact authorized graph node…</p>}
   {selectedNode.state==='unavailable'&&<p role="status">This exact graph node is no longer available in the current authorized view.</p>}
   {selectedNode.state==='superseded'&&<p role="status">The selected graph point now refers to a different indexed revision. No similar document was selected.</p>}
   {selectedNode.detail&&<><p>{display(selectedNode.detail.title||selectedNode.detail.path)}</p><p className="muted small">Indexed revision ID: <code>{display(selectedNode.detail.revision_id)}</code>. Location labels below appear only when the parser returned them.</p>{rows(selectedNode.detail.chunks).map(chunk=><KnowledgePassage key={chunk.chunk_id} item={{...chunk,source_id:selectedNode.source_id,document_id:selectedNode.document_id,revision_id:chunk.revision_id,citation:{...chunk.citation,source_id:selectedNode.source_id,document_id:selectedNode.document_id,revision_id:chunk.revision_id,content_hash:chunk.content_hash}}} onCopyCitation={onCopyCitation} onCopyPassage={onCopyPassage} onOpenCitation={onOpenCitation}/>)}</>}
   {selectedNode.type==='document'&&<button type="button" onClick={()=>onOpenDocument?.(selectedNode)}>Open this exact indexed document</button>}
   {selectedNode.type==='source'&&<button type="button" onClick={()=>onOpenSource?.(selectedNode)}>Open this exact source</button>}
  </article>}
 </section>;
}
