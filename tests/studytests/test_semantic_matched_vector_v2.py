"""Semantic matched study v2 and v1-repeat tests for issue #35.

Offline parts (always run): corpus v2 pinning and validation rules, the
lexical-isolation rule used by the paraphrase slices, topic-group quality
arithmetic, honest blocker reports, and integrity of the retained reports
(schema, corpus SHA, slice structure, no raw corpus text, findings as
recorded).

Live parts (skipped without a configured endpoint): one v2 run and one
v1-repeat run against the authorized LAN embedding endpoint. Live tests are
not offline fixtures and never fabricate metrics.
"""
import hashlib
import json
import unittest
from pathlib import Path

CORPUS_V1_SHA256 = 'a7fbc72d499f8f99da08c9cc1f28fc018d7ebf319b3abe9b93109b81d74e9ee2'
CORPUS_V2_SHA256 = '7848244e738b642b06faaf7d6347bdd64eeacde37ae32c2bc313c8949a443e36'
REPORT_DIR = (
    Path(__file__).resolve().parents[2]
    / 'evaluation' / 'reports' / 'semantic_vector_real_v1'
)
V2_SLICES = ('lexical-exact', 'paraphrase', 'paraphrase-broad-packet')


def _corpus_v2():
    from evaluation.semantic_matched_vector import DEFAULT_CORPUS_V2
    return json.loads(DEFAULT_CORPUS_V2.read_bytes())


class CorpusV2Tests(unittest.TestCase):
    """The v2 corpus is SHA pinned and structurally constrained."""

    def test_corpus_sha_pinned(self):
        from evaluation.semantic_matched_vector import DEFAULT_CORPUS_V2
        self.assertEqual(hashlib.sha256(DEFAULT_CORPUS_V2.read_bytes()).hexdigest(),
                         CORPUS_V2_SHA256)

    def test_corpus_loads_with_six_topics_three_slices(self):
        from evaluation.semantic_matched_vector import _load_corpus_v2, DEFAULT_CORPUS_V2
        _, corpus = _load_corpus_v2(DEFAULT_CORPUS_V2)
        self.assertEqual(len(corpus['topics']), 6)
        for name in V2_SLICES:
            self.assertEqual(sum(q['slice'] == name for q in corpus['queries']), 6, name)

    def test_lexical_exact_queries_equal_v1_queries(self):
        from evaluation.matched_vector import DEFAULT_CORPUS
        v1 = {q['id']: q['query'] for q in json.loads(DEFAULT_CORPUS.read_bytes())['queries']}
        for case in _corpus_v2()['queries']:
            if case['slice'] == 'lexical-exact':
                self.assertEqual(case['query'], v1[case['topic']])

    def test_facts_are_identical_to_v1_facts(self):
        """Same 18 facts: v1 builds "<v1 query> is <owner>", v2 uses the template."""
        from evaluation.matched_vector import DEFAULT_CORPUS
        v1 = json.loads(DEFAULT_CORPUS.read_bytes())
        v1_facts = {q['query'] + ' is ' + o for q in v1['queries'] for o in v1['owners']}
        v2 = _corpus_v2()
        v2_facts = {v2['fact_template'].format(topic=t, owner=o)
                    for t in v2['topics'] for o in v2['owners']}
        self.assertEqual(v1_facts, v2_facts)

    def test_paraphrase_queries_are_lexically_isolated_from_topics(self):
        from evaluation.semantic_matched_vector import _lexically_isolated
        corpus = _corpus_v2()
        for case in corpus['queries']:
            if case['slice'] != 'lexical-exact':
                self.assertTrue(_lexically_isolated(case['query'], corpus['topics']), case['id'])

    def test_lexical_isolation_rule_matches_fts_prefix_semantics(self):
        from evaluation.semantic_matched_vector import _lexically_isolated
        topics = ['gateway', 'archive']
        self.assertFalse(_lexically_isolated('Cedar gateway owner', topics))
        # Four-plus character tokens are FTS prefix matches in Store.search.
        self.assertFalse(_lexically_isolated('Cedar owner of the arch', topics))
        # Short tokens are exact matches only.
        self.assertTrue(_lexically_isolated('Cedar owner of the arc', topics))
        self.assertTrue(_lexically_isolated('Cedar owner for the reverse proxy', topics))

    def test_broad_packet_queries_equal_paraphrases(self):
        corpus = _corpus_v2()
        paraphrase = {q['topic']: q['query'] for q in corpus['queries'] if q['slice'] == 'paraphrase'}
        for case in corpus['queries']:
            if case['slice'] == 'paraphrase-broad-packet':
                self.assertEqual(case['query'], paraphrase[case['topic']])

    def _rejects(self, mutate, message):
        from evaluation.semantic_matched_vector import _load_corpus_v2
        import tempfile
        corpus = _corpus_v2()
        mutate(corpus)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'corpus.json'
            path.write_text(json.dumps(corpus))
            with self.assertRaises(ValueError) as ctx:
                _load_corpus_v2(path)
        self.assertIn(message, str(ctx.exception))

    def test_rejects_topic_leak_in_paraphrase(self):
        def mutate(corpus):
            case = next(q for q in corpus['queries'] if q['id'] == 'gateway-paraphrase')
            case['query'] = 'Cedar owner for the gateway proxy'
            broad = next(q for q in corpus['queries'] if q['id'] == 'gateway-broad')
            broad['query'] = case['query']
        self._rejects(mutate, 'leaks a topic token')

    def test_rejects_lexical_exact_drift_from_v1(self):
        def mutate(corpus):
            next(q for q in corpus['queries'] if q['id'] == 'gateway-lexical')['query'] = 'Cedar gateway owners'
        self._rejects(mutate, 'must equal the v1 query')

    def test_rejects_broad_packet_drift_from_paraphrase(self):
        def mutate(corpus):
            next(q for q in corpus['queries'] if q['id'] == 'gateway-broad')['query'] = 'Cedar owner for ingress'
        self._rejects(mutate, 'must equal the paraphrase')

    def test_rejects_wrong_broad_candidate_query(self):
        def mutate(corpus):
            corpus['broad_candidate_query'] = 'Cedar gateway owner'
        self._rejects(mutate, 'invalid semantic matched corpus v2')

    def test_rejects_duplicate_topic_slice(self):
        def mutate(corpus):
            # Two paraphrase rows for "queue": (topic, slice) must be unique.
            next(q for q in corpus['queries'] if q['id'] == 'gateway-paraphrase')['topic'] = 'queue'
        self._rejects(mutate, 'invalid semantic matched case')


class GroupQualityTests(unittest.TestCase):
    """Topic-group relevance arithmetic."""

    def _rows(self, labels):
        return [{'id': label, 'content': label} for label in labels]

    def test_first_relevant_rank_and_precision(self):
        from evaluation.semantic_matched_vector import _group_quality
        labels = {'a': 'x:1', 'b': 'y:1', 'c': 'x:2', 'd': 'x:3', 'e': 'z:1'}
        rows = self._rows(['a', 'b', 'c', 'd', 'e'])
        quality = _group_quality(rows, {'x:1', 'x:2', 'x:3'}, labels, 1.5)
        self.assertEqual(quality['reciprocal_rank'], 1.0)
        self.assertAlmostEqual(quality['precision_at_3'], 2 / 3)
        self.assertEqual(quality['recall_at_k'], 1.0)
        self.assertEqual(quality['latency_ms'], 1.5)
        self.assertEqual(quality['returned_ids'], ['x:1', 'y:1', 'x:2', 'x:3', 'z:1'])

    def test_no_relevant_returned(self):
        from evaluation.semantic_matched_vector import _group_quality
        labels = {'b': 'y:1', 'e': 'z:1'}
        quality = _group_quality(self._rows(['b', 'e']), {'x:1', 'x:2', 'x:3'}, labels, 0.0)
        self.assertEqual(quality['reciprocal_rank'], 0.0)
        self.assertEqual(quality['precision_at_3'], 0.0)
        self.assertEqual(quality['recall_at_k'], 0.0)

    def test_partial_recall_counts_group_members(self):
        from evaluation.semantic_matched_vector import _group_quality
        labels = {'b': 'y:1', 'c': 'x:2'}
        quality = _group_quality(self._rows(['b', 'c']), {'x:1', 'x:2', 'x:3'}, labels, 0.0)
        self.assertEqual(quality['reciprocal_rank'], 0.5)
        self.assertAlmostEqual(quality['recall_at_k'], 1 / 3)

    def test_empty_rows_are_not_a_signal_observation(self):
        from evaluation.semantic_matched_vector import _group_quality
        quality = _group_quality([], {'x:1'}, {}, 0.0)
        self.assertEqual(quality['reciprocal_rank'], 0.0)
        self.assertEqual(quality['context_bytes'], 0)

    def test_topic_order_extracts_owners_of_topic(self):
        from evaluation.semantic_matched_vector import _topic_order
        returned = ['gateway:Sol', 'queue:Mira', 'gateway:Nora', 'gateway:Mira']
        self.assertEqual(_topic_order(returned, 'gateway'), ['Sol', 'Nora', 'Mira'])


class BlockerReportTests(unittest.TestCase):
    """Without an endpoint the v2 and repeat studies report a blocker, never numbers."""

    def test_v2_blocker_report(self):
        from evaluation.semantic_matched_vector import run_matched_semantic_v2
        report = run_matched_semantic_v2(candidate_limit=18, limit=5, environ={})
        self.assertEqual(report['schema_version'], 'semantic-matched-vector-report-v2')
        self.assertIn('LM_STUDIO_EMBEDDING_URL', report['provider_blocker'])
        self.assertFalse(report['endpoint_config']['url_configured'])
        self.assertEqual(report['dataset_sha256'], CORPUS_V2_SHA256)
        self.assertEqual(report['baseline_version'], 'semantic-matched-baseline-v2')
        self.assertEqual(report['sample_size'], 0)
        self.assertEqual(report['rows'], [])
        self.assertEqual(report['slices'], {})
        self.assertIsNone(report['semantic_model_uplift'])
        self.assertIsNone(report['user_usefulness'])
        self.assertEqual(report['provider_kind'], 'none')

    def test_v1_repeat_blocker_report(self):
        from evaluation.semantic_matched_vector import run_v1_repeat
        report = run_v1_repeat(runs=2, candidate_limit=18, limit=5, environ={})
        self.assertEqual(report['schema_version'], 'semantic-matched-v1-repeat-report-v1')
        self.assertIn('LM_STUDIO_EMBEDDING_URL', report['provider_blocker'])
        self.assertEqual(report['runs_completed'], 0)
        self.assertEqual(report['owner_level_mrr_delta_per_run'], [])
        self.assertEqual(report['topics'], {})

    def test_v1_repeat_bounds_runs(self):
        from evaluation.semantic_matched_vector import run_v1_repeat
        with self.assertRaises(ValueError):
            run_v1_repeat(runs=1, environ={})
        with self.assertRaises(ValueError):
            run_v1_repeat(runs=11, environ={})

    def test_v2_bounds_limits(self):
        from evaluation.semantic_matched_vector import run_matched_semantic_v2
        with self.assertRaises(ValueError):
            run_matched_semantic_v2(candidate_limit=0, environ={})
        with self.assertRaises(ValueError):
            run_matched_semantic_v2(candidate_limit=5, limit=6, environ={})

    def test_cli_study_choices_and_blocker_exit(self):
        from evaluation.semantic_matched_vector import main
        import io
        from contextlib import redirect_stdout
        from unittest.mock import patch
        with patch.dict('os.environ', {}, clear=True):
            for study in ('v1', 'v2', 'v1-repeat'):
                out = io.StringIO()
                with redirect_stdout(out):
                    code = main(['--study', study, '--candidate-limit', '18', '--runs', '2'])
                self.assertEqual(code, 0)
                self.assertIn('provider_blocker', json.loads(out.getvalue()))
        with self.assertRaises(SystemExit):
            main(['--study', 'v3'])


class RetainedV2ReportTests(unittest.TestCase):
    """Integrity of the retained v2 report and the findings exactly as recorded."""

    @classmethod
    def setUpClass(cls):
        path = REPORT_DIR / 'semantic_matched_vector_v2.json'
        cls.text = path.read_text() if path.exists() else None
        cls.report = json.loads(cls.text) if cls.text else None

    def setUp(self):
        if self.report is None:
            self.skipTest('retained v2 report not found')

    def test_schema_corpus_and_provider(self):
        self.assertEqual(self.report['schema_version'], 'semantic-matched-vector-report-v2')
        self.assertEqual(self.report['dataset_sha256'], CORPUS_V2_SHA256)
        self.assertEqual(self.report['baseline_version'], 'semantic-matched-baseline-v2')
        self.assertEqual(self.report['provider_kind'], 'semantic-remote-gpu')
        self.assertIsNone(self.report['provider_blocker'])
        self.assertNotIn('synthetic', self.report['provider_model_id'].lower())
        self.assertEqual(self.report['provider_dimension'], 768)
        self.assertEqual(self.report['candidate_limit'], 18)
        self.assertEqual(self.report['limit'], 5)

    def test_eighteen_rows_six_per_slice(self):
        self.assertEqual(self.report['sample_size'], 18)
        for name in V2_SLICES:
            self.assertEqual(self.report['slices'][name]['sample_size'], 6)

    def test_both_arms_share_candidate_packet_per_row(self):
        for row in self.report['rows']:
            self.assertEqual(row['deterministic']['candidate_ids'], row['vector']['candidate_ids'])
            self.assertIn(row['slice'], V2_SLICES)

    def test_metrics_reported_separately_per_arm_and_slice(self):
        for name in V2_SLICES:
            arms = self.report['slices'][name]['arms']
            for arm in ('deterministic', 'vector'):
                for key in ('mean_reciprocal_rank', 'precision_at_3', 'recall_at_k'):
                    self.assertGreaterEqual(arms[arm][key], 0.0)
                    self.assertLessEqual(arms[arm][key], 1.0)
                self.assertEqual(arms[arm]['latency_ms']['samples'], 6)
                self.assertEqual(arms[arm]['context_bytes']['samples'], 6)
            self.assertIn('rate', self.report['slices'][name]['no_signal'])

    def test_no_failures_and_no_signal_rate_recorded(self):
        self.assertEqual(self.report['provider_failures'], 0)
        self.assertEqual(self.report['no_signal'], {'count': 0, 'denominator': 12, 'rate': 0.0})

    def test_lexical_exact_slice_is_cost_without_rank_benefit(self):
        found = self.report['slices']['lexical-exact']
        self.assertEqual(found['empty_candidate_queries'], 0)
        uplift = found['semantic_model_uplift']
        self.assertEqual(uplift['mrr_delta'], 0.0)
        self.assertEqual(uplift['precision_at_3_delta'], 0.0)
        self.assertEqual(uplift['recall_delta'], 0.0)
        self.assertGreater(uplift['latency_p50_delta_ms'], 50.0)
        for arm in ('deterministic', 'vector'):
            self.assertEqual(found['arms'][arm]['mean_reciprocal_rank'], 1.0)

    def test_paraphrase_slice_is_gated_not_a_signal_observation(self):
        found = self.report['slices']['paraphrase']
        self.assertEqual(found['empty_candidate_queries'], 6)
        self.assertIsNone(found['semantic_model_uplift'])
        self.assertIsNone(found['no_signal']['rate'])
        for row in self.report['rows']:
            if row['slice'] == 'paraphrase':
                self.assertEqual(row['candidate_count'], 0)
                self.assertFalse(row['provider_attempted'])
                self.assertEqual(row['provider_calls'], 0)
                self.assertIsNone(row['no_signal'])

    def test_broad_packet_slice_shows_semantic_rank_uplift(self):
        found = self.report['slices']['paraphrase-broad-packet']
        self.assertEqual(found['empty_candidate_queries'], 0)
        uplift = found['semantic_model_uplift']
        self.assertGreater(uplift['mrr_delta'], 0.5)
        self.assertGreater(uplift['precision_at_3_delta'], 0.5)
        self.assertGreater(uplift['recall_delta'], 0.5)
        self.assertGreater(uplift['latency_p50_delta_ms'], 50.0)
        self.assertEqual(found['arms']['vector']['mean_reciprocal_rank'], 1.0)
        for row in self.report['rows']:
            if row['slice'] == 'paraphrase-broad-packet':
                self.assertEqual(row['candidate_count'], 18)
                self.assertEqual(row['candidate_query_id'], 'broad')
                self.assertEqual(row['vector_methods'], ['deterministic+vector-rerank'])
                self.assertEqual(row['vector']['returned_ids'][0].split(':')[0], row['topic'])

    def test_user_usefulness_is_null(self):
        self.assertIsNone(self.report['user_usefulness'])

    def test_no_raw_corpus_text_or_secrets(self):
        corpus = _corpus_v2()
        for case in corpus['queries']:
            self.assertNotIn(case['query'], self.text)
        self.assertNotIn(corpus['broad_candidate_query'], self.text)
        self.assertNotIn('api_key', self.text.lower())
        self.assertNotIn('Cedar', self.text)


class RetainedV1RepeatReportTests(unittest.TestCase):
    """The retained repeat report documents v1 owner-level uplift as tie-order noise."""

    @classmethod
    def setUpClass(cls):
        path = REPORT_DIR / 'v1_repeat_runs.json'
        cls.text = path.read_text() if path.exists() else None
        cls.report = json.loads(cls.text) if cls.text else None

    def setUp(self):
        if self.report is None:
            self.skipTest('retained v1 repeat report not found')

    def test_schema_corpus_and_runs(self):
        self.assertEqual(self.report['schema_version'], 'semantic-matched-v1-repeat-report-v1')
        self.assertEqual(self.report['dataset_sha256'], CORPUS_V1_SHA256)
        self.assertIsNone(self.report['provider_blocker'])
        self.assertEqual(self.report['runs_completed'], self.report['runs_requested'])
        self.assertGreaterEqual(self.report['runs_completed'], 3)
        self.assertEqual(self.report['provider_failures'], 0)
        self.assertEqual(len(self.report['topics']), 6)

    def test_owner_level_uplift_does_not_reproduce(self):
        deltas = self.report['owner_level_mrr_delta_per_run']
        self.assertEqual(len(deltas), self.report['runs_completed'])
        self.assertGreater(self.report['owner_level_mrr_delta_distinct_values'], 1)
        low, high = self.report['owner_level_mrr_delta_range']
        self.assertLess(low, 0.0)
        self.assertGreater(high, 0.0)

    def test_deterministic_tie_order_varies_vector_order_stable(self):
        self.assertFalse(self.report['deterministic_within_topic_order_stable'])
        self.assertTrue(self.report['vector_within_topic_order_stable'])

    def test_topic_level_rank_is_perfect_in_both_arms(self):
        self.assertEqual(self.report['topic_level_mean_reciprocal_rank'],
                         {'deterministic': 1.0, 'vector': 1.0})

    def test_no_raw_corpus_text(self):
        self.assertNotIn('Cedar', self.text)


class LiveV2Tests(unittest.TestCase):
    """One live v2 run against the configured endpoint; skipped when absent."""

    @classmethod
    def setUpClass(cls):
        from evaluation.semantic_provider import discover_endpoint_config
        cls.report = None
        try:
            discover_endpoint_config()
        except ValueError:
            return
        from evaluation.semantic_matched_vector import run_matched_semantic_v2
        cls.report = run_matched_semantic_v2(candidate_limit=18, limit=5)

    def setUp(self):
        if self.report is None:
            self.skipTest('No semantic embedding endpoint configured; '
                          'set REMOTE_GPU_EMBEDDING_URL or LM_STUDIO_EMBEDDING_URL.')
        if self.report.get('provider_blocker'):
            self.skipTest(f'Endpoint configured but not reachable: {self.report["provider_blocker"]}')

    def test_live_schema_and_sha(self):
        self.assertEqual(self.report['schema_version'], 'semantic-matched-vector-report-v2')
        self.assertEqual(self.report['dataset_sha256'], CORPUS_V2_SHA256)
        self.assertEqual(self.report['provider_kind'], 'semantic-remote-gpu')
        self.assertIsInstance(self.report['provider_dimension'], int)

    def test_live_rows_and_slices(self):
        self.assertEqual(self.report['sample_size'], 18)
        self.assertEqual(self.report['provider_failures'], 0)
        for name in V2_SLICES:
            self.assertEqual(self.report['slices'][name]['sample_size'], 6)
        for row in self.report['rows']:
            self.assertEqual(row['deterministic']['candidate_ids'], row['vector']['candidate_ids'])
            self.assertIsNone(row['provider_error'])

    def test_live_paraphrase_slice_gated_by_candidate_selection(self):
        self.assertEqual(self.report['slices']['paraphrase']['empty_candidate_queries'], 6)
        self.assertIsNone(self.report['slices']['paraphrase']['semantic_model_uplift'])

    def test_live_lexical_and_broad_slices_report_uplift_values(self):
        for name in ('lexical-exact', 'paraphrase-broad-packet'):
            uplift = self.report['slices'][name]['semantic_model_uplift']
            self.assertIsNotNone(uplift, name)
            for key in ('mrr_delta', 'precision_at_3_delta', 'recall_delta', 'latency_p50_delta_ms'):
                self.assertIn(key, uplift)

    def test_live_vector_arm_matches_retained_order(self):
        """The semantic arm is deterministic for a fixed model: same order as retained."""
        path = REPORT_DIR / 'semantic_matched_vector_v2.json'
        if not path.exists():
            self.skipTest('retained v2 report not found')
        retained = json.loads(path.read_text())
        if retained['provider_model_id'] != self.report['provider_model_id']:
            self.skipTest('different model configured than the retained run')
        for live, kept in zip(self.report['rows'], retained['rows']):
            self.assertEqual(live['case_id'], kept['case_id'])
            self.assertEqual(live['vector']['returned_ids'], kept['vector']['returned_ids'], live['case_id'])


if __name__ == '__main__':
    unittest.main()
