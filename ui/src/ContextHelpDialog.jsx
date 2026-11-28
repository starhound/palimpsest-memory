import React,{useEffect,useRef} from 'react';
import { resolveContextHelp, contextHelpKeys, contextHelpTopic } from './context-help.mjs';
import './context-help.css';

export default function ContextHelpDialog({topicKey,onClose}){
 const dialog=useRef(null),returnFocus=useRef(null),topic=resolveContextHelp(topicKey);
 useEffect(()=>{
  const node=dialog.current;if(!node)return;
  if(!node.open){returnFocus.current=document.activeElement;node.showModal();requestAnimationFrame(()=>node.querySelector('.context-help-return')?.focus())}
  return()=>{if(node.open)node.close();requestAnimationFrame(()=>{if(returnFocus.current?.isConnected)returnFocus.current.focus()})};
 },[topicKey]);
 if(!topic)return null;
 return <dialog ref={dialog} className="context-help-dialog" aria-labelledby="context-help-title" aria-describedby="context-help-status" onCancel={event=>{event.preventDefault();onClose()}} onClose={onClose} onClick={event=>{if(event.target===dialog.current)onClose()}}>
  <div className="context-help-content">
   <header><div><p className="context-help-eyebrow">CONTEXTUAL HELP</p><h2 id="context-help-title">Help for this state</h2><p>Close help to return to the exact task you were viewing.</p></div><button type="button" className="context-help-close" aria-label="Close contextual help" onClick={onClose}>Close</button></header>
   <section className="context-help-observed" aria-labelledby="context-help-observed-heading"><h3 id="context-help-observed-heading">Current task</h3><p>{topic.task}</p><p id="context-help-status">{topic.status}</p></section>
   <section className="context-help-topic" aria-labelledby={topic.sectionId}>
    <p className="context-help-label">HELP TOPIC</p><h3 id={topic.sectionId}>{topic.title}</h3><p>{topic.explanation}</p>
    <h4>Suggested steps</h4><div className="context-help-table-scroll"><table className="context-help-step-table"><thead><tr><th scope="col">Step</th><th scope="col">Explanation</th><th scope="col">Action</th></tr></thead><tbody>{topic.steps.map(row=><tr key={row.step}><th scope="row" data-label="Step">{row.step}</th><td data-label="Explanation">{row.explanation}</td><td data-label="Action">{row.action.type==='guide'?<a href={topic.publicGuide} target="_blank" rel="noreferrer">{row.action.label}</a>:<button type="button" onClick={onClose}>{row.action.label}</button>}</td></tr>)}</tbody></table></div>
   </section>
   {topic.usedFallback&&<p className="context-help-fallback" role="status">The specific documentation anchor is unavailable; the closest supported guide section is linked instead.</p>}
   <footer><button type="button" className="context-help-return" onClick={onClose}>{topic.returnAction}</button><a href={topic.publicGuide} target="_blank" rel="noreferrer">Open public guide</a></footer>
   <p className="context-help-boundary">This guidance is read-only. It does not reload, apply, approve, register, or change access.</p>
  </div>
 </dialog>;
}

export function ContextHelpLinks({onOpen}){
 return <section className="help-context-topics" aria-labelledby="help-context-topics-heading"><h3 id="help-context-topics-heading">Common situations</h3><ul>{contextHelpKeys().map(key=>{const topic=contextHelpTopic(key);return <li key={key}><button type="button" onClick={()=>onOpen(key)}>{topic.title}</button><p>{topic.explanation}</p></li>})}</ul></section>;
}
