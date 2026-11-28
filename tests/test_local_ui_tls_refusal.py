"""Real TLS peer refusals and subsequent authenticated viewer recovery."""

import http.cookiejar
import json
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.request
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from adapters.local_ui import Handler, Viewer


class RecordingBackend:
    def __init__(self):
        self.calls = []

    def read(self, operation, args):
        self.calls.append((operation, args))
        return {
            "status": "ok",
            "version": "synthetic",
            "commit": None,
            "active_facts": None,
            "integrity_check": None,
            "namespace": None,
            "workspace": None,
        }


class ObservedViewer(Viewer):
    def __init__(self, *args, **kwargs):
        self.accepted = threading.Event()
        self.finished = threading.Event()
        self.errors = []
        super().__init__(*args, **kwargs)

    def get_request(self):
        result = super().get_request()
        self.accepted.set()
        return result

    def handle_error(self, request, client_address):
        self.errors.append(type(sys.exception()))

    def shutdown_request(self, request):
        try:
            super().shutdown_request(request)
        finally:
            self.finished.set()


class TLSRefusalTests(unittest.TestCase):
    def setUp(self):
        if not shutil.which("openssl"):
            self.skipTest("openssl required for disposable TLS certificate")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        cert, key = root / "cert.pem", root / "key.pem"
        subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-days",
                "1",
                "-subj",
                "/CN=127.0.0.1",
                "-addext",
                "subjectAltName=IP:127.0.0.1",
                "-keyout",
                str(key),
                "-out",
                str(cert),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=15,
        )
        self.backend = RecordingBackend()
        self.viewer = ObservedViewer(0, self.backend, root / "code", cert=cert, key=key)
        thread = threading.Thread(target=self.viewer.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.viewer.server_close)
        self.addCleanup(thread.join, 3)
        self.addCleanup(self.viewer.shutdown)
        self.context = ssl.create_default_context(cafile=str(cert))
        self.client = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPSHandler(context=self.context),
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()),
        )
        self.origin = "https://127.0.0.1:" + str(self.viewer.server_port)

    def call(self, path, body):
        req = urllib.request.Request(
            self.origin + path,
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json", "X-Palimpsest-UI": "1"},
        )
        with closing(self.client.open(req, timeout=5)) as response:
            return response.status, json.load(response), dict(response.headers)

    def raw_peer(self):
        peer = socket.create_connection(
            ("127.0.0.1", self.viewer.server_port), timeout=3
        )
        self.addCleanup(peer.close)
        self.assertTrue(self.viewer.accepted.wait(3), "viewer never accepted peer")
        return peer

    def assert_recovery(self):
        code = self.viewer.code_file.read_text().strip()
        status, _, headers = self.call("/api/login", {"code": code})
        self.assertEqual(status, 200)
        self.assertIn("; Secure", headers["Set-Cookie"])
        status, health, _ = self.call("/api/health", {})
        self.assertEqual(status, 200)
        self.assertEqual(health["status"], "ok")
        self.assertEqual(health["version"], "synthetic")
        self.assertEqual(self.backend.calls, [("health", {})])

    def assert_quiet_refusal(self, old_code):
        self.assertTrue(self.viewer.finished.wait(3), "refused peer was not closed")
        self.assertEqual(
            self.viewer.errors, [], "expected handshake refusal reached handle_error"
        )
        self.assertEqual(self.backend.calls, [])
        self.assertEqual(self.viewer.sessions, {})
        self.assertEqual(self.viewer.code_file.read_text(), old_code)
        self.assert_recovery()

    def test_peer_close_before_handshake_is_quiet(self):
        old_code = self.viewer.code_file.read_text()
        peer = self.raw_peer()
        peer.shutdown(socket.SHUT_RDWR)
        peer.close()
        self.assert_quiet_refusal(old_code)

    def test_plaintext_on_tls_is_quiet(self):
        old_code = self.viewer.code_file.read_text()
        peer = self.raw_peer()
        peer.sendall(b"GET / HTTP/1.0\r\n\r\n")
        self.assert_quiet_refusal(old_code)

    def test_unexpected_handshake_error_is_reported(self):
        # Inject an internal fault, not a TLS peer refusal. It must stay visible.
        with patch.object(
            ssl.SSLSocket, "do_handshake", side_effect=RuntimeError("synthetic")
        ):
            self.raw_peer()
            self.assertTrue(self.viewer.finished.wait(3))
        self.assertEqual(self.viewer.errors, [RuntimeError])
        self.assertEqual(self.backend.calls, [])
        self.assert_recovery()

    def test_post_handshake_ssl_error_is_reported(self):
        def application_failure(handler):
            # Setup/handshake already succeeded; finish must still close streams.
            raise ssl.SSLError("synthetic application fault")

        with patch.object(Handler, "handle", application_failure):
            with self.context.wrap_socket(
                socket.create_connection(
                    ("127.0.0.1", self.viewer.server_port), timeout=3
                ),
                server_hostname="127.0.0.1",
            ):
                self.assertTrue(self.viewer.finished.wait(3))
        self.assertEqual(self.viewer.errors, [ssl.SSLError])
        self.assertEqual(self.backend.calls, [])
        self.assert_recovery()


if __name__ == "__main__":
    unittest.main()
