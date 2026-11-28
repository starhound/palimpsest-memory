import {viewNames} from './workspace-navigation.mjs';

// Task language only: each key is a canonical, allowlisted workspace destination.
// Keep this list in sync with docs/quick-find-tasks.md.
export const TASK_SYNONYMS = Object.freeze(Object.fromEntries(Object.entries({
 Overview: ['dashboard','summary','workspace'],
 'All memories': ['library','memory','stored memories','records'],
 Search: ['find','recall','evidence','questions'],
 'Brain map': ['sphere','atlas','graph','memory space','connections'],
 'Review inbox': ['approvals','proposals','suggestions'],
 Projects: ['repository','repositories','repos','code','symbols','callers'],
 Integrations: ['documents','docs','sources','connect','providers','accounts','drive','onedrive','github','gitlab','uploads'],
 Lifecycle: ['history','aging','maintenance'],
 System: ['diagnostics','health','runtime','engine'],
 Settings: ['configuration','preferences','administration','system settings'],
 Help: ['guidance','documentation','support'],
}).map(([name,terms])=>[name,Object.freeze(terms)])));

export function destinationMatches(query){
 const term=String(query??'').trim().replace(/\s+/g,' ').toLowerCase();
 const ordered=['Search',...viewNames.filter(name=>name!=='Search')];
 return ordered.flatMap((name,index)=>{
  const canonical=name.toLowerCase();
  if(!term||canonical.includes(term))return [{name,reason:term?'Destination name':'Workspace destination',rank:canonical===term?0:1,index}];
  const aliases=TASK_SYNONYMS[name]||[];
  const alias=aliases.find(value=>value===term)||aliases.find(value=>value.includes(term));
  return alias?[{name,reason:'Matches task: '+alias,rank:alias===term?2:3,index}]:[];
 }).sort((a,b)=>a.rank-b.rank||a.index-b.index).map(({name,reason})=>({name,reason}));
}
