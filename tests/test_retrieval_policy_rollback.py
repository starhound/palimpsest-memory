"""Issue #229 bounded preview and CAS rollback of native result-policy selection."""
import json
import threading
import unittest
from unittest.mock import patch

from contracts.operations import ContractError, IdempotencyConflict
from palimpsest.service import Service
from palimpsest.store import Store
from tests.test_retrieval_comparison import AS_OF, LEFT, RetrievalComparisonTests


class RetrievalPolicyRollbackTests(unittest.TestCase):
    setUp = RetrievalComparisonTests.setUp
    fact = RetrievalComparisonTests.fact
    snapshot = RetrievalComparisonTests.snapshot

    def call(self, operation, args):
        return self.service.dispatch(operation, args, principal=self.principals['admin'])

    def preview_args(self, target='result-diversity-v2'):
        return {'target_policy': {'version': target}, 'query': 'Cedar backup',
                'limit': 3, 'as_of': AS_OF}

    def test_admin_revoked_after_comparison_cannot_apply_at_writer_admission(self):
        from contextlib import contextmanager

        preview = self.call('retrieval_policy_rollback_preview', self.preview_args())
        transaction = self.store.transaction
        revoked = False
        with self.store.read_connection() as db:
            documents = [tuple(row) for row in db.execute('SELECT * FROM documents ORDER BY name')]

        @contextmanager
        def revoke_before_admission():
            nonlocal revoked
            if not revoked:
                revoked = True
                with transaction() as db:
                    db.execute("UPDATE credentials SET revoked_at='2026-01-01T00:00:00Z' WHERE id=?",
                               (self.principals['admin'].credential_id,))
            with transaction() as db:
                yield db

        with patch.object(self.store, 'transaction', side_effect=revoke_before_admission):
            with self.assertRaises(ContractError):
                self.call('retrieval_policy_rollback_apply', {
                    'expected_policy_revision': preview['current_policy_revision'],
                    'review_token': preview['review_token']})
        with self.store.read_connection() as db:
            self.assertEqual([tuple(row) for row in db.execute('SELECT * FROM documents ORDER BY name')], documents)

    def test_signer_never_issues_a_token_larger_than_its_decoder_accepts(self):
        policy = self.service.engine_settings.retrieval_policy_rollback
        principal = self.principals['admin']
        payload = {'query': 'Cedar backup'}
        self.assertEqual(policy._decode(policy._sign(payload, principal), principal), payload)
        with self.assertRaises(ContractError):
            policy._sign({'query': '🙂' * 5000}, principal)

    def test_preview_is_authorized_bounded_content_free_and_does_not_call_provider(self):
        before = self.snapshot()
        with patch.object(self.service.research, 'configured_hybrid_search',
                          side_effect=AssertionError('rollback preview must not call provider')):
            report = self.call('retrieval_policy_rollback_preview', self.preview_args())
        self.assertTrue(report['comparison_complete'])
        self.assertEqual(report['version'], 'retrieval-policy-rollback-v1')
        self.assertEqual(report['current_policy'], {'version': 'native-default-v1'})
        self.assertEqual(report['target_policy'], {'version': 'result-diversity-v2'})
        self.assertEqual(report['unsupported_options'], [
            'native_bsc_reranking', 'configured_embedding_provider', 'relationship_policy',
            'normalization_policy', 'typo_policy', 'expansion_policy', 'interval_filters'])
        self.assertTrue(report['changed_result_ids'])
        self.assertFalse(report['content_included'])
        self.assertFalse(report['provider_called'])
        raw = json.dumps(report)
        for forbidden in ('Cedar backup', 'source:a', 'source:b', 'offline checksum validation'):
            self.assertNotIn(forbidden, raw)
        self.assertEqual(before, self.snapshot())
        for principal in (None, self.principals['agent'], self.principals['read-write']):
            with self.subTest(principal=principal), self.assertRaises(PermissionError):
                self.service.dispatch('retrieval_policy_rollback_preview', self.preview_args(), principal=principal)

    def test_apply_uses_revision_cas_and_only_changes_scoped_policy_document_and_audit(self):
        preview = self.call('retrieval_policy_rollback_preview', self.preview_args())
        with self.store._connection() as db:
            memory_before = [tuple(row) for row in db.execute(
                'SELECT id,content,vector_revision,status,namespace,workspace FROM memories ORDER BY id')]
            vector_before = [tuple(row) for row in db.execute('SELECT * FROM vector_materializations ORDER BY fact_id')]
            cleanup_before = [tuple(row) for row in db.execute('SELECT * FROM forget_cleanup_jobs ORDER BY fact_id')]
        applied = self.call('retrieval_policy_rollback_apply', {
            'expected_policy_revision': preview['current_policy_revision'],
            'review_token': preview['review_token']})
        self.assertEqual(applied['outcome'], 'applied')
        self.assertEqual(applied['current_policy'], {'version': 'result-diversity-v2'})
        self.assertFalse(applied['provider_called'])
        self.assertFalse(applied['facts_or_vectors_changed'])
        with self.store._connection() as db:
            self.assertEqual(memory_before, [tuple(row) for row in db.execute(
                'SELECT id,content,vector_revision,status,namespace,workspace FROM memories ORDER BY id')])
            self.assertEqual(vector_before, [tuple(row) for row in db.execute(
                'SELECT * FROM vector_materializations ORDER BY fact_id')])
            self.assertEqual(cleanup_before, [tuple(row) for row in db.execute(
                'SELECT * FROM forget_cleanup_jobs ORDER BY fact_id')])
            self.assertEqual(db.execute("SELECT COUNT(*) FROM audit_events WHERE operation='retrieval_policy_rollback_apply'").fetchone()[0], 1)
        with patch.object(self.service.research, 'configured_hybrid_search',
                          side_effect=AssertionError('active native policy bypasses optional provider')):
            active = self.service.dispatch('search_hybrid', {'query': 'Cedar backup', 'limit': 3,
                'as_of': AS_OF}, principal=self.principals['admin'])
        self.assertTrue(all(row['diversity']['version'] == 'result-diversity-v2'
                            for row in active['results']))
        explicit = self.service.dispatch('search_hybrid', {'query': 'Cedar backup', 'limit': 3,
            'as_of': AS_OF, 'diversity_policy': {'version': 'result-diversity-v1'}},
            principal=self.principals['admin'])
        self.assertTrue(all(row['diversity']['version'] == 'result-diversity-v1'
                            for row in explicit['results']))
        with self.assertRaises(IdempotencyConflict):
            self.call('retrieval_policy_rollback_apply', {
                'expected_policy_revision': preview['current_policy_revision'],
                'review_token': preview['review_token']})

    def test_preview_and_apply_can_restore_native_default_and_survive_restart(self):
        admin = self.principals['admin']
        original_native = self.service.dispatch('search_hybrid', {
            'query': 'Cedar backup', 'limit': 3, 'as_of': AS_OF}, principal=admin)
        first = self.call('retrieval_policy_rollback_preview', self.preview_args())
        self.call('retrieval_policy_rollback_apply', {
            'expected_policy_revision': first['current_policy_revision'], 'review_token': first['review_token']})
        restarted = Service(self.store, require_principal=True)
        restarted.security = self.service.security
        self.assertEqual(restarted.engine_settings.retrieval_policy_rollback.active_policy(),
                         {'version': 'result-diversity-v2'})
        rollback = restarted.dispatch('retrieval_policy_rollback_preview',
            self.preview_args('native-default-v1'), principal=admin)
        self.assertTrue(rollback['comparison_complete'])
        restored = restarted.dispatch('retrieval_policy_rollback_apply', {
            'expected_policy_revision': rollback['current_policy_revision'],
            'review_token': rollback['review_token']}, principal=admin)
        self.assertEqual(restored['current_policy'], {'version': 'native-default-v1'})
        self.assertIsNone(restarted.engine_settings.retrieval_policy_rollback.active_policy())
        native = restarted.dispatch('search_hybrid', {'query': 'Cedar backup', 'limit': 3,
            'as_of': AS_OF}, principal=admin)
        self.assertEqual(native, original_native)
        self.assertTrue(native['results'])
        self.assertTrue(all('diversity' not in row for row in native['results']))
        with self.store._connection() as db:
            policy_rows = db.execute("SELECT name,content FROM documents WHERE name LIKE '__palimpsest_retrieval_policy__:%'").fetchall()
        self.assertEqual(len(policy_rows), 1)
        self.assertIsNone(self.store.document('MEMORY.md'))
        self.assertIsNone(self.store.document('USER.md'))

    def test_preview_token_verifies_across_services_and_concurrent_cas_has_one_winner(self):
        first_service = self.service
        second_service = Service(self.store, require_principal=True)
        first_admin = self.principals['admin']
        self.service.security.provision(
            'second-admin', 'fixture', 'fixture', 'admin', token='synthetic-admin-two')
        second_admin = second_service.security.authenticate('synthetic-admin-two')
        first_preview = first_service.dispatch('retrieval_policy_rollback_preview',
            self.preview_args('result-diversity-v2'), principal=first_admin)
        second_preview = second_service.dispatch('retrieval_policy_rollback_preview',
            self.preview_args('result-diversity-v3'), principal=second_admin)
        barrier = threading.Barrier(2)
        results = []
        result_lock = threading.Lock()

        def apply(service, principal, preview):
            barrier.wait(timeout=5)
            try:
                value = service.dispatch('retrieval_policy_rollback_apply', {
                    'expected_policy_revision': preview['current_policy_revision'],
                    'review_token': preview['review_token']}, principal=principal)
                outcome = ('applied', value['current_policy']['version'])
            except IdempotencyConflict:
                outcome = ('stale', None)
            except Exception as exc:  # preserve unexpected thread failures for the assertion below
                outcome = ('error', type(exc).__name__ + ': ' + str(exc))
            with result_lock:
                results.append(outcome)

        threads = [
            threading.Thread(target=apply, args=(first_service, first_admin, first_preview)),
            threading.Thread(target=apply, args=(second_service, second_admin, second_preview)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=15)
        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertEqual(sorted(kind for kind, _ in results), ['applied', 'stale'], results)
        with self.store._connection() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM audit_events WHERE operation='retrieval_policy_rollback_apply'").fetchone()[0], 1)

    def test_stale_revision_removed_policy_and_foreign_scope_fail_closed(self):
        first = self.call('retrieval_policy_rollback_preview', self.preview_args())
        second = self.call('retrieval_policy_rollback_preview', self.preview_args('result-diversity-v3'))
        self.call('retrieval_policy_rollback_apply', {
            'expected_policy_revision': first['current_policy_revision'], 'review_token': first['review_token']})
        with self.assertRaises(IdempotencyConflict):
            self.call('retrieval_policy_rollback_apply', {
                'expected_policy_revision': second['current_policy_revision'], 'review_token': second['review_token']})
        v4 = self.call('retrieval_policy_rollback_preview', self.preview_args('result-diversity-v4'))
        self.call('retrieval_policy_rollback_apply', {
            'expected_policy_revision': v4['current_policy_revision'], 'review_token': v4['review_token']})
        from palimpsest import result_diversity
        with patch.object(result_diversity, 'INVENTORY_VERSION', 'removed-policy-implementation'):
            with self.assertRaises(ContractError):
                self.call('retrieval_policy_rollback_preview', self.preview_args('result-diversity-v4'))
            with self.assertRaises(ContractError):
                self.service.dispatch('search_hybrid', {'query': 'Cedar backup', 'limit': 3,
                    'as_of': AS_OF}, principal=self.principals['admin'])
        foreign_store = Store(self.path, namespace='fixture', workspace='other')
        foreign = Service(foreign_store, require_principal=True)
        foreign.security = self.service.security
        self.assertIsNone(foreign.engine_settings.retrieval_policy_rollback.active_policy())

    def test_changed_sample_requires_new_preview_and_read_only_store_cannot_apply(self):
        preview = self.call('retrieval_policy_rollback_preview', self.preview_args())
        self.fact('Cedar backup recovery uses an additional parity journal')
        with self.assertRaises(IdempotencyConflict):
            self.call('retrieval_policy_rollback_apply', {
                'expected_policy_revision': preview['current_policy_revision'],
                'review_token': preview['review_token']})
        current = self.call('retrieval_policy_rollback_preview', self.preview_args())
        with patch.object(self.store, 'read_only', True):
            with self.assertRaises(PermissionError):
                self.call('retrieval_policy_rollback_apply', {
                    'expected_policy_revision': current['current_policy_revision'],
                    'review_token': current['review_token']})


if __name__ == '__main__':
    unittest.main()
