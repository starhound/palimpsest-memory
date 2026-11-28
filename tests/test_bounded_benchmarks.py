"""Bounded synthetic benchmark accounting, not model-quality evidence."""
import json
import math
import unittest
from unittest.mock import patch

from evaluation.load import run_load, compare_baseline
from evaluation.matched_vector import run_matched
from evaluation.measurements import percentile
from evaluation.numeric_provider import FixtureVectorStore, NumericFixtureProvider, materialize_fixture_vectors
from evaluation.offline import ACTOR, fixture_service, isolated_environment, remember
from palimpsest.vector_identity import compatible, identity
from palimpsest.store import Store


class BoundedBenchmarkTests(unittest.TestCase):
    def test_percentiles_use_documented_nearest_rank(self):
        self.assertEqual(percentile([3, 1, 2, 4], .5), 2)
        self.assertEqual(percentile([3, 1, 2, 4], .95), 4)
        self.assertIsNone(percentile([], .95))

    def test_load_separates_modes_cache_state_and_concurrency(self):
        report = run_load(sizes=(6,), requests=4, workers=2)
        self.assertEqual(report['evidence_kind'], 'synthetic-offline-load')
        self.assertEqual(len(report['scenarios']), 6)
        for row in report['scenarios']:
            self.assertEqual(row['completed'], 4)
            self.assertEqual(row['errors'], 0)
            self.assertGreaterEqual(row['peak_inflight'], 1)
            self.assertLessEqual(row['peak_inflight'], 2)
            self.assertGreater(row['batch_wall_ms'], 0)
            self.assertLessEqual(row['latency_ms']['p50'], row['latency_ms']['p95'])
            self.assertGreater(row['context_bytes']['p50'], 0)
            self.assertTrue(row['budget_passed'])
            if row['mode'] == 'provider-outage':
                self.assertEqual(row['fallback_count'], 4)
            if row['mode'] == 'vector-fixture':
                self.assertEqual(row['fallback_count'], 0)
                if row['cache'] == 'cold':
                    self.assertEqual(row['query_cache_hits'], 0)
            if row['mode'] == 'vector-fixture' and row['cache'] == 'warm':
                self.assertEqual(row['query_cache_hits'], 4)
        self.assertIsNone(report['real_task_latency_ms'])

    def test_bounds_and_missing_observations_fail_closed(self):
        for kwargs in ({'sizes': ()}, {'sizes': (0,)}, {'sizes': (10001,)}, {'requests': True},
                       {'workers': 0}, {'workers': 9}, {'requests': 201}, {'p95_budget_ms': math.nan}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                run_load(**kwargs)
        with patch.object(Store, 'search', side_effect=RuntimeError('SECRET')):
            report = run_load(sizes=(2,), requests=2, workers=1)
        self.assertTrue(all(not row['budget_passed'] for row in report['scenarios']))
        self.assertTrue(all(row['latency_ms']['p95'] is None for row in report['scenarios']))
        self.assertNotIn('SECRET', json.dumps(report))

    def test_baseline_comparison_requires_identical_configuration_and_has_threshold(self):
        report = run_load(sizes=(2,), requests=2, workers=1)
        comparison = compare_baseline(report, report)
        self.assertTrue(comparison['passed'])
        changed = json.loads(json.dumps(report))
        changed['configuration']['workers'] = 2
        with self.assertRaises(ValueError):
            compare_baseline(report, changed)
        changed = json.loads(json.dumps(report))
        changed['scenarios'][0]['latency_ms']['p95'] *= 3
        self.assertFalse(compare_baseline(changed, report)['passed'])

    def test_matched_arms_share_corpus_queries_and_candidate_bound(self):
        report = run_matched(candidate_limit=5, limit=3)
        self.assertEqual(report['baseline_version'], 'matched-vector-baseline-v1')
        self.assertEqual(report['dataset_sha256'],
                         'a7fbc72d499f8f99da08c9cc1f28fc018d7ebf319b3abe9b93109b81d74e9ee2')
        self.assertEqual(report['provider_kind'], 'synthetic-numeric-fixture-not-semantic-model')
        self.assertEqual(len(report['rows']), 6)
        for pair in report['rows']:
            self.assertIsNone(pair['provider_error'])
            self.assertEqual(pair['provider_calls'], 1)
            if pair['case_id'] == 'archive':
                self.assertTrue(pair['no_signal'])
            if pair['no_signal']:
                self.assertEqual(pair['embedding_statuses'], ['no-positive-signal'])
                self.assertEqual(pair['vector_methods'], ['deterministic-fallback'])
            else:
                self.assertEqual(pair['vector_methods'], ['deterministic+vector-rerank'])
            self.assertEqual(pair['deterministic']['candidate_ids'], pair['vector']['candidate_ids'])
            self.assertEqual(len(pair['deterministic']['candidate_ids']), pair['candidate_count'])
            for arm in ('deterministic', 'vector'):
                row = pair[arm]
                self.assertGreaterEqual(row['reciprocal_rank'], 0)
                self.assertGreaterEqual(row['latency_ms'], 0)
                self.assertGreaterEqual(row['context_bytes'], 0)
        self.assertIsNone(report['semantic_model_uplift'])
        self.assertIsNone(report['user_usefulness'])
        self.assertEqual(report['no_signal']['denominator'], 6)
        self.assertGreater(report['no_signal']['count'], 0)

    def test_vector_failure_is_recorded_not_success_or_no_signal(self):
        report = run_matched(candidate_limit=5, limit=3, provider_mode='outage')
        self.assertEqual(report['provider_failures'], 6)
        self.assertEqual(report['no_signal']['count'], 0)
        self.assertTrue(all(r['provider_calls'] == 1 for r in report['rows']))
        self.assertIsNone(report['no_signal']['rate'])
        for pair in report['rows']:
            self.assertEqual(pair['vector']['returned_ids'], pair['deterministic']['returned_ids'])

    def test_no_candidates_is_not_a_successful_vector_signal_observation(self):
        with patch.object(Store, 'search', return_value=[]):
            report = run_matched(candidate_limit=5, limit=3)
        self.assertEqual(report['empty_candidate_queries'], 6)
        self.assertEqual(report['no_signal']['denominator'], 0)
        self.assertIsNone(report['no_signal']['rate'])

    def test_fixture_materialization_obeys_revision_identity_and_invalidation(self):
        with isolated_environment(), fixture_service() as service:
            row = remember(service, 'Cedar gateway owner is Mira', visibility='workspace')
            provider = NumericFixtureProvider()
            candidates = service.store.search('Cedar gateway owner', resolve=False, principal=ACTOR)
            with self.assertRaises(ValueError):
                service.research._vector_rerank_candidates(
                    'Cedar gateway owner', candidates, provider, FixtureVectorStore(), 3)
            self.assertEqual(provider.calls, 0)
            vectors = materialize_fixture_vectors(service, 1, ACTOR)
            with service.store._connection() as db:
                job = db.execute('SELECT status,unknown_target FROM forget_cleanup_jobs WHERE fact_id=?',
                                 (row['id'],)).fetchone()
            self.assertEqual((job['status'], job['unknown_target']), ('complete', 0))
            self.assertIsNotNone(service.research.vector_store.retention_identity())
            self.assertTrue(compatible(vectors.get(row['id']),
                                       identity(candidates[0], provider.model_id, provider.dimension)))
            result = service.research._vector_rerank_candidates(
                'Cedar gateway owner', candidates, provider, vectors, 3)
            self.assertEqual(result[0]['retrieval_method'], 'deterministic+vector-rerank')
            service.dispatch('correct', {'id': row['id'], 'content': 'Cedar gateway owner is Nora',
                             'source': 'evaluation:synthetic'}, principal=ACTOR)
            with self.assertRaises(ValueError):
                service.research._vector_rerank_candidates(
                    'Cedar gateway owner', candidates, provider, vectors, 3)

    def test_invalid_fixture_identity_is_not_signal_or_successful_outage(self):
        get = FixtureVectorStore.get

        def incompatible(backend, memory_id):
            record = get(backend, memory_id)
            return (record[0], dict(record[1], source_revision='obsolete')) if record else None

        with patch.object(FixtureVectorStore, 'get', incompatible):
            matched = run_matched(candidate_limit=5, limit=3)
            load = run_load(sizes=(2,), requests=2, workers=1)
        self.assertEqual(matched['provider_failures'], 6)
        self.assertEqual(matched['no_signal']['count'], 0)
        self.assertIsNone(matched['no_signal']['rate'])
        self.assertTrue(all(r['provider_calls'] == 0 for r in matched['rows']))
        self.assertTrue(all(r['errors'] == 2 and not r['budget_passed']
                            for r in load['scenarios'] if r['mode'] != 'deterministic'))


if __name__ == '__main__':
    unittest.main()
