"""Authenticated real-socket dispatch limits; disposable local SQLite only."""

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


class HTTPDispatchAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / "memory.db"
        self.server = None

    def listener(self, **kwargs):
        self.server = serve(self.db, "127.0.0.1", 0, "synthetic-token", **kwargs)
        self.addCleanup(self.server.server_close)
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(self.server.shutdown)

    def request(
        self,
        operation=None,
        args=None,
        *,
        token="synthetic-token",
        activity=False,
    ):
        connection = http.client.HTTPConnection(
            "127.0.0.1", self.server.server_port, timeout=5
        )
        try:
            method = "GET" if operation is None else "POST"
            path = "/v1/health" if operation is None else "/v1/dispatch"
            body = (
                None
                if operation is None
                else json.dumps({"operation": operation, "args": args or {}})
            )
            headers = {
                "Authorization": "Bearer " + token,
                "Content-Type": "application/json",
                **({"X-Palimpsest-Activity": "lifecycle-v1"} if activity else {}),
            }
            connection.request(method, path, body, headers)
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def coalesced_request(self, operation, args, *, token):
        """Write a complete overload probe once, avoiding split-write EPIPE."""
        body = json.dumps({"operation": operation, "args": args}).encode()
        request = (
            b"POST /v1/dispatch HTTP/1.1\r\n"
            + b"Host: 127.0.0.1\r\n"
            + b"Authorization: Bearer " + token.encode() + b"\r\n"
            + b"Content-Type: application/json\r\n"
            + b"Content-Length: " + str(len(body)).encode() + b"\r\n"
            + b"Connection: close\r\n\r\n"
            + body
        )
        with socket.create_connection(
            ("127.0.0.1", self.server.server_port), timeout=5
        ) as sock:
            sock.settimeout(5)
            sock.sendall(request)
            response = http.client.HTTPResponse(sock)
            response.begin()
            return response.status, json.loads(response.read())

    def test_default_dispatch_ceilings_are_independent_of_handler_ceiling(self):
        self.listener()
        self.assertEqual(getattr(self.server, "max_read_workers", None), 16)
        self.assertEqual(getattr(self.server, "max_write_workers", None), 4)
        self.assertEqual(self.server.max_workers, 32)
        self.assertEqual(self.request()[0], 200)

    def test_authenticated_same_lane_saturation_preserves_other_lane_and_recovers(self):
        self.listener(max_read_workers=1, max_write_workers=1)
        service = self.server.RequestHandlerClass.service
        original = service.dispatch
        for held, excess, other in (
            ("health", "health", "remember"),
            ("remember", "remember", "health"),
        ):
            with self.subTest(held=held):
                entered = threading.Event()
                release = threading.Event()
                seen = []
                lock = threading.Lock()

                def dispatch(
                    operation,
                    args,
                    *,
                    lock=lock,
                    seen=seen,
                    held=held,
                    entered=entered,
                    release=release,
                    **kwargs,
                ):
                    with lock:
                        seen.append(operation)
                        first = operation == held and seen.count(held) == 1
                    if first:
                        entered.set()
                        if not release.wait(5):
                            raise TimeoutError("fixture release missing")
                    return original(operation, args, **kwargs)

                def arguments(operation, suffix):
                    return (
                        {"content": "Synthetic lane " + suffix, "source": "fixture"}
                        if operation == "remember"
                        else {}
                    )

                with (
                    concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool,
                    patch.object(service, "dispatch", dispatch),
                ):
                    future = pool.submit(self.request, held, arguments(held, "held"))
                    try:
                        self.assertTrue(entered.wait(5))
                        status, payload = self.request(
                            excess, arguments(excess, "must-not-write")
                        )
                        self.assertEqual(status, 503)
                        self.assertEqual(
                            payload,
                            {
                                "error": {
                                    "code": "overloaded",
                                    "message": "request not admitted",
                                }
                            },
                        )
                        self.assertEqual(seen, [held])
                        self.assertEqual(
                            self.request(other, arguments(other, "other"))[0], 200
                        )
                        self.assertEqual(
                            self.request(excess, {}, token="wrong-token")[0], 401
                        )
                    finally:
                        release.set()
                    self.assertEqual(future.result()[0], 200)
                self.assertEqual(
                    self.request(held, arguments(held, "recovered"))[0], 200
                )

    def test_aggregate_read_write_handler_ceiling_spans_two_principals(self):
        self.listener(max_workers=2, max_read_workers=1, max_write_workers=1)
        service = self.server.RequestHandlerClass.service
        service.security.provision(
            "second-writer",
            "synthetic",
            service.store.workspace,
            "read-write",
            token="second-token",
        )
        entered = threading.Barrier(3)
        release = threading.Event()
        active = peak = 0
        owners = set()
        lock = threading.Lock()
        original = service.dispatch

        def dispatch(operation, args, **kwargs):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
                owners.add(kwargs["principal"].agent)
            entered.wait(timeout=5)
            try:
                if not release.wait(5):
                    raise TimeoutError("synthetic aggregate release deadline")
                return original(operation, args, **kwargs)
            finally:
                with lock:
                    active -= 1

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            with patch.object(service, "dispatch", side_effect=dispatch):
                read = pool.submit(
                    self.request, "health", {}, token="synthetic-token"
                )
                write = pool.submit(
                    self.request,
                    "remember",
                    {"content": "Private aggregate row", "source": "fixture"},
                    token="second-token",
                )
                try:
                    entered.wait(timeout=5)
                    self.assertEqual((active, peak), (2, 2))
                    self.assertEqual(owners, {"codex", "second-writer"})
                    for operation, token, args in (
                        ("health", "second-token", {}),
                        (
                            "remember",
                            "synthetic-token",
                            {"content": "Private overflow payload", "source": "fixture"},
                        ),
                    ):
                        status, payload = self.coalesced_request(
                            operation, args, token=token
                        )
                        self.assertEqual(status, 503)
                        self.assertEqual(
                            payload,
                            {
                                "error": {
                                    "code": "overloaded",
                                    "message": "request not admitted",
                                }
                            },
                        )
                        self.assertNotIn("Private", json.dumps(payload))
                        self.assertNotIn(token, json.dumps(payload))
                    self.assertEqual((active, peak), (2, 2))
                finally:
                    release.set()
                self.assertEqual(read.result()[0], 200)
                self.assertEqual(write.result()[0], 200)

        self.assertEqual((active, peak), (0, 2))
        with service.store.read_connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM memories").fetchone()[0], 1)
        self.assertEqual(self.request()[0], 200)

    def test_cli_exposes_dispatch_bounds_before_real_startup(self):
        import subprocess
        import sys

        result = subprocess.run(
            [sys.executable, "-m", "adapters.global_http", "--help"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        self.assertEqual(result.returncode, 0)
        self.assertIn("--max-read-workers", result.stdout)
        self.assertIn("--max-write-workers", result.stdout)

    def test_invalid_lane_bounds_refuse_before_database_creation(self):
        for name in ("max_read_workers", "max_write_workers"):
            for value in (0, -1, 257, True, 1.5, "2", None):
                with self.subTest(name=name, value=value):
                    with self.assertRaisesRegex(
                        ValueError, name + " must be an integer from 1 to 256"
                    ):
                        serve(
                            self.db, "127.0.0.1", 0, "synthetic-token", **{name: value}
                        )
                    self.assertFalse(self.db.exists())

    def test_alias_classification_uses_every_canonical_mutating_flag(self):
        from adapters.http_admission import DispatchOverloaded
        from contracts.operations import ALIASES, REGISTRY

        self.listener(max_read_workers=1, max_write_workers=1)
        for operation, canonical in [(name, name) for name in REGISTRY] + list(
            ALIASES.items()
        ):
            with self.subTest(operation=operation):
                selected = (
                    self.server._writes
                    if REGISTRY[canonical].mutating
                    else self.server._reads
                )
                other = (
                    self.server._reads
                    if REGISTRY[canonical].mutating
                    else self.server._writes
                )
                with self.server.dispatch_slot(operation):
                    self.assertFalse(selected.acquire(blocking=False))
                    self.assertTrue(other.acquire(blocking=False))
                    other.release()
                    with (
                        self.assertRaises(DispatchOverloaded),
                        self.server.dispatch_slot(operation),
                    ):
                        self.fail("saturated alias admitted")
                self.assertTrue(selected.acquire(blocking=False))
                selected.release()

    def test_public_alias_refusal_is_content_free_without_dispatch_or_retry(self):
        self.listener(max_read_workers=1, max_write_workers=1)
        with (
            self.server.dispatch_slot("remember"),
            patch.object(
                self.server.RequestHandlerClass.service, "dispatch"
            ) as dispatch,
        ):
            self.assertEqual(
                self.request(
                    "memory_prospective_add", {"content": "private-synthetic-input"}
                ),
                (
                    503,
                    {
                        "error": {
                            "code": "overloaded",
                            "message": "request not admitted",
                        }
                    },
                ),
            )
            self.assertEqual(self.request("remember", {}, token="wrong-token")[0], 401)
            dispatch.assert_not_called()
        self.assertEqual(self.request()[0], 200)

    def test_dispatch_exception_and_contract_refusal_release_the_same_lane(self):
        self.listener(max_read_workers=1, max_write_workers=1)
        service = self.server.RequestHandlerClass.service
        for operation in ("health", "remember"):
            with (
                self.subTest(operation=operation),
                patch.object(
                    service,
                    "dispatch",
                    side_effect=RuntimeError("private-synthetic-input"),
                ) as dispatch,
            ):
                status, payload = self.request(operation)
                self.assertEqual(
                    (status, payload),
                    (
                        500,
                        {
                            "error": {
                                "code": "internal_error",
                                "message": "internal server error",
                            }
                        },
                    ),
                )
                self.assertEqual(dispatch.call_count, 1)
            if operation == "remember":
                self.assertEqual(self.request(operation)[0], 400)
                self.assertEqual(
                    self.request(
                        operation, {"content": "recovery fixture", "source": "fixture"}
                    )[0],
                    200,
                )
            else:
                self.assertEqual(self.request()[0], 200)
        self.assertEqual(self.request("unknown-operation")[0], 400)
        self.assertEqual(self.request("mem0_extract_candidates")[0], 410)
        self.assertEqual(self.request()[0], 200)

    def test_cli_bounds_start_authenticated_listener_and_refuse_invalid_without_creation(
        self,
    ):
        import os
        import socket
        import subprocess
        import sys
        import time

        for flag in ("--max-read-workers", "--max-write-workers"):
            target = Path(self.tmp.name) / "invalid.db"
            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "adapters.global_http",
                    "--db",
                    str(target),
                    flag,
                    "0",
                ],
                env={**os.environ, "PALIMPSEST_TOKEN": "synthetic-token"},
                capture_output=True,
                timeout=5,
            )
            self.assertEqual(result.returncode, 2)
            self.assertIn(b"must be an integer from 1 to 256", result.stderr)
            self.assertFalse(target.exists())
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            port = reservation.getsockname()[1]
        process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "adapters.global_http",
                "--db",
                str(self.db),
                "--port",
                str(port),
                "--max-read-workers",
                "1",
                "--max-write-workers",
                "1",
            ],
            env={**os.environ, "PALIMPSEST_TOKEN": "synthetic-token"},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            deadline = time.monotonic() + 5
            while True:
                connection = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
                try:
                    connection.request(
                        "GET",
                        "/v1/health",
                        headers={"Authorization": "Bearer synthetic-token"},
                    )
                    response = connection.getresponse()
                    self.assertEqual(response.status, 200)
                    self.assertIsInstance(json.loads(response.read()), dict)
                    break
                except ConnectionRefusedError:
                    self.assertIsNone(process.poll())
                    if time.monotonic() >= deadline:
                        self.fail("CLI readiness deadline")
                    time.sleep(0.02)
                finally:
                    connection.close()
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
            try:
                connection.request("GET", "/v1/health")
                response = connection.getresponse()
                self.assertEqual(response.status, 401)
                response.read()
            finally:
                connection.close()
        finally:
            process.terminate()
            stdout, stderr = process.communicate(timeout=5)
        self.assertEqual(stdout, b"")
        self.assertEqual(stderr, b"")

    def test_overload_activity_optin_does_not_add_receipt_or_request_details(self):
        self.listener(max_write_workers=1)
        with self.server.dispatch_slot("remember"):
            status, payload = self.request(
                "remember", {"content": "private-synthetic-input"}, activity=True
            )
        self.assertEqual(status, 503)
        self.assertEqual(
            payload,
            {"error": {"code": "overloaded", "message": "request not admitted"}},
        )
