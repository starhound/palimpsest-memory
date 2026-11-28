import React,{useEffect,useRef,useState} from 'react';
import {STATUS_GLOSSARY,viewRoute} from './workspace-navigation.mjs';
import {destinationMatches} from './command-destinations.mjs';
import {ContextHelpLinks} from './ContextHelpDialog.jsx';

export function useDismissibleMenus(){
 useEffect(()=>{let swallow=false;
  const close=event=>{for(const menu of document.querySelectorAll('details[data-workspace-menu][open]'))if(!menu.contains(event.target)){menu.open=false;menu.querySelector('summary')?.setAttribute('aria-expanded','false');swallow=true;event.preventDefault();event.stopPropagation()}};
  const click=event=>{if(swallow){event.preventDefault();event.stopPropagation();swallow=false}};
  const key=event=>{if(event.key!=='Escape')return;const menu=document.querySelector('details[data-workspace-menu][open]');if(menu){event.preventDefault();event.stopPropagation();menu.open=false;menu.querySelector('summary')?.focus()}};
  document.addEventListener('pointerdown',close,true);document.addEventListener('click',click,true);document.addEventListener('keydown',key);
  return()=>{document.removeEventListener('pointerdown',close,true);document.removeEventListener('click',click,true);document.removeEventListener('keydown',key)};
 },[]);
}
export function WorkspaceMenu({className,label,children}){
 const ref=useRef(null);
 return <details ref={ref} data-workspace-menu className={className} onToggle={event=>event.currentTarget.querySelector('summary')?.setAttribute('aria-expanded',String(event.currentTarget.open))}><summary aria-label={label} aria-expanded='false'>{className==='mobile-more'?'More':'Account'}</summary><div onClick={event=>{if(event.target.closest('button,a'))ref.current.open=false}}>{children}</div></details>;
}
export function CommandPalette({onClose,onNavigate}){
 const dialog=useRef(null),input=useRef(null),opener=useRef(document.activeElement),[query,setQuery]=useState(''),[active,setActive]=useState(0);
 const rows=destinationMatches(query),selected=rows[active],optionId=name=>'command-'+viewRoute(name).slice(2);
 useEffect(()=>{dialog.current.showModal();input.current.focus();return()=>{dialog.current?.close();if(opener.current?.isConnected)opener.current.focus()}},[]);
 useEffect(()=>{dialog.current?.querySelector('[role=option][aria-selected=true]')?.scrollIntoView({block:'nearest',behavior:'instant'})},[selected?.name]);
 function choose(name){if(name){onClose();onNavigate(name,{focusSearch:name==='Search'})}}
 return <dialog ref={dialog} className='workspace-command command-destinations' aria-labelledby='command-title' onCancel={event=>{event.preventDefault();onClose()}} onClick={event=>{if(event.target===event.currentTarget)onClose()}}><div>
  <header><h2 id='command-title'>Quick find</h2><button onClick={onClose} aria-label='Close quick find'>Close</button></header>
  <p>Find a destination using the task you want to do.</p>
  <label htmlFor='command-query'>Search destinations</label>
  <input ref={input} id='command-query' value={query} autoComplete='off' maxLength={160} aria-controls='command-results' aria-describedby='command-hint command-status' aria-activedescendant={selected?optionId(selected.name):undefined} role='combobox' aria-expanded='true' onChange={event=>{setQuery(event.target.value);setActive(0)}} onKeyDown={event=>{if(['ArrowDown','ArrowUp','Home','End'].includes(event.key)){event.preventDefault();setActive(index=>event.key==='Home'?0:event.key==='End'?Math.max(0,rows.length-1):(index+(event.key==='ArrowDown'?1:-1)+Math.max(1,rows.length))%Math.max(1,rows.length))}if(event.key==='Enter'){event.preventDefault();choose(selected?.name)}}}/>
  <p id='command-hint' className='command-hint'>Canonical destinations stay visible.</p>
  <div className='command-columns' aria-hidden='true'><span>Destination</span><span>Match</span><span>Shortcut</span></div>
  <ul id='command-results' role='listbox' aria-label='Workspace sections'>{rows.map(({name,reason},index)=><li key={name} id={optionId(name)} role='option' aria-selected={active===index} onClick={()=>choose(name)}><span>{name}</span><span className='command-match'>{reason}</span><span className='command-shortcut'>Enter to open</span></li>)}</ul>
  {!rows.length&&<p>No matching sections. Clear the filter to see all destinations.</p>}
  <p id='command-status' role='status' aria-live='polite'>{rows.length} sections available. Arrow keys to move; Enter to open. Escape to close.</p>
  <div className='command-actions'><button className='command-open' disabled={!selected} onClick={()=>choose(selected?.name)}>{selected?'Open '+selected.name:'No destination selected'}</button><button onClick={()=>{setQuery('');setActive(0);input.current?.focus()}}>Clear search</button></div>
 </div></dialog>;
}
export function HelpCenter({shortcut,onContextHelp=()=>{}}){
 const docs='https://github.com/starhound/palimpsest-memory/blob/main/docs/site/';
 return <section className='help-center' aria-label='Workspace help'><h2 id='help-find-your-way-around'>Find your way through memory</h2><p>Use Quick find{shortcut?' ('+shortcut+')':''} to choose a workspace section. In the dialog, use arrow keys and Enter, or click a section. Escape closes it and returns focus.</p><h3>Scope and evidence</h3><p>The namespace and workspace identify the scope of the current server credential. Copying this label does not switch access. Indexed source documents are evidence; they become durable memories only after an explicit review action authorized by the engine.</p><h3>Understand a status</h3><dl>{Object.entries(STATUS_GLOSSARY).map(([label,description])=><React.Fragment key={label}><dt>{label}</dt><dd>{description}</dd></React.Fragment>)}</dl><h3>Next steps</h3><p>If a read is unavailable, retry its section. For refused access, sign in through the configured engine login or ask your operator to check the reported capability. Engine sign-in and third-party source authorization are separate.</p><ContextHelpLinks onOpen={onContextHelp}/><nav aria-label='Product documentation'><a href={docs+'getting-started.md'} target='_blank' rel='noreferrer'>Getting started</a><a href={docs+'sources.md'} target='_blank' rel='noreferrer'>Connecting sources</a><a href={docs+'memory.md'} target='_blank' rel='noreferrer'>Memory and retrieval</a><a href={docs+'security.md'} target='_blank' rel='noreferrer'>Security and access</a></nav></section>;
}
export function DraftGuard({busy,onStay,onDiscard,onKeep,context='settings'}){
 const source=context==='source';
 const ref=useRef(null),opener=useRef(document.activeElement);
 useEffect(()=>{ref.current.showModal();return()=>{ref.current?.close();if(opener.current?.isConnected)opener.current.focus()}},[]);
 return <dialog ref={ref} className='workspace-command' aria-labelledby='draft-title' onCancel={event=>{event.preventDefault();onStay()}}><div><h2 id='draft-title'>{busy?(source?'Wait for the source settings result':'Wait for the settings result'):(source?'Unapplied source settings':'Unapplied settings drafts')}</h2><p>{busy?(source?'A source settings request is still running. Stay here until its outcome is known.':'A settings request is still running. Stay here until its outcome is known.'):(source?'Your source settings have not been applied. Stay to review them, or discard the draft before leaving.':'Your edits have not been applied. Choose whether to retain them for this browser session or discard them before leaving.')}</p><button autoFocus onClick={onStay}>{source?'Stay in source settings':'Stay in settings'}</button>{!busy&&<>{onKeep&&<button onClick={onKeep}>Keep drafts and leave</button>}<button onClick={onDiscard}>{source?'Discard source changes and leave':'Discard drafts and leave'}</button></>}</div></dialog>;
}
