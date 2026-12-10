"""Offline acceptance: real SQLite search and authority search over an in-memory transport.

The authority fixture delivers candidates, not OpenSearch analyzer or kNN rankings.
"""
import hashlib
import json
import subprocess
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from benchmarks import bench_authority_retrieval as bench
from benchmarks import bench_authority_retrieval_heldout as heldout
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

    def test_distinct_queries_and_stale_controls(self):
        cases = self.fixture['cases']
        self.assertEqual(len({case['id'] for case in cases}), len(cases))
        by_phase_query = {(case['phase'], case['query']): case for case in cases}
        self.assertEqual(len(by_phase_query), len(cases))
        for case in cases:
            if case['kind'] == 'stale_negative':
                with self.subTest(case=case['id']):
                    control = by_phase_query[('before', case['query'])]
                    self.assertEqual(control['kind'], 'positive')
                    self.assertEqual(control['relevant'], case['forbidden'])

    def assert_quality(self, report):
        # Observed fixture results, not parity targets. Keep misses visible without changing labels.
        self.assertEqual(report['metrics'], {
            'recall_at_k': {'value': 0.8, 'cases': 10},
            'top1': {'value': 0.8, 'cases': 10},
            'no_answer_abstention': {'value': 1.0, 'cases': 5},
            'stale_negative_abstention': {'value': 1.0, 'cases': 4},
            'stale_leak_at_k': {'value': 0.0, 'cases': 15},
        })
        self.assertEqual({row['id'] for row in report['cases'] if row['relevant'] and not row['ranked']},
                         {'oven-temperature-live', 'oven-current-setpoint'})
        self.assertEqual(report['latency_ms']['samples'], 38)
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

    def test_heldout_scoring_reports_both_backends_without_claiming_stale_delivery(self):
        @contextmanager
        def authority_fixture(*, expected_version):
            self.assertEqual(expected_version, heldout.OPENSEARCH_VERSION)
            store = OpenSearchAuthority(RefreshLagFixture(), bench.TokenHashEmbedder(), bench.NAMESPACE, 'heldout')
            store.initialize()
            yield store, {}

        with patch.object(bench, 'disposable_authority', authority_fixture):
            report = heldout.run_live()
        self.assert_quality(report['sqlite']['common'])
        self.assert_quality(report['authority']['common'])
        self.assertEqual(report['configuration']['sqlite'], 'Store.search_hybrid')
        self.assertEqual(report['configuration']['authority'], 'OpenSearchAuthority.search')
        self.assertEqual([case['id'] for case in report['sqlite']['common']['cases']],
                         [case['id'] for case in report['authority']['common']['cases']])
        self.assertIs(report['stale_candidate_delivery_verified'], False)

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

    def test_report_distinguishes_staged_candidate_from_same_head(self):
        @contextmanager
        def authority_fixture(*, expected_version):
            store = OpenSearchAuthority(RefreshLagFixture(), bench.TokenHashEmbedder(), bench.NAMESPACE, 'heldout')
            store.initialize()
            yield store, {}

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            def git(*args):
                return subprocess.check_output(['git', '-C', tmp, *args]).strip().decode()

            git('init', '-q', '--template=')
            tracked = root / 'tracked.py'
            tracked.write_text('VERSION = 1\n')
            git('add', '--', tracked.name)
            git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
                'commit', '-qm', 'fixture')
            with patch.object(bench, 'ROOT', root), patch.object(bench, 'disposable_authority', authority_fixture):
                base = heldout.run_live()
                tracked.write_text('VERSION = 2\n')
                git('add', '--', tracked.name)
                candidate = heldout.run_live()
                self.assertEqual(candidate['base_revision'], base['base_revision'])
                self.assertIsNone(base['source']['tracked_patch_sha256'])
                self.assertRegex(candidate['source']['tracked_patch_sha256'], r'^[0-9a-f]{64}$')
                tracked.write_text('VERSION = 3\n')
                changed = heldout.run_live()
                self.assertNotEqual(candidate['source']['tracked_patch_sha256'],
                                    changed['source']['tracked_patch_sha256'])

                @contextmanager
                def changing_source(*, expected_version):
                    with authority_fixture(expected_version=expected_version) as result:
                        yield result
                    tracked.write_text('VERSION = 4\n')

                with patch.object(bench, 'disposable_authority', changing_source):
                    with self.assertRaisesRegex(RuntimeError, 'tracked benchmark source changed'):
                        heldout.run_live()

    def test_independent_fixture_scores_only_with_matching_frozen_bytes(self):
        @contextmanager
        def authority_fixture(*, expected_version):
            store = OpenSearchAuthority(RefreshLagFixture(), bench.TokenHashEmbedder(), bench.NAMESPACE, 'heldout')
            store.initialize()
            yield store, {}

        with tempfile.TemporaryDirectory(prefix='.heldout-', dir=bench.ROOT) as tmp:
            path = Path(tmp) / 'independent.json'
            fixture = {**self.fixture, 'version': 'independent-test'}
            frozen = json.dumps(fixture).encode()
            path.write_bytes(frozen)
            digest = hashlib.sha256(frozen).hexdigest()
            with patch.object(bench, 'disposable_authority', side_effect=authority_fixture) as authority:
                report = heldout.run_live(fixture_path=path, fixture_sha256=digest)
                self.assertEqual(report['fixture'], {
                    'file': path.name, 'version': 'independent-test', 'sha256': digest,
                })
                self.assert_quality(report['sqlite']['common'])
                self.assert_quality(report['authority']['common'])
                with self.assertRaisesRegex(ValueError, 'unavailable for the stale probe'):
                    heldout.run_live(stale_probe=True, fixture_path=path, fixture_sha256=digest)
                path.write_bytes(frozen + b'\n')
                with self.assertRaisesRegex(ValueError, 'fixture SHA-256 mismatch'):
                    heldout.run_live(fixture_path=path, fixture_sha256=digest)
                authority.assert_called_once_with(expected_version=heldout.OPENSEARCH_VERSION)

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
        controls = {'neighbor-live': ['mandrel-active'], 'correct-value': ['tide-west']}
        for case in self.fixture['cases']:
            case_id = case['id']
            if case['kind'] != 'stale_negative' and case_id not in controls:
                continue
            with self.subTest(case=case_id):
                backend.delivered.clear()
                backend.readbacks.clear()
                [row] = bench.measure(store.search, [case], self.by_content, K, REPEATS)
                self.assertEqual(row['rankings'], [controls.get(case_id, [])] * REPEATS)
                if case['kind'] == 'stale_negative':
                    [key] = case['forbidden']
                    ident = seeded[key]['id']
                    pre_write = next(hit for hit in backend.stale if hit['_id'] == ident)
                    current = backend.documents[ident]
                    self.assertLess(pre_write['_seq_no'], current['_seq_no'])
                    self.assertEqual(current['_source']['state'], 'active' if key == old else 'forgotten')
                    self.assertTrue(backend.delivered)
                    self.assertTrue(all((ident, pre_write['_seq_no']) in batch for batch in backend.delivered))
                    self.assertEqual(len(backend.readbacks), REPEATS)
                    for path, ids, docs in backend.readbacks:
                        self.assertIn('realtime=true', path.partition('?')[2].split('&'))
                        self.assertIn(ident, ids)
                        self.assertIn(current, docs)
