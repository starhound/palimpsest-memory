"""Real-process controls for the global JSON HTTP shutdown drain."""

import http.client
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from socketserver import ThreadingMixIn
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


class GlobalHTTPShutdownTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="global-http-drain-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def _wait_for_file(self, path, timeout=5):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if path.exists():
                return
            time.sleep(0.01)
        self.fail(f"timed out waiting for synthetic marker {path.name}")

    def _start(self, mode, timeout):
        db = self.root / "server.sqlite3"
        markers = {name: self.root / name for name in ("armed", "entered", "release", "returned", "fenced")}
        script = r'''
import os
import threading
import time
from pathlib import Path
from adapters import global_http

signal_fenced = False
original_flag_set = global_http._ShutdownFlag.set
def observe_flag_set(flag):
    original_flag_set(flag)
    global signal_fenced
    signal_fenced = True

global_http._ShutdownFlag.set = observe_flag_set

def report_fence_from_normal_thread():
    while not signal_fenced:
        time.sleep(0.005)
    Path(os.environ["SYNTHETIC_FENCED"]).touch()

threading.Thread(target=report_fence_from_normal_thread, daemon=True).start()

original = global_http.APIHandler._dispatch
mode = os.environ["SYNTHETIC_MODE"]
armed = Path(os.environ["SYNTHETIC_ARMED"])
entered = Path(os.environ["SYNTHETIC_ENTERED"])
release = Path(os.environ["SYNTHETIC_RELEASE"])
returned = Path(os.environ["SYNTHETIC_RETURNED"])

def wait_for_release():
    entered.touch()
    deadline = time.monotonic() + 15
    while not release.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    returned.touch()

def hooked(self, operation, args):
    if armed.exists() and mode == "read" and operation == "health":
        wait_for_release()
        return original(self, operation, args)
    result = original(self, operation, args)
    if armed.exists() and mode == "write" and operation == "remember":
        wait_for_release()
    return result

global_http.APIHandler._dispatch = hooked
global_http.main()
'''
        env = {
            key: value for key, value in os.environ.items()
            if not any(part in key.upper() for part in ("TOKEN", "SECRET", "PASSWORD", "API_KEY"))
            and not key.startswith(("PALIMPSEST_", "OPENAI_", "ANTHROPIC_", "GITHUB_", "GLAB_"))
        }
        env.update({
            "PALIMPSEST_TOKEN": "synthetic-shutdown-token",
            "SYNTHETIC_MODE": mode,
            "SYNTHETIC_ARMED": str(markers["armed"]),
            "SYNTHETIC_ENTERED": str(markers["entered"]),
            "SYNTHETIC_RELEASE": str(markers["release"]),
            "SYNTHETIC_RETURNED": str(markers["returned"]),
            "SYNTHETIC_FENCED": str(markers["fenced"]),
        })
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            port = reservation.getsockname()[1]
        process = subprocess.Popen(
            [
                sys.executable, "-c", script,
                "--db", str(db), "--host", "127.0.0.1", "--port", str(port),
                "--shutdown-timeout", str(timeout),
            ],
            cwd=ROOT,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self.addCleanup(self._cleanup_process, process, markers["release"])
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            self.assertIsNone(process.poll(), "CLI exited before readiness")
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=0.25)
            try:
                connection.request(
                    "GET", "/v1/health",
                    headers={"Authorization": "Bearer synthetic-shutdown-token"},
                )
                response = connection.getresponse()
                response.read()
                if response.status == 200:
                    break
            except (ConnectionRefusedError, TimeoutError, OSError):
                pass
            finally:
                connection.close()
            time.sleep(0.02)
        else:
            self.fail("global HTTP CLI readiness deadline")
        markers["armed"].touch()
        return process, port, db, markers

    @staticmethod
    def _request(port, method, path, body=None):
        payload = b"" if body is None else json.dumps(body).encode()
        with socket.create_connection(("127.0.0.1", port), timeout=3) as peer:
            peer.sendall(
                f"{method} {path} HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                "Authorization: Bearer synthetic-shutdown-token\r\n"
                "Content-Type: application/json\r\n"
                f"Content-Length: {len(payload)}\r\nConnection: close\r\n\r\n".encode()
                + payload
            )
            with http.client.HTTPResponse(peer) as response:
                response.begin()
                raw = response.read()
                return response.status, json.loads(raw) if raw else None

    def _wait_listener_closed(self, process, port):
        deadline = time.monotonic() + 1.2
        while time.monotonic() < deadline:
            self.assertIsNone(process.poll(), "process exited before held read was released")
            try:
                status, _ = self._request(port, "GET", "/v1/health")
                self.assertEqual(status, 503, "post-signal request crossed admission fence")
            except (ConnectionRefusedError, ConnectionResetError, OSError):
                return
            time.sleep(0.02)
        self.fail("listener remained open after shutdown request")

    @staticmethod
    def _cleanup_process(process, release):
        release.touch(exist_ok=True)
        if process.poll() is None:
            process.send_signal(signal.SIGTERM)
        try:
            process.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate(timeout=5)

    def test_sigterm_fences_new_requests_and_drains_admitted_read(self):
        process, port, _db, markers = self._start("read", 2.0)
        result = {}

        def request_read():
            try:
                result["response"] = self._request(port, "GET", "/v1/health")
            except Exception as exc:
                result["error"] = type(exc).__name__

        request_thread = threading.Thread(target=request_read, daemon=True)
        request_thread.start()
        try:
            self._wait_for_file(markers["entered"])
            process.send_signal(signal.SIGTERM)
            self._wait_for_file(markers["fenced"])
            self._wait_listener_closed(process, port)
            self.assertTrue(request_thread.is_alive(), "admitted read completed before release")
            markers["release"].touch()
            request_thread.join(timeout=4)
            self.assertFalse(request_thread.is_alive(), ("read client thread leaked", markers["returned"].exists()))
            stdout, stderr = process.communicate(timeout=5)
            self.assertEqual(stdout, b"")
            self.assertEqual(result.get("response", (None,))[0], 200,
                             (result, stderr, markers["returned"].exists()))
            self.assertNotIn(b"drain timed out", stderr)
        finally:
            markers["release"].touch()
            request_thread.join(timeout=2)

    def test_sigterm_drain_timeout_reports_unknown_committed_write_without_retry(self):
        process, port, db, markers = self._start("write", 0.15)
        body = {
            "operation": "remember",
            "args": {
                "content": "synthetic committed write with lost acknowledgement",
                "source": "global-http-shutdown-smoke",
                "request_id": "shutdown-write-once",
            },
        }
        request_result = {}

        def request_write():
            try:
                request_result["response"] = self._request(
                    port, "POST", "/v1/dispatch", body,
                )
            except Exception as exc:
                request_result["error"] = type(exc).__name__

        request_thread = threading.Thread(target=request_write, daemon=True)
        request_thread.start()
        try:
            self._wait_for_file(markers["entered"])
            process.send_signal(signal.SIGTERM)
            stdout, stderr = process.communicate(timeout=4)
            self.assertEqual(stdout, b"")
            self.assertIn(b"drain timed out", stderr)
            self.assertIn(b"unknown client outcomes", stderr)
            request_thread.join(timeout=2)
            self.assertFalse(request_thread.is_alive(), "client did not observe shutdown")
            self.assertIsNotNone(request_result.get("error"),
                                 ("held response was unexpectedly acknowledged", request_result, stderr))

            import sqlite3

            with closing(sqlite3.connect(db)) as connection:
                memory_count = connection.execute(
                    "SELECT count(*) FROM memories WHERE content=?",
                    (body["args"]["content"],),
                ).fetchone()[0]
                request_count = connection.execute(
                    "SELECT count(*) FROM requests WHERE request_id=?",
                    (body["args"]["request_id"],),
                ).fetchone()[0]
            self.assertEqual(memory_count, 1)
            self.assertEqual(request_count, 1)
        finally:
            markers["release"].touch()
            request_thread.join(timeout=2)

    def test_invalid_shutdown_timeout_refuses_before_database_creation(self):
        target = self.root / "must-not-exist.sqlite3"
        result = subprocess.run(
            [
                sys.executable, "-m", "adapters.global_http", "--db", str(target),
                "--shutdown-timeout", "nan",
            ],
            cwd=ROOT,
            env={**os.environ, "PALIMPSEST_TOKEN": "synthetic-shutdown-token"},
            capture_output=True,
            timeout=5,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn(b"shutdown_timeout must be finite", result.stderr)
        self.assertFalse(target.exists())

    def test_thread_start_failure_restores_active_count_and_worker_permit(self):
        from adapters.global_http import serve

        server = serve(
            self.root / "thread-start.sqlite3", "127.0.0.1", 0,
            "synthetic-thread-start-token", max_workers=1,
        )
        self.addCleanup(server.server_close)
        left, right = socket.socketpair()
        self.addCleanup(left.close)
        self.addCleanup(right.close)
        with patch.object(
            ThreadingMixIn, "process_request",
            side_effect=RuntimeError("synthetic thread start failure"),
        ):
            with self.assertRaisesRegex(RuntimeError, "synthetic thread start failure"):
                server.process_request(left, ("127.0.0.1", 0))
        self.assertEqual(server.active_requests, 0)
        self.assertTrue(server._workers.acquire(blocking=False))
        server._workers.release()

    def test_fence_refuses_before_handler_construction(self):
        from adapters.global_http import serve

        server = serve(
            self.root / "fence.sqlite3", "127.0.0.1", 0,
            "synthetic-fence-token", max_workers=1,
        )
        self.addCleanup(server.server_close)
        server.shutdown_flag.set()
        left, right = socket.socketpair()
        self.addCleanup(left.close)
        self.addCleanup(right.close)
        with patch.object(
            server.RequestHandlerClass, "__init__",
            side_effect=AssertionError("fenced request constructed a handler"),
        ) as handler_init:
            server.process_request(left, ("127.0.0.1", 0))
        handler_init.assert_not_called()
        self.assertIn(b"503 Service Unavailable", right.recv(1024))
        self.assertEqual(server.active_requests, 0)
        self.assertTrue(server._workers.acquire(blocking=False))
        server._workers.release()

    def test_handler_exception_restores_active_count_and_worker_permit(self):
        from adapters.global_http import serve

        server = serve(
            self.root / "handler-error.sqlite3", "127.0.0.1", 0,
            "synthetic-handler-error-token", max_workers=1,
        )
        listener = threading.Thread(target=server.serve_forever, daemon=True)
        listener.start()
        try:
            with patch.object(
                server.RequestHandlerClass, "_dispatch",
                side_effect=RuntimeError("synthetic handler error"),
            ):
                body = {"operation": "health", "args": {}}
                payload = json.dumps(body).encode()
                with socket.create_connection(
                    ("127.0.0.1", server.server_port), timeout=2
                ) as peer:
                    peer.sendall(
                        b"POST /v1/dispatch HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                        b"Authorization: Bearer synthetic-handler-error-token\r\n"
                        b"Content-Type: application/json\r\n"
                        + f"Content-Length: {len(payload)}\r\nConnection: close\r\n\r\n".encode()
                        + payload
                    )
                    with http.client.HTTPResponse(peer) as response:
                        response.begin()
                        self.assertEqual(response.status, 500)
                        response.read()
            self.assertTrue(server.wait_for_active_requests(2))
            self.assertEqual(server.active_requests, 0)
            self.assertTrue(server._workers.acquire(blocking=False))
            server._workers.release()
        finally:
            server.shutdown()
            listener.join(timeout=2)
            server.server_close()


if __name__ == "__main__":
    unittest.main()
