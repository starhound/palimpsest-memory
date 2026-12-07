import unittest
from unittest.mock import Mock

from benchmarks import bench_authority_retrieval as bench


class RetrievalBenchmarkTests(unittest.TestCase):
    def test_macro_recall_top1_abstention_and_leaks_are_independent(self):
        rows = [
            dict(kind='positive', relevant=['a', 'b'], forbidden=['old'], ranked=['old', 'a', 'a', 'b']),
            dict(kind='positive', relevant=['c'], forbidden=[], ranked=['c']),
            dict(kind='no_answer', relevant=[], forbidden=[], ranked=[]),
            dict(kind='no_answer', relevant=[], forbidden=[], ranked=['unrelated']),
            dict(kind='stale_negative', relevant=[], forbidden=['old'], ranked=['replacement']),
            dict(kind='stale_negative', relevant=[], forbidden=['old'], ranked=['old']),
        ]
        metrics = bench.score(rows, k=3)
        self.assertEqual(metrics['recall_at_k'], {'value': 0.75, 'cases': 2})
        self.assertEqual(metrics['top1'], {'value': 0.5, 'cases': 2})
        self.assertEqual(metrics['no_answer_abstention'], {'value': 0.5, 'cases': 2})
        self.assertEqual(metrics['stale_negative_abstention'], {'value': 0.0, 'cases': 2})
        self.assertEqual(metrics['stale_leak_at_k'], {'value': 2 / 3, 'cases': 3})
        self.assertEqual(bench.score([], 3)['top1'], {'value': None, 'cases': 0})

    def test_embedder_is_deterministic_and_label_blind(self):
        embedder = bench.TokenHashEmbedder()
        result = embedder.embed(['Fern fern lantern', 'Lantern FERN fern', '', 'elsewhere'])
        self.assertEqual(result.vectors[0], result.vectors[1])
        self.assertEqual(result.vectors[2], embedder.embed(['!']).vectors[0])
        self.assertNotEqual(result.vectors[0], result.vectors[3])
        for vector in result.vectors:
            self.assertEqual(len(vector), embedder.dimension)
            self.assertAlmostEqual(sum(value ** 2 for value in vector), 1.0)

    def test_offline_sqlite_positive_controls_and_source_hash_drift(self):
        report = bench.run(live=False, k=5, repeats=2)
        self.assertEqual(report['authority']['status'], 'not_run')
        sqlite = report['sqlite']
        self.assertEqual(sqlite['common']['latency_ms']['samples'], 24)
        common = {row['id']: row for row in sqlite['common']['cases']}
        self.assertIn('rivet-old', common['before-correction']['ranked'])
        self.assertIn('pollen-withdrawn', common['before-withdrawal']['ranked'])
        self.assertIn('rivet-current', common['corrected-control']['ranked'])
        self.assertNotIn('rivet-old', common['corrected-control']['ranked'])
        self.assertNotIn('pollen-withdrawn', common['withdrawn-only']['ranked'])
        for row in common.values():
            expected = {'rivet-old', 'pollen-withdrawn'} if row['phase'] == 'after' else set()
            self.assertEqual(set(row['forbidden']), expected)
        self.assertEqual(sqlite['common']['metrics']['stale_leak_at_k'], {'value': 0.0, 'cases': 10})
        before, after = sqlite['source_drift']['cases']
        self.assertEqual(before['ranked'], ['glimmer-source'])
        self.assertEqual(after['ranked'], [])
        self.assertEqual(sqlite['source_drift']['events'], ['revalidated', 'superseded'])
        self.assertEqual(report['unverified']['authority_live_source_evidence']['case_ids'],
                         ['source-before', 'source-changed'])

    def test_search_failures_do_not_count_as_abstention(self):
        search = Mock(side_effect=RuntimeError('backend unavailable'))
        case = {'id': 'x', 'query': 'unknown', 'kind': 'no_answer', 'relevant': [], 'forbidden': []}
        with self.assertRaisesRegex(RuntimeError, 'backend unavailable'):
            bench.measure(search, [case], {}, k=3, repeats=1)

    def test_wrong_cluster_refuses_before_index_access(self):
        backend = Mock()
        backend._request.return_value = {
            'cluster_name': 'another-cluster', 'cluster_uuid': 'id', 'version': {'distribution': 'opensearch'},
        }
        with self.assertRaisesRegex(RuntimeError, 'disposable'):
            bench.verify_cluster(backend)
        backend._request.assert_called_once_with('GET', '/', root=True)

    def test_cleanup_refuses_changed_cluster_and_index(self):
        backend = Mock(index='palimpsest-retrieval-eval-' + 'a' * 32)
        root = {'cluster_name': bench.CLUSTER, 'cluster_uuid': 'different',
                'version': {'distribution': 'opensearch'}}
        backend._request.return_value = root
        with self.assertRaisesRegex(RuntimeError, 'identity changed'):
            bench.cleanup_index(backend, 'expected', {}, 'index-id')
        backend._request.assert_called_once_with('GET', '/', root=True)
        backend.reset_mock()
        root['cluster_uuid'] = 'expected'
        backend._request.side_effect = [root, {backend.index: {
            'aliases': {}, 'settings': {'index': {'uuid': 'replacement'}}, 'mappings': {'_meta': {}},
        }}]
        with self.assertRaisesRegex(RuntimeError, 'ownership'):
            bench.cleanup_index(backend, 'expected', {}, 'index-id')
        self.assertEqual([c.args[0] for c in backend._request.call_args_list], ['GET', 'GET'])

    def test_cleanup_verifies_exact_index_absence(self):
        backend = Mock(index='palimpsest-retrieval-eval-' + 'a' * 32)
        root = {'cluster_name': bench.CLUSTER, 'cluster_uuid': 'expected',
                'version': {'distribution': 'opensearch'}}
        meta = {'workspace': backend.index}
        current = {backend.index: {'aliases': {}, 'settings': {'index': {'uuid': 'index-id'}},
                                   'mappings': {'_meta': meta}}}
        missing = {'status': 404, 'error': {'type': 'index_not_found_exception', 'index': backend.index}}
        backend._request.side_effect = [root, current, {'acknowledged': True}, missing]
        bench.cleanup_index(backend, 'expected', meta, 'index-id')
        self.assertEqual([c.args for c in backend._request.call_args_list],
                         [('GET', '/'), ('GET', ''), ('DELETE', ''), ('GET', '')])
