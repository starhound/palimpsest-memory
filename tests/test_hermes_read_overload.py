"""Native caller retry advice over real authenticated disposable MCP."""

import json
import unittest
from unittest.mock import patch

from adapters.mcp_http_admission import McpHttpAdmissionMiddleware
from tests import test_hermes_bsc_sequence as fixture

ADVICE = {
    "error": {
        "code": "overloaded",
        "message": "read not admitted; caller may retry",
        "retry_safe": True,
    }
}
UNKNOWN = {
    "error": "Palimpsest unavailable; operation outcome is unknown. Verify before retrying."
}


class NativeReadOverloadTransportTests(unittest.TestCase):
    setUp = fixture.HermesSequenceTransportTests.setUp
    stop = fixture.HermesSequenceTransportTests.stop
    provider = fixture.HermesSequenceTransportTests.provider
    capture = fixture.HermesSequenceTransportTests.capture
    approve = fixture.HermesSequenceTransportTests.approve

    def assert_refused_then_recovers(self, name, args, content):
        import urllib.request

        fact = self.approve(self.capture("overload", content))
        reader = self.provider("overload-A")
        self.assertTrue(reader._ready)
        app = self.server.config.loaded_app
        while not isinstance(app, McpHttpAdmissionMiddleware):
            app = app.middleware_stack if hasattr(app, "middleware_stack") else app.app
        before = json.loads(reader.handle_tool_call(name, args))
        self.assertEqual(before["results"][0]["citation"]["fact_id"], fact)
        # Receipt can precede ASGI cleanup. Bounded acquisition observes the
        # genuine release without a sleep or a race with handshake cleanup.
        acquired = 0
        self.addCleanup(lambda: [app._requests.release() for _ in range(acquired)])
        for _ in range(app.max_requests):
            self.assertTrue(app._requests.acquire(timeout=5))
            acquired += 1
        try:
            with patch.object(
                self.service, "dispatch", wraps=self.service.dispatch
            ) as dispatch:
                with patch(
                    "urllib.request.urlopen", wraps=urllib.request.urlopen
                ) as send:
                    refused = json.loads(reader.handle_tool_call(name, args))
                self.assertEqual(send.call_count, 1)
                dispatch.assert_not_called()
        finally:
            while acquired:
                app._requests.release()
                acquired -= 1
        self.assertEqual(
            refused, ADVICE, "known read admission refusal is not an unknown outcome"
        )
        self.assertTrue(reader._ready, "overload must not discard a healthy connection")
        self.assertEqual(json.loads(reader.handle_tool_call(name, args)), before)

        print(
            "NATIVE_OVERLOAD_OBSERVATION "
            + json.dumps(
                {
                    "tool": name,
                    "positive_rows": len(before["results"]),
                    "refused_requests": send.call_count,
                    "refused_dispatches": dispatch.call_count,
                    "advice": refused,
                    "recovery_equal": True,
                    "citation_verified": True,
                    "production_data": False,
                },
                sort_keys=True,
            )
        )

    def test_cited_sequence_overload_is_one_refusal_and_recovers(self):
        self.assert_refused_then_recovers(
            "memory_bsc_sequence_recall",
            {"episode": "Cedar"},
            "Cedar | step:1 | Review backup",
        )

    def test_cited_association_overload_is_one_refusal_and_recovers(self):
        self.assert_refused_then_recovers(
            "memory_bsc_association_recall",
            {"subject": "Cedar", "relation": "next action"},
            "Cedar | next action | Review backup",
        )


class NativeReadOverloadBoundaryTests(unittest.TestCase):
    def provider(self):
        module = fixture.load_provider()
        with patch.object(module, "_evaluation_config", return_value=None):
            provider = module.PalimpsestProvider({"bearer_token": "synthetic-only"})
        provider._ready = True
        self.addCleanup(provider.shutdown)
        return module, provider

    def test_known_read_refusal_is_bounded_closed_and_not_automatically_retried(self):
        import io
        from urllib.error import HTTPError

        _, provider = self.provider()
        for name, args in (
            ("memory_health", {}),
            ("memory_search_hybrid", {"query": "Cedar"}),
        ):
            with self.subTest(name=name):
                stream = io.BytesIO(
                    b'{"error":{"code":"overloaded","message":"request not admitted"}}'
                )
                error = HTTPError("http://synthetic", 503, "synthetic", {}, stream)
                with patch.object(error, "read", wraps=error.read) as read:
                    with patch("urllib.request.urlopen", side_effect=error) as send:
                        response = json.loads(provider.handle_tool_call(name, args))
                self.assertEqual(response, ADVICE)
                send.assert_called_once()
                read.assert_called_once_with(257)
                self.assertTrue(stream.closed)
                self.assertTrue(provider._ready)

    def test_malformed_refusals_never_certify_read_admission(self):
        import io
        from urllib.error import HTTPError

        for raw in (
            b"not json",
            b"{}",
            b"x" * 257,
            b'{"error":{"code":"overloaded","message":"different"}}',
            b'{"error":{"code":"wrong","code":"overloaded","message":"request not admitted"}}',
            b'{"error":{"code":"overloaded","message":"request not admitted"},"extra":1}',
        ):
            with self.subTest(raw=raw[:40]):
                _, provider = self.provider()
                stream = io.BytesIO(raw)
                error = HTTPError("http://synthetic", 503, "synthetic", {}, stream)
                with patch.object(error, "read", wraps=error.read) as read:
                    with patch("urllib.request.urlopen", side_effect=error) as send:
                        result = json.loads(
                            provider.handle_tool_call(
                                "memory_bsc_sequence_recall", {"episode": "Cedar"}
                            )
                        )
                self.assertEqual(result, UNKNOWN)
                self.assertFalse(provider._ready)
                read.assert_called_once_with(257)
                send.assert_called_once()
                self.assertTrue(stream.closed)

    def test_write_auth_other_status_and_unknown_transport_keep_conservative_contract(
        self,
    ):
        import io
        from urllib.error import HTTPError, URLError

        for name, args, status in (
            ("memory_remember", {"content": "synthetic", "source": "fixture"}, 503),
            ("memory_bsc_sequence_recall", {"episode": "Cedar"}, 401),
            ("memory_bsc_sequence_recall", {"episode": "Cedar"}, 403),
            ("memory_bsc_sequence_recall", {"episode": "Cedar"}, 500),
        ):
            with self.subTest(name=name, status=status):
                _, provider = self.provider()
                stream = io.BytesIO(
                    b'{"error":{"code":"overloaded","message":"request not admitted"}}'
                )
                error = HTTPError("http://synthetic", status, "synthetic", {}, stream)
                with patch.object(error, "read", wraps=error.read) as read:
                    with patch("urllib.request.urlopen", side_effect=error) as send:
                        self.assertEqual(
                            json.loads(provider.handle_tool_call(name, args)), UNKNOWN
                        )
                send.assert_called_once()
                read.assert_not_called()
                self.assertTrue(stream.closed)
        for name, args in (
            ("memory_bsc_sequence_recall", {"episode": "Cedar"}),
            ("memory_remember", {"content": "synthetic", "source": "fixture"}),
        ):
            _, provider = self.provider()
            with patch(
                "urllib.request.urlopen", side_effect=URLError("synthetic secret error")
            ) as send:
                self.assertEqual(
                    json.loads(provider.handle_tool_call(name, args)), UNKNOWN
                )
            send.assert_called_once()

    def test_error_body_read_failure_closes_and_preserves_unknown_result(self):
        from unittest.mock import Mock
        from urllib.error import HTTPError

        _, provider = self.provider()
        stream = Mock()
        stream.read.side_effect = RuntimeError("sensitive synthetic read failure")
        error = HTTPError("http://synthetic", 503, "synthetic", {}, stream)
        with patch("urllib.request.urlopen", side_effect=error) as send:
            result = json.loads(
                provider.handle_tool_call(
                    "memory_bsc_sequence_recall", {"episode": "Cedar"}
                )
            )
        self.assertEqual(result, UNKNOWN)
        stream.read.assert_called_once_with(257)
        stream.close.assert_called_once()
        send.assert_called_once()

    def test_initialize_unknown_method_and_unknown_tool_do_not_receive_read_advice(
        self,
    ):
        import io
        from urllib.error import HTTPError

        _, provider = self.provider()
        for method, params in (
            ("initialize", {}),
            ("tools/list", {}),
            ("tools/call", {"name": "unregistered"}),
            ("tools/call", {"name": "memory_remember"}),
            ("tools/call", {"name": "memory_context_packet"}),
        ):
            with self.subTest(method=method, params=params):
                stream = io.BytesIO(
                    b'{"error":{"code":"overloaded","message":"request not admitted"}}'
                )
                error = HTTPError("http://synthetic", 503, "synthetic", {}, stream)
                with patch.object(error, "read", wraps=error.read) as read:
                    with patch("urllib.request.urlopen", side_effect=error) as send:
                        with self.assertRaises(HTTPError) as caught:
                            provider._rpc(method, params, retry=False)
                self.assertIs(caught.exception, error)
                read.assert_not_called()
                send.assert_called_once()
                self.assertTrue(stream.closed)
