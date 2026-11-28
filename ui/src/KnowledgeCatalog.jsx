import React from 'react';
import {providerBrand} from './provider-brand-assets.mjs';

const CATALOG = [
 {id:'google_drive',name:'Google Drive',description:'Google Docs, PDFs and files from selected folders.',connect:'Continue with Google'},
 {id:'onedrive',name:'Microsoft OneDrive',description:'Selected documents with source access preserved.',connect:'Continue with Microsoft'},
 {id:'local',name:'Upload documents',description:'Add PDF, DOCX, Markdown or text files.',connect:'Choose files'},
 {id:'github',name:'GitHub',description:'Code, README files and docs from selected repositories.',connect:'Continue with GitHub'},
 {id:'gitlab',name:'GitLab',description:'Track selected projects and branches, including approved self-hosted instances.',connect:'Continue with GitLab'},
 {id:'local_git',name:'Local repository',description:'Use an operator-approved local repository alias.',connect:'Choose server alias'},
];

export function KnowledgeSummary({status,sources,proposalCount}){
 const repositories=sources.filter(s=>['github','gitlab','local_git'].includes(s.provider)).length;
 return <div className="knowledge-summary" aria-label="Knowledge inventory">
  <Summary label="Indexed documents" value={status?.documents} note="Selected, authorized sources"/>
  <Summary label="Tracked repositories" value={repositories} note="Selected repository sources"/>
  <Summary label="Memory proposals" value={proposalCount} note="Returned for review before saving"/>
 </div>;
}
function Summary({label,value,note}){return <div className="knowledge-summary-card"><span>{label}</span><strong>{Number.isFinite(value)?value:'—'}</strong><small>{note}</small></div>}

function accountRefreshError(code){if(code==='provider_access_lost')return 'The last refresh reported that provider access was lost.';if(code==='provider_unavailable')return 'The last refresh reported that the provider was unavailable; the failure may be temporary.';if(code==='source_changed_during_access_check')return 'The source changed during an access check; reload its current status.';return code?`The engine reported refresh status ${code}.`:'No refresh error was reported.'}
function bindingRevisionLabel(revision){if(typeof revision==='string'&&revision.trim())return revision;if(revision&&typeof revision==='object'&&revision.status==='verified_commit'&&typeof revision.value==='string'&&/^(?:[a-f0-9]{40}|[a-f0-9]{64})$/i.test(revision.value))return revision.value;return 'Not publicly reported'}
function AccountHealth({account,bindings,sources}){
 const linked=bindings.filter(binding=>binding.account_id===account.account_id);
 const needsReconnect=['reauth_required','access_lost','reauthorization_required'].includes(account.state)||linked.some(binding=>binding.last_error==='provider_access_lost');
 return <details className="provider-account-health"><summary>{account.state==='connected'?'Account details':`Account needs attention · ${account.state||'state not reported'}`}</summary>
  <AccountIdentity account={account}/>
  {needsReconnect&&<p className="authorization-warning" role="status">The engine reports that this account or one of its sources needs attention. {account.reason||'Review the status below before reconnecting.'}</p>}
  <p>{linked.length?`${linked.length} attached source${linked.length===1?'':'s'} use this account.`:'No attached sources were reported for this account.'}</p>
  {linked.length>0&&<ul className="provider-bound-sources">{linked.map(binding=>{const source=sources.find(item=>String(item.id??item.source_id)===String(binding.source_id));const label=source?.display_name||source?.label||source?.name||'Authorized source label unavailable';return <li key={binding.binding_id||binding.source_id}><strong>{label}</strong><span>Last indexed revision: {bindingRevisionLabel(binding.indexed_revision)}</span><span>Last successful index: {binding.last_success||'Not reported'}</span>{binding.last_error&&<span>{accountRefreshError(binding.last_error)}</span>}</li>})}</ul>}
  {needsReconnect&&<p className="muted small">Reauthorization updates the provider connection only. It does not attach a source, expand its selected scope, or start indexing. The last indexed revision above remains the last confirmed revision.</p>}
 </details>;
}

export function ProviderCatalog({providers,accounts,bindings=[],sources,connecting,canManage=false,adminProvisioned=false,providersLoading=false,providersLoaded=false,busy=false,onRetry,onChoose}){
 return <section className="knowledge-catalog" aria-label={connecting?'Choose a source provider':'Provider accounts'}>
  <h2 className="visually-hidden">Provider accounts</h2>
  {CATALOG.map(item=>{
   const row=providers.find(p=>p.provider===item.id);
   const providerAccounts=accounts.filter(a=>a.provider===item.id);
   const selectedSources=sources.filter(s=>s.provider===item.id);
   const connected=providerAccounts.some(a=>a.state==='connected');
   const state=item.id==='local'?(selectedSources.length?`${selectedSources.length} local sources`:'No uploads yet'):connected?`Connected · ${selectedSources.length} selected sources`:row?.capabilities?.can_authorize===true?'Ready to connect':row?.authorization_method==='rclone-browser-helper'?'Local helper unavailable':row?.state==='setup_required'?'Setup required':row?'Not connected':'Unavailable in this engine';
   const canAuthorize=row?.capabilities?.can_authorize===true;
   const canConfigure=row?.capabilities?.can_configure===true;
   const canSelect=providerAccounts.some(account=>account.capabilities?.can_select===true||account.capabilities?.can_browse===true||(account.selections||[]).length>0);
   const action=item.id==='local'?'Choose files':item.id==='local_git'?'View local repository setup':connected?(canSelect?'Select sources':'View connected account'):!canManage&&adminProvisioned?'Unlock source management':!row?(providersLoading?'Checking provider status':providersLoaded?'Retry provider status':'Check provider status'):canAuthorize&&row.authorization_method==='rclone-browser-helper'?'Connect with local helper':!canAuthorize&&row?.authorization_method==='rclone-browser-helper'?'Check local helper':canAuthorize?'Connect account':canConfigure?'Set up connection':'View setup status';
   const brand=providerBrand(item.id);
   return <article className="knowledge-source-card" key={item.id} data-provider={item.id}>
    <div className="knowledge-source-identity">{brand&&<img src={brand.src} alt="" width="24" height="24"/>}<h3>{item.name}</h3></div>
    <p>{item.description}</p><small>{state}</small>
    {providerAccounts.map(account=><AccountHealth key={account.account_id} account={account} bindings={bindings} sources={sources}/>)}
    <button className="knowledge-text-action" disabled={busy||(!row&&providersLoading&&item.id!=='local')} onClick={()=>row||item.id==='local'?onChoose(item,row):onRetry?.()} aria-label={`${action}: ${item.name}`}>{action} <span aria-hidden="true">→</span></button>
    {connected&&canAuthorize&&<button className="knowledge-text-action" disabled={busy} onClick={()=>onChoose(item,row,'authorize')} aria-label={`Connect another account or reconnect: ${item.name}`}>Connect another account or reconnect <span aria-hidden="true">→</span></button>}
    {connected&&canConfigure&&<button className="knowledge-text-action" disabled={busy} onClick={()=>onChoose(item,row,'configure')} aria-label={`Update connection setup: ${item.name}`}>Update connection setup <span aria-hidden="true">→</span></button>}
   </article>;
  })}
 </section>;
}

const PROVIDER_NAMES={google_drive:'Google Drive',onedrive:'OneDrive',github:'GitHub',gitlab:'GitLab'};
function grantDescription(provider,scopes){
 if(provider==='google_drive'&&scopes.includes('https://www.googleapis.com/auth/drive.readonly'))return 'Read access to Google Drive files and metadata.';
 if(provider==='onedrive'&&scopes.includes('Files.Read'))return `Read access to OneDrive files${scopes.includes('offline_access')?'; Microsoft also requests offline_access':''}.`;
 if(provider==='github'&&scopes.includes('repo'))return 'GitHub reports the repo permission; that permission can include repository write access.';
 if(provider==='gitlab'&&scopes.some(scope=>['api','write_repository'].includes(scope)))return 'GitLab reports broad API and repository-write permissions. Palimpsest uses read-only repository requests.';
 return scopes.length?`Reported provider permissions: ${scopes.join(', ')}.`:'The engine did not report the granted permissions.';
}
export function ProviderGrant({provider,scopes,label='Provider grant'}){
 const names=Array.isArray(scopes)?scopes:[];
 return <p className="provider-grant"><strong>{label}</strong> {grantDescription(provider,names)}{names.length>0&&<> <span className="muted small">Reported permission names: {names.join(', ')}</span></>}</p>;
}
export function AccountIdentity({account}){
 if(!account)return null;
 const provider=PROVIDER_NAMES[account.provider]||account.provider||'Provider';
 const verified=account.identity?.state==='verified'&&typeof account.identity?.label==='string'&&account.identity.label.trim();
 return <p className="account-identity" title={verified?account.identity.label:undefined} aria-label={verified?`${provider} account ${account.identity.label}`:`${provider} account identity unavailable`}><span>{provider} account:</span> <strong className={verified?'account-identity-value':'account-identity-unavailable'}>{verified?account.identity.label:'Identity unavailable from the provider'}</strong></p>;
}

export function ConnectionReview({account,selection,shareWithWorkspace,workspace}){
 if(!account)return null;
 const scopes=Array.isArray(account.scopes)?account.scopes:[];
 return <section className="connection-review" aria-label="Indexing scope review">
  <h3>Review this indexing scope</h3>
  <AccountIdentity account={account}/>
  <ProviderGrant provider={account.provider} scopes={scopes}/>
  <p><strong>Selected content</strong> {selection||'No file or folder selected yet.'}</p>
  <p className="muted small">Selecting files does not narrow the provider grant. Indexed evidence stays source evidence; it becomes a durable memory only after an individual proposal is explicitly approved.</p>
  <p className="muted small">Source access: {shareWithWorkspace&&workspace?`shared with workspace ${workspace}`:'private to the current identity'}.</p>
 </section>;
}

export function SourceActivity({sources,onInspect,onReview}){
 return <section className="knowledge-activity"><h2>Source activity</h2><p>Keep indexing state and memory review state separate.</p>
  {sources.length?sources.slice(0,3).map((s,i)=><div className="knowledge-activity-row" key={s.id||s.source_id||i}><button className="knowledge-text-action" onClick={()=>onInspect(String(s.id??s.source_id))}>{s.display_name||s.label||s.name||s.provider}</button><span>{s.freshness?.state||s.job_state||s.state||'State not reported'}</span></div>):<div className="knowledge-activity-row"><span>Selected sources</span><span>No sources connected yet</span></div>}
  <div className="knowledge-activity-row"><span>Memory formation</span><button className="knowledge-text-action" onClick={onReview}>Review required for every proposal <span aria-hidden="true">→</span></button></div>
  <small>Source and memory access follow the people authorized to read the original material.</small>
 </section>;
}

export function ConnectionPolicy({scope}){return <section className="knowledge-activity"><h2>You stay in control</h2><p>Selected sources stay private unless you confirm workspace sharing. Indexing never approves memories.</p><div className="knowledge-activity-row"><span>Destination</span><span>{scope?.namespace} / {scope?.workspace}</span></div><div className="knowledge-activity-row"><span>Document-derived memories</span><span>Suggest for review before saving</span></div><small>Provider authorization can allow more access than your selected content. Only explicitly selected sources enter this index.</small></section>}
