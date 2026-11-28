"""Outage/recovery tests use only fake loopback embedding endpoints."""
import json
import math
import socket
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch
from pathlib import Path

from palimpsest.embedding_provider import (EmbeddingProviderError, RemoteGPUEmbeddingProvider,
                                           urlopen as real_urlopen)


class DeadlineTransport:
    """Loopback transport fake that owns the request deadline instead of racing a clock.

    The provider's configured ``timeout`` is asserted to reach the transport but is never
    waited on: every request still travels to the loopback server (so ``server.calls``
    counts genuine admissions) under an adequate fixture budget.  With ``expired`` set,
    the handled request is reported as an elapsed read deadline exactly the way urllib
    does (``socket.timeout`` is an ``OSError``).  No sleeps are involved, so a normal
    reply delayed by scheduling pressure can never be mistaken for a timeout.
    """
    budget = 5.0

    def __init__(self, test, deadline):
        self.test = test
        self.deadline = deadline
        self.expired = False
        self.requests = 0

    def __call__(self, request, timeout=None):
        self.test.assertEqual(timeout, self.deadline)
        self.requests += 1
        response = real_urlopen(request, timeout=self.budget)
        if not self.expired:
            return response
        with response:
            response.read()
        raise socket.timeout('timed out')


class Embeddings(BaseHTTPRequestHandler):
    def do_POST(self):
        server = self.server
        with server.lock:
            server.calls += 1
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        mode = server.mode
        if mode in {'blocked', 'blocked-error'}:
            server.entered.set()
            server.release.wait(3)
        status = 200
        if mode in {'error', 'blocked-error'}:
            status, out = 503, {'error': 'secret-upstream-text'}
        elif mode == 'auth' or self.headers.get('Authorization') != 'Bearer fixture-key':
            status, out = 401, {'error': 'secret-upstream-text'}
        elif mode == 'redirect':
            self.send_response(302)
            self.send_header('Location', server.base + '/redirected')
            self.end_headers()
            return
        elif mode == 'malformed':
            out = b'not JSON secret-upstream-text'
        else:
            dim = 3 if mode == 'drift' else 2
            out = {'model': body['model'], 'data': [
                {'index': i, 'embedding': [1] + [0] * (dim - 1)}
                for i, _ in enumerate(body['input'])]}
            if mode == 'wrong-model':
                out['model'] = 'other-model'
            elif mode == 'wrong-index':
                out['data'][0]['index'] = True
            elif mode == 'wrong-count':
                out['data'] = []
            elif mode == 'zero-vector':
                out['data'][0]['embedding'] = [0, 0]
            elif mode == 'nan-vector':
                out['data'][0]['embedding'] = [math.nan, 0]
        raw = out if isinstance(out, bytes) else json.dumps(out).encode()
        self.send_response(status)
        self.send_header('Content-Length', str(len(raw)))
        self.end_headers()
        try:
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, *_):
        pass

    def do_GET(self):
        with self.server.lock:
            self.server.calls += 1
        self.send_response(503)
        self.end_headers()


class CircuitBreakerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(('127.0.0.1', 0), Embeddings)
        cls.server.base = f'http://127.0.0.1:{cls.server.server_port}/v1'
        cls.server.lock = threading.Lock()
        cls.server.entered = threading.Event()
        cls.server.release = threading.Event()
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.release.set()
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()

    def setUp(self):
        self.server.mode = 'normal'
        self.server.calls = 0
        self.server.entered.clear()
        self.server.release.clear()
        self.now = 100.0
        self.clock = patch('palimpsest.embedding_provider.time.monotonic', side_effect=lambda: self.now)
        self.clock.start()
        self.addCleanup(self.clock.stop)

    def provider(self, **kwargs):
        return RemoteGPUEmbeddingProvider(self.server.base, 'fixture-model', api_key='fixture-key',
                                          failure_threshold=2, recovery_timeout=5, **kwargs)

    def fails(self, provider):
        with self.assertRaises(EmbeddingProviderError) as caught:
            provider.embed(['private-input-text'])
        import traceback
        trace = ''.join(traceback.format_exception(caught.exception))
        for secret in ('fixture-key', 'private-input-text', 'secret-upstream-text', self.server.base):
            self.assertNotIn(secret, trace)

    def deadline_transport(self, provider):
        transport = DeadlineTransport(self, provider.timeout)
        patcher = patch('palimpsest.embedding_provider.urlopen', transport)
        patcher.start()
        self.addCleanup(patcher.stop)
        return transport

    def test_opens_skips_half_open_recovers_and_is_observable(self):
        provider = self.provider()
        self.server.mode = 'error'
        self.fails(provider)
        self.assertEqual(provider.circuit_status['state'], 'closed')
        self.fails(provider)
        self.assertEqual(provider.circuit_status['state'], 'open')
        before = self.server.calls
        self.fails(provider)
        self.assertEqual(self.server.calls, before)
        self.assertEqual(provider.circuit_status['skipped_requests'], 1)
        self.assertEqual(provider.circuit_status['retry_after'], 5)
        self.now += 5
        self.server.mode = 'normal'
        result = provider.embed(['recovery'])
        self.assertEqual(result.dimension, 2)
        status = provider.circuit_status
        self.assertEqual(status['state'], 'closed')
        self.assertEqual(status['consecutive_failures'], 0)
        self.assertEqual(status['failed_requests'], 2)
        self.assertEqual(status['successful_requests'], 1)
        status['state'] = 'tampered'
        self.assertEqual(provider.circuit_status['state'], 'closed')

    def test_failed_probe_reopens_full_cooldown(self):
        provider = self.provider()
        self.server.mode = 'error'
        self.fails(provider)
        self.fails(provider)
        self.now += 5
        self.fails(provider)
        self.assertEqual(provider.circuit_status['state'], 'open')
        self.assertEqual(provider.circuit_status['retry_after'], 5)
        before = self.server.calls
        self.fails(provider)
        self.assertEqual(self.server.calls, before)

    def test_auth_timeout_malformed_redirect_and_dimension_drift_count(self):
        for mode in ('auth', 'timeout', 'malformed', 'redirect', 'drift', 'wrong-model',
                     'wrong-index', 'wrong-count', 'zero-vector', 'nan-vector'):
            with self.subTest(mode=mode):
                provider = self.provider(timeout=0.02)
                transport = DeadlineTransport(self, provider.timeout)
                with patch('palimpsest.embedding_provider.urlopen', transport):
                    self.server.mode = 'normal'
                    provider.embed(['pin-dimension'])
                    before = self.server.calls
                    if mode == 'timeout':
                        transport.expired = True  # server stays healthy; only the deadline fails
                    else:
                        self.server.mode = mode
                    self.fails(provider)
                    self.fails(provider)
                    self.fails(provider)
                    self.assertEqual(self.server.calls, before + 2)
                    self.assertEqual(transport.requests, 3)
                    self.assertEqual(provider.circuit_status['state'], 'open')
                    self.assertEqual(provider.metadata['dimension'], 2)

    def test_delayed_normal_reply_is_not_a_timeout_before_deadline_fault(self):
        # Regression: the 20ms deadline used to be enforced against the real loopback
        # clock, so a healthy baseline reply delayed by full-suite scheduling failed
        # before the fault under test was ever injected.
        provider = self.provider(timeout=0.02)
        transport = self.deadline_transport(provider)
        self.assertEqual(provider.circuit_status['request_timeout'], 0.02)
        self.server.mode = 'blocked'
        with ThreadPoolExecutor(max_workers=1) as pool:
            delayed = pool.submit(provider.embed, ['delayed-normal'])
            self.assertTrue(self.server.entered.wait(2))
            # The reply is held by an event, far beyond the configured deadline.
            self.assertEqual(provider.circuit_status['failed_requests'], 0)
            self.server.release.set()
            self.assertEqual(delayed.result(timeout=2).dimension, 2)
        status = provider.circuit_status
        self.assertEqual((status['state'], status['successful_requests'],
                          status['failed_requests'], status['consecutive_failures']),
                         ('closed', 1, 0, 0))
        self.server.mode = 'normal'
        before = self.server.calls
        transport.expired = True
        self.fails(provider)
        self.assertEqual(provider.circuit_status['state'], 'closed')
        self.fails(provider)
        self.fails(provider)
        self.assertEqual(self.server.calls, before + 2)
        self.assertEqual(provider.circuit_status['state'], 'open')
        self.assertEqual(provider.circuit_status['failed_requests'], 2)
        self.assertEqual(provider.metadata['dimension'], 2)
        # Negative boundary: once the deadline no longer expires, the same provider and
        # server recover through the ordinary half-open probe without any fixture wait.
        transport.expired = False
        self.now += 5
        self.assertEqual(provider.embed(['recovered']).dimension, 2)
        self.assertEqual(provider.circuit_status['state'], 'closed')
        self.assertEqual(transport.requests, 4)

    def test_deadline_transport_rejects_unforwarded_timeout(self):
        # The fake only proves anything if the provider's deadline really reaches the
        # transport; a mismatched setting must surface instead of being swallowed as a
        # sanitized provider failure.
        provider = self.provider(timeout=0.02)
        with patch('palimpsest.embedding_provider.urlopen', DeadlineTransport(self, 0.5)):
            with self.assertRaises(AssertionError):
                provider.embed(['mismatched-deadline'])
        self.assertEqual(provider.circuit_status['failed_requests'], 0)

    def test_single_concurrent_half_open_probe_and_fast_rejection(self):
        provider = self.provider()
        self.server.mode = 'error'
        self.fails(provider)
        self.fails(provider)
        self.now += 5
        self.server.mode = 'blocked'
        with ThreadPoolExecutor(max_workers=10) as pool:
            probe = pool.submit(provider.embed, ['probe'])
            self.assertTrue(self.server.entered.wait(2))
            try:
                self.assertEqual(provider.circuit_status['state'], 'half-open')
                before = self.server.calls
                futures = [pool.submit(self.fails, provider) for _ in range(20)]
                for future in futures:
                    future.result(timeout=2)
                self.assertEqual(self.server.calls, before)
            finally:
                self.server.release.set()
            self.assertEqual(probe.result(timeout=2).dimension, 2)
        self.assertEqual(provider.circuit_status['state'], 'closed')
        self.assertEqual(provider.circuit_status['skipped_requests'], 20)

    def test_late_success_cannot_close_newly_opened_circuit(self):
        provider = self.provider()
        self.server.mode = 'blocked'
        with ThreadPoolExecutor(max_workers=2) as pool:
            late = pool.submit(provider.embed, ['old-request'])
            self.assertTrue(self.server.entered.wait(2))
            try:
                self.server.mode = 'error'
                self.fails(provider)
                self.fails(provider)
                self.assertEqual(provider.circuit_status['state'], 'open')
            finally:
                self.server.release.set()
            late.result(timeout=2)
        self.assertEqual(provider.circuit_status['state'], 'open')
        self.fails(provider)

    def test_concurrent_first_dimensions_are_pinned_atomically(self):
        provider = self.provider()
        self.server.mode = 'blocked'
        with ThreadPoolExecutor(max_workers=2) as pool:
            late = pool.submit(provider.embed, ['two-dimensions'])
            self.assertTrue(self.server.entered.wait(2))
            try:
                self.server.mode = 'drift'
                self.assertEqual(provider.embed(['three-dimensions']).dimension, 3)
            finally:
                self.server.release.set()
            with self.assertRaises(EmbeddingProviderError):
                late.result(timeout=2)
        self.assertEqual(provider.metadata['dimension'], 3)

    def test_late_failure_cannot_reopen_recovered_generation(self):
        provider = self.provider()
        self.server.mode = 'blocked-error'
        with ThreadPoolExecutor(max_workers=2) as pool:
            late = pool.submit(provider.embed, ['old-request'])
            self.assertTrue(self.server.entered.wait(2))
            try:
                self.server.mode = 'error'
                self.fails(provider)
                self.fails(provider)
                self.now += 5
                self.server.mode = 'normal'
                provider.embed(['recovered'])
                self.assertEqual(provider.circuit_status['state'], 'closed')
            finally:
                self.server.release.set()
            with self.assertRaises(EmbeddingProviderError):
                late.result(timeout=2)
        self.assertEqual(provider.circuit_status['state'], 'closed')
        self.assertEqual(provider.circuit_status['consecutive_failures'], 0)

    def test_concurrent_closed_failures_do_not_extend_open_cooldown(self):
        provider = self.provider()
        self.server.mode = 'error'
        barrier = threading.Barrier(8)

        def fail_together():
            barrier.wait(timeout=2)
            self.fails(provider)

        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = [pool.submit(fail_together) for _ in range(8)]
            for future in futures:
                future.result(timeout=3)
        status = provider.circuit_status
        self.assertEqual(status['state'], 'open')
        self.assertEqual(status['retry_after'], 5)
        self.assertEqual(status['consecutive_failures'], 2)
        self.assertEqual(status['failed_requests'] + status['skipped_requests'], 8)

    def test_validation_not_counted_and_configuration_bounded(self):
        provider = self.provider()
        with self.assertRaises(ValueError):
            provider.embed([])
        self.assertEqual(provider.circuit_status['failed_requests'], 0)
        for option, values in {'timeout': [0, math.nan, math.inf, 301],
                               'failure_threshold': [0, True, 101, 1.5],
                               'recovery_timeout': [0, math.nan, math.inf, 3601],
                               'batch_size': [0, True, 1025, 1.5]}.items():
            for value in values:
                with self.subTest(option=option, value=value), self.assertRaises(ValueError):
                    RemoteGPUEmbeddingProvider(self.server.base, 'm', **{option: value})
        for url in ('http://127.evil.invalid', 'http://u:p@127.0.0.1',
                    'http://127.0.0.1?query', 'http://127.0.0.1/#fragment'):
            with self.assertRaises(ValueError):
                RemoteGPUEmbeddingProvider(url, 'm')

    def test_multibatch_failure_returns_no_partial_batch_and_stops(self):
        provider = self.provider(batch_size=1)
        self.server.mode = 'error'
        self.fails(provider)
        with self.assertRaises(EmbeddingProviderError):
            provider.embed(['first', 'second', 'third'])
        self.assertEqual(self.server.calls, 2)
        self.assertEqual(provider.circuit_status['state'], 'open')

    def test_existing_retrieval_routes_keep_deterministic_results_without_network(self):
        from palimpsest.store import Store
        from palimpsest.research import ResearchLayer
        from palimpsest.service import Service
        from palimpsest.vector_store import SQLiteVectorStore
        from tests.retention_fixtures import remember_verified

        with tempfile.TemporaryDirectory() as tmp, patch.dict('os.environ', {
                'PALIMPSEST_EMBEDDING_ENABLED': '0', 'PALIMPSEST_MEMORY_BACKEND': 'deterministic'}):
            store = Store(Path(tmp) / 'memories.db', namespace='fixture', workspace='fixture')
            layer = ResearchLayer(store)
            backend = SQLiteVectorStore(str(Path(tmp) / 'vectors.db'))
            self.addCleanup(backend.close)
            provider = self.provider()
            layer.vector_provider = provider
            layer.vector_store = backend
            service = Service(store)
            service.research = layer
            remember_verified(store, 'Casey relay conformance fixture', 'test')
            query = 'Casey relay'
            expected = [row['id'] for row in store.search(query, limit=5, resolve=False)]
            self.assertTrue(expected)
            self.server.mode = 'error'
            self.fails(provider)
            self.fails(provider)
            calls = self.server.calls
            routes = [lambda: layer.embedding_search(query, limit=5),
                      lambda: layer.configured_hybrid_search(query, limit=5),
                      lambda: service.dispatch('embedding_search', {'query': query})['results'],
                      lambda: service.dispatch('search_hybrid', {'query': query})['results']]
            for route in routes:
                rows = route()
                self.assertEqual([r['id'] for r in rows], expected)
                self.assertTrue(all(r['retrieval_method'] == 'deterministic-fallback' for r in rows))
            self.assertEqual(self.server.calls, calls)
            self.assertEqual(backend.db.execute('SELECT count(*) FROM palimpsest_vectors').fetchone()[0], 0)

    def test_success_resets_consecutive_failures(self):
        provider = self.provider()
        self.server.mode = 'error'
        self.fails(provider)
        self.server.mode = 'normal'
        provider.embed(['healthy'])
        self.server.mode = 'error'
        self.fails(provider)
        self.assertEqual(provider.circuit_status['state'], 'closed')
        self.assertEqual(provider.circuit_status['consecutive_failures'], 1)

    def test_from_environment_forwards_explicit_breaker_settings(self):
        provider = RemoteGPUEmbeddingProvider.from_environment(
            environ={'REMOTE_GPU_EMBEDDING_URL': self.server.base,
                     'REMOTE_GPU_EMBEDDING_MODEL': 'fixture-model'},
            failure_threshold=1, recovery_timeout=7, timeout=0.1)
        self.assertEqual(provider.circuit_status['failure_threshold'], 1)
        self.assertEqual(provider.circuit_status['recovery_timeout'], 7)

    def test_truncated_response_is_a_sanitized_counted_failure(self):
        from http.client import IncompleteRead
        provider = self.provider()
        with patch('palimpsest.embedding_provider.urlopen', side_effect=IncompleteRead(b'private-input-text')):
            self.fails(provider)
            self.fails(provider)
        self.assertEqual(provider.circuit_status['state'], 'open')


if __name__ == '__main__':
    unittest.main()
