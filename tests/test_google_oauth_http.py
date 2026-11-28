"""Tests for the isolated, bounded Google OAuth token transport."""

from __future__ import annotations

import base64
import json
import os
import ssl
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import ClassVar
from unittest.mock import patch
from urllib.parse import urlencode

from palimpsest import google_oauth_http as transport
from palimpsest.google_oauth_http_worker import perform
from palimpsest.knowledge_connectors import ConnectorError


def _body(**overrides):
    fields = {
        "client_id": "client.apps.googleusercontent.com",
        "client_secret": "secret-value",
        "redirect_uri": "https://palimpsest.example.test:17840/auth/source/google/callback",
        "code": "authorization-code",
        "grant_type": "authorization_code",
        "code_verifier": "pkce-verifier",
    }
    fields.update(overrides)
    return urlencode(fields).encode("ascii")


class GoogleOAuthHTTPTests(unittest.TestCase):
    def test_rejects_any_other_method_url_headers_or_form_parameters_before_spawn(self):
        cases = [
            (
                "GET",
                transport.TOKEN_URL,
                {"Content-Type": "application/x-www-form-urlencoded"},
                _body(),
                100,
            ),
            (
                "POST",
                "https://accounts.google.com/token",
                {"Content-Type": "application/x-www-form-urlencoded"},
                _body(),
                100,
            ),
            (
                "POST",
                "http://oauth2.googleapis.com/token",
                {"Content-Type": "application/x-www-form-urlencoded"},
                _body(),
                100,
            ),
            (
                "POST",
                transport.TOKEN_URL + "?next=https://attacker.example",
                {"Content-Type": "application/x-www-form-urlencoded"},
                _body(),
                100,
            ),
            (
                "POST",
                transport.TOKEN_URL,
                {
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Authorization": "Bearer secret",
                },
                _body(),
                100,
            ),
            (
                "POST",
                transport.TOKEN_URL,
                {"Content-Type": "application/json"},
                _body(),
                100,
            ),
            (
                "POST",
                transport.TOKEN_URL,
                {"Content-Type": "application/x-www-form-urlencoded"},
                _body(extra="parameter"),
                100,
            ),
        ]
        with patch.object(transport.subprocess, "run") as run:
            for args in cases:
                with self.subTest(args=args[:2]), self.assertRaises(ConnectorError):
                    transport.google_oauth_http(*args)
            run.assert_not_called()

    def test_request_and_response_protocol_sizes_are_bounded(self):
        too_long = _body(code="x" * transport.MAX_FORM_BYTES)
        with patch.object(transport.subprocess, "run") as run:
            with self.assertRaises(ConnectorError):
                transport.google_oauth_http(
                    "POST",
                    transport.TOKEN_URL,
                    {"Content-Type": "application/x-www-form-urlencoded"},
                    too_long,
                    transport.MAX_RESPONSE_BYTES,
                )
            with self.assertRaises(ConnectorError):
                transport.google_oauth_http(
                    "POST",
                    transport.TOKEN_URL,
                    {"Content-Type": "application/x-www-form-urlencoded"},
                    _body(),
                    transport.MAX_RESPONSE_BYTES + 1,
                )
            run.assert_not_called()

        with self.assertRaises(ConnectorError):
            transport._decode_worker_result(
                b"x" * (transport.MAX_PROTOCOL_BYTES + 1), 100
            )
        oversized = {
            "ok": True,
            "status": 200,
            "body_b64": base64.b64encode(b"x" * 101).decode(),
        }
        with self.assertRaises(ConnectorError):
            transport._decode_worker_result(json.dumps(oversized).encode(), 100)

    def test_child_environment_preserves_only_ca_overrides_and_response_is_safe(self):
        body = b'{"ok":true,"status":200,"body_b64":"e30="}'
        completed = subprocess.CompletedProcess([], 0, stdout=body, stderr=b"")
        with (
            patch.dict(
                os.environ,
                {
                    "GH_TOKEN": "must-not-inherit",
                    "SSLKEYLOGFILE": "/tmp/must-not-write-keylog",
                    "SSL_CERT_FILE": "/etc/ssl/certs/ca-certificates.crt",
                    "AWS_SECRET_ACCESS_KEY": "must-not-inherit",
                    "LD_LIBRARY_PATH": "/tmp/must-not-load-native-code",
                },
                clear=True,
            ),
            patch.object(transport.subprocess, "run", return_value=completed) as run,
        ):
            status, headers, response = transport.google_oauth_http(
                "POST",
                transport.TOKEN_URL,
                {"Content-Type": "application/x-www-form-urlencoded"},
                _body(),
                100,
            )
        self.assertEqual((status, headers, response), (200, {}, b"{}"))
        child_env = run.call_args.kwargs["env"]
        expected_env = {"SSL_CERT_FILE": "/etc/ssl/certs/ca-certificates.crt"}
        runtime_lib = Path(sys.base_prefix).resolve() / "lib"
        if sys.platform.startswith("linux") and runtime_lib.is_dir():
            expected_env["LD_LIBRARY_PATH"] = str(runtime_lib)
        self.assertEqual(child_env, expected_env)
        self.assertNotIn("/tmp/must-not-load-native-code", child_env.values())
        self.assertEqual(run.call_args.args[0][1:3], ["-I", "-S"])
        self.assertEqual(
            Path(run.call_args.args[0][3]).name, "google_oauth_http_worker.py"
        )
        self.assertNotIn("secret-value", " ".join(run.call_args.args[0]))
        self.assertEqual(run.call_args.kwargs["stderr"], subprocess.DEVNULL)
        self.assertEqual(run.call_args.kwargs["timeout"], transport.TIMEOUT_SECONDS)
        self.assertNotIn("must-not-inherit", run.call_args.kwargs["input"].decode())

    def test_real_isolated_interpreter_starts_with_its_runtime_libraries(self):
        result = subprocess.run(
            [transport._PYTHON, "-I", "-S", "-c", "import ssl; print('ready')"],
            env=transport._minimal_environment(),
            cwd="/",
            capture_output=True,
            timeout=10,
            check=False,
        )
        self.assertEqual(
            result.returncode, 0, result.stderr[:512].decode(errors="replace")
        )
        self.assertEqual(result.stdout.strip(), b"ready")

    def test_timeout_terminates_and_reaps_real_worker_child(self):
        with tempfile.TemporaryDirectory() as tmp:
            pid_path = Path(tmp) / "child.pid"
            worker = Path(tmp) / "slow_worker.py"
            worker.write_text(
                "import os, time\n"
                f"open({str(pid_path)!r}, 'w').write(str(os.getpid()))\n"
                "time.sleep(30)\n"
            )
            with (
                patch.object(transport, "_WORKER", worker),
                patch.object(transport, "TIMEOUT_SECONDS", 1.0),
            ):
                with self.assertRaisesRegex(ConnectorError, "timed out"):
                    transport.google_oauth_http(
                        "POST",
                        transport.TOKEN_URL,
                        {"Content-Type": "application/x-www-form-urlencoded"},
                        _body(),
                        transport.MAX_RESPONSE_BYTES,
                    )
            self.assertTrue(pid_path.exists(), "test child did not start")
            child_pid = int(pid_path.read_text())
            with self.assertRaises(ProcessLookupError):
                os.kill(child_pid, 0)

    def test_worker_uses_verified_tls_and_refuses_redirect_without_following(self):
        class FakeResponse:
            status = 302

            def read(self, limit):
                self.limit = limit
                return b"redirect body"

        class FakeConnection:
            created: ClassVar[list] = []

            def __init__(self, host, port, *, timeout, context):
                self.created.append((host, port, timeout, context))
                self.response = FakeResponse()
                self.request_args = None
                self.closed = False

            def request(self, method, path, *, body, headers):
                self.request_args = (method, path, body, headers)

            def getresponse(self):
                return self.response

            def close(self):
                self.closed = True

        with patch("http.client.HTTPSConnection", FakeConnection):
            with self.assertRaises(ValueError):
                perform(_body(), "authorization_code", 100)
        host, port, timeout, context = FakeConnection.created[0]
        self.assertEqual((host, port), ("oauth2.googleapis.com", 443))
        self.assertEqual(timeout, 3)
        self.assertTrue(context.check_hostname)
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)


if __name__ == "__main__":
    unittest.main()
