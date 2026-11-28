"""Executable PR124 reviewer probes, with completion invariants (not delete mocks)."""
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from palimpsest.research import ResearchLayer
from palimpsest.store import Store
from palimpsest.vector_store import SQLiteVectorStore
from tests.test_vector_provenance import StubProvider


class CompletionFenceTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {'PALIMPSEST_EMBEDDING_ENABLED': '0',
                                     'PALIMPSEST_LANGFUSE_ENABLED': '0'})
        env.start()
        self.addCleanup(env.stop)
        network = patch('socket.socket.connect', side_effect=AssertionError('network forbidden'))
        network.start()
        self.addCleanup(network.stop)
        self.tmp = tempfile.TemporaryDirectory(prefix='retention124-security-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = Store(self.root / 'source.db', namespace='independent-review', workspace='w')
        self.layer = ResearchLayer(self.store)
        self.backend = SQLiteVectorStore(str(self.root / 'active.db'))
        self.addCleanup(self.backend.close)
        self.layer.vector_store = self.backend
        self.layer.vector_provider = StubProvider()
        self.fact_id = self.store.remember('Synthetic independent retention probe', 'test')['id']
        self.assertEqual(self.layer.embed_current_memories()['embedded'], 1)

    def expire_and_purge(self):
        self.layer.set_retention(self.fact_id, '2000-01-01T00:00:00Z')
        receipt = self.snapshot('initial')
        self.assertEqual(receipt['counts']['local_payloads_purged'], 1)
        self.assertEqual(receipt['counts']['external_vector_jobs_pending'], 1)
        return receipt

    def snapshot(self, request_id):
        preview = self.store.retention_preview(now='2027-01-01T00:00:00Z')
        return self.store.retention_execute(
            now=preview['now'], policy_version=preview['policy_version'],
            preview_hash=preview['preview_hash'], confirmed=True, request_id=request_id)

    def assert_held(self, worker, original):
        self.assertEqual((worker['completed'], worker['pending']), (0, 1))
        with self.store._connection() as db:
            jobs = [dict(r) for r in db.execute('SELECT status,unknown_target FROM forget_cleanup_jobs')]
        self.assertEqual(jobs, [{'status': 'pending', 'unknown_target': 0}])
        fresh = self.snapshot('after')
        self.assertEqual(fresh['counts']['external_vector_jobs_pending'], 1)
        self.assertTrue(self.store.retention_receipt('after')['valid'])
        self.assertEqual(self.store.retention_receipt('initial')['receipt'], original)

    def test_same_path_UUID_preserving_replacement_cannot_discharge_moved_original(self):
        old_identity = self.backend.retention_identity()
        original_receipt = self.expire_and_purge()
        self.backend.close()
        active = self.root / 'active.db'
        retained = self.root / 'original-moved.db'
        active.rename(retained)
        shutil.copyfile(retained, active)
        replacement = SQLiteVectorStore(str(active))
        self.addCleanup(replacement.close)
        original = SQLiteVectorStore(str(retained), read_only=True)
        self.addCleanup(original.close)
        self.assertFalse(active.samefile(retained))
        self.assertEqual(replacement.db.execute('SELECT storage_uuid FROM palimpsest_vector_identity').fetchone(),
                         original.db.execute('SELECT storage_uuid FROM palimpsest_vector_identity').fetchone())
        self.layer.vector_store = replacement
        worker = self.layer.forget_cleanup_process()
        self.assert_held(worker, original_receipt)
        self.assertNotEqual(replacement.retention_identity(), old_identity)
        self.assertIsNotNone(replacement.get(self.fact_id))
        self.assertIsNotNone(original.get(self.fact_id))

    def test_backend_transaction_rollback_cannot_restore_acknowledged_delete(self):
        original_receipt = self.expire_and_purge()
        try:
            with self.backend.transaction():
                # A real unrelated caller write must not be committed by cleanup.
                self.backend.upsert('caller-unrelated', [1, 0], {})
                worker = self.layer.forget_cleanup_process()
                self.assertTrue(self.backend.db.in_transaction)
                raise RuntimeError('synthetic caller rollback')
        except RuntimeError as exc:
            self.assertEqual(str(exc), 'synthetic caller rollback')
        self.assertIsNotNone(self.backend.get(self.fact_id))
        self.assertIsNone(self.backend.get('caller-unrelated'))
        self.assert_held(worker, original_receipt)
        self.assertEqual(worker['reason_code'], 'vector_backend_transaction_active')
        # A standalone retry commits the actual delete before source completion.
        retry = self.layer.forget_cleanup_process()
        self.assertEqual((retry['completed'], retry['pending']), (1, 0))
        reopened = SQLiteVectorStore(str(self.root / 'active.db'), read_only=True)
        self.addCleanup(reopened.close)
        self.assertIsNone(reopened.get(self.fact_id))
        self.assertEqual(self.store.retention_receipt('initial')['receipt'], original_receipt)

    def test_live_connection_path_replacement_is_unknown_until_original_restored(self):
        old_identity = self.backend.retention_identity()
        original_receipt = self.expire_and_purge()
        active = self.root / 'active.db'
        retained = self.root / 'original-moved.db'
        active.rename(retained)
        shutil.copy2(retained, active)  # Also preserve copyable file metadata.
        self.assertIsNone(self.backend.retention_identity())
        self.assert_held(self.layer.forget_cleanup_process(), original_receipt)
        self.assertIsNotNone(self.backend.get(self.fact_id))
        replacement = SQLiteVectorStore(str(active), read_only=True)
        self.addCleanup(replacement.close)
        self.assertNotEqual(replacement.retention_identity(), old_identity)
        self.assertIsNotNone(replacement.get(self.fact_id))
        replacement.close()
        active.unlink()
        retained.rename(active)
        self.assertEqual(self.backend.retention_identity(), old_identity)
        self.assertEqual(self.layer.forget_cleanup_process()['pending'], 0)
        self.assertIsNone(self.backend.get(self.fact_id))

    def test_raw_backend_transaction_is_held_without_committing_unrelated_work(self):
        original_receipt = self.expire_and_purge()
        self.backend.db.execute('BEGIN')
        self.backend.db.execute('INSERT INTO palimpsest_vectors VALUES(?,?,?)',
                                ('caller-unrelated', '[1,0]', '{}'))
        worker = self.layer.forget_cleanup_process()
        self.assertTrue(self.backend.db.in_transaction)
        self.assertIsNotNone(self.backend.get(self.fact_id))
        self.backend.db.rollback()
        self.assertIsNone(self.backend.get('caller-unrelated'))
        self.assert_held(worker, original_receipt)
        self.assertEqual(worker['reason_code'], 'vector_backend_transaction_active')

    def test_standalone_delete_is_visible_before_lost_source_ack_and_retry(self):
        original_receipt = self.expire_and_purge()
        observed = []
        def lost_ack(*args):
            observer = SQLiteVectorStore(str(self.root / 'active.db'), read_only=True)
            try:
                # Independent SQLite connection sees the committed delete before
                # the source acknowledgement is even attempted.
                self.assertIsNone(observer.get(self.fact_id))
                self.assertFalse(self.backend.db.in_transaction)
                observed.append(True)
            finally:
                observer.close()
            raise RuntimeError('synthetic lost source acknowledgement')
        with patch('palimpsest.vector_invalidation.acknowledge', side_effect=lost_ack):
            worker = self.layer.forget_cleanup_process()
        self.assertEqual(observed, [True])
        self.assertEqual(worker['failed'], 1)
        self.assert_held(worker, original_receipt)
        self.assertIsNone(self.backend.get(self.fact_id))
        retry = self.layer.forget_cleanup_process()
        self.assertEqual((retry['completed'], retry['pending']), (1, 0))

    def test_materialization_cannot_discharge_cleanup_inside_backend_transaction(self):
        with self.store.transaction() as db:
            db.execute('UPDATE memories SET content=? WHERE id=?',
                       ('Synthetic changed source', self.fact_id))
        calls = len(self.layer.vector_provider.calls)
        before = self.backend.get(self.fact_id)
        with self.backend.transaction():
            self.backend.upsert('caller-unrelated', [1, 0], {})
            with self.assertRaisesRegex(ValueError, 'caller-owned backend transaction'):
                self.layer.embed_current_memories()
            self.assertTrue(self.backend.db.in_transaction)
        self.assertEqual(len(self.layer.vector_provider.calls), calls)
        self.assertEqual(self.backend.get(self.fact_id), before)
        self.assertEqual(len(self.store.forget_cleanup_jobs()), 1)
        self.assertEqual(self.layer.forget_cleanup_process()['pending'], 0)
        self.assertIsNone(self.backend.get(self.fact_id))
        self.assertIsNotNone(self.backend.get('caller-unrelated'))

    def test_provider_started_transaction_is_not_committed_by_late_materialization(self):
        from types import SimpleNamespace
        with self.store.transaction() as db:
            db.execute('UPDATE memories SET content=? WHERE id=?',
                       ('Synthetic changed source', self.fact_id))
        before = self.backend.get(self.fact_id)
        def provider_transaction(texts):
            self.backend.db.execute('BEGIN')
            self.backend.db.execute('INSERT INTO palimpsest_vectors VALUES(?,?,?)',
                                    ('caller-unrelated', '[1,0]', '{}'))
            return SimpleNamespace(model_id='stub-v1', dimension=2, normalized=True,
                                   vectors=[(1., 0.) for _ in texts])
        self.layer.vector_provider.hook = provider_transaction
        self.assertEqual(self.layer.embed_current_memories()['embedded'], 0)
        self.assertTrue(self.backend.db.in_transaction)
        self.assertEqual(self.backend.get(self.fact_id), before)
        self.backend.db.rollback()
        self.assertIsNone(self.backend.get('caller-unrelated'))
        self.assertEqual(len(self.store.forget_cleanup_jobs()), 1)

    def test_unavailable_file_fence_is_unknown_without_deleting_registered_row(self):
        original_receipt = self.expire_and_purge()
        # Capability failure only; neither deletion nor its result is mocked.
        with patch('palimpsest.vector_store._file_instance', return_value=None):
            self.assertIsNone(self.backend.retention_identity())
            worker = self.layer.forget_cleanup_process()
        self.assert_held(worker, original_receipt)
        self.assertEqual(worker['reason_code'], 'vector_backend_identity_unknown')
        self.assertIsNotNone(self.backend.get(self.fact_id))
        self.assertEqual(self.layer.forget_cleanup_process()['pending'], 0)


if __name__ == '__main__':
    unittest.main()
