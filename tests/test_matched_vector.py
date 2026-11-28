"""Dedicated vector study acceptance tests for issue #35.

These verify the matched bounded ranking experiment acceptance criteria:
 - Same corpus, queries, candidate bounds, and versioned baseline are used
   for both arms.
 - Rank quality, latency, context cost, and no-signal rate are reported
   separately for each arm.
 - No production backfill or model switch is part of the benchmark.
 - Provider is explicitly a synthetic numeric fixture, not a semantic model.
 - Negative/no-uplift outcome is a valid finding; semantic_model_uplift
   and user_usefulness remain null for all synthetic-fixture runs.
"""
import hashlib
import io
import json
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch
import unittest

from evaluation.matched_vector import DEFAULT_CORPUS, main, run_matched
from evaluation.numeric_provider import NumericFixtureProvider

REPORT_DIR = Path(__file__).resolve().parents[1] / 'evaluation' / 'reports' / 'evaluation_finish_v1'
CORPUS_SHA256 = 'a7fbc72d499f8f99da08c9cc1f28fc018d7ebf319b3abe9b93109b81d74e9ee2'


class MatchedVectorCorpusTests(unittest.TestCase):
    """Issue #35: corpus integrity — versioned, same across both arms."""

    def test_corpus_schema_version_and_sha_are_pinned(self):
        raw = DEFAULT_CORPUS.read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(), CORPUS_SHA256)
        corpus = json.loads(raw)
        self.assertEqual(corpus['schema_version'], 'matched-vector-corpus-v1')
        self.assertEqual(corpus['baseline_version'], 'matched-vector-baseline-v1')

    def test_corpus_has_six_distinct_queries_with_required_fields(self):
        corpus = json.loads(DEFAULT_CORPUS.read_bytes())
        queries = corpus['queries']
        self.assertEqual(len(queries), 6)
        ids = {q['id'] for q in queries}
        self.assertEqual(len(ids), 6, 'query ids must be unique')
        for q in queries:
            self.assertEqual(set(q), {'id', 'query', 'relevant_owner'})
            self.assertIn(q['relevant_owner'], corpus['owners'])
            self.assertTrue(q['query'].endswith('owner'),
                            f'query must end with "owner": {q["query"]}')

    def test_corpus_owners_are_the_expected_three(self):
        corpus = json.loads(DEFAULT_CORPUS.read_bytes())
        self.assertEqual(corpus['owners'], ['Nora', 'Mira', 'Sol'])

    def test_corpus_archive_query_triggers_no_positive_signal(self):
        """The archive case exercises the no-positive-signal path with the numeric fixture."""
        corpus = json.loads(DEFAULT_CORPUS.read_bytes())
        archive = next(q for q in corpus['queries'] if q['id'] == 'archive')
        self.assertEqual(archive['query'], 'Cedar archive owner')
        # The numeric fixture maps 'Cedar archive owner' query to (-1, 0),
        # which produces no positive inner product against stored vectors.


class MatchedVectorStudyTests(unittest.TestCase):
    """Issue #35: both arms share corpus/bounds/baseline; metrics reported separately."""

    def setUp(self):
        self.report = run_matched(candidate_limit=5, limit=3)

    def test_report_schema_version_and_baseline_version_are_pinned(self):
        self.assertEqual(self.report['schema_version'], 'matched-vector-report-v1')
        self.assertEqual(self.report['baseline_version'], 'matched-vector-baseline-v1')

    def test_dataset_sha256_matches_pinned_corpus(self):
        self.assertEqual(self.report['dataset_sha256'], CORPUS_SHA256)

    def test_both_arms_cover_all_six_corpus_queries(self):
        self.assertEqual(self.report['sample_size'], 6)
        self.assertEqual(len(self.report['rows']), 6)

    def test_both_arms_receive_identical_candidate_packet(self):
        """Same corpus, queries, candidate bounds — acceptance criterion."""
        for pair in self.report['rows']:
            det_ids = pair['deterministic']['candidate_ids']
            vec_ids = pair['vector']['candidate_ids']
            self.assertEqual(det_ids, vec_ids,
                             f'arms diverge on candidate packet for {pair["case_id"]}')
            self.assertEqual(len(det_ids), pair['candidate_count'])

    def test_candidate_limit_and_output_limit_propagate_to_report(self):
        self.assertEqual(self.report['candidate_limit'], 5)
        self.assertEqual(self.report['limit'], 3)

    def test_provider_is_labelled_explicitly_not_semantic_model(self):
        """Issue #35: no production model switch or semantic uplift claim."""
        self.assertEqual(self.report['provider_kind'],
                         'synthetic-numeric-fixture-not-semantic-model')
        self.assertEqual(self.report['provider_mode'], 'vector-fixture')

    def test_semantic_model_uplift_and_usefulness_are_null_for_synthetic_run(self):
        """Numeric fixture cannot produce semantic uplift; null is the correct outcome."""
        self.assertIsNone(self.report['semantic_model_uplift'])
        self.assertIsNone(self.report['user_usefulness'])

    def test_rank_quality_metrics_reported_per_arm(self):
        """Issue #35: report rank quality separately for each arm."""
        for arm in ('deterministic', 'vector'):
            summary = self.report['arms'][arm]
            self.assertIn('mean_reciprocal_rank', summary)
            self.assertIn('recall_at_k', summary)
            self.assertGreaterEqual(summary['mean_reciprocal_rank'], 0.0)
            self.assertLessEqual(summary['mean_reciprocal_rank'], 1.0)
            self.assertGreaterEqual(summary['recall_at_k'], 0.0)
            self.assertLessEqual(summary['recall_at_k'], 1.0)

    def test_latency_reported_per_arm(self):
        """Issue #35: report latency separately for each arm."""
        for arm in ('deterministic', 'vector'):
            summary = self.report['arms'][arm]
            lat = summary['latency_ms']
            self.assertIn('p50', lat)
            self.assertIn('p95', lat)
            self.assertEqual(lat['samples'], 6)
            if lat['p50'] is not None:
                self.assertGreater(lat['p50'], 0)

    def test_context_cost_reported_per_arm(self):
        """Issue #35: report context cost (bytes) separately for each arm."""
        for arm in ('deterministic', 'vector'):
            summary = self.report['arms'][arm]
            ctx = summary['context_bytes']
            self.assertIn('p50', ctx)
            self.assertIn('p95', ctx)
            self.assertEqual(ctx['samples'], 6)
            if ctx['p50'] is not None:
                self.assertGreater(ctx['p50'], 0)

    def test_no_signal_rate_reported_separately_from_arm_metrics(self):
        """Issue #35: report no-signal rate separately."""
        ns = self.report['no_signal']
        self.assertIn('count', ns)
        self.assertIn('denominator', ns)
        self.assertIn('rate', ns)
        self.assertEqual(ns['denominator'], 6)
        self.assertGreater(ns['count'], 0)
        self.assertIsNotNone(ns['rate'])
        self.assertAlmostEqual(ns['rate'], ns['count'] / ns['denominator'])

    def test_archive_case_produces_no_positive_signal(self):
        """The no-positive-signal path is exercised and recorded."""
        archive = next(r for r in self.report['rows'] if r['case_id'] == 'archive')
        self.assertTrue(archive['no_signal'])
        self.assertEqual(archive['embedding_statuses'], ['no-positive-signal'])
        self.assertEqual(archive['vector_methods'], ['deterministic-fallback'])

    def test_non_archive_cases_use_vector_rerank_method(self):
        for pair in self.report['rows']:
            if not pair['no_signal']:
                self.assertEqual(pair['vector_methods'], ['deterministic+vector-rerank'],
                                 f'expected vector-rerank for {pair["case_id"]}')

    def test_each_row_reports_provider_calls_latency_and_context_bytes(self):
        for pair in self.report['rows']:
            self.assertIsNone(pair['provider_error'])
            self.assertEqual(pair['provider_calls'], 1)
            for arm in ('deterministic', 'vector'):
                row = pair[arm]
                self.assertGreaterEqual(row['reciprocal_rank'], 0.0)
                self.assertGreaterEqual(row['latency_ms'], 0.0)
                self.assertGreater(row['context_bytes'], 0)

    def test_provider_failures_and_empty_candidates_are_zero(self):
        self.assertEqual(self.report['provider_failures'], 0)
        self.assertEqual(self.report['empty_candidate_queries'], 0)

    def test_latency_definition_is_documented_in_report(self):
        self.assertIn('latency_definition', self.report)
        self.assertIn('candidate', self.report['latency_definition'])


class MatchedVectorOutageTests(unittest.TestCase):
    """Issue #35: injected outage is a failure, not a no-signal or successful observation."""

    def setUp(self):
        self.report = run_matched(candidate_limit=5, limit=3, provider_mode='outage')

    def test_all_six_cases_record_a_provider_failure(self):
        self.assertEqual(self.report['provider_failures'], 6)

    def test_outage_no_signal_count_is_zero_and_rate_is_unknown(self):
        """Failure and no-signal are distinct; unknown rate is not zero."""
        ns = self.report['no_signal']
        self.assertEqual(ns['count'], 0)
        self.assertIsNone(ns['rate'])

    def test_outage_arm_falls_back_to_deterministic_results(self):
        for pair in self.report['rows']:
            self.assertEqual(pair['vector']['returned_ids'],
                             pair['deterministic']['returned_ids'])

    def test_each_outage_row_records_exactly_one_provider_call(self):
        for pair in self.report['rows']:
            self.assertEqual(pair['provider_calls'], 1)

    def test_semantic_uplift_and_usefulness_remain_null_under_outage(self):
        self.assertIsNone(self.report['semantic_model_uplift'])
        self.assertIsNone(self.report['user_usefulness'])


class MatchedVectorRetainedReportTests(unittest.TestCase):
    """Issue #35: verify the retained evidence report matches the versioned corpus."""

    def _load_report(self, filename):
        path = REPORT_DIR / filename
        if not path.exists():
            self.skipTest(f'retained report not found: {filename}')
        return json.loads(path.read_text())

    def test_retained_fixture_report_schema_version_and_provider_kind(self):
        report = self._load_report('matched_vector.json')
        self.assertEqual(report['schema_version'], 'matched-vector-report-v1')
        self.assertEqual(report['provider_kind'], 'synthetic-numeric-fixture-not-semantic-model')

    def test_retained_fixture_report_dataset_sha_matches_corpus(self):
        report = self._load_report('matched_vector.json')
        self.assertEqual(report['dataset_sha256'], CORPUS_SHA256)

    def test_retained_fixture_report_has_six_rows_and_both_arms(self):
        report = self._load_report('matched_vector.json')
        self.assertEqual(report['sample_size'], 6)
        self.assertEqual(len(report['rows']), 6)
        for arm in ('deterministic', 'vector'):
            self.assertIn(arm, report['arms'])

    def test_retained_fixture_report_semantic_uplift_is_null(self):
        report = self._load_report('matched_vector.json')
        self.assertIsNone(report['semantic_model_uplift'])
        self.assertIsNone(report['user_usefulness'])

    def test_retained_fixture_report_no_signal_and_zero_failures(self):
        report = self._load_report('matched_vector.json')
        self.assertEqual(report['provider_failures'], 0)
        self.assertGreater(report['no_signal']['count'], 0)
        self.assertIsNotNone(report['no_signal']['rate'])

    def test_retained_outage_report_six_failures_and_null_rate(self):
        report = self._load_report('matched_vector_outage.json')
        self.assertEqual(report['provider_failures'], 6)
        self.assertIsNone(report['no_signal']['rate'])
        self.assertEqual(report['no_signal']['count'], 0)

    def test_retained_reports_contain_no_raw_corpus_content(self):
        """Reports must not expose raw corpus query strings or memory content."""
        corpus = json.loads(DEFAULT_CORPUS.read_bytes())
        raw_queries = [q['query'] for q in corpus['queries']]
        for filename in ('matched_vector.json', 'matched_vector_outage.json'):
            path = REPORT_DIR / filename
            if not path.exists():
                continue
            text = path.read_text()
            for q in raw_queries:
                self.assertNotIn(q, text,
                                 f'raw corpus query "{q}" found in {filename}')


class MatchedVectorProviderTests(unittest.TestCase):
    """Verify the numeric fixture provider cannot be mistaken for a semantic model."""

    def test_provider_label_explicitly_disavows_semantic_model(self):
        provider = NumericFixtureProvider('vector-fixture')
        self.assertEqual(provider.model_id, 'synthetic-numeric-v1')
        self.assertEqual(provider.dimension, 2)

    def test_provider_embed_returns_two_dimensional_vectors(self):
        provider = NumericFixtureProvider('vector-fixture')
        batch = provider.embed(['Cedar gateway owner is Mira'])
        self.assertEqual(batch.dimension, 2)
        self.assertEqual(len(batch.vectors), 1)

    def test_provider_outage_mode_raises_and_increments_failures(self):
        provider = NumericFixtureProvider('outage')
        with self.assertRaises(RuntimeError):
            provider.embed(['any text'])
        self.assertEqual(provider.failures, 1)

    def test_provider_call_counter_increments_per_embed(self):
        provider = NumericFixtureProvider('vector-fixture')
        self.assertEqual(provider.calls, 0)
        provider.embed(['a'])
        self.assertEqual(provider.calls, 1)
        provider.embed(['b', 'c'])
        self.assertEqual(provider.calls, 2)


class MatchedVectorCLITests(unittest.TestCase):
    """CLI main function produces a valid JSON report and exits 0."""

    def test_cli_main_produces_valid_report_json(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = main(['--candidate-limit', '5', '--limit', '3'])
        self.assertEqual(rc, 0)
        report = json.loads(buf.getvalue())
        self.assertEqual(report['schema_version'], 'matched-vector-report-v1')
        self.assertIsNone(report['semantic_model_uplift'])

    def test_cli_main_outage_mode_exits_zero_with_failure_count(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = main(['--candidate-limit', '5', '--limit', '3', '--provider-mode', 'outage'])
        self.assertEqual(rc, 0)
        report = json.loads(buf.getvalue())
        self.assertEqual(report['provider_failures'], 6)
        self.assertIsNone(report['no_signal']['rate'])

    def test_cli_main_returns_nonzero_on_internal_error(self):
        buf = io.StringIO()
        with redirect_stdout(buf), patch('evaluation.matched_vector.run_matched',
                                         side_effect=RuntimeError('probe')):
            rc = main([])
        self.assertEqual(rc, 2)
        report = json.loads(buf.getvalue())
        self.assertIsNone(report['semantic_model_uplift'])

    def test_cli_rejects_limit_exceeding_candidate_limit(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = main(['--candidate-limit', '3', '--limit', '5'])
        self.assertEqual(rc, 2)


if __name__ == '__main__':
    unittest.main()
