import test from 'node:test';
import assert from 'node:assert/strict';
import {normalizeSourcePolicy,parsePolicyLines,sourcePolicyEqual,validatePolicyApply,validatePolicyImpact,validatePolicyPreview} from './source-policy-ui.mjs';

const policy={version:1,include_prefixes:['docs/'],exclude_patterns:['**/private/**']};
const impact={readable_active_documents:8,readable_withdrawal_count:2,readable_withdrawal_samples:[{path:'docs/private/notes.md'}],addition_count:null,addition_status:'unknown_until_explicit_refresh',unchanged_readable_count:6,full_reconciliation_required:true,reconciliation_timing:{mode:'scheduled',next_due:'2026-11-08T02:00:00Z'},next_reconciliation:'next_authorized_refresh'};
const preview={source_id:'source-1',policy_schema:1,generation:4,current_policy:{version:1,include_prefixes:[],exclude_patterns:[]},proposed_policy:policy,indexed_revision:{value:'a'.repeat(40),status:'verified_commit'},impact,preview_sha256:'b'.repeat(64)};

test('policy normalization and editor lines enforce bounded, explicit entries',()=>{
 assert.deepEqual(normalizeSourcePolicy(policy),policy);
 assert.deepEqual(parsePolicyLines('\n docs/ \n\n'),{items:['docs/'],error:''});
 assert.match(parsePolicyLines(Array(34).fill('x').join('\n')).error,/no more than 32/);
 assert.match(parsePolicyLines('x'.repeat(257)).error,/256 characters or fewer/);
 assert.match(parsePolicyLines('docs/\ndocs/').error,/duplicate/);
 assert.equal(normalizeSourcePolicy({...policy,version:2}),null);
 assert.equal(normalizeSourcePolicy({...policy,exclude_patterns:['../outside']} )?.exclude_patterns[0],'../outside','the UI preserves text; the engine validates source-relative path semantics');
 assert.equal(sourcePolicyEqual(policy,{...policy,include_prefixes:['other/']}),false);
});

test('preview validation binds source, generation, current policy, proposal, revision and impact',()=>{
 const checked=validatePolicyPreview(preview,{sourceId:'source-1',generation:4,currentPolicy:preview.current_policy,proposedPolicy:policy});
 assert.equal(checked.source_id,'source-1');
 assert.equal(checked.impact.addition_count,null);
 assert.equal(checked.impact.reconciliation_timing.next_due,impact.reconciliation_timing.next_due);
 assert.equal(validatePolicyPreview({...preview,source_id:'source-2'},{sourceId:'source-1',generation:4,currentPolicy:preview.current_policy,proposedPolicy:policy}),null);
 assert.equal(validatePolicyPreview({...preview,generation:3},{sourceId:'source-1',generation:4,currentPolicy:preview.current_policy,proposedPolicy:policy}),null);
 assert.equal(validatePolicyPreview({...preview,proposed_policy:preview.current_policy},{sourceId:'source-1',generation:4,currentPolicy:preview.current_policy,proposedPolicy:policy}),null);
 assert.equal(validatePolicyPreview({...preview,indexed_revision:{value:'provider-delta-token',status:'verified_commit'}},{sourceId:'source-1',generation:4,currentPolicy:preview.current_policy,proposedPolicy:policy}),null);
 assert.equal(validatePolicyPreview({...preview,impact:{...impact,addition_count:7}},{sourceId:'source-1',generation:4,currentPolicy:preview.current_policy,proposedPolicy:policy}),null);
 assert.equal(validatePolicyPreview({...preview,impact:{...impact,readable_withdrawal_samples:[{path:'x'.repeat(1025)}]}},{sourceId:'source-1',generation:4,currentPolicy:preview.current_policy,proposedPolicy:policy}),null);
 assert.equal(validatePolicyPreview({...preview,impact:{...impact,unchanged_readable_count:5}},{sourceId:'source-1',generation:4,currentPolicy:preview.current_policy,proposedPolicy:policy}),null);
 assert.equal(validatePolicyPreview({...preview,impact:{...impact,reconciliation_timing:{mode:'scheduled',next_due:'unknown'}}},{sourceId:'source-1',generation:4,currentPolicy:preview.current_policy,proposedPolicy:policy}),null,'invalid scheduled timing does not become a false “not reported” state');
});

test('apply accepts exact no-op receipts but refuses wrong targets and incomplete receipts',()=>{
 const noOp={source_id:'source-1',applied:false,generation:4,effective_policy:policy,indexed_revision:{value:null,status:'not_publicly_reported'},readable_withdrawn_count:0,full_reconciliation_required:false};
 assert.equal(validatePolicyApply(noOp,{sourceId:'source-1',expectedGeneration:4,proposedPolicy:policy}).applied,false);
 const applied={...noOp,applied:true,generation:5,readable_withdrawn_count:2};
 assert.equal(validatePolicyApply(applied,{sourceId:'source-1',expectedGeneration:4,proposedPolicy:policy}).applied,true);
 assert.equal(validatePolicyApply({...noOp,source_id:'other'},{sourceId:'source-1',expectedGeneration:4,proposedPolicy:policy}),null);
 assert.equal(validatePolicyApply({...noOp,generation:5},{sourceId:'source-1',expectedGeneration:4,proposedPolicy:policy}),null,'no-op may not advance the source generation');
 assert.equal(validatePolicyApply({...applied,generation:4},{sourceId:'source-1',expectedGeneration:4,proposedPolicy:policy}),null,'apply must advance the source generation exactly once');
 assert.equal(validatePolicyApply({...applied,readable_withdrawn_count:null},{sourceId:'source-1',expectedGeneration:4,proposedPolicy:policy}),null);
 assert.equal(validatePolicyApply({...noOp,effective_policy:{version:1,include_prefixes:[],exclude_patterns:[]}},{sourceId:'source-1',expectedGeneration:4,proposedPolicy:policy}),null);
 assert.equal(validatePolicyApply({...noOp,indexed_revision:{value:'cursor',status:'verified_commit'}},{sourceId:'source-1',expectedGeneration:4,proposedPolicy:policy}),null);
 assert.equal(validatePolicyImpact({...impact,full_reconciliation_required:'false'}),null);
});
