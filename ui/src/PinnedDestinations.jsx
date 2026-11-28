import React,{useEffect,useMemo,useRef,useState} from 'react';
import { WORKSPACE_VIEWS } from './workspace-navigation.mjs';
import { MAX_PINNED_DESTINATIONS, normalizePinnedDestinations } from './pinned-destinations.mjs';
import './pinned-destinations.css';

const DISPLAY_NAME=name=>({'All memories':'Library','Brain map':'Memory space'}[name]||name);
const VIEW_BY_SLUG=new Map(WORKSPACE_VIEWS.map(([name,slug])=>[slug,name]));

export default function PinnedDestinations({pins,onPin,onUnpin,onMove,onReset}){
 const safePins=useMemo(()=>normalizePinnedDestinations(pins),[pins]);
 const available=useMemo(()=>WORKSPACE_VIEWS.filter(([,slug])=>!safePins.includes(slug)),[safePins]);
 const [adding,setAdding]=useState(false),[candidate,setCandidate]=useState(''),[announcement,setAnnouncement]=useState('');
 const addSelect=useRef(null),addButton=useRef(null),rowActions=useRef(new Map()),pendingFocus=useRef(null);
 const atLimit=safePins.length>=MAX_PINNED_DESTINATIONS;
 useEffect(()=>{if(available.length&&!available.some(([,slug])=>slug===candidate))setCandidate(available[0][1]);else if(!available.length)setCandidate('')},[available,candidate]);
 useEffect(()=>{if(!adding)return;requestAnimationFrame(()=>addSelect.current?.focus())},[adding]);
 useEffect(()=>{const target=pendingFocus.current;if(!target)return;pendingFocus.current=null;requestAnimationFrame(()=>{if(target==='add')addButton.current?.focus();else rowActions.current.get(target)?.focus()})},[safePins]);
 function move(slug,direction){
  const current=safePins.indexOf(slug),nextIndex=current+direction;
  if(current<0||nextIndex<0||nextIndex>=safePins.length)return;
  pendingFocus.current=slug;
  onMove(slug,direction);
  setAnnouncement(`${DISPLAY_NAME(VIEW_BY_SLUG.get(slug))} moved to ${nextIndex+1} of ${safePins.length}.`);
 }
 function unpin(slug){
  const index=safePins.indexOf(slug),next=safePins[index+1]||safePins[index-1];
  pendingFocus.current=next||'add';onUnpin(slug);
  setAnnouncement(`${DISPLAY_NAME(VIEW_BY_SLUG.get(slug))} unpinned. Current workspace view remains open.`);
 }
 function pin(){if(!candidate||atLimit)return;pendingFocus.current=candidate;onPin(candidate);setAdding(false);setAnnouncement(`${DISPLAY_NAME(VIEW_BY_SLUG.get(candidate))} pinned.`)}
 return <section id="pinned-destinations" className="pinned-destinations-page" aria-label="Manage pinned destinations">
  {atLimit&&<p className="pinned-limit-note" role="status">Six views are pinned. Unpin a view before adding another.</p>}
  <section className="pinned-destination-panel" aria-labelledby="pinned-this-session-heading">
   <h2 id="pinned-this-session-heading">Pinned this session · {safePins.length} / {MAX_PINNED_DESTINATIONS}</h2>
   {safePins.length?<ol className="pinned-destination-list">{safePins.map((slug,index)=>{
    const name=VIEW_BY_SLUG.get(slug);if(!name)return null;
    return <li key={slug} data-pinned-slug={slug}>
     <span className="pinned-destination-name">{DISPLAY_NAME(name)} · {index+1} of {safePins.length}</span>
     <div className="pinned-destination-actions">
      <button type="button" disabled={index===0} aria-label={`Move ${DISPLAY_NAME(name)} up`} onClick={()=>move(slug,-1)}>Move up</button>
      <button type="button" disabled={index===safePins.length-1} aria-label={`Move ${DISPLAY_NAME(name)} down`} onClick={()=>move(slug,1)}>Move down</button>
      <button type="button" ref={node=>{if(node)rowActions.current.set(slug,node);else rowActions.current.delete(slug)}} aria-label={`Unpin ${DISPLAY_NAME(name)}`} onClick={()=>unpin(slug)}>Unpin</button>
     </div>
    </li>;
   })}</ol>:<p className="pinned-empty">No destinations are pinned for this session.</p>}
  </section>
  <div className="pinned-destination-footer">
   <div className="pinned-destination-buttons">
    <button ref={addButton} type="button" className="pinned-another" disabled={atLimit||!available.length} aria-expanded={adding} onClick={()=>setAdding(value=>!value)}>{adding?'Cancel adding destination':'Pin another view'}</button>
    <button type="button" className="pinned-reset" disabled={!safePins.length} onClick={()=>{onReset();setAnnouncement('All pinned destinations were reset.')}}>Reset pins</button>
   </div>
   {adding&&<div className="pinned-add-panel"><label htmlFor="pinned-destination-select">Choose a workspace destination<select ref={addSelect} id="pinned-destination-select" value={candidate} onChange={event=>setCandidate(event.target.value)}>{available.map(([name,slug])=><option key={slug} value={slug}>{name}</option>)}</select></label><button type="button" className="pinned-add-confirm" disabled={!candidate} onClick={pin}>Add pinned destination</button></div>}
   <p className="pinned-session-note">This browser session · resets at sign-out</p>
  </div>
  <span className="sr-only" role="status" aria-live="polite">{announcement}</span>
 </section>;
}
