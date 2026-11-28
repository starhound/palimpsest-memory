import React from 'react';
import {citationTargetFromPassage,passageAnchorId,reportedLocation} from './knowledge-reader.mjs';

const display=(value,fallback='Not reported')=>value===null||value===undefined||value===''?fallback:String(value);

export default function KnowledgePassage({item,onCopyCitation,onCopyPassage,onOpenCitation,onPropose,canPropose=false,active=false,headingRef}){
 const citation=item?.citation&&typeof item.citation==='object'?item.citation:{},target=citationTargetFromPassage(item),chunkId=item?.chunk_id||item?.passage_id||item?.id,anchor=passageAnchorId(chunkId),location=reportedLocation(citation),revisionId=item?.revision_id||citation.revision_id;
 return <article className={`passage-card ${active?'passage-card-active':''}`} id={anchor||undefined} data-passage-anchor={chunkId||undefined} data-passage-active={String(active)} aria-current={active?'location':undefined}>
  <h4 ref={headingRef} id={anchor?`${anchor}-heading`:undefined} tabIndex="-1">{Number.isSafeInteger(citation.chunk)?`Passage ${citation.chunk+1}`:'Indexed passage'}{active&&<span className="passage-current-label"> · Cited passage</span>}</h4>
  <div className="tags"><span className="badge">{display(item?.source_kind||item?.provider,'Source')}</span><span className="badge">{revisionId?`Indexed revision ID ${revisionId}`:'Indexed revision ID unavailable'}</span></div>
  <p>{display(item?.content||item?.text,'No passage text was returned.')}</p>
  <small>{[citation.title||citation.document||citation.path||citation.file_path,location].filter(Boolean).join(' · ')||'Citation location unavailable'}</small>
  <div className="passage-actions">{target&&<><button type="button" onClick={()=>onCopyCitation?.(item)}>Copy citation</button><button type="button" onClick={()=>onOpenCitation?.(item)}>Open exact indexed passage</button></>}{typeof (item?.content??item?.text)==='string'&&<button type="button" onClick={()=>onCopyPassage?.(item)}>Copy passage ({String(item.content??item.text).length.toLocaleString()} characters)</button>}{onPropose&&<button className="passage-propose" disabled={!canPropose} onClick={onPropose}>Propose memory for review</button>}</div>
  {!target&&<p className="muted small">This result lacks the exact engine IDs, revision ID, or chunk digest needed for a safe citation link.</p>}
  {onPropose&&!canPropose&&<p className="muted small">Submitting a proposal requires the separately authorized review capability.</p>}
 </article>;
}
