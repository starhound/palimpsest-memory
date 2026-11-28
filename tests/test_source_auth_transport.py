"""Real engine and TLS viewer boundaries for secret setup and OAuth returns."""

import hashlib
import http.client
import json
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlencode, urlsplit

from adapters.global_http import serve
from adapters.local_ui import Backend, Viewer
from palimpsest.google_source_oauth import DRIVE_SCOPE, GoogleSourceOAuth
from palimpsest.knowledge_accounts import FileCredentialVault


class SourceAuthTransportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.engine = serve(
            self.root / "db.sqlite3",
            "127.0.0.1",
            0,
            "admin-token",
            agent="manager",
            deployment="test",
            workspace="ws",
        )
        self.service = self.engine.RequestHandlerClass.service
        self.service.security.provision(
            "reader", "test", "ws", "agent", token="reader-token"
        )
        self.owner = self.service.security.authenticate("admin-token")
        self.calls, self.connected = [], []
        self.oauth = GoogleSourceOAuth(
            self.root / "accounts",
            FileCredentialVault(self.root / "vault" / "creds.json"),
            lambda principal, ref, metadata: self.connected.append((principal, ref))
            or "google:account",
            transport=self.token_request,
        )
        self.service.knowledge._accounts = SimpleNamespace(google_login=self.oauth)
        self.trace = self.service._trace = Mock()
        self.engine.graph_activity.publish_request = Mock()
        self.start(self.engine)
        self.ip_cert, self.ip_key = self.certificate("ip", "IP:127.0.0.1")
        self.named_cert, self.named_key = self.certificate(
            "named", "DNS:viewer.example.test"
        )
        self.origin = "https://viewer.example.test:8443"
        self.viewer = Viewer(
            0,
            Backend(f"http://127.0.0.1:{self.engine.server_port}", "reader-token"),
            self.root / "login",
            cert=self.ip_cert,
            key=self.ip_key,
            admin_backend=Backend(
                f"http://127.0.0.1:{self.engine.server_port}", "admin-token"
            ),
            admin_code_file=self.root / "admin",
            public_origin=self.origin,
            public_cert=self.named_cert,
            public_key=self.named_key,
        )
        self.start(self.viewer)
        self.context = ssl.create_default_context(cafile=str(self.ip_cert))
        self.context.load_verify_locations(cafile=str(self.named_cert))
        self.cookies = {}
        self.config = {
            "provider": "google_drive",
            "client_id": "123-client.apps.googleusercontent.com",
            "client_secret": "CLIENT-SECRET-SENTINEL",
            "redirect_uri": self.origin + "/auth/source/google/callback",
        }

    def start(self, server):
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

    def certificate(self, name, san):
        cert, key = self.root / (name + ".pem"), self.root / (name + ".key")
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
                "/CN=disposable",
                "-addext",
                "subjectAltName=" + san,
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
        return cert, key

    def token_request(self, method, url, headers, body, max_bytes):
        self.calls.append(parse_qs(body.decode()))
        return (
            200,
            {},
            json.dumps(
                {
                    "access_token": "ACCESS-SECRET-SENTINEL",
                    "refresh_token": "REFRESH-SECRET-SENTINEL",
                    "expires_in": 3600,
                    "scope": DRIVE_SCOPE,
                    "token_type": "Bearer",
                }
            ).encode(),
        )

    def request(
        self, path, body=None, *, cookies=None, host=None, origin=None, method="POST"
    ):
        connection = http.client.HTTPSConnection(
            "127.0.0.1", self.viewer.server_port, context=self.context, timeout=6
        )
        self.addCleanup(connection.close)
        jar = self.cookies if cookies is None else cookies
        headers = {
            "Host": host or urlsplit(self.origin).netloc,
            "Origin": origin or self.origin,
            "X-Palimpsest-UI": "1",
            "Content-Type": "application/json",
            "Cookie": "; ".join(k + "=" + v for k, v in jar.items()),
        }
        connection.request(
            method,
            path,
            json.dumps(body).encode() if body is not None else None,
            headers,
        )
        response = connection.getresponse()
        data, header_items = response.read(), response.getheaders()
        for key, value in header_items:
            if key.lower() == "set-cookie" and cookies is None:
                name, value = value.split(";", 1)[0].split("=", 1)
                self.cookies[name] = value
        return response.status, data, dict(header_items)

    def login(self):
        self.assertEqual(self.request("/api/login", {"code": self.viewer.code})[0], 200)
        self.assertEqual(
            self.request("/api/admin-login", {"code": self.viewer.admin_code})[0], 200
        )

    def test_secret_config_requires_management_and_never_uses_dispatch_or_trace(self):
        self.assertEqual(
            self.request("/api/source-oauth-configure", self.config)[0], 403
        )
        self.assertEqual(self.request("/api/login", {"code": self.viewer.code})[0], 200)
        self.assertEqual(
            self.request("/api/source-oauth-configure", self.config)[0], 403
        )
        self.assertEqual(
            self.request("/api/admin-login", {"code": self.viewer.admin_code})[0], 200
        )
        with patch.object(
            self.service,
            "dispatch",
            side_effect=AssertionError("secret must not enter dispatch"),
        ):
            status, raw, _ = self.request("/api/source-oauth-configure", self.config)
        self.assertEqual(status, 200, raw)
        self.assertTrue(json.loads(raw)["configured"])
        self.assertNotIn(b"CLIENT-SECRET-SENTINEL", raw)
        self.trace.assert_not_called()
        self.engine.graph_activity.publish_request.assert_not_called()
        self.assertEqual(
            self.request(
                "/api/source-oauth-configure",
                self.config,
                origin="https://attacker.example",
            )[0],
            403,
        )
        self.assertEqual(
            self.request(
                "/api/source-oauth-configure",
                {
                    **self.config,
                    "redirect_uri": "https://attacker.example/auth/source/google/callback",
                },
            )[0],
            400,
        )

    def test_microsoft_public_client_setup_uses_dedicated_authenticated_tls_route(self):
        from palimpsest.microsoft_source_oauth import MicrosoftSourceOAuth

        microsoft = MicrosoftSourceOAuth(
            self.root / "microsoft-accounts",
            FileCredentialVault(self.root / "microsoft-vault" / "creds.json"),
            lambda *_args: self.fail("configuration must not authorize an account"),
        )
        self.service.knowledge._accounts.microsoft_login = microsoft
        body = {
            "provider": "onedrive",
            "client_id": "11111111-2222-3333-4444-555555555555",
            "tenant": "common",
        }
        self.assertEqual(self.request("/api/source-oauth-configure", body)[0], 403)
        self.login()
        with patch.object(
            self.service,
            "dispatch",
            side_effect=AssertionError("provider setup must not enter generic dispatch"),
        ):
            status, raw, _ = self.request("/api/source-oauth-configure", body)
        self.assertEqual(status, 200, raw)
        result = json.loads(raw)
        self.assertTrue(result["configured"])
        self.assertEqual(result["client_id"], body["client_id"])
        self.assertEqual(result["tenant"], "common")
        self.trace.assert_not_called()
        self.engine.graph_activity.publish_request.assert_not_called()
        self.assertEqual(
            self.request(
                "/api/source-oauth-configure", body, origin="https://attacker.example"
            )[0],
            403,
        )
        self.assertEqual(
            self.request(
                "/api/source-oauth-configure",
                {**body, "redirect_uri": "https://attacker.example/callback"},
            )[0],
            400,
        )

    def bound_flow(self):
        from adapters.local_ui_source_auth import bind_google_flow

        self.oauth.configure(
            self.owner,
            self.config["client_id"],
            self.config["client_secret"],
            self.config["redirect_uri"],
        )
        flow = self.oauth.begin(self.owner)
        # Use the actual browser binding helper with a handler-shaped view of
        # this authenticated TLS session; callback requests remain real HTTP.
        handler = SimpleNamespace(
            server=self.viewer, headers={"Host": urlsplit(self.origin).netloc}
        )
        sid = hashlib.sha256(self.cookies["pm_session"].encode()).hexdigest()
        extra = bind_google_flow(handler, flow, sid)
        self.cookies["pm_source_oauth"] = (
            extra["Set-Cookie"].split(";", 1)[0].split("=", 1)[1]
        )
        return flow, parse_qs(urlsplit(flow["authorization_uri"]).query)["state"][0]

    def test_cross_site_callback_needs_own_cookie_and_live_original_management_session(
        self,
    ):
        self.login()
        _flow, state = self.bound_flow()
        path = "/auth/source/google/callback?" + urlencode(
            {"state": state, "code": "CODE-SECRET-SENTINEL"}
        )
        self.assertEqual(self.request(path, method="GET", cookies={})[0], 403)
        # The Strict pm_session cookie is deliberately absent on Google's return.
        status, raw, _ = self.request(
            path,
            method="GET",
            cookies={"pm_source_oauth": self.cookies["pm_source_oauth"]},
        )
        self.assertEqual(status, 200, raw)
        self.assertEqual(len(self.connected), 1)
        self.assertNotIn(b"CODE-SECRET-SENTINEL", raw)
        self.assertEqual(self.request(path, method="GET")[0], 403)
        __flow, state = self.bound_flow()
        sid = hashlib.sha256(self.cookies["pm_session"].encode()).hexdigest()
        self.viewer.admin_sessions[sid] = 0
        self.assertEqual(
            self.request(
                "/auth/source/google/callback?"
                + urlencode({"state": state, "code": "code"}),
                method="GET",
            )[0],
            403,
        )
        self.assertEqual(len(self.connected), 1)

    def test_callback_refuses_forged_state_or_foreign_host_before_token_exchange(self):
        self.login()
        _, state = self.bound_flow()
        cookie = {"pm_source_oauth": self.cookies["pm_source_oauth"]}
        self.assertEqual(
            self.request(
                "/auth/source/google/callback?state=forged&code=code",
                method="GET",
                cookies=cookie,
            )[0],
            403,
        )
        self.assertEqual(
            self.request(
                "/auth/source/google/callback?"
                + urlencode({"state": state, "code": "code"}),
                method="GET",
                host="attacker.example",
                cookies=cookie,
            )[0],
            403,
        )
        self.assertEqual(self.calls, [])

    def test_named_host_sni_selects_named_certificate_and_ip_keeps_its_certificate(
        self,
    ):
        for name, expected in [
            ("viewer.example.test", ("DNS", "viewer.example.test")),
            ("127.0.0.1", ("IP Address", "127.0.0.1")),
        ]:
            with socket.create_connection(
                ("127.0.0.1", self.viewer.server_port), timeout=3
            ) as raw:
                with self.context.wrap_socket(raw, server_hostname=name) as peer:
                    self.assertIn(expected, peer.getpeercert()["subjectAltName"])
                    host = (
                        urlsplit(self.origin).netloc
                        if name != "127.0.0.1"
                        else "127.0.0.1:" + str(self.viewer.server_port)
                    )
                    peer.sendall(
                        (
                            "GET /auth/config HTTP/1.0\r\nHost: " + host + "\r\n\r\n"
                        ).encode()
                    )
                    response = b""
                    while block := peer.recv(4096):
                        response += block
                    self.assertIn(b"200 OK", response)
        self.assertEqual(
            self.request(
                "/auth/config",
                method="GET",
                host="127.0.0.1:" + str(self.viewer.server_port),
                origin="https://127.0.0.1:" + str(self.viewer.server_port),
            )[0],
            200,
        )

    def test_secret_body_total_deadline_releases_admission(self):
        self.login()
        self.viewer.source_body_timeout = 0.15
        connection = http.client.HTTPSConnection(
            "127.0.0.1", self.viewer.server_port, context=self.context, timeout=3
        )
        self.addCleanup(connection.close)
        connection.putrequest("POST", "/api/source-oauth-configure", skip_host=True)
        for key, value in {
            "Host": urlsplit(self.origin).netloc,
            "Origin": self.origin,
            "X-Palimpsest-UI": "1",
            "Content-Type": "application/json",
            "Content-Length": "100",
            "Cookie": "; ".join(k + "=" + v for k, v in self.cookies.items()),
        }.items():
            connection.putheader(key, value)
        connection.endheaders(b"{")
        time.sleep(0.25)
        self.assertEqual(connection.getresponse().status, 408)
        self.assertEqual(
            self.request("/api/source-oauth-configure", self.config)[0], 200
        )
