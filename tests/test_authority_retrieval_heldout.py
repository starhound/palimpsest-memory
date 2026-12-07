"""Offline acceptance: real SQLite search and authority search over an in-memory transport.

The authority fixture delivers candidates, not OpenSearch analyzer or kNN rankings.
"""
import json
import tempfile
import unittest
from pathlib import Path

from benchmarks import bench_authority_retrieval as bench
from benchmarks.bench_authority_retrieval_heldout import FIXTURE, REPEATS, K
from palimpsest.opensearch_authority import OpenSearchAuthority
from tests.test_opensearch_authority import OpenSearchFixture


class RefreshLagFixture(OpenSearchFixture):
    """Keep pre-write candidates visible while realtime readback sees the write."""
    dimension = bench.TokenHashEmbedder.dimension

    def __init__(self):
        super().__init__()
        self.delivered = []
        self.readbacks = []

    def _request(self, method, path, body=None, **kwargs):
        response = super()._request(method, path, body, **kwargs)
        if method == 'POST' and path.startswith('/_search?'):
            envelope = response['hits']
            assert isinstance(envelope, dict)
            self.delivered.append([(hit['_id'], hit['_seq_no']) for hit in envelope['hits']])
        elif method == 'POST' and path.startswith('/_mget?'):
            assert body is not None
            self.readbacks.append((path, body['ids'], response['docs']))
        return response


class HeldoutRetrievalTests(unittest.TestCase):
    def setUp(self):
        self.fixture = json.loads(FIXTURE.read_bytes())
        self.by_content = {text: key for key, text in self.fixture['documents'].items()}
        self.assertEqual(len(self.by_content), len(self.fixture['documents']))

    def assert_quality(self, report):
        self.assertEqual(report['metrics'], {
            'recall_at_k': {'value': 1.0, 'cases': 6},
            'top1': {'value': 1.0, 'cases': 6},
            'no_answer_abstention': {'value': 1.0, 'cases': 3},
            'stale_negative_abstention': {'value': 1.0, 'cases': 2},
            'stale_leak_at_k': {'value': 0.0, 'cases': 9},
        })
        self.assertEqual(report['cases_with_repeat_rank_changes'], 0)

    def test_sqlite_hybrid(self):
        with tempfile.TemporaryDirectory(prefix='.heldout-', dir=bench.ROOT) as tmp:
            store = bench.sqlite_store(Path(tmp) / 'heldout.sqlite3', 'heldout')
            self.assert_quality(bench.evaluate_common(store, self.fixture, self.by_content, K, REPEATS))

    def test_authority_with_offline_candidates(self):
        backend = RefreshLagFixture()
        store = OpenSearchAuthority(backend, bench.TokenHashEmbedder(), bench.NAMESPACE, 'heldout')
        store.initialize()
        self.assert_quality(bench.evaluate_common(store, self.fixture, self.by_content, K, REPEATS,
                                                authority=True))

    def test_replacement_requires_current_candidate_sequence(self):
        backend = RefreshLagFixture()
        store = OpenSearchAuthority(backend, bench.TokenHashEmbedder(), bench.NAMESPACE, 'heldout')
        store.initialize()
        old, new = self.fixture['correction']
        documents = self.fixture['documents']
        original = store.remember(documents[old], bench.SOURCE)
        ident = original['id']
        old_hit = backend.documents[ident]
        replacement = store.correct(ident, documents[new], bench.SOURCE, original['revision'])
        current_hit = backend.documents[ident]
        self.assertLess(old_hit['_seq_no'], current_hit['_seq_no'])
        query = next(case['query'] for case in self.fixture['cases'] if case['id'] == 'replacement-live')

        # Hold the candidate payload and realtime document fixed; change only the hit sequence.
        for seq, expected in ((old_hit['_seq_no'], []), (current_hit['_seq_no'], [replacement])):
            with self.subTest(sequence=seq):
                backend.stale = [{**old_hit, '_seq_no': seq}]
                for _ in range(REPEATS):
                    backend.delivered.clear()
                    backend.readbacks.clear()
                    hits = store.search(query, limit=K)
                    self.assertTrue(backend.delivered)
                    self.assertTrue(all(batch == [(ident, seq)] for batch in backend.delivered),
                                    backend.delivered)
                    self.assertEqual(len(backend.readbacks), 1)
                    path, ids, docs = backend.readbacks[0]
                    self.assertIn('realtime=true', path.partition('?')[2].split('&'))
                    self.assertEqual(ids, [ident])
                    self.assertEqual(docs, [current_hit])
                    self.assertEqual([(hit['id'], hit['revision'], hit['content']) for hit in hits],
                                     [(row['id'], row['revision'], documents[new]) for row in expected])

    def test_authority_with_stale_candidates_and_live_controls(self):
        backend = RefreshLagFixture()
        store = OpenSearchAuthority(backend, bench.TokenHashEmbedder(), bench.NAMESPACE, 'heldout')
        store.initialize()
        documents = self.fixture['documents']
        seeded = {key: store.remember(documents[key], bench.SOURCE) for key in self.fixture['seed']}
        backend.stale = list(backend.documents.values())
        old, new = self.fixture['correction']
        withdrawn = self.fixture['withdrawal']
        store.correct(seeded[old]['id'], documents[new], bench.SOURCE, seeded[old]['revision'])
        store.forget(seeded[withdrawn]['id'], seeded[withdrawn]['revision'])
        cases = [case for case in self.fixture['cases'] if case['kind'] == 'stale_negative'
                 or case['id'] in ('neighbor-live', 'correct-value')]
        rows = bench.measure(store.search, cases, self.by_content, K, REPEATS)
        self.assertEqual({row['id']: row['rankings'] for row in rows}, {
            'old-setpoint-retired': [[], []], 'diameter-retired': [[], []],
            'neighbor-live': [['mandrel-active'], ['mandrel-active']],
            'correct-value': [['tide-west'], ['tide-west']],
        })
        for hit in backend.stale:
            if hit['_id'] in (seeded[old]['id'], seeded[withdrawn]['id']):
                self.assertTrue(any((hit['_id'], hit['_seq_no']) in batch for batch in backend.delivered))
                self.assertNotEqual(hit['_seq_no'], backend.documents[hit['_id']]['_seq_no'])
