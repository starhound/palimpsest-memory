"""Issue 10 backend-identity reproduction: synthetic SQLite only, no embeddings.

The final test is deliberately RED on be25d2e. Do not mark it expectedFailure:
cleanup on B must not discharge A's outstanding deletion obligation.
Backend injection is a trusted local harness seam, NOT a client dispatch option.
"""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from palimpsest.identity import Identity
from palimpsest.service import Service
from palimpsest.store import Store
from palimpsest.vector_store import SQLiteVectorStore


class RetentionBackendIdentityTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {
            'PALIMPSEST_EMBEDDING_ENABLED': '0',
            'PALIMPSEST_LANGFUSE_ENABLED': '0',
        })
        env.start()
        self.addCleanup(env.stop)
        # Fail rather than silently exercising an inherited provider endpoint.
        network = patch('socket.socket.connect', side_effect=AssertionError('network forbidden'))
        network.start()
        self.addCleanup(network.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'memory.db'
        self.paths = {name: Path(self.tmp.name) / (name + '.sqlite3') for name in ('A', 'B')}
        self.backends = {}
        for name, path in self.paths.items():
            backend = SQLiteVectorStore(str(path))
            self.backends[name] = backend
            self.addCleanup(backend.close)
        self.env = patch.dict(os.environ, {'PALIMPSEST_VECTOR_DB': str(self.paths['A'])})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.owner = Identity('owner', 'synthetic-deployment', 'w')
        self.store = Store(self.path, namespace='backend-identity-repro', workspace='w')
        self.service = Service(self.store)
        self.assertIsNone(self.service.research.vector_provider)
        self.assertIsNone(self.service.research.vector_store)
        self.service.research.vector_store = self.backends['A']
        self.row = self.call('remember', {
            'content': 'Synthetic Quenlax backend identity payload',
            'source': 'user', 'visibility': 'private',
        })
        # Public low-level SQLite API permits legacy/plaintext metadata. Normal
        # embed_current_memories writes identity/provenance, NOT this content key.
        self.backends['A'].upsert(self.row['id'], [1, 0], {
            'namespace': self.store.namespace, 'workspace': self.store.workspace,
            'content': self.row['content'],
        })
        self.call('set_retention', {
            'fact_id': self.row['id'], 'expires_at': '2000-01-01T00:00:00Z',
        })
        self.a_before = self.dump(self.backends['A'])

    def call(self, operation, args=None):
        return self.service.dispatch(operation, {} if args is None else args, principal=self.owner)

    @staticmethod
    def dump(backend):
        return '\n'.join(backend.db.iterdump())

    def execute(self, request_id):
        preview = self.call('retention_preview', {'now': '2027-01-01T00:00:00Z'})
        args = dict(now='2027-01-01T00:00:00Z', policy_version='retention-purge-v1',
                    preview_hash=preview['preview_hash'], confirmed=True, request_id=request_id)
        return self.call('retention_execute', args), args

    def purge(self):
        receipt, args = self.execute('initial-purge')
        self.assertEqual(receipt['counts']['local_payloads_purged'], 1)
        self.assertEqual(receipt['status'], 'partial_vector_cleanup_pending')
        self.assertEqual(receipt['external_vectors'], 'queued_not_certified')
        self.assertEqual(receipt['counts']['external_vector_jobs_pending'], 1)
        self.assertEqual(self.store.inspect(self.row['id'], principal=self.owner)['content'], '')
        self.assertEqual(self.call('search', {'query': 'Quenlax'})['results'], [])
        return receipt, args

    def reopen(self, name, attach=True):
        # New Service/Store handles, same synthetic source DB; no server restart.
        os.environ['PALIMPSEST_VECTOR_DB'] = str(self.paths[name])
        self.store = Store(self.path, namespace='backend-identity-repro', workspace='w')
        self.service = Service(self.store)
        self.assertIsNone(self.service.research.vector_provider)
        self.assertIsNone(self.service.research.vector_store)
        if attach:
            self.service.research.vector_store = self.backends[name]

    def completed_snapshot(self, original, args):
        # Historical receipt remains pending even after worker acknowledgement.
        self.assertEqual(self.call('retention_execute', args), original)
        verified = self.call('retention_receipt', {'request_id': 'initial-purge'})
        self.assertTrue(verified['valid'])
        self.assertEqual(verified['receipt'], original)
        final, _ = self.execute('post-cleanup-snapshot')
        self.assertEqual(final['status'], 'local_payload_purge_complete')
        self.assertEqual(final['external_vectors'], 'no_work')
        self.assertEqual(final['counts']['external_vector_jobs_pending'], 0)
        self.assertEqual(final['erasure_scope'], 'standalone_local_payload_only')
        self.assertTrue(self.call('retention_receipt', {'request_id': 'post-cleanup-snapshot'})['valid'])
        # Neither response identifies the backend whose deletion was acknowledged.
        for response in (original, final):
            self.assertNotIn(self.row['content'], json.dumps(response))
            self.assertNotIn('backend_id', response)
        return final

    def test_unchanged_A_control_purge_alone_does_not_delete_vector(self):
        self.purge()
        self.assertEqual(self.dump(self.backends['A']), self.a_before)
        self.assertEqual(self.backends['A'].get(self.row['id'])[1]['content'], self.row['content'])
        self.assertEqual(len(self.store.forget_cleanup_jobs(principal=self.owner)), 1)

    def test_legacy_same_backend_is_not_implicitly_adopted(self):
        original, args = self.purge()
        self.reopen('A')
        worker = self.call('forget_cleanup_process')
        self.assertEqual((worker['status'], worker['completed'], worker['pending']), ('retry_pending', 0, 1))
        self.assertEqual(worker['reason_code'], 'vector_backend_identity_unknown')
        self.assertEqual(self.dump(self.backends['A']), self.a_before)
        self.assertEqual(self.call('retention_execute', args), original)
        self.assertTrue(self.call('retention_receipt', {'request_id': 'initial-purge'})['valid'])

    def test_disabled_config_switch_refuses_to_acknowledge_without_backend(self):
        self.purge()
        self.reopen('B', attach=False)
        worker = self.call('forget_cleanup_process')
        self.assertEqual((worker['status'], worker['completed'], worker['pending']), ('retry_pending', 0, 1))
        self.assertEqual(worker['reason_code'], 'vector_store_unavailable')
        final, _ = self.execute('disabled-config-snapshot')
        self.assertEqual(final['status'], 'partial_vector_cleanup_pending')
        self.assertEqual(self.dump(self.backends['A']), self.a_before)

    def switched_backend_evidence(self):
        original, args = self.purge()
        self.reopen('B')
        b_before = self.dump(self.backends['B'])
        self.assertIsNone(self.backends['B'].get(self.row['id']))
        worker = self.call('forget_cleanup_process')
        self.assertEqual((worker['status'], worker['completed'], worker['failed'], worker['pending']),
                         ('retry_pending', 0, 0, 1))
        self.assertEqual(self.dump(self.backends['B']), b_before)
        self.assertEqual(len(self.store.forget_cleanup_jobs(principal=self.owner)), 1)
        self.assertEqual(self.call('retention_execute', args), original)
        return worker

    def test_switched_backend_legacy_hold_on_empty_B_leaves_A_unchanged(self):
        self.switched_backend_evidence()
        self.assertEqual(self.dump(self.backends['A']), self.a_before)
        self.assertEqual(self.backends['A'].get(self.row['id'])[1]['content'], self.row['content'])
        self.assertEqual(self.backends['A'].search([1, 0])[0].metadata['content'], self.row['content'])
        # Independent handle confirms persisted plaintext, not an object cache.
        reopened = SQLiteVectorStore(str(self.paths['A']), read_only=True)
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.get(self.row['id'])[1]['content'], self.row['content'])

    def test_regression_cleanup_on_B_must_not_certify_A_deleted(self):
        self.purge()
        self.reopen('B')
        worker = self.call('forget_cleanup_process')
        # Either actually delete A or keep its obligation unresolved. Do not
        # require automatic deletion where a conservative pending/HOLD is valid.
        self.assertTrue(self.backends['A'].get(self.row['id']) is None or worker['pending'] > 0,
                        'BUG: cleanup on empty B returned complete but A still contains plaintext')

    def configured_service(self, name):
        # Exercise ResearchLayer's real configuration constructor, not injection.
        from tests.test_vector_provenance import StubProvider
        env = {
            'PALIMPSEST_VECTOR_DB': str(self.paths[name]),
            'PALIMPSEST_EMBEDDING_ENABLED': '1',
            'REMOTE_GPU_EMBEDDING_URL': 'http://network-forbidden.invalid',
        }
        with patch.dict(os.environ, env), patch(
                'palimpsest.embedding_provider.RemoteGPUEmbeddingProvider.from_environment',
                return_value=StubProvider()):
            self.service = Service(self.store)
        os.environ['PALIMPSEST_VECTOR_DB'] = str(self.paths[name])
        self.addCleanup(self.service.research.vector_store.close)
        return self.service

    def configured_materialization(self):
        self.configured_service('A')
        fact = self.call('remember', {'content': 'Synthetic configured provider record', 'source': 'user'})
        result = self.call('embed_current_memories', {'limit': 10})
        self.assertEqual(result['embedded'], 1)
        record = self.backends['A'].get(fact['id'])
        self.assertIn('source_revision', record[1])
        self.assertNotIn('content', record[1])  # Normal metadata is NOT legacy plaintext.
        self.call('set_retention', {'fact_id': fact['id'], 'expires_at': '2000-01-01T00:00:00Z'})
        self.execute('configured-purge')
        return fact, record

    def test_actual_configured_switch_with_fake_provider_stays_pending(self):
        fact, record = self.configured_materialization()
        self.configured_service('B')
        worker = self.call('forget_cleanup_process')
        self.assertEqual((worker['completed'], worker['pending']), (0, 2))
        self.assertIn(worker['reason_code'], {'vector_backend_identity_unknown', 'vector_backend_identity_mismatch'})
        self.assertEqual(self.backends['A'].get(fact['id']), record)
        final, _ = self.execute('configured-switch-snapshot')
        self.assertEqual(final['status'], 'partial_vector_cleanup_pending')
        self.assertTrue(self.call('retention_receipt', {'request_id': 'configured-switch-snapshot'})['valid'])

    def test_present_copy_on_B_does_not_prove_prior_A_deleted(self):
        fact, record = self.configured_materialization()
        self.backends['B'].upsert(fact['id'], *record)
        self.configured_service('B')
        worker = self.call('forget_cleanup_process')
        self.assertEqual((worker['completed'], worker['pending']), (0, 2))
        self.assertEqual(self.backends['A'].get(fact['id']), record)

    def test_configured_same_backend_deletes_but_unbound_obligation_holds(self):
        fact, _ = self.configured_materialization()
        worker = self.call('forget_cleanup_process')
        self.assertIsNone(self.backends['A'].get(fact['id']))
        self.assertIsNotNone(self.backends['A'].get(self.row['id']))
        self.assertEqual((worker['completed'], worker['pending']), (1, 1))
        retried = self.call('forget_cleanup_process')
        self.assertEqual((retried['completed'], retried['pending']), (0, 1))
        with self.store._connection() as db:
            self.assertTrue(all(r[0] >= 2 for r in db.execute("SELECT retry_count FROM forget_cleanup_jobs WHERE unknown_target=1")))

    def test_configured_A_attached_B_is_refused_without_deleting_B(self):
        self.purge()
        self.backends['B'].upsert(self.row['id'], [1, 0], {'namespace': self.store.namespace, 'workspace': 'w'})
        self.service.research.vector_store = self.backends['B']
        before = self.dump(self.backends['B'])
        worker = self.call('forget_cleanup_process')
        self.assertEqual((worker['completed'], worker['pending']), (0, 1))
        # Config A is not evidence of a historical destination for this row.
        self.assertEqual(worker['reason_code'], 'vector_backend_identity_unknown')
        self.assertEqual(self.dump(self.backends['B']), before)

    def test_external_backend_delete_is_not_assumed_to_prove_erasure(self):
        from unittest.mock import Mock
        self.purge()
        external = Mock()
        self.service.research.vector_store = external
        worker = self.call('forget_cleanup_process')
        self.assertEqual((worker['completed'], worker['pending']), (0, 1))
        self.assertEqual(worker['reason_code'], 'vector_backend_identity_unknown')
        external.delete.assert_not_called()


if __name__ == '__main__':
    unittest.main()
