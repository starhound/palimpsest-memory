"""Synthetic, offline runtime acceptance for #48; no provider or live data."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
import sqlite3
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from evaluation.metrics_contract import validate_metrics
from evaluation.offline import ACTOR, fixture_service, isolated_environment, remember
from palimpsest.observability import AggregateMetrics
from palimpsest.security import Principal
from palimpsest.research import ResearchLayer
from palimpsest.service import Service
from palimpsest.store import Store
from palimpsest.schema import SchemaCompatibilityError
from palimpsest.embedding_provider import EmbeddingBatch
from palimpsest.vector_store import SQLiteVectorStore
from palimpsest.tracing import NativeTracer
from palimpsest.retired import RetiredIntegration
from tests.retention_fixtures import repair_verified


def value(payload, name, **labels):
    return next(row['value'] for row in payload['series']
                if row['name'] == name and row['labels'] == labels)


class AggregateMetricsTests(unittest.TestCase):
    def test_existing_wire_contract_and_detached_snapshot(self):
        metrics = AggregateMetrics()
        first = metrics.snapshot()
        self.assertEqual(validate_metrics(first), first)
        first['series'][0]['labels']['query'] = 'PRIVATE_QUERY'
        self.assertNotIn('PRIVATE_QUERY', json.dumps(metrics.snapshot()))
        self.assertEqual(metrics.health(), dict.fromkeys(('core_store', 'vector'), 'unknown'))

    def test_nested_calls_and_failures_count_one_outer_outcome(self):
        metrics = AggregateMetrics()
        with metrics.retrieval() as outer:
            with metrics.retrieval() as inner:
                inner['outcome'] = 'abstained'
            outer['outcome'] = 'supported'
        with self.assertRaisesRegex(RuntimeError, 'PRIVATE_ERROR'):
            with metrics.retrieval():
                raise RuntimeError('PRIVATE_ERROR')
        payload = metrics.snapshot()
        self.assertEqual(value(payload, 'retrieval_total', outcome='supported'), 1)
        self.assertEqual(value(payload, 'retrieval_total', outcome='abstained'), 0)
        self.assertEqual(value(payload, 'retrieval_total', outcome='error'), 1)
        self.assertNotIn('PRIVATE_ERROR', json.dumps(payload))

    def test_fixed_labels_reject_content_and_identity(self):
        metrics = AggregateMetrics()
        for component, state in [('PRIVATE_ID', 'available'), ('vector', 'PRIVATE_CONTENT')]:
            with self.assertRaises(ValueError):
                metrics.component(component, state)
        for operation, outcome in [('PRIVATE_QUERY', 'ok'), ('forget', 'PRIVATE_SECRET')]:
            with self.assertRaises(ValueError):
                metrics.mutation(operation, outcome)
        self.assertNotIn('PRIVATE', json.dumps(metrics.snapshot()))

    def test_concurrent_counts_and_snapshots(self):
        metrics = AggregateMetrics()
        def run(_):
            with metrics.retrieval() as observation:
                metrics.mutation('forget', 'ok')
                validate_metrics(metrics.snapshot())
                observation['outcome'] = 'abstained'
        with ThreadPoolExecutor(max_workers=4) as executor:
            list(executor.map(run, range(80)))
        payload = metrics.snapshot()
        self.assertEqual(value(payload, 'retrieval_total', outcome='abstained'), 80)
        self.assertEqual(value(payload, 'lifecycle_mutations_total', operation='forget', outcome='ok'), 80)


class RuntimeObservabilityTests(unittest.TestCase):
    def setUp(self):
        from contextlib import ExitStack
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(isolated_environment())
        self.service = self.stack.enter_context(fixture_service())
        self.layer = self.service.research
        self.row = remember(self.service, 'PRIVATE_MEMORY Cedar gateway owner is Mira', visibility='workspace')

    def snapshot(self):
        return validate_metrics(self.layer.observability_snapshot(trusted_local=True))

    def test_actual_service_supported_abstained_and_error_routes(self):
        self.assertTrue(self.service.dispatch('search_hybrid', {'query': 'Cedar gateway'}, principal=ACTOR)['results'])
        self.assertFalse(self.service.dispatch('search_hybrid', {'query': 'qqzzxxnomatch'}, principal=ACTOR)['results'])
        with self.assertRaises(ValueError):
            self.layer.configured_hybrid_search('PRIVATE_QUERY', limit=0)
        payload = self.snapshot()
        for outcome in ('supported', 'abstained', 'error'):
            self.assertEqual(value(payload, 'retrieval_total', outcome=outcome), 1)
        self.assertEqual(value(payload, 'component_available', component='core_store'), 1)
        self.assertEqual(value(payload, 'component_available', component='vector'), 0)
        self.assertNotIn('upstream', json.dumps(payload))
        for marker in ('PRIVATE_MEMORY', 'PRIVATE_QUERY', self.row['id'], ACTOR.agent, ACTOR.workspace):
            self.assertNotIn(marker, json.dumps(payload))

    def test_actual_vector_success_no_signal_and_failure_keep_core_healthy(self):
        class Provider:
            model_id = 'PRIVATE_MODEL'
            dimension = 2
            mode = 'positive'
            def embed(self, texts):
                if self.mode == 'failure':
                    raise RuntimeError('PRIVATE_PROVIDER_ERROR')
                vectors = tuple((-1.0, 0.0) if self.mode == 'no-signal' else (1.0, 0.0) for t in texts)
                return EmbeddingBatch(vectors=vectors, model_id=self.model_id, dimension=2)
        provider = Provider()
        # This positive fixture needs a NEW, known destination before repair.
        # The generic remember helper has already created an unknown-target
        # obligation; it must not be adopted or cleared by attaching a backend.
        self.service = self.stack.enter_context(fixture_service())
        self.layer = self.service.research
        self.row = self.service.dispatch('remember', {
            'content': 'PRIVATE_MEMORY Cedar gateway owner is Mira',
            'source': 'evaluation:synthetic', 't_valid': '2026-01-01T00:00:00Z',
            'visibility': 'workspace',
        }, principal=ACTOR)
        backend = SQLiteVectorStore(self.service.store._path + '.synthetic-vectors')
        self.stack.callback(backend.close)
        self.layer.vector_provider, self.layer.vector_store = provider, backend
        self.row = repair_verified(self.service, self.row, ACTOR, backend=backend)
        # Repair invalidated the bootstrap write and real cleanup deleted it.
        self.assertIsNone(backend.get(self.row['id']))
        cleanup = self.layer.forget_cleanup_process()
        self.assertEqual(cleanup['pending'], 0)
        materialized = self.service.dispatch('embed_current_memories', {'limit': 10}, principal=ACTOR)
        self.assertEqual(materialized['embedded'], 1)
        self.assertIsNotNone(backend.get(self.row['id']))
        for mode in ('positive', 'no-signal', 'failure'):
            provider.mode = mode
            self.layer._query_embedding_cache.clear()
            self.layer._embedding_cache.clear()
            result = self.service.dispatch('search_hybrid', {'query': 'Cedar gateway'}, principal=ACTOR)
            self.assertTrue(result['results'])
            payload = self.snapshot()
            self.assertEqual(value(payload, 'component_available', component='vector'), int(mode != 'failure'))
            self.assertEqual(value(payload, 'component_available', component='core_store'), 1)
            if mode == 'no-signal':
                self.assertEqual(result['results'][0]['embedding_status'], 'no-positive-signal')
        self.assertEqual(value(self.snapshot(), 'retrieval_total', outcome='supported'), 3)
        self.assertEqual(value(self.snapshot(), 'retrieval_total', outcome='error'), 0)
        self.assertNotIn('PRIVATE_PROVIDER_ERROR', json.dumps(self.snapshot()))
        self.assertNotIn('PRIVATE_MODEL', json.dumps(self.snapshot()))

    def test_retired_hms_selector_is_refused_without_subprocess_or_health_change(self):
        # The upstream HMS reranker was retired in 0.6.0. A deployment that still
        # selects it must get an explicit refusal, never a silent deterministic
        # fallback that pretends the engine ran, and never a Node subprocess.
        before = self.snapshot()
        with patch.dict(os.environ, {'PALIMPSEST_MEMORY_BACKEND': 'hms'}):
            with patch('subprocess.Popen', side_effect=AssertionError('no upstream worker may spawn')), \
                 patch('subprocess.run', side_effect=AssertionError('no upstream process may run')):
                with self.assertRaises(RetiredIntegration) as refused:
                    self.layer.configured_hybrid_search('Cedar gateway', principal=ACTOR)
                with self.assertRaises(RetiredIntegration):
                    Service(self.service.store)
        self.assertIn('retired in Palimpsest 0.6.0', str(refused.exception))
        self.assertIn('PALIMPSEST_MEMORY_BACKEND', str(refused.exception))
        self.assertEqual(self.snapshot(), before)
        self.assertNotIn('upstream', json.dumps(self.layer.research_health()['components']))
        self.assertEqual(self.layer.research_health()['configured_memory_backend'], 'deterministic')
        self.assertEqual(self.layer.research_health()['external_engines'], [])
        # The native path is unaffected once the retired selector is gone.
        self.assertTrue(self.layer.configured_hybrid_search('Cedar gateway', principal=ACTOR))
        self.assertEqual(value(self.snapshot(), 'component_available', component='core_store'), 1)

    def test_empty_candidates_do_not_assert_optional_availability(self):
        self.layer.vector_provider = object()
        self.layer.vector_store = object()
        self.assertEqual(self.layer.configured_hybrid_search('qqzzxxnomatch', principal=ACTOR), [])
        self.assertEqual(self.layer.research_health()['components']['vector'], 'unknown')
        self.assertEqual(set(self.layer.research_health()['components']), {'core_store', 'vector'})

    def test_real_core_schema_failure_does_not_change_optional_health(self):
        path = Path(self.service.store._path)
        healthy = path.read_bytes()
        with self.service.store._connection(write=True) as db:
            db.execute('ALTER TABLE memories RENAME TO unavailable_memories')
        corrupt = path.read_bytes()
        with self.assertRaises(SchemaCompatibilityError):
            self.layer.configured_hybrid_search('Cedar gateway', principal=ACTOR)
        payload = self.snapshot()
        self.assertEqual(value(payload, 'component_available', component='core_store'), 0)
        self.assertEqual(value(payload, 'retrieval_total', outcome='error'), 1)
        self.assertEqual(self.layer.research_health()['status'], 'unavailable')
        self.assertEqual(self.layer.research_health()['components']['vector'], 'disabled')
        self.assertEqual(path.read_bytes(), corrupt)
        # Isolated byte-for-byte restore, not migration/repair through admission.
        # Renaming back changes stored DDL quoting and is not an exact restore.
        path.write_bytes(healthy)
        self.assertTrue(self.layer.configured_hybrid_search('Cedar gateway', principal=ACTOR))
        self.assertEqual(self.layer.research_health()['status'], 'ok')
        self.assertEqual(value(self.snapshot(), 'retrieval_total', outcome='supported'), 1)

    def test_real_service_trace_and_metrics_redact_on_success_and_failure(self):
        tracer = NativeTracer(enabled=True)
        captured = []
        original = tracer.record
        tracer.record = lambda *a, **k: captured.append(original(*a, **k))
        self.service.tracer = tracer
        self.service.dispatch('search_hybrid', {'query': 'Cedar gateway'}, principal=ACTOR)
        search = self.service.store.search

        def fail_after_admission(*args, **kwargs):
            # Service and this retained transaction are admitted BEFORE the
            # synthetic corruption. Exercise real SQL, not a mocked exception.
            # Rollback restores the schema before Service's failure audit.
            with self.service.store.transaction() as db:
                db.execute('ALTER TABLE memories RENAME TO unavailable_memories')
                return search(*args, **kwargs)

        with patch.object(self.service.store, 'search', side_effect=fail_after_admission) as attempted:
            with self.assertRaises(sqlite3.OperationalError):
                self.service.dispatch('search_hybrid', {'query': 'PRIVATE_QUERY_SECRET'}, principal=ACTOR)
        attempted.assert_called_once()
        self.service.store.schema_status()
        self.assertEqual(self.service.store.inspect(self.row['id'])['content'], self.row['content'])
        self.assertEqual(len(captured), 2)
        self.assertEqual(captured[-1]['outcome'], 'error')
        # Error type names outside the allow-list collapse to 'Error': the
        # sqlite message and table name never reach the trace.
        self.assertEqual(captured[-1]['error_type'], 'Error')
        self.assertEqual(captured[0]['outcome'], 'supported')
        self.assertEqual(captured[0]['query_length'], len('Cedar gateway'))
        self.assertNotIn('query', captured[0])
        stats = tracer.snapshot()['operations']['search_hybrid']
        self.assertEqual((stats['count'], stats['errors'], stats['ok']), (2, 1, 1))
        self.assertIsNotNone(stats['latency_ms']['p95'])
        payload = self.snapshot()
        self.assertEqual(value(payload, 'retrieval_total', outcome='supported'), 1)
        self.assertEqual(value(payload, 'retrieval_total', outcome='error'), 1)
        serialized = json.dumps([captured, payload, tracer.snapshot(), tracer.status()])
        for marker in ('PRIVATE_MEMORY', 'PRIVATE_QUERY_SECRET', self.row['id'], ACTOR.agent, ACTOR.workspace,
                       'no such table', 'unavailable_memories', 'Cedar gateway'):
            self.assertNotIn(marker, serialized)

    def test_new_store_and_retained_service_refuse_corrupt_schema_without_writes_or_traces(self):
        # All extension handles were initialized in setUp before corruption.
        tracer = NativeTracer(enabled=True)
        self.service.tracer = tracer
        path = Path(self.service.store._path)
        with self.service.store._connection(write=True) as db:
            db.execute('ALTER TABLE memories RENAME TO unavailable_memories')
        corrupt = path.read_bytes()
        before = self.snapshot()
        for options in ({}, {'read_only': True}, {'initialize': False}):
            with self.subTest(options=options), self.assertRaises(SchemaCompatibilityError):
                Store(path, **options)
            self.assertEqual(path.read_bytes(), corrupt)
        with self.assertRaises(SchemaCompatibilityError):
            self.service.dispatch('search_hybrid', {'query': 'PRIVATE_QUERY_SECRET'}, principal=ACTOR)
        self.assertEqual(path.read_bytes(), corrupt)
        self.assertEqual(tracer.snapshot()['operations'], {})
        self.assertEqual(self.snapshot(), before)

    def test_reconfigured_health_resets_without_probe_calls_or_count_changes(self):
        self.layer.configured_hybrid_search('Cedar gateway', principal=ACTOR)
        before = self.snapshot()
        provider = SimpleNamespace(embed=lambda *args: self.fail('health must not embed'))
        backend = SimpleNamespace(get=lambda *args: self.fail('health must not read vectors'))
        self.layer.vector_provider, self.layer.vector_store = provider, backend
        with patch('subprocess.Popen', side_effect=AssertionError('health must not spawn a process')):
            self.assertEqual(self.layer.research_health()['components'],
                             {'core_store': 'available', 'vector': 'unknown'})
            self.assertEqual(self.snapshot(), before)
        self.layer.vector_provider = None
        self.assertEqual(self.layer.research_health()['components']['vector'], 'disabled')

    def test_health_does_not_recreate_a_missing_database(self):
        path = Path(self.service.store._path)
        offline = path.with_suffix('.offline')
        path.rename(offline)
        try:
            self.assertEqual(self.layer.research_health()['status'], 'unavailable')
            self.assertFalse(path.exists(), 'a read health probe must not create a database')
        finally:
            offline.rename(path)

    def test_concurrent_real_retrievals_share_counts_without_cross_thread_nesting(self):
        def retrieve(_):
            return self.layer.configured_hybrid_search('Cedar gateway', principal=ACTOR)
        with ThreadPoolExecutor(max_workers=4) as executor:
            rows = list(executor.map(retrieve, range(12)))
        self.assertTrue(all(rows))
        self.assertEqual(value(self.snapshot(), 'retrieval_total', outcome='supported'), 12)

    def test_scoped_export_requires_explicit_capability_and_isolated_collectors(self):
        for principal, trusted in [(None, False), (None, 1), (ACTOR, False),
                                   (Principal('id', 'agent', 'deployment', 'wrong', 'admin', 'cred'), False)]:
            with self.subTest(principal=principal), self.assertRaises(PermissionError):
                self.layer.observability_snapshot(principal=principal, trusted_local=trusted)
        admin = Principal('PRIVATE_PRINCIPAL', 'agent', 'deployment', ACTOR.workspace, 'admin', 'PRIVATE_CREDENTIAL')
        self.layer.embedding_search('Cedar gateway', principal=ACTOR)
        self.assertEqual(value(self.layer.observability_snapshot(principal=admin), 'retrieval_total', outcome='supported'), 1)
        other = Store(self.service.store._path, namespace='other-namespace', workspace='other-workspace')
        layer = ResearchLayer(other)
        self.assertEqual(value(layer.observability_snapshot(trusted_local=True), 'retrieval_total', outcome='supported'), 0)
        self.layer.store = other
        with self.assertRaises(ValueError):
            self.layer.observability_snapshot(trusted_local=True)
        with self.assertRaises(ValueError):
            self.layer.embedding_search('Cedar gateway')


if __name__ == '__main__':
    unittest.main()
