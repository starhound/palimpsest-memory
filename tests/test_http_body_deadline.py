"""Real authenticated slow-peer body deadlines on disposable SQLite."""

import json
import socket
import threading
import time
import unittest
from unittest.mock import patch

from tests import test_http_body_admission as body_fixtures


class HTTPBodyDeadlineTests(unittest.TestCase):
    setUp = body_fixtures.HTTPBodyAdmissionTests.setUp
    listener = body_fixtures.HTTPBodyAdmissionTests.listener
    request = body_fixtures.HTTPBodyAdmissionTests.request

    def test_trickling_body_cannot_renew_deadline_and_slot_recovers(self):
        self.listener(max_workers=1)
        self.server.body_timeout = 0.4
        body = b'{"operation":"health","args":{}}'
        packet = (
            "POST /v1/dispatch HTTP/1.1\r\nHost: localhost\r\n"
            "Authorization: Bearer synthetic-token\r\n"
            f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n"
        ).encode()
        stopped = threading.Event()
        errors = []
        with socket.create_connection(
            ("127.0.0.1", self.server.server_port), timeout=5
        ) as peer:
            peer.sendall(packet)

            def trickle():
                try:
                    for byte in body:
                        if stopped.is_set():
                            break
                        peer.sendall(bytes([byte]))
                        if stopped.wait(0.08):
                            break
                except (BrokenPipeError, ConnectionResetError):
                    pass  # Expected only when the server closes its timed-out connection.
                except BaseException as exc:
                    errors.append(exc)

            sender = threading.Thread(target=trickle)
            service = self.server.RequestHandlerClass.service
            with patch.object(service, "dispatch", wraps=service.dispatch) as dispatch:
                started = time.monotonic()
                sender.start()
                try:
                    response = bytearray()
                    while block := peer.recv(65536):
                        response.extend(block)
                finally:
                    stopped.set()
                    sender.join(5)
                elapsed = time.monotonic() - started
                head, raw = bytes(response).split(b"\r\n\r\n", 1)
                self.assertEqual(int(head.split(b" ")[1]), 408)
                self.assertEqual(
                    json.loads(raw),
                    {
                        "error": {
                            "code": "body_timeout",
                            "message": "request body deadline exceeded",
                        }
                    },
                )
                self.assertLess(elapsed, 1.8)
                self.assertFalse(sender.is_alive())
                self.assertEqual(errors, [])
                dispatch.assert_not_called()
                print(
                    "BODY_DEADLINE_OBSERVATION "
                    + json.dumps(
                        {
                            "kind": "synthetic-authenticated-trickle-contract",
                            "body_timeout_seconds": 0.4,
                            "elapsed_seconds": elapsed,
                            "status": 408,
                            "service_calls": dispatch.call_count,
                            "production_or_model_benefit_measured": False,
                        },
                        sort_keys=True,
                    )
                )
        self.assertTrue(self.server._workers.acquire(timeout=2))
        self.server._workers.release()
        self.assertEqual(self.request([f"Content-Length: {len(body)}"], body)[0], 200)

    def test_listener_has_finite_total_body_deadline_by_default(self):
        import tempfile
        from pathlib import Path

        from adapters.global_http import serve

        with tempfile.TemporaryDirectory() as directory:
            server = serve(
                Path(directory) / "memory.db", "127.0.0.1", 0, "synthetic-token"
            )
            try:
                self.assertEqual(getattr(server, "body_timeout", None), 10.0)
            finally:
                server.server_close()

    def test_cli_exposes_total_body_deadline(self):
        import subprocess
        import sys

        result = subprocess.run(
            [sys.executable, "-m", "adapters.global_http", "--help"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        self.assertEqual(result.returncode, 0)
        self.assertIn("--body-timeout", result.stdout)

    def test_timeout_validation_precedes_database_creation(self):
        from adapters.global_http import APIHandler, serve
        from adapters.http_admission import BoundedHTTPServer

        for value in (0, -1, 0.049, 301, True, "1", None, float("inf"), float("nan")):
            with self.subTest(value=value):
                with self.assertRaisesRegex(ValueError, "body_timeout must be finite"):
                    serve(
                        self.db, "127.0.0.1", 0, "synthetic-token", body_timeout=value
                    )
                self.assertFalse(self.db.exists())
                with self.assertRaisesRegex(ValueError, "body_timeout must be finite"):
                    BoundedHTTPServer(("127.0.0.1", 0), APIHandler, body_timeout=value)
        self.listener(body_timeout=0.4)
        self.assertEqual(self.server.body_timeout, 0.4)
        self.assertEqual(self.request(["Content-Length: 32"])[0], 200)

    def test_idle_all_post_routes_restore_timeout_refuse_and_recover(self):
        self.listener(body_timeout=0.15, max_workers=1)
        restored = []
        original = self.server.RequestHandlerClass._read_json_body

        def observe(handler):
            try:
                return original(handler)
            finally:
                restored.append(handler.connection.gettimeout())

        service = self.server.RequestHandlerClass.service
        with patch.object(self.server.RequestHandlerClass, "_read_json_body", observe):
            for path in (
                "/v1/dispatch",
                "/v1/graph-activity",
                "/v1/collection-activity",
            ):
                with (
                    self.subTest(path=path),
                    patch.object(
                        service, "dispatch", wraps=service.dispatch
                    ) as dispatch,
                ):
                    packet = (
                        f"POST {path} HTTP/1.1\r\nHost: localhost\r\n"
                        "Authorization: Bearer synthetic-token\r\n"
                        "Content-Length: 32\r\nConnection: close\r\n\r\n"
                    ).encode()
                    with socket.create_connection(
                        ("127.0.0.1", self.server.server_port), timeout=5
                    ) as peer:
                        peer.sendall(packet)
                        response = bytearray()
                        while block := peer.recv(65536):
                            response.extend(block)
                    head, raw = bytes(response).split(b"\r\n\r\n", 1)
                    self.assertEqual(int(head.split(b" ")[1]), 408)
                    self.assertEqual(
                        json.loads(raw)["error"],
                        {
                            "code": "body_timeout",
                            "message": "request body deadline exceeded",
                        },
                    )
                    dispatch.assert_not_called()
                self.assertTrue(self.server._workers.acquire(timeout=2))
                self.server._workers.release()
                self.assertEqual(self.request(["Content-Length: 32"])[0], 200)
                # EOF precedes process_request_thread's final slot release.
                # Await the successful recovery worker too, before the next peer.
                self.assertTrue(self.server._workers.acquire(timeout=2))
                self.server._workers.release()
            self.assertEqual(self.request(["Content-Length: 64"])[0], 400)
            self.assertTrue(self.server._workers.acquire(timeout=2))
            self.server._workers.release()
        self.assertEqual(restored, [None] * 7)

    def test_idle_recovery_waits_for_worker_finalization(self):
        """Socket EOF is not a worker-release receipt, even after success."""
        listener = self.listener
        release_worker = threading.Event()
        errors = []
        held = []

        def controlled_listener(**kwargs):
            listener(**kwargs)
            server = self.server
            shutdown = server.shutdown_request
            semaphore = server._workers

            class ObservedSlots:
                def acquire(self, blocking=True, timeout=None):
                    if blocking:
                        release_worker.set()
                    return semaphore.acquire(blocking, timeout)

                def release(self):
                    semaphore.release()

            def close_before_release(request):
                release_worker.clear()
                held.append(True)
                shutdown(request)
                if not release_worker.wait(2):
                    errors.append("worker finalization was not awaited")

            server._workers = ObservedSlots()
            server.shutdown_request = close_before_release

        self.addCleanup(release_worker.set)
        with patch.object(self, "listener", controlled_listener):
            self.test_idle_all_post_routes_restore_timeout_refuse_and_recover()
        self.assertEqual(errors, [])
        self.assertEqual(len(held), 7)

    def test_authentication_and_framing_refuse_before_deadline_body_reads(self):
        self.listener(body_timeout=0.15)
        self.assertEqual(
            self.request(["Content-Length: 32"], token="wrong-token")[0], 401
        )
        self.assertEqual(self.request(["Content-Length: -1"])[0], 400)
        self.assertEqual(self.request(["Content-Length: 1048577"])[0], 413)
        self.assertEqual(self.read_sizes, [])
        self.assertEqual(self.request(["Content-Length: 32"])[0], 200)

    def test_real_cli_validates_and_applies_body_deadline(self):
        import os
        import subprocess
        import sys
        from types import SimpleNamespace

        argv = [
            sys.executable,
            "-m",
            "adapters.global_http",
            "--db",
            str(self.db),
            "--body-timeout",
        ]
        env = {**os.environ, "PALIMPSEST_TOKEN": "synthetic-token"}
        for value in ("0", "nan", "inf", "301"):
            result = subprocess.run(
                [*argv, value], env=env, capture_output=True, timeout=5
            )
            self.assertEqual(result.returncode, 2)
            self.assertIn(b"body_timeout must be finite", result.stderr)
            self.assertFalse(self.db.exists())
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            port = reservation.getsockname()[1]
        process = subprocess.Popen(
            [*argv, "0.2", "--port", str(port)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self.server = SimpleNamespace(server_port=port)
        try:
            ready_by = time.monotonic() + 5
            while True:
                try:
                    self.assertEqual(self.request(["Content-Length: 32"])[0], 200)
                    break
                except ConnectionRefusedError:
                    self.assertIsNone(process.poll())
                    if time.monotonic() >= ready_by:
                        self.fail("CLI readiness deadline")
                    time.sleep(0.02)
            with socket.create_connection(("127.0.0.1", port), timeout=5) as peer:
                peer.sendall(
                    b"POST /v1/dispatch HTTP/1.1\r\nHost: localhost\r\n"
                    b"Authorization: Bearer synthetic-token\r\n"
                    b"Content-Length: 32\r\nConnection: close\r\n\r\n"
                )
                response = bytearray()
                while block := peer.recv(65536):
                    response.extend(block)
            head, raw = bytes(response).split(b"\r\n\r\n", 1)
            self.assertEqual(int(head.split(b" ")[1]), 408)
            self.assertEqual(json.loads(raw)["error"]["code"], "body_timeout")
            self.assertEqual(self.request(["Content-Length: 32"])[0], 200)
        finally:
            process.terminate()
            stdout, stderr = process.communicate(timeout=5)
        self.assertEqual(stdout, b"")
        self.assertEqual(stderr, b"")

    def test_huge_integer_timeout_has_fixed_validation_refusal(self):
        from adapters.http_admission import validate_body_timeout

        with self.assertRaisesRegex(ValueError, "body_timeout must be finite"):
            validate_body_timeout(10**1000)
