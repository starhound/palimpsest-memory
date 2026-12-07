"""Issue #30: synthetic, bounded providers and isolated databases only."""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from palimpsest.embedding_provider import (
    EmbeddingProviderError,
    RemoteGPUEmbeddingProvider,
)
from palimpsest.research import ResearchLayer
from palimpsest.service import Service
from palimpsest.store import Store
from palimpsest.vector_adapters import RemoteVectorAdapter
from palimpsest.vector_identity import GENERATION_POLICY, identity
from palimpsest.vector_store import SQLiteVectorStore
from tests.embedding_transport_fixture import embedding_response
from tests.retention_fixtures import remember_verified


class StubProvider:
    model_id = 'stub-v1'
    dimension = 2

    def __init__(self):
        self.calls = []
        self.hook = None

    def embed(self, texts):
        self.calls.append(list(texts))
        if self.hook:
            return self.hook(texts)
        return SimpleNamespace(model_id=self.model_id, dimension=self.dimension,
                               normalized=True, vectors=[(1., 0.) for _ in texts])


class VectorProvenanceTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict('os.environ', {'PALIMPSEST_EMBEDDING_ENABLED': '0'})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / 'memories.db', namespace='n', workspace='w')
        self.research = ResearchLayer(self.store)
        self.backend = SQLiteVectorStore(str(Path(self.tmp.name) / 'vectors.db'))
        self.addCleanup(self.backend.close)
        self.provider = StubProvider()
        self.research.vector_store = self.backend
        self.research.vector_provider = self.provider
        self.fact = remember_verified(self.store, 'Casey relay provenance', 'test', backend=self.backend)

    def raw(self, vector, metadata):
        self.backend.db.execute('INSERT OR REPLACE INTO palimpsest_vectors VALUES(?,?,?)',
                                (self.fact['id'], json.dumps(vector), json.dumps(metadata)))
        self.backend.db.commit()

    def search(self):
        return self.research.embedding_search('Casey relay', limit=5)

    def test_persisted_identity_and_idempotent_reopen(self):
        self.assertEqual(self.research.embed_current_memories()['embedded'], 1)
        vector, meta = self.backend.get(self.fact['id'])
        self.assertEqual(meta['generation_policy'], GENERATION_POLICY)
        self.assertEqual(meta['content_sha256'], identity(self.fact, 'stub-v1', 2)['content_sha256'])
        self.assertEqual((meta['model_id'], meta['dimension'], meta['normalized'],
                          meta['namespace'], meta['workspace']), ('stub-v1', 2, True, 'n', 'w'))
        reopened = SQLiteVectorStore(str(Path(self.tmp.name) / 'vectors.db'))
        self.addCleanup(reopened.close)
        self.research.vector_store = reopened
        self.assertEqual(self.research.embed_current_memories()['unchanged'], 1)
        self.assertEqual(len(self.provider.calls), 1)
        self.assertEqual(self.search()[0]['retrieval_method'], 'deterministic+vector-rerank')

    def test_legacy_rows_are_not_rewritten_or_mixed(self):
        # This source has no reviewed target history, unlike the tracked baseline.
        self.store.forget(self.fact['id'])
        self.assertEqual(self.research.forget_cleanup_process()['pending'], 0)
        self.fact = remember_verified(self.store, 'Casey relay provenance', 'test')
        for metadata in ({}, {'model_id': 'stub-v1', 'dimension': 2},
                         identity(self.fact, 'other-model', 2)):
            with self.subTest(metadata=metadata):
                self.raw([1, 0], metadata)
                before = self.backend.get(self.fact['id'])
                rows = self.search()
                self.assertEqual(rows[0]['retrieval_method'], 'deterministic-fallback')
                self.assertEqual(self.backend.get(self.fact['id']), before)
                self.assertEqual(self.research.embed_current_memories(dry_run=True)['to_embed'], 1)
        self.assertTrue(all(batch == ['Casey relay'] for batch in self.provider.calls))
        self.assertEqual(self.research.embed_current_memories()['embedded'], 1)
        # Rewriting a legacy current row is not reviewed historical adoption.
        self.assertEqual(self.search()[0]['retrieval_method'], 'deterministic-fallback')
        self.assertEqual(self.research.forget_cleanup_process()['pending'], 1)

    def test_each_identity_change_fails_closed_even_after_warm_read(self):
        self.research.embed_current_memories()
        good_vector, good_meta = self.backend.get(self.fact['id'])
        for field, value in [('model_id', 'other'), ('dimension', 3), ('normalized', False),
                             ('namespace', 'other'), ('workspace', 'other'),
                             ('generation_policy', 'future-v2'), ('content_sha256', '0'*64)]:
            with self.subTest(field=field):
                self.raw(good_vector, good_meta)
                self.assertIn('embedding_score', self.search()[0])
                self.raw(good_vector, dict(good_meta, **{field: value}))
                self.assertEqual(self.search()[0]['retrieval_method'], 'deterministic-fallback')
        self.raw(good_vector, good_meta)
        self.provider.model_id = 'stub-v2'
        self.assertEqual(self.search()[0]['retrieval_method'], 'deterministic-fallback')
        self.provider.model_id = 'stub-v1'
        self.provider.dimension = 3
        self.assertEqual(self.search()[0]['retrieval_method'], 'deterministic-fallback')

    def test_content_change_excludes_persisted_vector(self):
        self.research.embed_current_memories()
        with self.store._connection(write=True) as db:
            db.execute('UPDATE memories SET content=? WHERE id=?', ('Casey relay changed', self.fact['id']))
        self.assertEqual(self.search()[0]['retrieval_method'], 'deterministic-fallback')
        self.assertEqual(self.research.embed_current_memories()['embedded'], 1)
        self.assertIn('embedding_score', self.search()[0])

    def test_bad_batches_rejected_before_any_write_direct_and_service(self):
        service = Service(self.store)
        service.research = self.research
        remember_verified(self.store, 'Casey second relay', 'test', backend=self.backend)
        bad = [((0, 0), 2, 'stub-v1', True), ((float('nan'), 1), 2, 'stub-v1', True),
               ((float('inf'), 1), 2, 'stub-v1', True), ((1, 0, 0), 2, 'stub-v1', True),
               ((1, 0), 2, 'other-model', True), ((1, 0), 2, 'stub-v1', False),
               ((1, 0), True, 'stub-v1', True)]
        for vector, dim, model, normalized in bad:
            for via_service in (False, True):
                with self.subTest(vector=vector, dimension=dim, service=via_service):
                    self.provider.hook = lambda texts: SimpleNamespace(
                        vectors=[(1, 0), vector], model_id=model, dimension=dim, normalized=normalized)
                    with self.assertRaises(ValueError):
                        if via_service:
                            service.dispatch('embed_current_memories', {'limit': 10})
                        else:
                            self.research.embed_current_memories()
                    self.assertEqual(self.backend.db.execute('SELECT count(*) FROM palimpsest_vectors').fetchone()[0], 0)

    def test_late_content_scope_policy_and_provider_changes_skip_write(self):
        changes = [('content', 'Casey revised relay'), ('workspace', 'elsewhere'),
                   ('namespace', 'elsewhere'), ('stale_status', 'stale'),
                   ('category', 'secret'), ('visibility', 'private')]
        for field, value in changes:
            with self.subTest(field=field):
                with self.store._connection() as db:
                    old = db.execute('SELECT '+field+' FROM memories WHERE id=?', (self.fact['id'],)).fetchone()[0]
                def late(texts):
                    with self.store._connection(write=True) as db:
                        db.execute('UPDATE memories SET '+field+'=? WHERE id=?', (value, self.fact['id']))
                    return SimpleNamespace(vectors=[(1, 0)], model_id='stub-v1', dimension=2)
                self.provider.hook = late
                self.assertEqual(self.research.embed_current_memories()['embedded'], 0)
                self.assertIsNone(self.backend.get(self.fact['id']))
                with self.store._connection(write=True) as db:
                    db.execute('UPDATE memories SET '+field+'=? WHERE id=?', (old, self.fact['id']))
        def late_model(texts):
            self.provider.model_id = 'new-model'
            return SimpleNamespace(vectors=[(1, 0)], model_id='stub-v1', dimension=2)
        self.provider.hook = late_model
        self.assertEqual(self.research.embed_current_memories()['embedded'], 0)

    def test_forget_cleanup_before_late_reply_cannot_resurrect(self):
        self.research.embed_current_memories()  # Known target permits real cleanup.
        self.provider.model_id = 'stub-v2'  # Force a new provider request.
        def late(texts):
            self.store.forget(self.fact['id'])
            self.assertEqual(self.research.forget_cleanup_process()['pending'], 0)
            return SimpleNamespace(vectors=[(1, 0)], model_id='stub-v2', dimension=2)
        self.provider.hook = late
        self.assertEqual(self.research.embed_current_memories()['embedded'], 0)
        self.assertIsNone(self.backend.get(self.fact['id']))
        self.assertEqual(self.search(), [])

    def test_cleanup_failure_retry_is_durable(self):
        self.research.embed_current_memories()
        self.store.forget(self.fact['id'])
        with patch.object(self.backend, 'delete', side_effect=RuntimeError('offline')):
            result = self.research.forget_cleanup_process()
        self.assertEqual((result['failed'], result['pending']), (1, 1))
        self.assertEqual(self.search(), [])
        self.assertEqual(self.research.forget_cleanup_process()['pending'], 0)
        self.assertIsNone(self.backend.get(self.fact['id']))

    def test_malformed_backend_records_fail_closed_without_write(self):
        meta = identity(self.fact, 'stub-v1', 2)
        for record in [([], meta), ([0, 0], meta), ([float('nan'), 0], meta),
                       ([float('inf'), 0], meta), ([2, 0], meta), ([1], meta),
                       ([1, 0], []), ('malformed',), {'bad': 'shape'}]:
            with self.subTest(record=record), patch.object(self.backend, 'get', return_value=record):
                self.assertEqual(self.search()[0]['retrieval_method'], 'deterministic-fallback')
        self.assertEqual(self.backend.db.execute('SELECT count(*) FROM palimpsest_vectors').fetchone()[0], 0)

    def test_low_level_writes_and_queries_reject_invalid_vectors(self):
        remote = RemoteVectorAdapter('http://127.0.0.1:9')
        for backend in (self.backend, remote):
            for vector in [[], [0, 0], [float('nan'), 1], [float('inf'), 1]]:
                with self.subTest(backend=type(backend).__name__, vector=vector):
                    with self.assertRaises(ValueError):
                        backend.upsert('bad', vector)
                    with self.assertRaises(ValueError):
                        backend.search(vector)
            with self.assertRaises(ValueError):
                backend.upsert('bad', [1, 0], {'dimension': 3})
            with self.assertRaises(ValueError):
                backend.upsert('bad', [1, 0], {'generation_policy': GENERATION_POLICY})

    def test_remote_malformed_matches_rejected(self):
        remote = RemoteVectorAdapter('http://127.0.0.1:9')
        for document in [{}, {'matches': None}, {'matches': {}}, []]:
            with self.subTest(document=document), patch.object(remote, '_call', return_value=document):
                with self.assertRaises(ValueError):
                    remote.search([1, 0])
        for row in [{'id': 'x', 'score': float('nan')}, {'id': 'x', 'score': float('inf')},
                    {'id': '', 'score': 1}, {'id': 'x', 'score': 1, 'metadata': []}]:
            with self.subTest(row=row), patch.object(remote, '_call', return_value={'matches': [row]}):
                with self.assertRaises(ValueError):
                    remote.search([1, 0])

    def test_query_and_candidate_batch_failure_fallback_on_all_public_routes(self):
        service = Service(self.store)
        service.research = self.research
        routes = [self.search,
                  lambda: self.research.hybrid_search('Casey relay', self.provider, self.backend),
                  lambda: service.dispatch('embedding_search', {'query': 'Casey relay'})['results'],
                  lambda: service.dispatch('search_hybrid', {'query': 'Casey relay'})['results']]
        for invalid_on in ('query', 'candidate'):
            for vector in [(0, 0), (float('nan'), 1), (float('inf'), 1), (1, 0, 0)]:
                for route in routes:
                    with self.subTest(stage=invalid_on, vector=vector, route=route):
                        self.research._embedding_cache.clear()
                        self.research._query_embedding_cache.clear()
                        def broken(texts):
                            is_query = texts == ['Casey relay']
                            values = vector if is_query == (invalid_on == 'query') else (1, 0)
                            return SimpleNamespace(vectors=[values for _ in texts],
                                                   model_id='stub-v1', dimension=2)
                        self.provider.hook = broken
                        rows = route()
                        self.assertEqual(rows[0]['id'], self.fact['id'])
                        self.assertEqual(rows[0]['retrieval_method'], 'deterministic-fallback')
                        self.assertEqual(self.research._embedding_cache, {})
                        self.assertIsNone(self.backend.get(self.fact['id']))

    def test_scoped_materialization_and_reads_do_not_mix_workspaces_or_namespaces(self):
        self.research.embed_current_memories()
        for namespace, workspace in [('n', 'other'), ('other', 'w')]:
            with self.subTest(namespace=namespace, workspace=workspace):
                other = Store(Path(self.tmp.name) / 'memories.db', namespace=namespace, workspace=workspace)
                layer = ResearchLayer(other)
                layer.vector_provider = StubProvider()
                layer.vector_store = self.backend
                fact = remember_verified(other, 'Casey relay provenance', 'test', backend=self.backend)
                self.assertEqual(layer.embed_current_memories()['eligible'], 1)
                self.assertEqual(self.backend.get(fact['id'])[1]['namespace'], namespace)
                self.assertEqual(self.backend.get(fact['id'])[1]['workspace'], workspace)
                rows = layer.embedding_search('Casey relay')
                self.assertEqual([row['id'] for row in rows], [fact['id']])
                self.assertEqual([row['id'] for row in self.search()], [self.fact['id']])

    def test_legacy_embeddings_table_is_not_a_vector_source(self):
        with self.store._connection(write=True) as db:
            db.execute('INSERT INTO embeddings VALUES(?,?,?)',
                       (self.fact['id'], '[0, 1]', 'legacy-model'))
        self.provider.hook = lambda texts: (_ for _ in ()).throw(RuntimeError('unavailable'))
        self.assertEqual(self.search()[0]['retrieval_method'], 'deterministic-fallback')
        with self.store._connection() as db:
            self.assertEqual(db.execute('SELECT vector,model FROM embeddings').fetchone()[:],
                             ('[0, 1]', 'legacy-model'))

    def test_mixed_compatible_and_legacy_records_keep_deterministic_order(self):
        other = remember_verified(self.store, 'Casey relay second provenance', 'test', backend=self.backend)
        self.research.embed_current_memories()
        self.backend.upsert(other['id'], [0, 1], {'model_id': 'legacy'})
        expected = [row['id'] for row in self.store.search('Casey relay', resolve=False)]
        rows = self.search()
        self.assertEqual([row['id'] for row in rows], expected)
        self.assertTrue(all(row['retrieval_method'] == 'deterministic-fallback' for row in rows))

    def test_large_finite_vectors_do_not_overflow_to_zero(self):
        self.backend.upsert('large', [1e308, 1e308], {'dimension': 2})
        vector, _ = self.backend.get('large')
        self.assertAlmostEqual(sum(x*x for x in vector), 1.0)
        self.assertEqual(self.backend.search([1e308, 1e308])[0].key, 'large')

    def test_late_retrieval_identity_changes_remove_vector_signal(self):
        for change in ('content', 'namespace', 'model', 'dimension'):
            with self.subTest(change=change):
                self.provider.hook = None
                self.research.embed_current_memories()
                self.research._embedding_cache.clear()
                self.research._query_embedding_cache.clear()
                def late(texts):
                    if change in ('content', 'namespace'):
                        with self.store._connection(write=True) as db:
                            db.execute('UPDATE memories SET '+change+'=? WHERE id=?',
                                       ('Casey relay changed' if change == 'content' else 'other', self.fact['id']))
                    elif change == 'model':
                        self.provider.model_id = 'other-model'
                    else:
                        self.provider.dimension = 3
                    return SimpleNamespace(vectors=[(1, 0) for _ in texts],
                                           model_id='stub-v1', dimension=2)
                self.provider.hook = late
                rows = self.search()
                if change in ('content', 'namespace'):
                    self.assertEqual(rows, [])
                else:
                    self.assertEqual(rows[0]['retrieval_method'], 'deterministic-fallback')
                self.provider.model_id = 'stub-v1'
                self.provider.dimension = 2
                with self.store._connection(write=True) as db:
                    db.execute('UPDATE memories SET content=?,namespace=? WHERE id=?',
                               (self.fact['content'], 'n', self.fact['id']))
                # #32 durably invalidates restored sources too. Discharge that
                # obligation before the next independent late-read probe.
                self.research.forget_cleanup_process()

    def test_sqlite_search_skips_corrupt_rows_without_repair(self):
        for vector, metadata in [([0, 0], {}), ([float('nan'), 1], {}),
                                 ([1, 0], {'dimension': 3}), ([1, 0], [])]:
            with self.subTest(vector=vector, metadata=metadata):
                self.raw(vector, metadata)
                before = self.backend.db.execute('SELECT vector,metadata FROM palimpsest_vectors').fetchone()
                self.assertEqual(self.backend.search([1, 0]), [])
                self.assertEqual(self.backend.db.execute('SELECT vector,metadata FROM palimpsest_vectors').fetchone(), before)

    def test_provider_malformed_response_model_indices_dimensions_and_norm(self):
        documents = [
            {'model': 'other', 'data': [{'index': 0, 'embedding': [1, 0]}]},
            {'data': [{'index': 1, 'embedding': [1, 0]}]},
            {'data': [{'index': 0, 'embedding': [0, 0]}]},
            {'data': [{'index': 0, 'embedding': [float('nan'), 1]}]},
            {'data': [{'index': 0, 'embedding': [1, 0]}, {'index': 0, 'embedding': [1, 0]}]},
            {'data': [{'index': 0, 'embedding': [1, 0]}, {'index': 1, 'embedding': [1, 0, 0]}]},
        ]
        for document in documents:
            with self.subTest(document=document):
                provider = RemoteGPUEmbeddingProvider('http://127.0.0.1:9', 'stub-v1')
                response = embedding_response(json.dumps(document).encode())
                with patch('palimpsest.embedding_provider.urlopen', return_value=response):
                    with self.assertRaisesRegex(EmbeddingProviderError, '^embedding provider returned invalid data$'):
                        provider.embed(['one', 'two'] if len(document['data']) == 2 else ['one'])
                self.assertIsNone(provider._dimension)


if __name__ == '__main__':
    unittest.main()
