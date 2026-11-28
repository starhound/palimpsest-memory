export const SOURCE_POLICY_LIMITS=Object.freeze({entries:32,characters:256,previewLifetimeMs:5*60*1000});

export function normalizeSourcePolicy(value){
 if(!value||typeof value!=='object'||value.version!==1||!Array.isArray(value.include_prefixes)||!Array.isArray(value.exclude_patterns))return null;
 const normalize=items=>{
  if(items.length>SOURCE_POLICY_LIMITS.entries)return null;
  const result=[];
  for(const item of items){
   if(typeof item!=='string'||!item||item.length>SOURCE_POLICY_LIMITS.characters||item.trim()!==item||/[\u0000-\u001f\u007f]/.test(item)||result.includes(item))return null;
   result.push(item);
  }
  return result;
 };
 const include=normalize(value.include_prefixes),exclude=normalize(value.exclude_patterns);
 return include&&exclude?{version:1,include_prefixes:include,exclude_patterns:exclude}:null;
}

export function sourcePolicyEqual(left,right){
 const a=normalizeSourcePolicy(left),b=normalizeSourcePolicy(right);
 return Boolean(a&&b&&JSON.stringify(a)===JSON.stringify(b));
}

export function parsePolicyLines(value){
 if(typeof value!=='string')return {items:null,error:'Enter one value per line.'};
 const items=value.split(/\r?\n/).map(line=>line.trim()).filter(Boolean);
 if(items.length>SOURCE_POLICY_LIMITS.entries)return {items:null,error:`Use no more than ${SOURCE_POLICY_LIMITS.entries} entries.`};
 if(items.some(item=>item.length>SOURCE_POLICY_LIMITS.characters))return {items:null,error:`Each entry must be ${SOURCE_POLICY_LIMITS.characters} characters or fewer.`};
 if(items.some(item=>/[\u0000-\u001f\u007f]/.test(item)))return {items:null,error:'Entries cannot contain control characters.'};
 if(new Set(items).size!==items.length)return {items:null,error:'Remove duplicate entries before previewing.'};
 return {items,error:''};
}

export function parseIndexedRevision(value){
 if(!value||typeof value!=='object')return null;
 if(value.status==='not_publicly_reported'&&value.value===null)return {value:null,status:value.status};
 if(value.status==='verified_commit'&&typeof value.value==='string'&&/^(?:[0-9a-f]{40}|[0-9a-f]{64})$/i.test(value.value))return {value:value.value.toLowerCase(),status:value.status};
 return null;
}

export function validatePolicyImpact(value){
 if(!value||typeof value!=='object')return null;
 const count=(candidate)=>Number.isSafeInteger(candidate)&&candidate>=0?candidate:null;
 const active=count(value.readable_active_documents),withdrawal=count(value.readable_withdrawal_count),unchanged=count(value.unchanged_readable_count);
 if(active===null||withdrawal===null||unchanged===null||active!==withdrawal+unchanged)return null;
 if(!Array.isArray(value.readable_withdrawal_samples)||value.readable_withdrawal_samples.length>20)return null;
 const samples=[];
 for(const sample of value.readable_withdrawal_samples){
  if(!sample||typeof sample.path!=='string'||!sample.path||sample.path.length>1024||/[\u0000-\u001f\u007f]/.test(sample.path))return null;
  samples.push({path:sample.path});
 }
 if(samples.length>withdrawal)return null;
 if(!((value.addition_status==='none_proven'&&value.addition_count===0)||(value.addition_status==='unknown_until_explicit_refresh'&&value.addition_count===null)))return null;
 if(typeof value.full_reconciliation_required!=='boolean')return null;
 const timing=value.reconciliation_timing;
 const timingMode=timing&&['manual','scheduled','not_reported'].includes(timing.mode)?timing.mode:'not_reported';
 if(timingMode==='scheduled'&&timing?.next_due!==null&&!(typeof timing?.next_due==='string'&&Number.isFinite(Date.parse(timing.next_due))))return null;
 const nextDue=timingMode==='scheduled'&&typeof timing?.next_due==='string'&&Number.isFinite(Date.parse(timing.next_due))?timing.next_due:null;
 const nextReconciliation=typeof value.next_reconciliation==='string'&&value.next_reconciliation.length<=128?value.next_reconciliation:null;
 return {readable_active_documents:active,readable_withdrawal_count:withdrawal,readable_withdrawal_samples:samples,addition_count:value.addition_count,addition_status:value.addition_status,unchanged_readable_count:unchanged,full_reconciliation_required:value.full_reconciliation_required,reconciliation_timing:{mode:timingMode,next_due:nextDue},next_reconciliation:nextReconciliation};
}

export function validatePolicyPreview(value,{sourceId,generation,currentPolicy,proposedPolicy}){
 if(!value||typeof value!=='object'||value.source_id!==sourceId||value.policy_schema!==1||value.generation!==generation)return null;
 if(!sourcePolicyEqual(value.current_policy,currentPolicy)||!sourcePolicyEqual(value.proposed_policy,proposedPolicy))return null;
 if(typeof value.preview_sha256!=='string'||! /^[0-9a-f]{64}$/.test(value.preview_sha256))return null;
 const revision=parseIndexedRevision(value.indexed_revision),impact=validatePolicyImpact(value.impact);
 if(!revision||!impact)return null;
 return {source_id:sourceId,policy_schema:1,generation,current_policy:normalizeSourcePolicy(value.current_policy),proposed_policy:normalizeSourcePolicy(value.proposed_policy),indexed_revision:revision,impact,preview_sha256:value.preview_sha256};
}

export function validatePolicyApply(value,{sourceId,expectedGeneration,proposedPolicy}){
 if(!value||typeof value!=='object'||value.source_id!==sourceId||typeof value.applied!=='boolean'||!Number.isSafeInteger(expectedGeneration)||expectedGeneration<0||!Number.isSafeInteger(value.generation)||value.generation<0||value.generation!==(expectedGeneration+(value.applied?1:0))||!sourcePolicyEqual(value.effective_policy,proposedPolicy)||typeof value.full_reconciliation_required!=='boolean')return null;
 const withdrawn=Number.isSafeInteger(value.readable_withdrawn_count)&&value.readable_withdrawn_count>=0?value.readable_withdrawn_count:null;
 if(withdrawn===null)return null;
 const revision=parseIndexedRevision(value.indexed_revision);
 if(!revision)return null;
 return {source_id:sourceId,applied:value.applied,generation:value.generation,effective_policy:normalizeSourcePolicy(value.effective_policy),indexed_revision:revision,readable_withdrawn_count:withdrawn,full_reconciliation_required:value.full_reconciliation_required};
}
