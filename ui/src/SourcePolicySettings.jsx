import React,{useCallback,useEffect,useRef,useState}from'react';
import ConfirmDialog from './ConfirmDialog.jsx';
import {normalizeSourcePolicy,parsePolicyLines,sourcePolicyEqual,SOURCE_POLICY_LIMITS,validatePolicyApply,validatePolicyPreview}from'./source-policy-ui.mjs';
import './source-policy-settings.css';

const policyText=values=>Array.isArray(values)?values.join('\n'):'';
const formatRevision=(value,provider)=>['local_git','github','gitlab'].includes(provider)&&typeof value==='string'&&/^(?:[0-9a-f]{40}|[0-9a-f]{64})$/i.test(value)?value.toLowerCase():'Not publicly reported';
const shownCount=value=>Number.isSafeInteger(value)&&value>=0?String(value):'Not reported';

export default function SourcePolicySettings({api,sourceId,binding,generation,canManage=false,scopeKey='',onDraftStateChange,onApplied}){
 const initial=normalizeSourcePolicy(binding?.effective_policy);
 const [effectivePolicy,setEffectivePolicy]=useState(initial),[includeText,setIncludeText]=useState(policyText(initial?.include_prefixes)),[excludeText,setExcludeText]=useState(policyText(initial?.exclude_patterns));
 const [preview,setPreview]=useState(null),[busy,setBusy]=useState(false),[confirming,setConfirming]=useState(false),[error,setError]=useState(''),[notice,setNotice]=useState(''),[clock,setClock]=useState(Date.now());
 const requestEpoch=useRef(0),applyReceiptRef=useRef(null),contextRef=useRef({sourceId,scopeKey,generation});contextRef.current={sourceId,scopeKey,generation};
 const include=parsePolicyLines(includeText),exclude=parsePolicyLines(excludeText);
 const proposedPolicy=include.error||exclude.error?null:normalizeSourcePolicy({version:1,include_prefixes:include.items,exclude_patterns:exclude.items});
 const dirty=Boolean(effectivePolicy)&&(includeText!==policyText(effectivePolicy.include_prefixes)||excludeText!==policyText(effectivePolicy.exclude_patterns));
 const canEdit=canManage&&binding?.capabilities?.can_update_policy===true&&Boolean(effectivePolicy)&&Number.isSafeInteger(generation)&&generation>=0;
 const discard=useCallback(()=>{const current=normalizeSourcePolicy(binding?.effective_policy);setEffectivePolicy(current);setIncludeText(policyText(current?.include_prefixes));setExcludeText(policyText(current?.exclude_patterns));setPreview(null);setConfirming(false);setError('');setNotice('')},[binding?.effective_policy]);

 useEffect(()=>{
  requestEpoch.current++;
  const current=normalizeSourcePolicy(binding?.effective_policy);
  const receipt=applyReceiptRef.current,preserveReceipt=Boolean(receipt&&receipt.sourceId===sourceId&&receipt.scopeKey===scopeKey&&receipt.generation===generation&&sourcePolicyEqual(receipt.policy,current));
  setEffectivePolicy(current);setIncludeText(policyText(current?.include_prefixes));setExcludeText(policyText(current?.exclude_patterns));setPreview(null);setConfirming(false);setBusy(false);setError('');setNotice(preserveReceipt?receipt.notice:'');if(preserveReceipt)applyReceiptRef.current=null;
 },[sourceId,scopeKey,generation,binding?.effective_policy]);
 useEffect(()=>{onDraftStateChange?.({dirty,busy:dirty&&busy,discard})},[dirty,busy,discard,onDraftStateChange]);
 useEffect(()=>()=>onDraftStateChange?.({dirty:false,busy:false}),[onDraftStateChange]);
 useEffect(()=>{const timer=window.setInterval(()=>setClock(Date.now()),10000);return()=>window.clearInterval(timer)},[]);
 useEffect(()=>{const clear=()=>{requestEpoch.current++;setPreview(null);setConfirming(false);setBusy(false);setError('');setNotice('');const current=normalizeSourcePolicy(binding?.effective_policy);setEffectivePolicy(current);setIncludeText(policyText(current?.include_prefixes));setExcludeText(policyText(current?.exclude_patterns));onDraftStateChange?.({dirty:false,busy:false,discard:null})};window.addEventListener('palimpsest:session-ended',clear);return()=>window.removeEventListener('palimpsest:session-ended',clear)},[binding?.effective_policy,onDraftStateChange]);

 const parsedError=include.error||exclude.error;
 const hasPreview=Boolean(preview&&preview.source_id===sourceId&&preview.scopeKey===scopeKey&&preview.generation===generation&&sourcePolicyEqual(preview.proposed_policy,proposedPolicy)&&clock-preview.createdAt<=SOURCE_POLICY_LIMITS.previewLifetimeMs);
 function edit(setter,value){requestEpoch.current++;setPreview(null);setConfirming(false);setError('');setNotice('');setter(value)}
 async function requestPreview(){
  if(!canEdit||!dirty||!proposedPolicy||parsedError||busy)return;
  const context={sourceId,scopeKey,generation},epoch=++requestEpoch.current;
  setBusy(true);setPreview(null);setConfirming(false);setError('');setNotice('');
  try{
   const response=await api('knowledge',{operation:'source_policy_preview',args:{source_id:sourceId,proposed_policy:proposedPolicy}});
   if(epoch!==requestEpoch.current||contextRef.current.sourceId!==context.sourceId||contextRef.current.scopeKey!==context.scopeKey||contextRef.current.generation!==context.generation)return;
   const validated=validatePolicyPreview(response,{sourceId,generation,currentPolicy:effectivePolicy,proposedPolicy});
   if(!validated){setError('The policy preview did not return a complete, matching source review. No policy change was sent. Reload this source and preview again.');return}
   setPreview({...validated,createdAt:Date.now(),createdAtISO:new Date().toISOString(),scopeKey});
  }catch(requestError){if(epoch===requestEpoch.current)setError(`Policy preview could not be confirmed: ${requestError.message||'review unavailable'}. No policy change was sent.`)}
  finally{if(epoch===requestEpoch.current)setBusy(false)}
 }
 async function applyPreview(){
  if(!canEdit||busy||!hasPreview||!dirty||!proposedPolicy)return;
  const reviewed=preview,context={sourceId,scopeKey,generation},epoch=++requestEpoch.current;
  if(reviewed.source_id!==sourceId||reviewed.generation!==generation){setPreview(null);setConfirming(false);setError('This review no longer matches the selected source generation. Preview the policy again.');return}
  setBusy(true);setError('');setNotice('');
  try{
   const response=await api('knowledge',{operation:'source_policy_apply',args:{source_id:sourceId,expected_generation:generation,preview_sha256:reviewed.preview_sha256,proposed_policy:reviewed.proposed_policy}});
   if(epoch!==requestEpoch.current||contextRef.current.sourceId!==context.sourceId||contextRef.current.scopeKey!==context.scopeKey||contextRef.current.generation!==context.generation)return;
   const result=validatePolicyApply(response,{sourceId,expectedGeneration:generation,proposedPolicy:reviewed.proposed_policy});
   if(!result){setPreview(null);setConfirming(false);setError(`The save response could not be confirmed for source ${sourceId}. Check the source policy before reviewing or saving again.`);return}
   setConfirming(false);setPreview(null);setEffectivePolicy(result.effective_policy);setIncludeText(policyText(result.effective_policy.include_prefixes));setExcludeText(policyText(result.effective_policy.exclude_patterns));
   const withdrawn=shownCount(result.readable_withdrawn_count);
   const reconciliation=result.full_reconciliation_required?' A full source reconciliation is required on the next authorized refresh.':'';
   const receiptNotice=result.applied?`Indexing policy for source ${sourceId} was saved. ${withdrawn} readable documents were withdrawn. No refresh or proposal was started.${reconciliation}`:`No policy change was needed for source ${sourceId}. The effective policy matches the reviewed proposal. No refresh or proposal was started.${reconciliation}`;
   applyReceiptRef.current={sourceId,scopeKey,generation:result.generation,policy:result.effective_policy,notice:receiptNotice};
   setNotice(receiptNotice);
   onDraftStateChange?.({dirty:false,busy:false,discard:null});
   await onApplied?.(result);
   if(contextRef.current.sourceId===context.sourceId&&contextRef.current.scopeKey===context.scopeKey)setNotice(receiptNotice);
  }catch(requestError){if(epoch===requestEpoch.current){setPreview(null);setConfirming(false);setError(`The policy save response could not be confirmed for source ${sourceId}. Check its current policy before retrying.`)}}
  finally{if(epoch===requestEpoch.current)setBusy(false)}
 }
 const impact=hasPreview?preview.impact:null;
 const timing=impact?.reconciliation_timing;
 const nextRefresh=timing?.mode==='scheduled'&&timing.next_due?`Scheduled for ${new Intl.DateTimeFormat(undefined,{dateStyle:'medium',timeStyle:'short'}).format(new Date(timing.next_due))}`:timing?.mode==='scheduled'?'Scheduled refresh; next time not reported.':timing?.mode==='manual'?'Manual refresh is configured.':'Refresh schedule: Not reported.';
 const reconciliation=impact?.next_reconciliation==='next_authorized_refresh'?'Next authorized refresh':impact?.next_reconciliation||'Not reported';
 return <section className="source-policy-settings" aria-labelledby="source-policy-title">
  <h3 id="source-policy-title">Indexing policy</h3>
  <p className="source-policy-scope-note">This policy narrows or widens indexed paths within the currently attached source. It does not change provider authorization, account, repository, branch, or ref.</p>
  <dl className="source-policy-current"><div><dt>Effective include prefixes</dt><dd>{effectivePolicy?effectivePolicy.include_prefixes.length?effectivePolicy.include_prefixes.map(value=><code key={value}>{value}</code>):'None reported':''}</dd></div><div><dt>Effective exclude patterns</dt><dd>{effectivePolicy?effectivePolicy.exclude_patterns.length?effectivePolicy.exclude_patterns.map(value=><code key={value}>{value}</code>):'None reported':''}</dd></div><div><dt>Indexed revision</dt><dd>{formatRevision(binding?.indexed_revision,binding?.provider)}</dd></div><div><dt>Full reconciliation required</dt><dd>{typeof binding?.full_reconciliation_required==='boolean'?(binding.full_reconciliation_required?'Yes':'No'):'Not reported'}</dd></div></dl>
  {!effectivePolicy&&<p className="permission-note" role="status">The backend did not return a valid effective indexing policy. Editing is unavailable until the source policy can be read safely.</p>}
  {effectivePolicy&&!canEdit&&<p className="permission-note" role="note">{!canManage?'This session is read-only. Policy changes require source-management access.':binding?.capabilities?.can_update_policy===true?'The source generation or policy data is unavailable.':'The backend did not report policy-edit capability for this attached source.'} No edits are enabled.</p>}
  {canEdit&&<>
   <div className="source-policy-editors">
    <label>Proposed include prefixes<textarea rows="4" maxLength={SOURCE_POLICY_LIMITS.entries*(SOURCE_POLICY_LIMITS.characters+1)} value={includeText} disabled={busy} aria-describedby="source-policy-include-help" onChange={event=>edit(setIncludeText,event.target.value)}/><small id="source-policy-include-help">One case-sensitive relative path prefix per line. Blank lines are ignored. Up to {SOURCE_POLICY_LIMITS.entries} entries, {SOURCE_POLICY_LIMITS.characters} characters each.</small></label>
    <label>Proposed exclude patterns<textarea rows="4" maxLength={SOURCE_POLICY_LIMITS.entries*(SOURCE_POLICY_LIMITS.characters+1)} value={excludeText} disabled={busy} aria-describedby="source-policy-exclude-help" onChange={event=>edit(setExcludeText,event.target.value)}/><small id="source-policy-exclude-help">One case-sensitive relative-path glob per line. The engine validates paths within this selected source; it does not change provider grants.</small></label>
   </div>
   {parsedError&&<p className="source-policy-error" role="alert">{parsedError}</p>}
   <div className="source-policy-actions"><button type="button" disabled={busy||!dirty||!proposedPolicy||Boolean(parsedError)} onClick={()=>void requestPreview()}>{busy?'Reviewing…':'Preview policy change'}</button>{dirty&&<button type="button" disabled={busy} onClick={discard}>Discard policy edits</button>}</div>
  </>}
  {error&&<p className="source-policy-error" role="alert">{error}</p>}{notice&&<p className="source-policy-notice" role="status">{notice}</p>}
  {hasPreview&&impact&&<section className="source-policy-preview" aria-label="Indexing policy preview" role="status">
   <h4>Policy preview for source {preview.source_id}</h4><p>Reviewed {new Date(preview.createdAtISO).toLocaleString()} · source generation {preview.generation} · indexed revision {preview.indexed_revision.value||'Not publicly reported'}.</p>
   <dl><div><dt>Readable active documents</dt><dd>{impact.readable_active_documents}</dd></div><div><dt>Readable documents to withdraw</dt><dd>{impact.readable_withdrawal_count}</dd></div><div><dt>New additions</dt><dd>{impact.addition_status==='none_proven'?'0 additions proven':'Unknown until the next authorized refresh'}</dd></div><div><dt>Unchanged readable documents</dt><dd>{impact.unchanged_readable_count}</dd></div><div><dt>Reconciliation</dt><dd>{impact.full_reconciliation_required?'Full source reconciliation required':`No full reconciliation reported; ${reconciliation}`}</dd></div><div><dt>Existing refresh schedule</dt><dd>{nextRefresh}</dd></div></dl>
   {impact.readable_withdrawal_samples.length>0&&<div><h5>Withdrawal examples</h5><ul>{impact.readable_withdrawal_samples.map((sample,index)=><li key={`${sample.path}-${index}`}><code>{sample.path}</code></li>)}</ul></div>}
   <p>Preview digest: <code>{preview.preview_sha256}</code>. This preview is bound to the source generation above and expires locally after five minutes. Applying a policy does not fetch content; additions remain unknown until the next authorized refresh.</p>
   <button type="button" className="primary" disabled={busy||!dirty||!hasPreview} onClick={()=>setConfirming(true)}>Review and apply policy</button>
  </section>}
  {confirming&&hasPreview&&impact&&<ConfirmDialog title={`Apply indexing policy to source ${sourceId}?`} description={`This applies only to the selected source. The backend previews ${impact.readable_withdrawal_count} readable withdrawals and ${impact.unchanged_readable_count} unchanged readable documents. ${impact.addition_status==='none_proven'?'No additions are proven by the preview.':'New additions remain unknown until the next authorized refresh.'} Existing refresh schedule: ${nextRefresh} Preview and save do not fetch content or create memory proposals.`} busy={busy} confirmLabel="Apply policy change" onCancel={()=>setConfirming(false)} onConfirm={()=>void applyPreview()}/>}</section>;
}
