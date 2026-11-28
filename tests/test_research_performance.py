"""Research-owned regression probes: real reranking, disposable synthetic DBs."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import unittest

from evaluation.numeric_provider import NumericFixtureProvider, materialize_fixture_vectors
from evaluation.offline import ACTOR, fixture_service, isolated_environment, remember
from palimpsest.vector_identity import GENERATION_POLICY


class ResearchPerformanceTests(unittest.TestCase):
    def setUp(self):
        self.environment = isolated_environment()
        self.environment.__enter__()
        self.addCleanup(self.environment.__exit__, None, None, None)
        self.fixture = fixture_service()
        self.service = self.fixture.__enter__()
        self.addCleanup(self.fixture.__exit__, None, None, None)
        for index in range(50):
            remember(self.service, f'Cedar gateway owner is Mira for shard {index}', visibility='workspace')
        self.vectors = materialize_fixture_vectors(self.service, 50, ACTOR)
        self.layer = self.service.research
        self.store = self.service.store
        self.candidates = self.store.search('Cedar gateway owner', limit=50, resolve=False, principal=ACTOR)
        self.assertEqual(len(self.candidates), 50)

    def rerank(self, provider=None):
        return self.layer._vector_rerank_candidates('Cedar gateway owner', self.candidates,
                                                  provider or NumericFixtureProvider(), self.vectors, 5)

    def test_fifty_candidates_use_bounded_sql_not_four_queries_each(self):
        statements = []
        connection = self.store._connection

        @contextmanager
        def traced(*args, **kwargs):
            with connection(*args, **kwargs) as db:
                db.set_trace_callback(statements.append)
                try:
                    yield db
                finally:
                    db.set_trace_callback(None)

        self.store._connection = traced
        rows = self.rerank()
        self.assertEqual(len(rows), 5)
        selects = [sql for sql in statements if sql.lstrip().upper().startswith('SELECT')]
        self.assertLessEqual(len(selects), 4, f'{len(selects)} SELECTs for 50 candidates')
        self.assertTrue(all(row['retrieval_method'] == 'deterministic+vector-rerank' for row in rows))

    def test_late_mutations_including_aba_fail_closed(self):
        original = NumericFixtureProvider()
        for field, value in [('content', 'changed'), ('visibility', 'private'),
                             ('provenance_complete', 0), ('namespace', 'elsewhere')]:
            with self.subTest(field=field):
                candidate = self.candidates[-1]
                before = candidate[field]
                class MutatingProvider(NumericFixtureProvider):
                    def embed(inner, texts):
                        with self.store.transaction() as db:
                            db.execute(f'UPDATE memories SET {field}=? WHERE id=?', (value, candidate['id']))
                            db.execute(f'UPDATE memories SET {field}=? WHERE id=?', (before, candidate['id']))
                        return original.embed(texts)
                with self.assertRaises(ValueError):
                    self.rerank(MutatingProvider())
                self.layer.embed_current_memories(limit=50, principal=ACTOR)
                self.candidates = self.store.search('Cedar gateway owner', limit=50, resolve=False, principal=ACTOR)
                self.layer._query_embedding_cache.clear()

    def test_pending_due_and_malformed_deadlines_block_before_provider(self):
        fact_id = self.candidates[-1]['id']
        for deadline in (None, 'malformed', '2000-01-01T00:00:00Z'):
            with self.subTest(deadline=deadline):
                with self.store.transaction() as db:
                    db.execute("UPDATE forget_cleanup_jobs SET status='pending',not_before=? WHERE fact_id=?", (deadline, fact_id))
                provider = NumericFixtureProvider()
                with self.assertRaises(ValueError):
                    self.rerank(provider)
                self.assertEqual(provider.calls, 0)

    def test_future_pending_does_not_block_compatible_record(self):
        future = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
        with self.store.transaction() as db:
            db.execute("UPDATE forget_cleanup_jobs SET status='pending',not_before=? WHERE fact_id=?",
                       (future, self.candidates[-1]['id']))
        self.assertEqual(len(self.rerank()), 5)

    def test_completed_history_cannot_reuse_missing_backend_from_ram(self):
        self.rerank()
        provider = NumericFixtureProvider()
        row = self.candidates[-1]
        key = (id(provider), id(self.vectors), GENERATION_POLICY,
               self.store.namespace, self.store.workspace, provider.model_id, provider.dimension,
               row['id'], row['vector_revision'], hashlib.sha256(row['content'].encode()).hexdigest())
        self.layer._embedding_cache[key] = self.vectors.records[row['id']][0]
        del self.vectors.records[row['id']]
        with self.assertRaises(ValueError):
            self.rerank(provider)
        self.assertEqual(provider.calls, 0)

    def test_cleanup_job_rearmed_during_provider_call_blocks_final_fence(self):
        outer = self
        class RearmingProvider(NumericFixtureProvider):
            def embed(self, texts):
                with outer.store.transaction() as db:
                    db.execute("UPDATE forget_cleanup_jobs SET status='pending',not_before=NULL WHERE fact_id=?",
                               (outer.candidates[-1]['id'],))
                return super().embed(texts)
        with self.assertRaises(ValueError):
            self.rerank(RearmingProvider())

    def test_empty_negative_query_never_calls_provider(self):
        provider = NumericFixtureProvider()
        rows = self.layer.hybrid_search('quantum banana telescope', provider, self.vectors, principal=ACTOR)
        self.assertEqual(rows, [])
        self.assertEqual(provider.calls, 0)


if __name__ == '__main__':
    unittest.main()
