"""Actual authenticated client overload contract; no production services."""

import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from adapters.global_http import serve
from palimpsest.client import RemoteClient
from palimpsest.identity import Identity


class RemoteReadOverloadTests(unittest.TestCase):
    def test_authenticated_read_overload_is_explicit_and_never_retried(self):
        with tempfile.TemporaryDirectory() as tmp:
            server = serve(
                Path(tmp) / "memory.db",
                "127.0.0.1",
                0,
                "synthetic-read-overload-token",
                max_read_workers=1,
                agent="writer",
                deployment="fixture",
                workspace="global",
            )
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            client = RemoteClient(
                f"http://127.0.0.1:{server.server_port}",
                "synthetic-read-overload-token",
                Identity("writer", "fixture", "global"),
            )
            try:
                service = server.RequestHandlerClass.service
                with patch.object(
                    service, "dispatch", wraps=service.dispatch
                ) as dispatch:
                    with server.dispatch_slot("search_hybrid"):
                        with self.assertRaises(HTTPError) as caught:
                            client.search("Cedar")
                    caught.exception.close()
                    self.assertEqual(caught.exception.code, 503)
                    self.assertEqual(
                        type(caught.exception).__name__, "RetryableReadOverload"
                    )
                    self.assertTrue(caught.exception.retry_safe)
                    self.assertEqual(caught.exception.code, 503)
                    self.assertEqual(
                        str(caught.exception), "read not admitted; caller may retry"
                    )
                    dispatch.assert_not_called()
                self.assertEqual(client.search("Cedar"), [])
            finally:
                server.shutdown()
                server.server_close()
                thread.join(5)
            self.assertFalse(thread.is_alive())

    def test_health_get_reports_read_overload_and_recovers(self):
        with tempfile.TemporaryDirectory() as tmp:
            server = serve(
                Path(tmp) / "health.db",
                "127.0.0.1",
                0,
                "synthetic-health-token",
                agent="writer",
                deployment="fixture",
            )
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            client = RemoteClient(
                f"http://127.0.0.1:{server.server_port}",
                "synthetic-health-token",
                Identity("writer", "fixture", "global"),
            )
            # Health bypasses dispatch admission, so occupy all handler slots.
            for _ in range(server.max_workers):
                self.assertTrue(server._workers.acquire(False))
            try:
                with self.assertRaises(HTTPError) as caught:
                    client.health()
                caught.exception.close()
                self.assertEqual(
                    type(caught.exception).__name__, "RetryableReadOverload"
                )
            finally:
                for _ in range(server.max_workers):
                    server._workers.release()
                try:
                    self.assertTrue(client.health())
                finally:
                    server.shutdown()
                    server.server_close()
                    thread.join(5)
            self.assertFalse(thread.is_alive())

    def test_duplicate_json_keys_do_not_certify_admission_refusal(self):
        import io

        from palimpsest.read_overload import raise_read_overload

        raw = b'{"error":{"code":"other","code":"overloaded","message":"request not admitted"}}'
        error = HTTPError("http://fixture", 503, "fixture", {}, io.BytesIO(raw))
        with self.assertRaises(HTTPError) as caught:
            raise_read_overload(error)
        self.assertIs(caught.exception, error)
        self.assertTrue(error.fp.closed)

    def test_refusal_inspection_fault_preserves_original_http_error(self):
        from unittest.mock import Mock

        from palimpsest.read_overload import raise_read_overload

        stream = Mock()
        stream.read.side_effect = RuntimeError("sensitive synthetic read failure")
        error = HTTPError("http://fixture", 503, "fixture", {}, stream)
        with self.assertRaises(HTTPError) as caught:
            raise_read_overload(error)
        self.assertIs(caught.exception, error)
        stream.close.assert_called_once()

    def test_bounded_unrecognized_refusals_close_without_retry_advice(self):
        import io

        from palimpsest.read_overload import MAX_REFUSAL_BYTES, raise_read_overload

        for raw in (
            b"not json",
            b"{}",
            b"x" * (MAX_REFUSAL_BYTES + 1),
            b'{"error":{"code":"overloaded","message":"different"}}',
            b'{"error":{"code":"overloaded","message":"request not admitted"},"extra":1}',
        ):
            with self.subTest(size=len(raw)):
                stream = io.BytesIO(raw)
                error = HTTPError("http://fixture", 503, "fixture", {}, stream)
                with patch.object(error, "read", wraps=error.read) as read:
                    with self.assertRaises(HTTPError) as caught:
                        raise_read_overload(error)
                self.assertIs(caught.exception, error)
                read.assert_called_once_with(MAX_REFUSAL_BYTES + 1)
                self.assertTrue(stream.closed)

    def test_mutations_unknown_operations_and_auth_errors_keep_original_contract(self):
        import io
        from urllib.error import URLError

        from palimpsest.read_overload import READ_OPERATIONS

        client = RemoteClient(
            "http://fixture", "synthetic", Identity("writer", "fixture", "global")
        )
        raw = b'{"error":{"code":"overloaded","message":"request not admitted"}}'
        for operation, code in (
            ("remember", 503),
            ("unknown", 503),
            ("batch", 503),
            ("search_hybrid", 401),
            ("context_packet", 403),
            ("search_hybrid", 500),
        ):
            with self.subTest(operation=operation, code=code):
                stream = io.BytesIO(raw)
                error = HTTPError("http://fixture", code, "fixture", {}, stream)
                with patch("urllib.request.urlopen", side_effect=error) as send:
                    with self.assertRaises(HTTPError) as caught:
                        client._request(operation, {})
                self.assertIs(caught.exception, error)
                self.assertFalse(stream.closed)
                self.assertEqual(stream.tell(), 0)
                send.assert_called_once()
                error.close()
        for operation in READ_OPERATIONS | {"remember"}:
            with self.subTest(operation=operation):
                error = URLError("synthetic uncertain transport")
                with patch("urllib.request.urlopen", side_effect=error) as send:
                    with self.assertRaises(URLError) as caught:
                        client._request(operation, {})
                self.assertIs(caught.exception, error)
                send.assert_called_once()

    def test_context_packet_exact_refusal_is_compatible_http_error_and_closed(self):
        import io

        from palimpsest.read_overload import RetryableReadOverload

        stream = io.BytesIO(
            b'{"error":{"code":"overloaded","message":"request not admitted"}}'
        )
        error = HTTPError("http://fixture", 503, "fixture", {}, stream)
        client = RemoteClient(
            "http://fixture", "synthetic", Identity("writer", "fixture", "global")
        )
        with patch("urllib.request.urlopen", side_effect=error) as send:
            with self.assertRaises(RetryableReadOverload) as caught:
                client.context_packet("Cedar")
        self.assertTrue(caught.exception.retry_safe)
        self.assertEqual(caught.exception.code, 503)
        self.assertTrue(stream.closed)
        caught.exception.close()
        send.assert_called_once()
