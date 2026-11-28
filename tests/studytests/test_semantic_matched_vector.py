"""Dedicated semantic vector study tests for issue #35.

These tests cover:
  - SemanticProviderWrapper interface contract (matches NumericFixtureProvider)
  - discover_endpoint_config: required env vars and blocker behaviour
  - run_matched_semantic: blocker report when no endpoint configured
  - run_matched_semantic: live study structure and schema when endpoint live
  - Retained report integrity checks (corpus SHA, schema, no raw corpus content)

Security assertions (no raw corpus publication) are preserved from the
existing test_matched_vector.py MatchedVectorRetainedReportTests pattern.
"""
import hashlib
import json
import os
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

# Corpus SHA pinned; any change to matched_vector_v1.json must update both files.
CORPUS_SHA256 = 'a7fbc72d499f8f99da08c9cc1f28fc018d7ebf319b3abe9b93109b81d74e9ee2'
REPORT_DIR = (
    Path(__file__).resolve().parents[2]
    / 'evaluation' / 'reports' / 'semantic_vector_real_v1'
)


class SemanticProviderWrapperTests(unittest.TestCase):
    """SemanticProviderWrapper must expose the same interface as NumericFixtureProvider."""

    def _make_wrapper(self, model_id='test-model', dimension=768):
        from evaluation.semantic_provider import SemanticProviderWrapper
        inner = MagicMock()
        inner.model_id = model_id
        inner._dimension = dimension
        return SemanticProviderWrapper(inner)

    def test_wrapper_exposes_model_id(self):
        w = self._make_wrapper('text-embedding-nomic-embed-text-v1.5')
        self.assertEqual(w.model_id, 'text-embedding-nomic-embed-text-v1.5')

    def test_wrapper_exposes_dimension_from_inner(self):
        w = self._make_wrapper(dimension=768)
        self.assertEqual(w.dimension, 768)

    def test_wrapper_dimension_none_before_first_embed(self):
        from evaluation.semantic_provider import SemanticProviderWrapper
        inner = MagicMock()
        inner.model_id = 'test-model'
        inner._dimension = None
        w = SemanticProviderWrapper(inner)
        self.assertIsNone(w.dimension)

    def test_wrapper_calls_counter_starts_at_zero(self):
        w = self._make_wrapper()
        self.assertEqual(w.calls, 0)

    def test_wrapper_calls_increments_on_embed(self):
        w = self._make_wrapper()
        w._provider.embed.return_value = MagicMock()
        w.embed(['test text'])
        self.assertEqual(w.calls, 1)
        w.embed(['a', 'b'])
        self.assertEqual(w.calls, 2)

    def test_wrapper_failures_counter_increments_on_embed_error(self):
        w = self._make_wrapper()
        w._provider.embed.side_effect = RuntimeError('provider down')
        with self.assertRaises(RuntimeError):
            w.embed(['text'])
        self.assertEqual(w.failures, 1)
        self.assertEqual(w.calls, 1)

    def test_wrapper_calls_still_increments_on_failure(self):
        w = self._make_wrapper()
        w._provider.embed.side_effect = RuntimeError('fail')
        with self.assertRaises(RuntimeError):
            w.embed(['x'])
        self.assertEqual(w.calls, 1)

    def test_wrapper_delegates_embed_to_inner(self):
        w = self._make_wrapper()
        fake_batch = MagicMock()
        w._provider.embed.return_value = fake_batch
        result = w.embed(['hello world'])
        w._provider.embed.assert_called_once_with(['hello world'])
        self.assertIs(result, fake_batch)


class DiscoverEndpointConfigTests(unittest.TestCase):
    """discover_endpoint_config must return config metadata or raise a precise blocker."""

    def test_raises_when_no_url_env_var(self):
        from evaluation.semantic_provider import discover_endpoint_config
        env = {'PALIMPSEST_EMBEDDING_ALLOW_REMOTE': '1'}
        with self.assertRaises(ValueError) as ctx:
            discover_endpoint_config(env)
        self.assertIn('REMOTE_GPU_EMBEDDING_URL', str(ctx.exception))
        self.assertIn('LM_STUDIO_EMBEDDING_URL', str(ctx.exception))

    def test_accepts_remote_gpu_embedding_url(self):
        from evaluation.semantic_provider import discover_endpoint_config
        env = {
            'REMOTE_GPU_EMBEDDING_URL': 'http://192.0.2.3:1234/v1',
            'REMOTE_GPU_EMBEDDING_MODEL': 'my-model',
            'PALIMPSEST_EMBEDDING_ALLOW_REMOTE': '1',
        }
        config = discover_endpoint_config(env)
        self.assertTrue(config['url_configured'])
        self.assertEqual(config['model_id'], 'my-model')
        self.assertTrue(config['allow_remote'])
        self.assertEqual(config['host'], '192.0.2.3')
        self.assertEqual(config['port'], 1234)

    def test_accepts_lm_studio_embedding_url(self):
        from evaluation.semantic_provider import discover_endpoint_config
        env = {
            'LM_STUDIO_EMBEDDING_URL': 'http://192.0.2.10:1234/v1',
            'LM_STUDIO_EMBEDDING_MODEL': 'nomic',
            'PALIMPSEST_EMBEDDING_ALLOW_REMOTE': '1',
        }
        config = discover_endpoint_config(env)
        self.assertTrue(config['url_configured'])
        self.assertEqual(config['model_id'], 'nomic')

    def test_remote_gpu_url_takes_precedence_over_lm_studio(self):
        from evaluation.semantic_provider import discover_endpoint_config
        env = {
            'REMOTE_GPU_EMBEDDING_URL': 'http://192.0.2.1:9999/v1',
            'LM_STUDIO_EMBEDDING_URL': 'http://192.0.2.1:1234/v1',
            'PALIMPSEST_EMBEDDING_ALLOW_REMOTE': '1',
        }
        config = discover_endpoint_config(env)
        self.assertEqual(config['host'], '192.0.2.1')

    def test_model_id_shows_not_configured_when_absent(self):
        from evaluation.semantic_provider import discover_endpoint_config
        env = {
            'REMOTE_GPU_EMBEDDING_URL': 'http://192.0.2.1:1234/v1',
            'PALIMPSEST_EMBEDDING_ALLOW_REMOTE': '0',
        }
        config = discover_endpoint_config(env)
        self.assertEqual(config['model_id'], '(none configured)')

    def test_allow_remote_false_when_not_set(self):
        from evaluation.semantic_provider import discover_endpoint_config
        env = {'REMOTE_GPU_EMBEDDING_URL': 'http://192.0.2.1:1234/v1'}
        config = discover_endpoint_config(env)
        self.assertFalse(config['allow_remote'])

    def test_blocker_message_contains_required_config_details(self):
        from evaluation.semantic_provider import discover_endpoint_config
        with self.assertRaises(ValueError) as ctx:
            discover_endpoint_config({})
        msg = str(ctx.exception)
        self.assertIn('REMOTE_GPU_EMBEDDING_URL', msg)
        self.assertIn('LM_STUDIO_EMBEDDING_URL', msg)


class RunMatchedSemanticBlockerTests(unittest.TestCase):
    """run_matched_semantic returns an honest blocker report when endpoint absent."""

    def _run_no_endpoint(self):
        from evaluation.semantic_matched_vector import run_matched_semantic
        # Empty environment: no URL configured.
        return run_matched_semantic(
            candidate_limit=5, limit=3, environ={})

    def test_blocker_report_schema_version(self):
        report = self._run_no_endpoint()
        self.assertEqual(report['schema_version'], 'semantic-matched-vector-report-v1')

    def test_blocker_report_has_provider_blocker_key(self):
        report = self._run_no_endpoint()
        self.assertIsNotNone(report['provider_blocker'])
        self.assertIn('REMOTE_GPU_EMBEDDING_URL', report['provider_blocker'])

    def test_blocker_report_semantic_uplift_is_null(self):
        report = self._run_no_endpoint()
        self.assertIsNone(report['semantic_model_uplift'])

    def test_blocker_report_has_zero_rows_and_zero_sample_size(self):
        report = self._run_no_endpoint()
        self.assertEqual(report['sample_size'], 0)
        self.assertEqual(report['rows'], [])

    def test_blocker_report_provider_kind_is_none(self):
        report = self._run_no_endpoint()
        self.assertEqual(report['provider_kind'], 'none')

    def test_blocker_report_url_configured_false(self):
        report = self._run_no_endpoint()
        self.assertFalse(report['endpoint_config']['url_configured'])

    def test_blocker_report_user_usefulness_is_null(self):
        report = self._run_no_endpoint()
        self.assertIsNone(report['user_usefulness'])

    def test_blocker_report_corpus_sha_still_pinned(self):
        report = self._run_no_endpoint()
        self.assertEqual(report['dataset_sha256'], CORPUS_SHA256)


class RunMatchedSemanticLiveTests(unittest.TestCase):
    """run_matched_semantic produces a valid report when the LAN endpoint is reachable.

    These tests are skipped if no embedding endpoint is configured in the
    environment — they are not offline fixtures and must not fabricate metrics.
    """

    @classmethod
    def setUpClass(cls):
        from evaluation.semantic_provider import discover_endpoint_config
        try:
            cls._endpoint_meta = discover_endpoint_config()
        except ValueError:
            cls._endpoint_meta = None

    def _skip_if_no_endpoint(self):
        if self._endpoint_meta is None:
            self.skipTest(
                'No semantic embedding endpoint configured; '
                'set REMOTE_GPU_EMBEDDING_URL or LM_STUDIO_EMBEDDING_URL to run live tests.')

    def _get_live_report(self):
        self._skip_if_no_endpoint()
        from evaluation.semantic_matched_vector import run_matched_semantic
        # Small candidate/limit for test speed; same corpus and bounds contract.
        report = run_matched_semantic(candidate_limit=18, limit=3)
        if report.get('provider_blocker'):
            self.skipTest(
                f'Endpoint configured but not reachable: {report["provider_blocker"]}')
        return report

    def test_live_report_schema_version(self):
        report = self._get_live_report()
        self.assertEqual(report['schema_version'], 'semantic-matched-vector-report-v1')

    def test_live_report_baseline_version_matches_corpus(self):
        report = self._get_live_report()
        self.assertEqual(report['baseline_version'], 'matched-vector-baseline-v1')

    def test_live_report_dataset_sha_matches_pinned_corpus(self):
        report = self._get_live_report()
        self.assertEqual(report['dataset_sha256'], CORPUS_SHA256)

    def test_live_report_provider_kind_is_semantic(self):
        report = self._get_live_report()
        self.assertEqual(report['provider_kind'], 'semantic-remote-gpu')

    def test_live_report_provider_blocker_is_null(self):
        report = self._get_live_report()
        self.assertIsNone(report['provider_blocker'])

    def test_live_report_provider_model_id_is_not_synthetic(self):
        report = self._get_live_report()
        self.assertIsNotNone(report['provider_model_id'])
        self.assertNotIn('synthetic', report['provider_model_id'].lower())

    def test_live_report_provider_dimension_is_positive_integer(self):
        report = self._get_live_report()
        self.assertIsInstance(report['provider_dimension'], int)
        self.assertGreater(report['provider_dimension'], 0)

    def test_live_report_has_six_rows(self):
        report = self._get_live_report()
        self.assertEqual(report['sample_size'], 6)
        self.assertEqual(len(report['rows']), 6)

    def test_live_report_both_arms_cover_same_candidate_packet(self):
        report = self._get_live_report()
        for pair in report['rows']:
            det_ids = pair['deterministic']['candidate_ids']
            vec_ids = pair['vector']['candidate_ids']
            self.assertEqual(det_ids, vec_ids,
                             f'candidate packet diverges for {pair["case_id"]}')

    def test_live_report_rank_quality_in_unit_range(self):
        report = self._get_live_report()
        for arm in ('deterministic', 'vector'):
            s = report['arms'][arm]
            self.assertGreaterEqual(s['mean_reciprocal_rank'], 0.0)
            self.assertLessEqual(s['mean_reciprocal_rank'], 1.0)
            self.assertGreaterEqual(s['recall_at_k'], 0.0)
            self.assertLessEqual(s['recall_at_k'], 1.0)

    def test_live_report_latency_reported_per_arm(self):
        report = self._get_live_report()
        for arm in ('deterministic', 'vector'):
            lat = report['arms'][arm]['latency_ms']
            self.assertIn('p50', lat)
            self.assertIn('p95', lat)
            self.assertEqual(lat['samples'], 6)

    def test_live_report_context_bytes_reported_per_arm(self):
        report = self._get_live_report()
        for arm in ('deterministic', 'vector'):
            ctx = report['arms'][arm]['context_bytes']
            self.assertIn('p50', ctx)
            self.assertIn('p95', ctx)
            self.assertEqual(ctx['samples'], 6)

    def test_live_report_no_signal_rate_present(self):
        report = self._get_live_report()
        ns = report['no_signal']
        self.assertIn('count', ns)
        self.assertIn('denominator', ns)
        self.assertIn('rate', ns)
        # With a real semantic model, rate may be 0.0 (no no-signal) or non-zero.
        # Both are valid; rate must be a float, not None, when no failures.
        if report['provider_failures'] == 0 and ns['denominator'] > 0:
            self.assertIsNotNone(ns['rate'])
            self.assertGreaterEqual(ns['rate'], 0.0)
            self.assertLessEqual(ns['rate'], 1.0)

    def test_live_report_semantic_uplift_is_not_null_on_success(self):
        report = self._get_live_report()
        if report['provider_failures'] == 0:
            self.assertIsNotNone(report['semantic_model_uplift'])
            uplift = report['semantic_model_uplift']
            self.assertIn('mrr_delta', uplift)
            self.assertIn('recall_delta', uplift)

    def test_live_report_uplift_delta_is_finite(self):
        report = self._get_live_report()
        if report['semantic_model_uplift'] is not None:
            import math
            uplift = report['semantic_model_uplift']
            self.assertTrue(math.isfinite(uplift['mrr_delta']))
            self.assertTrue(math.isfinite(uplift['recall_delta']))

    def test_live_report_user_usefulness_is_null(self):
        report = self._get_live_report()
        self.assertIsNone(report['user_usefulness'])

    def test_live_report_no_provider_failures_with_live_endpoint(self):
        report = self._get_live_report()
        # Failures here means the reranker raised on a live endpoint — a real issue.
        self.assertEqual(report['provider_failures'], 0)

    def test_live_report_endpoint_config_has_no_secret_values(self):
        """Endpoint config must not contain API key or raw URL with credentials."""
        report = self._get_live_report()
        cfg = report['endpoint_config']
        self.assertNotIn('api_key', cfg)
        self.assertNotIn('key', str(cfg).lower().replace('url_configured', ''))

    def test_live_rows_use_semantic_rerank_method(self):
        """With a live semantic provider, rows should show vector-rerank method."""
        report = self._get_live_report()
        for row in report['rows']:
            if not row.get('no_signal'):
                self.assertIn('deterministic+vector-rerank', row['vector_methods'],
                              f'expected vector-rerank for {row["case_id"]}')

    def test_live_rows_each_have_provider_calls_latency_context(self):
        report = self._get_live_report()
        for row in report['rows']:
            self.assertIsNone(row['provider_error'])
            self.assertGreaterEqual(row['provider_calls'], 0)
            for arm in ('deterministic', 'vector'):
                self.assertGreaterEqual(row[arm]['latency_ms'], 0.0)
                self.assertGreater(row[arm]['context_bytes'], 0)


class SemanticRetainedReportTests(unittest.TestCase):
    """Retained semantic report integrity: schema, corpus SHA, no raw corpus content."""

    def _load_report(self, filename='semantic_matched_vector.json'):
        path = REPORT_DIR / filename
        if not path.exists():
            self.skipTest(f'retained semantic report not found: {path}')
        return json.loads(path.read_text())

    def test_retained_report_schema_version(self):
        report = self._load_report()
        self.assertEqual(report['schema_version'], 'semantic-matched-vector-report-v1')

    def test_retained_report_dataset_sha_matches_corpus(self):
        report = self._load_report()
        self.assertEqual(report['dataset_sha256'], CORPUS_SHA256)

    def test_retained_report_provider_kind_is_semantic(self):
        report = self._load_report()
        # If endpoint was reachable: semantic-remote-gpu. If blocker: none.
        self.assertIn(report['provider_kind'], {'semantic-remote-gpu', 'none'})

    def test_retained_report_six_rows_when_not_blocked(self):
        report = self._load_report()
        if report.get('provider_blocker') is None:
            self.assertEqual(report['sample_size'], 6)

    def test_retained_report_semantic_uplift_present_when_not_blocked(self):
        report = self._load_report()
        if report.get('provider_blocker') is None:
            # Uplift may be positive, zero, or negative; null is not valid on success.
            self.assertIsNotNone(report['semantic_model_uplift'])

    def test_retained_report_user_usefulness_is_null(self):
        report = self._load_report()
        self.assertIsNone(report['user_usefulness'])

    def test_retained_report_contains_no_raw_corpus_queries(self):
        """Security: report must not expose raw corpus query strings."""
        from evaluation.matched_vector import DEFAULT_CORPUS
        corpus = json.loads(DEFAULT_CORPUS.read_bytes())
        raw_queries = [q['query'] for q in corpus['queries']]
        report_text = (REPORT_DIR / 'semantic_matched_vector.json').read_text() if (
            REPORT_DIR / 'semantic_matched_vector.json').exists() else ''
        if not report_text:
            self.skipTest('retained report not found')
        for q in raw_queries:
            self.assertNotIn(q, report_text,
                             f'raw corpus query "{q}" found in retained report')


if __name__ == '__main__':
    unittest.main()
