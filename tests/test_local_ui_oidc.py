"""Signed OIDC callback, not a mocked successful login or trusted header."""

import importlib.util
import tempfile
import time
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlsplit


@unittest.skipUnless(
    importlib.util.find_spec("jwt") and importlib.util.find_spec("cryptography"),
    "install ui-sso extra",
)
class OIDCTests(unittest.TestCase):
    def setUp(self):
        import jwt
        from cryptography.hazmat.primitives.asymmetric import rsa

        self.jwt = jwt
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.config = {
            "issuer": "https://id.example/application/o/atlas/",
            "client_id": "atlas",
            "client_secret": "fixture-only-not-production",
            "redirect_uri": "https://127.0.0.1:17840/auth/callback",
            "allowed_subjects": ["stable-subject"],
            "session_seconds": 28800,
        }
        self.metadata = {
            "issuer": self.config["issuer"],
            "authorization_endpoint": "https://id.example/application/o/authorize/",
            "token_endpoint": "https://id.example/application/o/token/",
            "userinfo_endpoint": "https://id.example/application/o/userinfo/",
            "jwks_uri": "https://id.example/application/o/atlas/jwks/",
            "code_challenge_methods_supported": ["S256"],
        }
        self.claims = {}
        self.userinfo_claims = {}
        self.requests = []

    def manager(self):
        self.assertIsNotNone(
            importlib.util.find_spec("adapters.local_ui_oidc"),
            "native OIDC login missing",
        )
        from adapters.local_ui_oidc import OIDC

        return OIDC(self.config, request=self.exchange)

    def exchange(self, url, form=None, bearer=None):
        self.requests.append((url, form, bearer))
        if url.endswith("openid-configuration"):
            return self.metadata
        if url.endswith("jwks/"):
            return {
                "keys": [
                    {
                        **self.jwt.algorithms.RSAAlgorithm.to_jwk(
                            self.key.public_key(), as_dict=True
                        ),
                        "kid": "fixture-key",
                        "alg": "RS256",
                        "use": "sig",
                    }
                ]
            }
        if url == self.metadata["token_endpoint"]:
            state = self.current
            claims = {
                "iss": self.config["issuer"],
                "aud": "atlas",
                "sub": "stable-subject",
                "nonce": state["nonce"],
                "iat": int(time.time()),
                "exp": int(time.time()) + 300,
                **self.claims,
            }
            return {
                "access_token": "synthetic-opaque",
                "token_type": "Bearer",
                "id_token": self.jwt.encode(
                    claims, self.key, algorithm="RS256", headers={"kid": "fixture-key"}
                ),
            }
        if url == self.metadata["userinfo_endpoint"]:
            return {
                "sub": "stable-subject",
                "preferred_username": "sample-user",
                **self.userinfo_claims,
            }
        raise AssertionError("unexpected endpoint")

    def start(self, m):
        url, cookie = m.begin()
        q = parse_qs(urlsplit(url).query)
        self.current = {"nonce": q["nonce"][0]}
        return url, cookie, q["state"][0]

    def test_signed_callback_creates_bounded_read_identity_without_tokens(self):
        m = self.manager()
        url, cookie, state = self.start(m)
        result = m.finish({"state": [state], "code": ["auth-code"]}, cookie)
        self.assertEqual(
            result, {"subject": "stable-subject", "session_seconds": 28800}
        )
        form = next(
            f for u, f, b in self.requests if u == self.metadata["token_endpoint"]
        )
        import base64
        import hashlib

        self.assertEqual(
            parse_qs(urlsplit(url).query)["code_challenge"],
            [
                base64.urlsafe_b64encode(
                    hashlib.sha256(form["code_verifier"].encode()).digest()
                )
                .decode()
                .rstrip("=")
            ],
        )
        with self.assertRaises(ValueError):
            m.finish({"state": [state], "code": ["auth-code"]}, cookie)

    def test_management_requires_exact_configured_group_or_role_membership(self):
        self.config.update(
            management_groups=["authentik Admins"], management_roles=["atlas-admin"]
        )
        m = self.manager()
        _, cookie, state = self.start(m)
        self.userinfo_claims = {"groups": ["users", "authentik Admins"]}
        self.assertEqual(
            m.finish({"state": [state], "code": ["auth-code"]}, cookie),
            {
                "subject": "stable-subject",
                "session_seconds": 28800,
                "management_authorized": True,
            },
        )

        m = self.manager()
        _, cookie, state = self.start(m)
        self.userinfo_claims = {"groups": ["authentik Admins-typo"], "roles": ["atlas-admin"]}
        self.assertTrue(
            m.finish({"state": [state], "code": ["auth-code"]}, cookie)[
                "management_authorized"
            ]
        )

        m = self.manager()
        _, cookie, state = self.start(m)
        self.userinfo_claims = {"groups": ["ordinary-user"], "roles": ["viewer"]}
        self.assertFalse(
            m.finish({"state": [state], "code": ["auth-code"]}, cookie)[
                "management_authorized"
            ]
        )

    def test_verified_id_token_claim_fallback_and_empty_userinfo_revocation(self):
        self.config["management_groups"] = ["authentik Admins"]
        self.claims = {"groups": ["authentik Admins"]}
        m = self.manager()
        _, cookie, state = self.start(m)
        self.assertTrue(
            m.finish({"state": [state], "code": ["auth-code"]}, cookie)[
                "management_authorized"
            ]
        )

        # A present empty userinfo claim is authoritative; stale JWT membership
        # cannot restore access after the identity provider revokes the group.
        self.userinfo_claims = {"groups": []}
        m = self.manager()
        _, cookie, state = self.start(m)
        self.assertFalse(
            m.finish({"state": [state], "code": ["auth-code"]}, cookie)[
                "management_authorized"
            ]
        )

    def test_malformed_management_claims_never_grant_access(self):
        self.config["management_groups"] = ["authentik Admins"]
        for source, malformed in (
            ("userinfo", {"groups": {"authentik Admins": True}}),
            ("userinfo", {"groups": ["authentik Admins", 7]}),
            ("userinfo", {"groups": ["authentik Admins"] * 33}),
            ("userinfo", {"groups": None}),
            ("id_token", {"groups": {"authentik Admins": True}}),
            ("id_token", {"groups": ["authentik Admins", {"name": "x"}]}),
        ):
            with self.subTest(source=source, malformed=malformed):
                self.userinfo_claims = {}
                self.claims = {}
                if source == "userinfo":
                    self.userinfo_claims = malformed
                    # Also put an admin in the ID token to verify malformed
                    # userinfo overrides instead of falling back.
                    self.claims = {"groups": ["authentik Admins"]}
                else:
                    self.claims = malformed
                m = self.manager()
                _, cookie, state = self.start(m)
                self.assertFalse(
                    m.finish({"state": [state], "code": ["auth-code"]}, cookie)[
                        "management_authorized"
                    ]
                )
        self.claims = {}
        self.userinfo_claims = {}

    def test_browser_state_cookie_nonce_and_signature_refusals(self):
        m = self.manager()
        _, cookie, state = self.start(m)
        with self.assertRaises(ValueError):
            m.finish({"state": [state], "code": ["auth-code"]}, "x" * 43)
        self.claims["nonce"] = "wrong"
        with self.assertRaises(ValueError):
            m.finish({"state": [state], "code": ["auth-code"]}, cookie)
        with self.assertRaises(ValueError):
            m.finish({"state": [state], "code": ["auth-code"]}, cookie)
        self.claims = {"sub": "different-stable-subject"}
        _, cookie, state = self.start(m)
        with self.assertRaises(PermissionError):
            m.finish({"state": [state], "code": ["auth-code"]}, cookie)

    def test_expiry_audience_issuer_and_azp_are_verified(self):
        for overrides in (
            {"exp": int(time.time()) - 60},
            {"iat": int(time.time()) - 700},
            {"aud": "other-app"},
            {"iss": "https://evil.example/"},
            {"azp": "other-app"},
        ):
            with self.subTest(overrides=overrides):
                m = self.manager()
                _, cookie, state = self.start(m)
                self.claims = overrides
                with self.assertRaises((self.jwt.InvalidTokenError, ValueError)):
                    m.finish({"state": [state], "code": ["auth-code"]}, cookie)
        self.claims = {}

    def test_unsigned_or_wrong_key_token_is_never_identity(self):
        from cryptography.hazmat.primitives.asymmetric import rsa

        m = self.manager()
        _, cookie, state = self.start(m)
        original = m.request
        wrong = rsa.generate_private_key(public_exponent=65537, key_size=2048)

        def corrupt(url, form=None, bearer=None):
            value = original(url, form, bearer)
            if url == self.metadata["token_endpoint"]:
                claims = self.jwt.decode(
                    value["id_token"], options={"verify_signature": False}
                )
                value["id_token"] = self.jwt.encode(
                    claims, wrong, algorithm="RS256", headers={"kid": "fixture-key"}
                )
            return value

        m.request = corrupt
        with self.assertRaises(self.jwt.InvalidSignatureError):
            m.finish({"state": [state], "code": ["auth-code"]}, cookie)

    def test_pending_flow_expiry_capacity_and_duplicate_callback_keys(self):
        m = self.manager()
        _, cookie, state = self.start(m)
        m.pending[state]["expires"] = 0
        with self.assertRaises(ValueError):
            m.finish({"state": [state], "code": ["auth-code"]}, cookie)
        for _ in range(32):
            self.start(m)
        with self.assertRaisesRegex(ValueError, "capacity"):
            self.start(m)
        with self.assertRaises(ValueError):
            m.finish({"state": [state, state], "code": ["auth-code"]}, cookie)

    def test_discovery_cannot_redirect_credentials_to_another_origin(self):
        m = self.manager()
        self.metadata["token_endpoint"] = "https://evil.example/token"
        with self.assertRaises(ValueError):
            m.begin()
        self.assertFalse(any(form for _, form, _ in self.requests))

    def test_config_permissions_symlinks_and_explicit_subject_bounds(self):
        import json

        from adapters.local_ui_oidc import load_config

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "sso.json"
            p.write_text(json.dumps(self.config))
            p.chmod(0o600)
            self.assertEqual(load_config(p), self.config)
            p.chmod(0o644)
            with self.assertRaises(ValueError):
                load_config(p)
            p.chmod(0o600)
            q = Path(tmp) / "link"
            q.symlink_to(p)
            with self.assertRaises(OSError):
                load_config(q)
        for key, value in (
            ("allowed_subjects", []),
            ("issuer", "http://id.example/"),
            ("redirect_uri", "https://127.0.0.1:17840/evil"),
            ("session_seconds", True),
            ("management_groups", ["*"]),
            ("management_roles", ["admin\nrole"]),
            ("management_groups", ["same", "same"]),
            ("management_roles", ["x" * 257]),
            ("management_groups", ["g"] * 33),
        ):
            from adapters.local_ui_oidc import OIDC

            with self.subTest(key=key), self.assertRaises(ValueError):
                OIDC({**self.config, key: value}, request=self.exchange)

    def test_real_tls_callback_cookie_readonly_logout_and_replay(self):
        import http.cookiejar
        import json
        import ssl
        import subprocess
        import threading
        import urllib.error
        import urllib.request

        from adapters.local_ui import Viewer
        from adapters.local_ui_oidc import NoRedirect
        from tests.test_local_ui_dashboard import Source

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cert = root / "cert.pem"
            key = root / "key.pem"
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
            source = Source()
            v = Viewer(0, source, root / "code", cert=cert, key=key)
            m = self.manager()
            v.oidc = m
            thread = threading.Thread(target=v.serve_forever, daemon=True)
            thread.start()
            origin = "https://127.0.0.1:" + str(v.server_port)
            m.origin = origin
            m.config["redirect_uri"] = origin + "/auth/callback"
            jar = http.cookiejar.CookieJar()
            client = urllib.request.build_opener(
                urllib.request.ProxyHandler({}),
                NoRedirect(),
                urllib.request.HTTPSHandler(
                    context=ssl.create_default_context(cafile=str(cert))
                ),
                urllib.request.HTTPCookieProcessor(jar),
            )

            def call(path, body=None, headers=None):
                req = urllib.request.Request(
                    origin + path,
                    data=json.dumps(body).encode() if body is not None else None,
                    headers={
                        "Content-Type": "application/json",
                        "X-Palimpsest-UI": "1",
                        **(headers or {}),
                    },
                )
                try:
                    response = client.open(req, timeout=5)
                except urllib.error.HTTPError as e:
                    response = e
                with response:
                    return response.status, response.read(), dict(response.headers)

            try:
                status, raw, _ = call("/auth/config")
                self.assertEqual(status, 200, "viewer has no native SSO discovery")
                self.assertEqual(
                    json.loads(raw), {"sso": True, "login_url": "/auth/login"}
                )
                before = len(self.requests)
                self.assertEqual(
                    call("/auth/login", headers={"Sec-Fetch-Site": "cross-site"})[0],
                    403,
                )
                self.assertEqual(len(self.requests), before)
                status, _, headers = call("/auth/login")
                self.assertEqual(status, 302)
                q = parse_qs(urlsplit(headers["Location"]).query)
                self.current = {"nonce": q["nonce"][0]}
                self.assertIn("SameSite=Lax", headers["Set-Cookie"])
                self.assertIn("Secure", headers["Set-Cookie"])
                callback = (
                    "/auth/callback?state=" + q["state"][0] + "&code=fixture-code"
                )
                self.assertEqual(
                    call(callback, headers={"Origin": "https://id.example"})[0],
                    302,
                    "cross-origin IdP top-level navigation is allowed only at bound callback",
                )
                status, raw, _ = call("/api/overview", {})
                self.assertEqual(status, 200)
                self.assertNotIn(b"synthetic-opaque", raw)
                self.assertNotIn(b"fixture-only-not-production", raw)
                self.assertEqual(call("/api/settings-update", {"settings": {}})[0], 403)
                self.assertEqual(call(callback)[0], 401)
                self.assertEqual(call("/api/logout", {})[0], 200)
                self.assertEqual(call("/api/overview", {})[0], 401)
                self.assertFalse(v.admin_sessions)
                self.assertFalse(v.sessions)
            finally:
                v.shutdown()
                thread.join(3)
                v.server_close()

    def test_optional_fixed_transport_preserves_issuer_tls_name(self):
        from adapters.local_ui_oidc import OIDC

        config = {**self.config, "connect_ip": "192.0.2.200"}
        m = OIDC(config, request=self.exchange)
        self.assertEqual(m.connect_ip, "192.0.2.200")
        self.assertEqual(m.issuer.hostname, "id.example")
        for value in ("evil.example", "127.0.0.1:8000", "0.0.0.0", "224.1.2.3"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                OIDC({**config, "connect_ip": value}, request=self.exchange)

    def test_transport_deadline_refuses_slow_drip_tls_response(self):
        import http.server
        import os
        import ssl
        import subprocess
        import threading
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            cert = Path(tmp) / "cert.pem"
            key = Path(tmp) / "key.pem"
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
            done = threading.Event()

            class Drip(http.server.BaseHTTPRequestHandler):
                def log_message(self, *args):
                    pass

                def do_GET(self):
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", "64")
                    self.end_headers()
                    try:
                        for _ in range(64):
                            if done.wait(0.1):
                                break
                            self.wfile.write(b" ")
                            self.wfile.flush()
                    except (OSError, ssl.SSLError):
                        pass

            srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Drip)
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(cert, key)
            srv.socket = context.wrap_socket(srv.socket, server_side=True)
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            thread.start()
            try:
                from adapters.local_ui_oidc import OIDC

                with patch.dict(os.environ, {"SSL_CERT_FILE": str(cert)}):
                    m = OIDC(
                        {
                            **self.config,
                            "issuer": "https://127.0.0.1:" + str(srv.server_port) + "/",
                        }
                    )
                    start = time.monotonic()
                    with self.assertRaises((ValueError, TimeoutError, OSError)):
                        m.metadata()
                    self.assertLess(
                        time.monotonic() - start,
                        4.5,
                        "body inactivity timeout must not replace total exchange deadline",
                    )
            finally:
                done.set()
                srv.shutdown()
                srv.server_close()
                thread.join(3)
