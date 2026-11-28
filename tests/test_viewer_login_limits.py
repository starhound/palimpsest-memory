"""Defensive login throttling: separate lanes, bounded per-client state.

These are regression tests for denial resistance, not attack tooling: every
client is synthetic and every request is loopback-only.
"""

import importlib.util
import json
import ssl
import subprocess
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import closing
from pathlib import Path

from adapters.local_ui import Backend, LoginLane, Viewer


class FakeClock:
    def __init__(self, start=1000.0):
        self.now = start

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def _viewer(tmp, **kwargs):
    return Viewer(
        0,
        Backend("http://127.0.0.1:9", "synthetic-backend"),
        Path(tmp) / "code",
        **kwargs,
    )


class LoginLaneTests(unittest.TestCase):
    def test_budget_is_per_client_and_lane_state_is_isolated(self):
        clock = FakeClock()
        lane = LoginLane(10, clock=clock)
        for _ in range(10):
            self.assertTrue(lane.allow("198.51.100.7"))
        self.assertFalse(lane.allow("198.51.100.7"))
        # One client exhausting its budget never denies a different client.
        self.assertTrue(lane.allow("198.51.100.8"))
        # A second lane is independent even for the same client key.
        other = LoginLane(10, clock=clock)
        self.assertTrue(other.allow("198.51.100.7"))

    def test_window_expiry_and_retry_after(self):
        clock = FakeClock()
        lane = LoginLane(2, window=60.0, clock=clock)
        self.assertTrue(lane.allow("client"))
        self.assertTrue(lane.allow("client"))
        self.assertFalse(lane.allow("client"))
        self.assertGreater(lane.retry_after("client"), 0)
        clock.advance(61.0)
        self.assertTrue(lane.allow("client"))
        self.assertEqual(lane.retry_after("client"), 0)

    def test_tracked_clients_and_per_client_attempts_are_bounded(self):
        clock = FakeClock()
        lane = LoginLane(4, window=60.0, max_clients=8, clock=clock)
        for index in range(200):
            lane.allow("client-%d" % index)
        self.assertLessEqual(lane.tracked_clients, 8)
        # Denied repeats must not grow a single client's stored state.
        for _ in range(100):
            lane.allow("client-199")
        self.assertLessEqual(lane.tracked_clients, 8)
        clock.advance(61.0)
        self.assertTrue(lane.allow("fresh-client"))

    def test_invalid_limit_is_refused(self):
        for value in (0, -1, True, 1.5, "10"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                LoginLane(value)


class ViewerLaneTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_code_admin_and_oidc_lanes_have_separate_budgets(self):
        with _viewer(self.tmp.name) as viewer:
            key = "198.51.100.7"
            for _ in range(10):
                self.assertIsNone(viewer.login_allowed("code", key))
            self.assertIsInstance(viewer.login_allowed("code", key), int)
            # A local-code flood must not consume admin or SSO budgets.
            self.assertIsNone(viewer.login_allowed("admin", key))
            self.assertIsNone(viewer.login_allowed("oidc", key))
            # The old shared list must not survive as an implicit global lane.
            self.assertFalse(hasattr(viewer, "attempts"))

    def test_unknown_lane_is_refused(self):
        with _viewer(self.tmp.name) as viewer:
            with self.assertRaises(ValueError):
                viewer.login_allowed("knowledge", "198.51.100.7")


class ForwardedHeaderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_header_trust_defaults_off(self):
        with _viewer(self.tmp.name) as viewer:
            self.assertEqual(viewer.client_ip_header, None)
            self.assertEqual(
                viewer.client_identity(("198.51.100.9", 1234), "203.0.113.7"),
                "198.51.100.9",
            )

    def test_header_is_honored_only_from_an_explicit_trusted_peer(self):
        with _viewer(
            self.tmp.name,
            trusted_proxies=["127.0.0.1/32", "10.0.0.0/8"],
            client_ip_header="CF-Connecting-IP",
        ) as viewer:
            self.assertEqual(
                viewer.client_identity(("127.0.0.1", 1234), "203.0.113.7"),
                "203.0.113.7",
            )
            self.assertEqual(
                viewer.client_identity(("10.4.5.6", 1234), "203.0.113.8"),
                "203.0.113.8",
            )
            # An untrusted peer cannot choose its own identity.
            self.assertEqual(
                viewer.client_identity(("198.51.100.9", 1234), "203.0.113.7"),
                "198.51.100.9",
            )

    def test_ambiguous_or_malformed_header_falls_back_to_the_peer(self):
        with _viewer(
            self.tmp.name,
            trusted_proxies=["127.0.0.1/32"],
            client_ip_header="X-Forwarded-For",
        ) as viewer:
            for value in (
                "203.0.113.7, 198.51.100.4",
                "203.0.113.7 198.51.100.4",
                "not-an-ip",
                "",
                "203.0.113.7\r\nX-Evil: 1",
                "0.0.0.0",
                "224.0.0.1",
            ):
                with self.subTest(value=value):
                    self.assertEqual(
                        viewer.client_identity(("127.0.0.1", 1234), value),
                        "127.0.0.1",
                    )

    def test_configuration_requires_explicit_peer_and_known_header(self):
        for kwargs in (
            {"client_ip_header": "CF-Connecting-IP"},
            {"trusted_proxies": ["127.0.0.1/32"]},
            {
                "trusted_proxies": ["127.0.0.1/32"],
                "client_ip_header": "X-Forwarded-Host",
            },
            {"trusted_proxies": ["0.0.0.0/0"], "client_ip_header": "CF-Connecting-IP"},
            {"trusted_proxies": ["::/0"], "client_ip_header": "X-Forwarded-For"},
            {"trusted_proxies": ["not-a-network"], "client_ip_header": "CF-Connecting-IP"},
            {"trusted_proxies": "127.0.0.1/32", "client_ip_header": "CF-Connecting-IP"},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                _viewer(self.tmp.name, **kwargs)


class PendingStateTests(unittest.TestCase):
    @unittest.skipUnless(
        importlib.util.find_spec("jwt") and importlib.util.find_spec("cryptography"),
        "install ui-sso extra",
    )
    def test_pending_flows_are_capped_per_client_and_never_fill_globally(self):
        from adapters.local_ui_oidc import PENDING_PER_CLIENT, PENDING_TOTAL, OIDC

        config = {
            "issuer": "https://id.example/application/o/atlas/",
            "client_id": "atlas",
            "client_secret": "fixture-only-not-production",
            "redirect_uri": "https://viewer.example/auth/callback",
            "allowed_subjects": ["stable-subject"],
            "session_seconds": 3600,
        }
        metadata = {
            "issuer": config["issuer"],
            "authorization_endpoint": "https://id.example/authorize/",
            "token_endpoint": "https://id.example/token/",
            "userinfo_endpoint": "https://id.example/userinfo/",
            "jwks_uri": "https://id.example/jwks/",
            "code_challenge_methods_supported": ["S256"],
        }

        def request(url, form=None, bearer=None):
            self.assertEqual(url, config["issuer"] + ".well-known/openid-configuration")
            return metadata

        manager = OIDC(config, request=request)
        for _ in range(PENDING_PER_CLIENT):
            manager.begin(client_key="client-a")
        with self.assertRaisesRegex(ValueError, "capacity"):
            manager.begin(client_key="client-a")
        # A different client still has its own allowance.
        manager.begin(client_key="client-b")

        # Many distinct clients cannot exhaust a shared pending pool: a new
        # legitimate client evicts the oldest flow instead of being refused.
        clients = PENDING_TOTAL // PENDING_PER_CLIENT + 2
        for index in range(clients):
            for _ in range(PENDING_PER_CLIENT):
                try:
                    manager.begin(client_key="filler-%d" % index)
                except ValueError:
                    break
        self.assertLessEqual(len(manager.pending), PENDING_TOTAL)
        manager.begin(client_key="late-legitimate-client")
        self.assertLessEqual(len(manager.pending), PENDING_TOTAL)


class _StubOIDC:
    origin = "https://viewer.example"

    def begin(self, *, client_key=None):
        return (
            "https://id.example/authorize?state=synthetic",
            "synthetic-flow-cookie",
        )


class HttpLaneIsolationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def _certificate(self, root):
        cert, key = root / "cert.pem", root / "key.pem"
        subprocess.run(
            [
                "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                "-days", "1", "-subj", "/CN=127.0.0.1",
                "-addext", "subjectAltName=IP:127.0.0.1",
                "-keyout", str(key), "-out", str(cert),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=15,
        )
        return cert, key

    @unittest.skipUnless(
        importlib.util.find_spec("cryptography"), "openssl backend needs cryptography"
    )
    def test_unauthenticated_code_flood_does_not_block_sso_start(self):
        root = Path(self.tmp.name)
        cert, key = self._certificate(root)
        viewer = Viewer(
            0,
            Backend("http://127.0.0.1:9", "synthetic-backend"),
            root / "code",
            cert=cert,
            key=key,
        )
        viewer.oidc = _StubOIDC()
        thread = threading.Thread(target=viewer.serve_forever, daemon=True)
        thread.start()
        origin = "https://127.0.0.1:" + str(viewer.server_port)
        viewer.oidc.origin = origin
        from adapters.local_ui_oidc import NoRedirect

        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            NoRedirect(),
            urllib.request.HTTPSHandler(
                context=ssl.create_default_context(cafile=str(cert))
            ),
        )

        def call(path, body=None, headers=None):
            request = urllib.request.Request(
                origin + path,
                data=json.dumps(body).encode() if body is not None else None,
                headers={"Content-Type": "application/json", "X-Palimpsest-UI": "1", **(headers or {})},
            )
            try:
                response = opener.open(request, timeout=5)
            except urllib.error.HTTPError as error:
                response = error
            with closing(response):
                return response.status, response.read(), dict(response.headers)

        try:
            for _ in range(10):
                self.assertEqual(call("/api/login", {"code": "wrong"})[0], 401)
            status, _, headers = call("/api/login", {"code": "wrong"})
            self.assertEqual(status, 429)
            self.assertIn("Retry-After", headers)
            # Regression: the old global list returned 429 here as well.
            status, _, headers = call("/auth/login")
            self.assertEqual(status, 302)
            self.assertIn("pm_oidc_flow=", headers["Set-Cookie"])
        finally:
            viewer.shutdown()
            thread.join(3)
            viewer.server_close()


class HstsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def _certificate(self, root):
        cert, key = root / "cert.pem", root / "key.pem"
        subprocess.run(
            [
                "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                "-days", "1", "-subj", "/CN=127.0.0.1",
                "-addext", "subjectAltName=IP:127.0.0.1",
                "-keyout", str(key), "-out", str(cert),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=15,
        )
        return cert, key

    @unittest.skipUnless(
        importlib.util.find_spec("cryptography"), "openssl backend needs cryptography"
    )
    def test_hsts_only_for_the_public_origin(self):
        root = Path(self.tmp.name)
        cert, key = self._certificate(root)
        with Viewer(
            0,
            Backend("http://127.0.0.1:9", "synthetic-backend"),
            root / "code",
            cert=cert,
            key=key,
            public_origin="https://viewer.example",
        ) as viewer:
            thread = threading.Thread(target=viewer.serve_forever, daemon=True)
            thread.start()
            origin = "https://127.0.0.1:" + str(viewer.server_port)
            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({}),
                urllib.request.HTTPSHandler(
                    context=ssl.create_default_context(cafile=str(cert))
                ),
            )

            def headers_for(host):
                request = urllib.request.Request(origin + "/auth/config")
                if host:
                    request.add_header("Host", host)
                with closing(opener.open(request, timeout=5)) as response:
                    return dict(response.headers)

            try:
                self.assertEqual(
                    headers_for("viewer.example").get("Strict-Transport-Security"),
                    "max-age=31536000",
                )
                self.assertNotIn(
                    "Strict-Transport-Security", headers_for(None)
                )
            finally:
                viewer.shutdown()
                thread.join(3)
                viewer.server_close()


if __name__ == "__main__":
    unittest.main()