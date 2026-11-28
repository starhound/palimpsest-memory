"""Real-socket HTTP body admission on disposable SQLite."""

import json
import socket
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from adapters.global_http import serve


class HTTPBodyAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / "memory.db"

    def listener(self, **kwargs):
        self.server = serve(self.db, "127.0.0.1", 0, "synthetic-token", **kwargs)
        self.addCleanup(self.server.server_close)
        self.read_sizes = []
        original_setup = self.server.RequestHandlerClass.setup
        read_sizes = self.read_sizes

        class Reader:
            def __init__(self, stream):
                self.stream = stream

            def __getattr__(self, name):
                return getattr(self.stream, name)

            def read1(self, size):
                read_sizes.append(size)
                return self.stream.read1(size)

        def setup(handler):
            original_setup(handler)
            handler.rfile = Reader(handler.rfile)

        self.server.RequestHandlerClass.setup = setup
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(self.server.shutdown)

    def request(
        self,
        headers,
        body=b'{"operation":"health","args":{}}',
        path="/v1/dispatch",
        token="synthetic-token",
    ):
        packet = (
            "POST " + path + " HTTP/1.1\r\nHost: localhost\r\n"
            "Authorization: Bearer "
            + token
            + "\r\n"
            + "\r\n".join(headers)
            + "\r\nConnection: close\r\n\r\n"
        ).encode() + body
        with socket.create_connection(
            ("127.0.0.1", self.server.server_port), timeout=5
        ) as peer:
            peer.sendall(packet)
            peer.shutdown(socket.SHUT_WR)
            response = bytearray()
            while block := peer.recv(65536):
                response.extend(block)
        head, payload = bytes(response).split(b"\r\n\r\n", 1)
        return int(head.split(b" ")[1]), json.loads(payload)

    def test_default_ceiling_refuses_oversized_body_before_any_service_call(self):
        self.listener()
        with patch.object(
            self.server.RequestHandlerClass.service,
            "dispatch",
            wraps=self.server.RequestHandlerClass.service.dispatch,
        ) as dispatch:
            self.assertEqual(
                self.request(["Content-Length: 1048577"]),
                (
                    413,
                    {
                        "error": {
                            "code": "body_too_large",
                            "message": "request body exceeds limit",
                        }
                    },
                ),
            )
            dispatch.assert_not_called()
        self.assertEqual(self.read_sizes, [])

    def test_ambiguous_framing_refuses_without_body_read_and_recovers(self):
        self.listener()
        body = b'{"operation":"health","args":{}}'
        length = "Content-Length: " + str(len(body))
        invalid_headers = (
            [],
            ["Content-Length: -1"],
            ["Content-Length: +30"],
            ["Content-Length: 0"],
            ["Content-Length: 3.0"],
            ["Content-Length: 30, 30"],
            [length, length],
            [length, "Content-Length: 1"],
            [length, "Transfer-Encoding: chunked"],
            ["Transfer-Encoding: identity"],
            ["Content-Length: " + "9" * 5000],
        )
        service = self.server.RequestHandlerClass.service
        with patch.object(service, "dispatch", wraps=service.dispatch) as dispatch:
            for headers in invalid_headers:
                with self.subTest(headers=[h[:60] for h in headers]):
                    self.assertEqual(
                        self.request(headers, body),
                        (
                            400,
                            {
                                "error": {
                                    "code": "invalid_body",
                                    "message": "invalid request body framing",
                                }
                            },
                        ),
                    )
            dispatch.assert_not_called()
        self.assertEqual(self.read_sizes, [])
        self.assertEqual(self.request([length], body)[0], 200)
        self.assertEqual(self.read_sizes, [len(body)])

    def test_cli_exposes_configurable_byte_bound(self):
        import subprocess
        import sys

        result = subprocess.run(
            [sys.executable, "-m", "adapters.global_http", "--help"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        self.assertEqual(result.returncode, 0)
        self.assertIn("--max-body-bytes", result.stdout)

    def test_configured_exact_boundary_and_invalid_limits_before_creation(self):
        from adapters.global_http import APIHandler
        from adapters.http_admission import BoundedHTTPServer

        for limit in (0, -1, 16777217, True, 1.5, "32", None):
            with self.subTest(limit=limit):
                with self.assertRaisesRegex(
                    ValueError, "max_body_bytes must be an integer from 1 to 16777216"
                ):
                    serve(
                        self.db, "127.0.0.1", 0, "synthetic-token", max_body_bytes=limit
                    )
                self.assertFalse(self.db.exists())
                with self.assertRaisesRegex(ValueError, "max_body_bytes"):
                    BoundedHTTPServer(
                        ("127.0.0.1", 0), APIHandler, max_body_bytes=limit
                    )
        self.listener(max_body_bytes=64)
        self.assertEqual(self.server.max_body_bytes, 64)
        body = b'{"operation":"health","args":{}}'.ljust(64)
        self.assertEqual(self.request(["Content-Length: 64"], body)[0], 200)
        self.assertEqual(self.read_sizes, [64])
        self.assertEqual(self.request(["Content-Length: 65"], body + b" ")[0], 413)
        self.assertEqual(self.read_sizes, [64])
        self.assertEqual(
            self.request(["Content-Length: 64"], body, token="wrong-token")[0], 401
        )
        self.assertEqual(self.read_sizes, [64])

    def test_short_body_refuses_before_dispatch_and_recovers(self):
        self.listener()
        service = self.server.RequestHandlerClass.service
        with patch.object(service, "dispatch", wraps=service.dispatch) as dispatch:
            self.assertEqual(
                self.request(["Content-Length: 64"]),
                (
                    400,
                    {
                        "error": {
                            "code": "invalid_body",
                            "message": "invalid request body framing",
                        }
                    },
                ),
            )
            dispatch.assert_not_called()
        self.assertEqual(
            self.read_sizes, [64, 32]
        )  # Remaining bounded read detects EOF.
        self.assertEqual(self.request(["Content-Length: 32"])[0], 200)

    def test_subscription_routes_keep_stricter_cap_without_reading(self):
        self.listener()
        for path in ("/v1/graph-activity", "/v1/collection-activity"):
            with self.subTest(path=path):
                self.assertEqual(
                    self.request(["Content-Length: 16385"], path=path),
                    (
                        413,
                        {
                            "error": {
                                "code": "body_too_large",
                                "message": "request body exceeds limit",
                            }
                        },
                    ),
                )
                self.assertEqual(
                    self.request(["Content-Length: -1"], path=path)[0], 400
                )
                self.assertEqual(
                    self.request(
                        ["Content-Length: 99999999"], path=path, token="wrong-token"
                    )[0],
                    401,
                )
        self.assertEqual(self.read_sizes, [])
        self.assertEqual(self.request(["Content-Length: 32"])[0], 200)

    def test_real_cli_uses_bound_and_rejects_invalid_before_database_creation(self):
        import os
        import subprocess
        import sys
        import time
        from types import SimpleNamespace

        env = {**os.environ, "PALIMPSEST_TOKEN": "synthetic-token"}
        argv = [
            sys.executable,
            "-m",
            "adapters.global_http",
            "--db",
            str(self.db),
            "--max-body-bytes",
        ]
        invalid = subprocess.run([*argv, "0"], env=env, capture_output=True, timeout=5)
        self.assertEqual(invalid.returncode, 2)
        self.assertIn(b"max_body_bytes must be an integer", invalid.stderr)
        self.assertFalse(self.db.exists())
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            port = reservation.getsockname()[1]
        process = subprocess.Popen(
            [*argv, "64", "--port", str(port)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self.server = SimpleNamespace(server_port=port)
        try:
            deadline = time.monotonic() + 5
            while True:
                try:
                    body = b'{"operation":"health","args":{}}'.ljust(64)
                    status, payload = self.request(["Content-Length: 64"], body)
                    self.assertEqual(status, 200)
                    self.assertEqual(payload["result"]["status"], "ok")
                    break
                except ConnectionRefusedError:
                    self.assertIsNone(process.poll())
                    if time.monotonic() >= deadline:
                        self.fail("CLI readiness deadline")
                    time.sleep(0.02)
            self.assertEqual(self.request(["Content-Length: 65"], body + b" ")[0], 413)
            self.assertEqual(
                self.request(["Content-Length: 64"], body, token="wrong-token")[0], 401
            )
        finally:
            process.terminate()
            stdout, stderr = process.communicate(timeout=5)
        self.assertEqual(stdout, b"")
        self.assertEqual(stderr, b"")
