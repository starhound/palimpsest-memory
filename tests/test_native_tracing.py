"""Native content-free tracing replaces the Langfuse exporter.

The privacy assertions the Langfuse loopback suite made are kept: no query,
memory content, identifier, principal or raw error message may ever appear in
a trace record, a snapshot or the optional local file; tracing never changes
a result or masks a refusal.
"""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from palimpsest.service import Service
from palimpsest.store import Store
from palimpsest.tracing import NativeTracer, TRACED_OPERATIONS, get_tracer
from tests.retention_fixtures import remember_verified


class NativeTracerUnitTests(unittest.TestCase):
    def test_record_is_content_free_and_bounded(self):
        tracer = NativeTracer(enabled=True, capacity=16)
        record = tracer.record('search', 12.5, result={'results': [{'content': 'PRIVATE_MEMORY', 'id': 'PRIVATE_ID'}]},
                               args={'query': 'PRIVATE_QUERY', 'limit': 5, 'request_id': 'PRIVATE_REQUEST', 'as_of': '2026-01-01'})
        self.assertEqual(record['operation'], 'search')
        self.assertEqual(record['result_count'], 1)
        self.assertEqual(record['limit'], 5)
        self.assertEqual(record['query_length'], len('PRIVATE_QUERY'))
        serialized = json.dumps([record, tracer.snapshot(), tracer.status()])
        for marker in ('PRIVATE_MEMORY', 'PRIVATE_ID', 'PRIVATE_QUERY', 'PRIVATE_REQUEST', '2026-01-01'):
            self.assertNotIn(marker, serialized)
        # Out-of-bound, bool or non-int limits are omitted, never coerced.
        for bad in (0, 1001, True, '5', 5.0, None):
            self.assertNotIn('limit', tracer.record('search', 1.0, result={'results': []}, args={'limit': bad}))
        for _ in range(100):
            tracer.record('search', 1.0, result={'results': []})
        stats = tracer.snapshot()['operations']['search']
        self.assertEqual(stats['count'], 107)
        self.assertLessEqual(stats['latency_ms']['samples'], 16)
        self.assertEqual(stats['latency_ms']['max'], 12.5)

    def test_error_types_are_allow_listed_and_messages_dropped(self):
        tracer = NativeTracer(enabled=True)
        safe = tracer.record('search', 1.0, error=ValueError('PRIVATE_MESSAGE'))
        self.assertEqual((safe['outcome'], safe['error_type']), ('error', 'ValueError'))
        class LeakyPrivateError(Exception):
            pass
        unsafe = tracer.record('search', 1.0, error=LeakyPrivateError('PRIVATE_MESSAGE'))
        self.assertEqual(unsafe['error_type'], 'Error')
        serialized = json.dumps([safe, unsafe, tracer.snapshot()])
        self.assertNotIn('PRIVATE_MESSAGE', serialized)
        self.assertNotIn('LeakyPrivateError', serialized)

    def test_disabled_tracer_records_nothing_and_never_raises(self):
        tracer = NativeTracer(enabled=False)
        self.assertIsNone(tracer.record('search', 1.0, result={'results': []}))
        self.assertIsNone(tracer.record('search', float('nan'), result=object()))
        self.assertEqual(tracer.snapshot()['operations'], {})
        with patch.dict(os.environ, {'PALIMPSEST_TRACE_ENABLED': '0'}):
            self.assertFalse(NativeTracer().enabled)
        self.assertIsNone(NativeTracer(enabled=True).record(None, 'not-a-number'))

    def test_local_file_sink_is_content_free_jsonl_and_write_failures_are_counted(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / 'trace.jsonl'
            tracer = NativeTracer(enabled=True, path=str(path))
            tracer.record('search_hybrid', 3.0, result={'results': [{'content': 'PRIVATE_MEMORY'}]}, args={'query': 'PRIVATE_QUERY'})
            lines = path.read_text().splitlines()
            self.assertEqual(len(lines), 1)
            row = json.loads(lines[0])
            self.assertEqual(row['schema'], 'native-trace-v1')
            self.assertNotIn('PRIVATE', path.read_text())
            self.assertEqual(tracer.snapshot()['sink'], 'local_file')
            broken = NativeTracer(enabled=True, path=str(Path(td) / 'missing-dir' / 'trace.jsonl'))
            self.assertIsNotNone(broken.record('search', 1.0, result={'results': []}))
            self.assertEqual(broken.snapshot()['dropped_writes'], 1)

    def test_status_declares_no_external_exporter(self):
        status = NativeTracer(enabled=True).status()
        self.assertIsNone(status['external_exporter'])
        self.assertTrue(status['content_free'])
        self.assertTrue(status['redacted_default'])
        self.assertEqual(status['traced_operations'], sorted(TRACED_OPERATIONS))
        self.assertIsInstance(get_tracer(), NativeTracer)


class ServiceTracingTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.td.name) / 'trace.sqlite3', namespace='trace-ns', workspace='trace-ws')
        self.tracer = NativeTracer(enabled=True)
        self.service = Service(self.store, tracer=self.tracer)
        self.row = remember_verified(self.store, 'Cedar gateway PRIVATE_MEMORY token', 'fixture')

    def tearDown(self):
        self.td.cleanup()

    def test_dispatch_traces_retrieval_without_content_and_trace_status_operation(self):
        result = self.service.dispatch('search', {'query': 'Cedar gateway', 'limit': 3})
        self.assertTrue(result['results'])
        self.service.dispatch('search', {'query': 'zzqqnomatch'})
        status = self.service.dispatch('trace_status', {})
        self.assertEqual(status['schema'], 'native-trace-v1')
        self.assertIn('search', status['observed_operations'])
        stats = self.tracer.snapshot()['operations']['search']
        self.assertEqual((stats['count'], stats['empty_results']), (2, 1))
        serialized = json.dumps([status, self.tracer.snapshot()])
        for marker in ('Cedar gateway', 'PRIVATE_MEMORY', self.row['id'], 'zzqqnomatch'):
            self.assertNotIn(marker, serialized)

    def test_tracing_failures_never_alter_results_or_refusals(self):
        self.tracer.record = lambda *a, **k: (_ for _ in ()).throw(RuntimeError('tracer exploded'))
        self.assertTrue(self.service.dispatch('search', {'query': 'Cedar gateway'})['results'])
        with self.assertRaises(ValueError):
            self.service.dispatch('search', {'query': 'Cedar gateway', 'limit': 0})

    def test_a_disabled_tracer_observes_nothing(self):
        service = Service(self.store, tracer=NativeTracer(enabled=False))
        service.dispatch('search', {'query': 'Cedar gateway'})
        self.assertEqual(service.dispatch('trace_status', {})['observed_operations'], [])


if __name__ == '__main__':
    unittest.main()
