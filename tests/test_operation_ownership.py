"""Explicit execution ownership is independent of the public replay flag."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from contracts.operations import REGISTRY
from palimpsest.identity import Identity
from palimpsest.service import Service
from palimpsest.store import Store

class OperationOwnershipTests(unittest.TestCase):
    def test_every_operation_declares_execution_and_audit_ownership(self):
        for name,spec in REGISTRY.items():
            with self.subTest(operation=name):
                self.assertIn(getattr(spec,'owner',None),{'store','service','improvements','research','code_index'})
                self.assertIn(getattr(spec,'audit_owner',None),{'none','store','service_observed','service_atomic'})
                self.assertIn(getattr(spec,'principal_arg','missing'),{None,'principal'})
                self.assertIn(getattr(spec,'result_key','missing'),{None,'results','retrieval'})
        self.assertEqual(REGISTRY['candidate_review_approve'].audit_owner,'store')
        self.assertFalse(REGISTRY['candidate_review_approve'].idempotent,'compatibility flag is not silently changed')
        self.assertEqual(
            (REGISTRY['source_policy_preview'].owner,
             REGISTRY['source_policy_preview'].audit_owner,
             REGISTRY['source_policy_preview'].error_audit),
            ('service', 'none', 'none'),
        )
        self.assertEqual(
            (REGISTRY['source_policy_apply'].owner,
             REGISTRY['source_policy_apply'].audit_owner,
             REGISTRY['source_policy_apply'].error_audit),
            ('service', 'store', 'service'),
        )

    def test_review_approval_audits_once_and_replay_does_not_append(self):
        with tempfile.TemporaryDirectory() as d:
            store=Store(Path(d)/'db',namespace='n',workspace='w');service=Service(store)
            owner=Identity('reviewer','test','w')
            service.dispatch('candidate_propose_batch',{'content':'Remember Cedar owner is Nia','source':'synthetic:one','facts':['Cedar owner is Nia']},principal=owner)
            ident=service.dispatch('candidate_list',{'status':'pending'},principal=owner)['results'][0]['id']
            args={'id':ident,'confirmed_content_sha256':hashlib.sha256(b'Cedar owner is Nia').hexdigest(),'request_id':'review-one'}
            def audits():return [r for r in store.audit_list(limit=100) if r['operation']=='candidate_review_approve' and r['outcome']=='ok']
            result=service.dispatch('candidate_review_approve',args,principal=owner)
            first=audits();self.assertEqual(len(first),1,'review owner plus outer Service duplicated audit')
            self.assertEqual(first[0]['resource'],ident)
            service.dispatch('candidate_review_approve',args,principal=owner)
            service.dispatch('candidate_review_approve',{k:v for k,v in args.items() if k!='request_id'},principal=owner)
            self.assertEqual(audits(),first)
            self.assertNotIn('Cedar owner',json.dumps(first))
            self.assertTrue(result['memory_id'])

    def test_review_audit_failure_rolls_back_promotion(self):
        with tempfile.TemporaryDirectory() as d:
            store=Store(Path(d)/'db',namespace='n',workspace='w');service=Service(store);owner=Identity('reviewer','test','w')
            service.dispatch('candidate_propose_batch',{'content':'Cedar owner is Nia','source':'synthetic:two','facts':['Cedar owner is Nia']},principal=owner)
            ident=service.dispatch('candidate_list',{},principal=owner)['results'][0]['id']
            with patch.object(store,'audit_event',side_effect=RuntimeError('audit unavailable')):
                with self.assertRaisesRegex(RuntimeError,'audit unavailable'):
                    service.dispatch('candidate_review_approve',{'id':ident,'confirmed_content_sha256':hashlib.sha256(b'Cedar owner is Nia').hexdigest()},principal=owner)
            self.assertEqual(store.list_facts(),[])
            self.assertEqual(store.candidate_inspect(ident)['status'],'pending')


    def test_all_generic_routes_preserve_target_principal_and_wrapping(self):
        from types import SimpleNamespace
        calls=[]
        class Owner:
            def __init__(self, name):self.name=name
            def __getattr__(self,method):
                def call(**kwargs):calls.append((self.name,method,kwargs));return [{'synthetic':'result'}]
                return call
        service=Service.__new__(Service)
        for owner in ('store','research','improvements','code_index'):setattr(service,owner,Owner(owner))
        principal=object()
        for name,spec in REGISTRY.items():
            if spec.owner=='service':continue
            with self.subTest(operation=name):
                calls.clear();r=service._dispatch(name,{},principal=principal)
                self.assertEqual(calls,[(spec.owner,spec.handler,{'principal':principal} if spec.principal_arg else {})])
                expected=[{'synthetic':'result'}]
                if spec.result_key=='retrieval':
                    self.assertEqual([{k:v for k,v in row.items() if k != 'retrieval_reason_trace'}
                                      for row in r['results']], expected)
                    self.assertEqual(r['retrieval_status'],'supported')
                    if r['results'] and 'retrieval_reason_trace' in r['results'][0]:
                        self.assertEqual(r['results'][0]['retrieval_reason_trace']['version'],
                                         'retrieval-reason-trace-v1')
                elif spec.result_key:self.assertEqual(r,{spec.result_key:expected})
                else:self.assertEqual(r,expected)

    def test_public_contract_baseline_digest_is_preserved(self):
        now={n:{'args':sorted(o.args),'required':sorted(o.required),'mutating':o.mutating,'principal_required':o.principal_required,'idempotent':o.idempotent,'permission':o.permission} for n,o in REGISTRY.items()}
        self.assertEqual(now.pop('session_signature_verify'), {
            'args': ['document', 'signature'], 'required': ['document'], 'mutating': False,
            'principal_required': True, 'idempotent': False, 'permission': 'read'})
        self.assertEqual(now.pop('session_export_select'), {
            'args': ['include_pins', 'item_ids', 'limit', 'redact_fields', 'session_id'],
            'required': ['session_id'], 'mutating': False, 'principal_required': True,
            'idempotent': False, 'permission': 'read'})
        # Validate the reviewed additions before checking the unchanged historical digest.
        additions = json.loads((Path(__file__).parent / 'fixtures/knowledge_operations_v0130.json').read_text())
        additions.update(json.loads((Path(__file__).parent / 'fixtures/code_repository_unregister_operations_v1.json').read_text()))
        additions.update(json.loads((Path(__file__).parent / 'fixtures/code_revision_history_operations_v1.json').read_text()))
        additions.update(json.loads((Path(__file__).parent / 'fixtures/code_architecture_operations_v1.json').read_text()))
        additions.update(json.loads((Path(__file__).parent / 'fixtures/source_disconnect_review_operations_v1.json').read_text()))
        additions.update(json.loads((Path(__file__).parent / 'fixtures/source_access_apply_operations_v1.json').read_text()))
        additions.update(json.loads((Path(__file__).parent / 'fixtures/source_policy_operations_v1.json').read_text()))
        for name, expected in additions.items():
            actual = now.pop(name)
            self.assertEqual(actual, {key: expected[key] for key in actual}, name)
        self.assertEqual(now.pop('retrieval_policy_compare'), {
            'args': ['as_of', 'candidate_limit', 'left_policy', 'limit', 'prefetch', 'query', 'right_policy', 'sql_step_limit', 'work_limit'],
            'required': ['left_policy', 'query', 'right_policy'], 'mutating': False,
            'principal_required': True, 'idempotent': False, 'permission': 'diagnostic'})
        self.assertEqual(now.pop('freshness_policy_preview'), {
            'args': ['as_of', 'proposed_policy', 'scan_limit'], 'required': ['proposed_policy'],
            'mutating': False, 'principal_required': True, 'idempotent': False, 'permission': 'admin'})
        self.assertEqual(now.pop('freshness_policy_apply'), {
            'args': ['proposed_policy', 'review_token'], 'required': ['proposed_policy', 'review_token'],
            'mutating': True, 'principal_required': True, 'idempotent': False, 'permission': 'admin'})
        self.assertEqual(now.pop('retrieval_policy_rollback_preview'), {
            'args': ['as_of', 'candidate_limit', 'limit', 'prefetch', 'query', 'sql_step_limit',
                     'target_policy', 'work_limit'],
            'required': ['query', 'target_policy'], 'mutating': False,
            'principal_required': True, 'idempotent': False, 'permission': 'admin'})
        self.assertEqual(now.pop('retrieval_policy_rollback_apply'), {
            'args': ['expected_policy_revision', 'review_token'],
            'required': ['expected_policy_revision', 'review_token'], 'mutating': True,
            'principal_required': True, 'idempotent': False, 'permission': 'admin'})
        for name, expected in {
            'entity_identity_preview': {
                'args': ['mentions'], 'required': ['mentions'], 'mutating': False,
                'principal_required': True, 'idempotent': False, 'permission': 'read'},
            'entity_identity_link': {
                'args': ['canonical_entity_id', 'confirmed', 'mentions', 'request_id', 'review_hash'],
                'required': ['canonical_entity_id', 'confirmed', 'mentions', 'request_id', 'review_hash'],
                'mutating': True, 'principal_required': True, 'idempotent': True, 'permission': 'write'},
            'entity_identity_revoke': {
                'args': ['confirmed', 'link_id', 'reason', 'request_id'],
                'required': ['confirmed', 'link_id', 'reason', 'request_id'],
                'mutating': True, 'principal_required': True, 'idempotent': True, 'permission': 'write'},
        }.items():
            self.assertEqual(now.pop(name), expected, name)
        # Explicitly account for the two additive selector fields while keeping
        # their pre-existing operation fields in the frozen digest below.
        for name in ('search', 'search_hybrid'):
            self.assertIn('subject_id', now[name]['args'])
            self.assertNotIn('subject_id', now[name]['required'])
            now[name]['args'].remove('subject_id')
        self.assertEqual(now.pop('session_import_preview'), {
            'args': ['allow_foreign_scope', 'document', 'import_as_candidates', 'request_id', 'session_id'],
            'required': ['document'], 'mutating': False,
            'principal_required': True, 'idempotent': False, 'permission': 'read'})
        # Bind the new optional import field separately while preserving the
        # historical contract digest for all established operations.
        self.assertIn('expected_preview_sha256', now['session_import']['args'])
        now['session_import']['args'].remove('expected_preview_sha256')
        # Preserve the pre-settings digest byte-for-byte, not a repinned digest
        # that could conceal unrelated operation drift.
        self.assertEqual(now.pop('search_capabilities'), {
            'args': [], 'required': [], 'mutating': False,
            'principal_required': True, 'idempotent': False, 'permission': 'read'})
        self.assertEqual(now.pop('engine_settings_read'), {
            'args': [], 'required': [], 'mutating': False,
            'principal_required': True, 'idempotent': False, 'permission': 'read'})
        self.assertEqual(now.pop('engine_settings_update'), {
            'args': ['changes', 'expected_version'], 'required': ['changes', 'expected_version'],
            'mutating': True, 'principal_required': True,
            'idempotent': False, 'permission': 'admin'})
        self.assertEqual(now.pop('native_tls_inspect'), {
            'args': [], 'required': [], 'mutating': False,
            'principal_required': True, 'idempotent': False, 'permission': 'admin'})
        # Additive overview contract is checked explicitly; do not repin the
        # original digest and accidentally admit changes to existing tools.
        self.assertEqual(now.pop('code_repository_register'), {
            'args': ['alias', 'confirmed', 'expected_revision', 'path', 'request_id'],
            'required': ['alias', 'confirmed', 'expected_revision', 'path', 'request_id'],
            'mutating': True, 'principal_required': True,
            'idempotent': True, 'permission': 'admin'})
        self.assertEqual(now.pop('candidate_duplicate_dismiss'), {
            'args': ['group_id', 'request_id', 'rules_version'],
            'required': ['group_id', 'request_id', 'rules_version'],
            'mutating': True, 'principal_required': True,
            'idempotent': True, 'permission': 'write'})
        self.assertEqual(now.pop('code_scope_preview'), {
            'args': ['path'], 'required': ['path'], 'mutating': False,
            'principal_required': True, 'idempotent': False, 'permission': 'read'})
        self.assertEqual(now.pop('code_project_overview'), {
            'args': ['limit', 'max_bytes', 'repository'], 'required': ['repository'],
            'mutating': False, 'principal_required': True,
            'idempotent': False, 'permission': 'read'})
        self.assertEqual(now.pop('code_symbol_search'), {
            'args': ['cursor', 'kind', 'language', 'limit', 'qualified_name_prefix', 'repository'],
            'required': ['repository'], 'mutating': False, 'principal_required': True,
            'idempotent': False, 'permission': 'read'})
        self.assertEqual(now.pop('code_incoming_calls'), {
            'args': ['depth', 'limit', 'max_bytes', 'offset', 'repository', 'snapshot', 'symbol_id'],
            'required': ['repository', 'symbol_id'], 'mutating': False,
            'principal_required': True, 'idempotent': False, 'permission': 'read'})
        self.assertEqual(now.pop('bsc_association_recall'), {
            'args': ['limit', 'prefetch', 'relation', 'subject'],
            'required': ['relation', 'subject'], 'mutating': False,
            'principal_required': True, 'idempotent': False, 'permission': 'read'})
        self.assertEqual(now.pop('bsc_sequence_recall'), {
            'args': ['episode', 'from_position', 'limit', 'prefetch'], 'required': ['episode'],
            'mutating': False, 'principal_required': True, 'idempotent': False, 'permission': 'read'})
        self.assertEqual(now.pop('bsc_rebuild'), {
            'args': ['fact_ids'], 'required': ['fact_ids'], 'mutating': True,
            'principal_required': True, 'idempotent': True, 'permission': 'write'})
        self.assertEqual(now.pop('brain_map'), {
            'args': ['anchor_node', 'include_activity', 'include_bsc', 'limit', 'max_bytes', 'max_edges', 'max_nodes', 'neighborhood_nodes', 'overview_page', 'query'],
            'required': ['query'], 'mutating': False, 'principal_required': True,
            'idempotent': False, 'permission': 'read'})
        self.assertEqual(now.pop('memory_representations'), {
            'args': ['fact_ids'], 'required': ['fact_ids'], 'mutating': False,
            'principal_required': True, 'idempotent': False, 'permission': 'read'})
        self.assertEqual(now.pop('code_outgoing_dependencies'), {
            'args': ['depth', 'kinds', 'limit', 'max_bytes', 'offset', 'repository', 'snapshot', 'symbol_id'],
            'required': ['kinds', 'repository', 'symbol_id'], 'mutating': False,
            'principal_required': True, 'idempotent': False, 'permission': 'read'})
        self.assertEqual(now.pop('code_untracked_preview'), {
            'args': ['limit', 'offset', 'preview_token', 'repository'],
            'required': ['repository'], 'mutating': False,
            'principal_required': True, 'idempotent': False, 'permission': 'read'})
        self.assertEqual(now.pop('code_untracked_index'), {
            'args': ['preview_token', 'repository', 'untracked_paths'],
            'required': ['preview_token', 'repository', 'untracked_paths'],
            'mutating': True, 'principal_required': True,
            'idempotent': False, 'permission': 'write'})
        self.assertEqual(now.pop('correction_batch'), {
            'args': ['confirmed', 'items', 'request_id', 'review_hash', 'source_turn_id'],
            'required': ['items', 'source_turn_id'], 'mutating': True,
            'principal_required': True, 'idempotent': False, 'permission': 'write'})
        self.assertEqual(now.pop('bsc_put_association'), {
            'args': ['dimensions', 'expires_at', 'memory_id', 'relation', 'request_id', 'role', 'subject', 'value'],
            'required': ['relation', 'subject', 'value'], 'mutating': True,
            'principal_required': True, 'idempotent': True, 'permission': 'write'})
        self.assertEqual(now.pop('bsc_query_association'), {
            'args': ['candidates', 'dimensions', 'relation', 'role', 'subject'],
            'required': ['candidates', 'relation', 'subject'], 'mutating': False,
            'principal_required': True, 'idempotent': False, 'permission': 'read'})
        self.assertEqual(now.pop('bsc_put_sequence'), {
            'args': ['dimensions', 'expires_at', 'items', 'memory_id', 'request_id'],
            'required': ['items'], 'mutating': True,
            'principal_required': True, 'idempotent': True, 'permission': 'write'})
        self.assertEqual(now.pop('bsc_query_sequence'), {
            'args': ['dimensions', 'sequence'],
            'required': ['sequence'], 'mutating': False,
            'principal_required': True, 'idempotent': False, 'permission': 'read'})
        self.assertEqual(now.pop('bsc_invalidate_projection'), {
            'args': ['document_name', 'memory_id', 'projection_id', 'request_id'],
            'required': [], 'mutating': True,
            'principal_required': True, 'idempotent': True, 'permission': 'write'})
        self.assertEqual(now.pop('bsc_rebuild_projections'), {
            'args': ['request_id', 'scope'],
            'required': [], 'mutating': True,
            'principal_required': True, 'idempotent': True, 'permission': 'write'})
        self.assertEqual(now.pop('bsc_purge_expired'), {
            'args': ['request_id'],
            'required': [], 'mutating': True,
            'principal_required': True, 'idempotent': True, 'permission': 'write'})
        self.assertEqual(now.pop('bsc_recover_projections'), {
            'args': ['memory_id', 'projection_id', 'request_id'],
            'required': [], 'mutating': True,
            'principal_required': True, 'idempotent': True, 'permission': 'write'})
        self.assertEqual(now.pop('source_upload_preview'), {
            'args': ['content_b64', 'expected_generation', 'filename', 'mime_type', 'source_id'],
            'required': ['content_b64', 'filename', 'mime_type'], 'mutating': False,
            'principal_required': True, 'idempotent': False, 'permission': 'read'})
        self.assertEqual(now.pop('source_refresh_history'), {
            'args': ['limit', 'source_id'],
            'required': ['source_id'], 'mutating': False,
            'principal_required': True, 'idempotent': False, 'permission': 'read'})
        # Reviewed change: temporal evidence references are a default-off,
        # temporal-only reference projection, not a body read or a new role.
        self.assertEqual(now.pop('search_hybrid'), {
            'args': ['as_of', 'diversity_policy', 'expansion_policy', 'include_evidence_references',
                     'limit', 'normalization_policy', 'overlap_end', 'overlap_start', 'prefetch',
                     'query', 'relationship_policy', 'resolve', 'typo_policy'],
            'required': ['query'], 'mutating': False,
            'principal_required': True, 'idempotent': False, 'permission': 'read'})
        self.assertEqual(now.pop('candidate_review_preview'), {
            'args': ['id'], 'required': ['id'], 'mutating': True,
            'principal_required': True, 'idempotent': False, 'permission': 'write'})
        # Reviewed additive exact-consent envelope fields on the existing ops.
        for op in ('candidate_review_approve', 'candidate_reject'):
            for field in ('review_envelope_sha256', 'expected_revision'):
                self.assertIn(field, now[op]['args'])
                self.assertNotIn(field, now[op]['required'])
                now[op]['args'].remove(field)
        self.assertEqual(hashlib.sha256(json.dumps(now,sort_keys=True).encode()).hexdigest(),'1e803af41c086ba405e4f210a4d079250f5b4b413fd9ef3a8098afa37787acb7')

    def test_new_operation_without_reviewed_execution_policy_is_refused(self):
        from contracts.operations import Operation
        from contracts.execution import bind_execution
        with self.assertRaisesRegex(ValueError,'reviewed routing'):
            bind_execution(dict(REGISTRY,new_unreviewed=Operation('new_unreviewed')))

if __name__=='__main__':unittest.main()
