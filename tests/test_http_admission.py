"""Real sockets verify bounded pre-handler admission, without production data."""

import concurrent.futures
import http.client
import json
import socket
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from adapters.global_http import serve


class HTTPAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.server = serve(
            Path(self.tmp.name) / "memory.db", "127.0.0.1", 0, "fixture-token"
        )
        self.addCleanup(self.server.server_close)

    def start(self):
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(self.server.shutdown)

    def request(self, method="GET", body=None):
        path = "/v1/health" if method == "GET" else "/v1/dispatch"
        payload = body.encode() if body else b""
        # One complete small request avoids http.client's separate header/body
        # writes racing a pre-handler refusal. Real lost responses still have
        # unknown outcome and are never retried here.
        raw = (
            f"{method} {path} HTTP/1.1\r\nHost: fixture\r\n"
            "Authorization: Bearer fixture-token\r\n"
            "Content-Type: application/json\r\n"
            f"Content-Length: {len(payload)}\r\nConnection: close\r\n\r\n"
        ).encode() + payload
        with socket.create_connection(
            ("127.0.0.1", self.server.server_port), timeout=5
        ) as peer:
            peer.sendall(raw)
            with http.client.HTTPResponse(peer) as response:
                response.begin()
                return response.status, json.loads(response.read())

    def test_legacy_constructor_export_uses_bounded_authenticated_listener(self):
        from adapters import global_http
        from adapters.http_admission import BoundedHTTPServer

        constructor = getattr(global_http, "ThreadingHTTPServer", None)
        self.assertIs(constructor, BoundedHTTPServer)
        self.server.server_close()
        self.server = constructor(("127.0.0.1", 0), self.server.RequestHandlerClass)
        self.addCleanup(self.server.server_close)
        self.assertEqual(self.server.max_workers, 32)
        self.start()
        self.assertEqual(self.request()[0], 200)
        connection = http.client.HTTPConnection(
            "127.0.0.1", self.server.server_port, timeout=5
        )
        try:
            connection.request("GET", "/v1/health")
            response = connection.getresponse()
            self.assertEqual(response.status, 401)
            response.read()
        finally:
            connection.close()

    def test_default_listener_has_finite_worker_ceiling(self):
        self.assertEqual(getattr(self.server, "max_workers", None), 32)

    def test_real_saturation_rejects_read_and_write_before_dispatch_then_recovers(self):
        self.server.server_close()
        self.server = serve(
            Path(self.tmp.name) / "memory.db",
            "127.0.0.1",
            0,
            "fixture-token",
            max_workers=2,
        )
        self.addCleanup(self.server.server_close)
        self.start()
        entered = threading.Barrier(3)
        release = threading.Event()
        original = self.server.RequestHandlerClass._authorized
        calls = 0
        lock = threading.Lock()

        def blocked(handler):
            nonlocal calls
            with lock:
                calls += 1
                wait = calls <= 2
            if wait:
                entered.wait(timeout=5)
                if not release.wait(5):
                    raise TimeoutError("fixture release missing")
            return original(handler)

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            with (
                patch.object(self.server.RequestHandlerClass, "_authorized", blocked),
                patch.object(
                    self.server.RequestHandlerClass.service,
                    "dispatch",
                    wraps=self.server.RequestHandlerClass.service.dispatch,
                ) as dispatch,
            ):
                futures = [pool.submit(self.request) for _ in range(2)]
                try:
                    entered.wait(timeout=5)
                    for method, body in (
                        ("GET", None),
                        (
                            "POST",
                            json.dumps(
                                {
                                    "operation": "remember",
                                    "args": {"content": "MUST_NOT_BE_WRITTEN"},
                                }
                            ),
                        ),
                    ):
                        status, result = self.request(method, body)
                        self.assertEqual(status, 503)
                        self.assertEqual(
                            result,
                            {
                                "error": {
                                    "code": "overloaded",
                                    "message": "request not admitted",
                                }
                            },
                        )
                    dispatch.assert_not_called()
                finally:
                    release.set()
            self.assertEqual([future.result()[0] for future in futures], [200, 200])
        self.assertEqual(self.request()[0], 200)

    def test_invalid_worker_limit_refuses_before_database_creation(self):
        for value in (0, -1, 257, True, 1.5, "2", None):
            with self.subTest(value=value):
                target = Path(self.tmp.name) / "not-created.db"
                with self.assertRaisesRegex(
                    ValueError, "max_workers must be an integer from 1 to 256"
                ):
                    serve(target, "127.0.0.1", 0, "fixture-token", max_workers=value)
                self.assertFalse(target.exists())

    def test_cli_exposes_worker_limit(self):
        import subprocess
        import sys

        result = subprocess.run(
            [sys.executable, "-m", "adapters.global_http", "--help"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        self.assertEqual(result.returncode, 0)
        self.assertIn("--max-workers", result.stdout)

    def test_idle_peer_cancellation_releases_permit(self):
        self.server.server_close()
        self.server = serve(
            Path(self.tmp.name) / "memory.db",
            "127.0.0.1",
            0,
            "fixture-token",
            max_workers=1,
        )
        self.addCleanup(self.server.server_close)
        entered = threading.Event()
        original = self.server.RequestHandlerClass.setup

        def setup(handler):
            original(handler)
            entered.set()

        with patch.object(self.server.RequestHandlerClass, "setup", setup):
            self.start()
            peer = socket.create_connection(
                ("127.0.0.1", self.server.server_port), timeout=5
            )
            try:
                self.assertTrue(entered.wait(5))
                self.assertEqual(self.request()[0], 503)
            finally:
                peer.close()
            self.assertTrue(self.server._workers.acquire(timeout=5))
            self.server._workers.release()
        self.assertEqual(self.request()[0], 200)

    def test_thread_start_failure_returns_permit(self):
        from http.server import ThreadingHTTPServer

        from adapters.http_admission import BoundedHTTPServer

        self.server.server_close()
        self.server = serve(
            Path(self.tmp.name) / "memory.db",
            "127.0.0.1",
            0,
            "fixture-token",
            max_workers=1,
        )
        self.addCleanup(self.server.server_close)
        left, right = socket.socketpair()
        self.addCleanup(left.close)
        self.addCleanup(right.close)
        with patch.object(
            ThreadingHTTPServer,
            "process_request",
            side_effect=RuntimeError("thread start refused"),
        ):
            with self.assertRaisesRegex(RuntimeError, "thread start refused"):
                BoundedHTTPServer.process_request(self.server, left, ("127.0.0.1", 0))
        self.assertTrue(self.server._workers.acquire(blocking=False))
        self.server._workers.release()
        self.start()
        self.assertEqual(self.request()[0], 200)

    def test_cli_worker_limit_starts_real_authenticated_listener(self):
        import os
        import subprocess
        import sys
        import time

        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            port = reservation.getsockname()[1]
        process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "adapters.global_http",
                "--db",
                str(Path(self.tmp.name) / "cli.db"),
                "--port",
                str(port),
                "--max-workers",
                "1",
            ],
            env={**os.environ, "PALIMPSEST_TOKEN": "synthetic-cli-token"},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            deadline = time.monotonic() + 5
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self.fail("CLI readiness deadline")
                connection = http.client.HTTPConnection(
                    "127.0.0.1", port, timeout=remaining
                )
                try:
                    connection.request(
                        "GET",
                        "/v1/health",
                        headers={"Authorization": "Bearer synthetic-cli-token"},
                    )
                    response = connection.getresponse()
                    payload = json.loads(response.read())
                    self.assertLess(
                        time.monotonic(), deadline, "CLI readiness deadline"
                    )
                    self.assertEqual(response.status, 200)
                    self.assertTrue(payload)
                    break
                except ConnectionRefusedError:
                    self.assertIsNone(process.poll(), "CLI exited before readiness")
                    if time.monotonic() >= deadline:
                        self.fail("CLI readiness deadline")
                    time.sleep(0.02)
                finally:
                    connection.close()
            # The authenticated readiness response can arrive just before
            # its handler releases the single worker permit. A following
            # connection may therefore receive the server's explicit
            # pre-handler overload response. Retry only that rejection; it
            # proves the unauthenticated request was not admitted or handled.
            auth_deadline = time.monotonic() + 5
            while True:
                remaining = auth_deadline - time.monotonic()
                if remaining <= 0:
                    self.fail("unauthenticated CLI request remained overloaded")
                connection = http.client.HTTPConnection(
                    "127.0.0.1", port, timeout=remaining
                )
                try:
                    connection.request("GET", "/v1/health")
                    response = connection.getresponse()
                    status = response.status
                    response.read()
                finally:
                    connection.close()
                if status == 401:
                    break
                self.assertEqual(status, 503)
                time.sleep(0)
        finally:
            process.terminate()
            stdout, stderr = process.communicate(timeout=5)
        self.assertEqual(stdout, b"")
        self.assertEqual(stderr, b"")

    def test_cli_readiness_accepts_health_delay_within_total_budget(self):
        """A real response taking >1s must retain the original 5s allowance."""
        self._run_cli_with_health_delay(1.2)

    def test_cli_readiness_still_refuses_health_beyond_total_budget(self):
        """A response timeout is not retried, even for this read-only probe."""
        with self.assertRaises(TimeoutError):
            self._run_cli_with_health_delay(6)

    def _run_cli_with_health_delay(self, seconds):
        import subprocess

        original = subprocess.Popen
        script = (
            "import time; import adapters.global_http as m; "
            "original=m.APIHandler.do_GET; "
            "m.APIHandler.do_GET=lambda self: "
            f"(time.sleep({seconds!r}), original(self))[-1]; m.main()"
        )
        launched = []

        def delayed(args, **kwargs):
            self.assertEqual(args[1:3], ["-m", "adapters.global_http"])
            launched.append(True)
            return original([args[0], "-c", script, *args[3:]], **kwargs)

        try:
            with patch.object(subprocess, "Popen", side_effect=delayed):
                self.test_cli_worker_limit_starts_real_authenticated_listener()
        finally:
            self.assertEqual(launched, [True])

    def test_cli_invalid_worker_limit_does_not_create_database(self):
        import os
        import subprocess
        import sys

        target = Path(self.tmp.name) / "invalid-cli.db"
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "adapters.global_http",
                "--db",
                str(target),
                "--max-workers",
                "0",
            ],
            env={**os.environ, "PALIMPSEST_TOKEN": "synthetic-cli-token"},
            capture_output=True,
            timeout=5,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn(b"max_workers must be an integer from 1 to 256", result.stderr)
        self.assertFalse(target.exists())

    def test_overflow_send_failure_still_closes_unadmitted_peer(self):
        from unittest.mock import Mock

        peer = Mock()
        peer.sendall.side_effect = OSError("synthetic closed peer")
        for _ in range(self.server.max_workers):
            self.assertTrue(self.server._workers.acquire(blocking=False))
        try:
            self.server.process_request(peer, ("127.0.0.1", 0))
            peer.settimeout.assert_called_once_with(0.1)
            peer.shutdown.assert_called_once()
            peer.close.assert_called_once()
            self.assertFalse(self.server._workers.acquire(blocking=False))
        finally:
            for _ in range(self.server.max_workers):
                self.server._workers.release()


if __name__ == "__main__":
    unittest.main()
