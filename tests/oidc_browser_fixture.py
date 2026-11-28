"""Disposable signed TLS IdP+viewer fixture, deliberately synthetic identities."""

import base64
import hashlib
import http.server
import json
import os
import secrets
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit


def main():
    from adapters.global_http import APIHandler
    from adapters.global_http import ThreadingHTTPServer as EngineServer
    from adapters.local_ui import Backend, Viewer
    from palimpsest.service import Service
    from palimpsest.store import Store
    from tests.brain_browser_fixture import remember_verified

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
        runtime = {k: os.environ[k] for k in ("LD_LIBRARY_PATH",) if k in os.environ}
        with patch.dict(
            os.environ, {**runtime, "SSL_CERT_FILE": str(cert)}, clear=True
        ):
            run(
                root,
                cert,
                key,
                Store,
                Service,
                APIHandler,
                EngineServer,
                Viewer,
                Backend,
                remember_verified,
            )


def run(
    root,
    cert,
    key,
    Store,
    Service,
    APIHandler,
    EngineServer,
    Viewer,
    Backend,
    remember_verified,
):
    import jwt
    from cryptography.hazmat.primitives.asymmetric import rsa

    from adapters.local_ui_oidc import OIDC

    management = "--management" in sys.argv

    signing = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    codebook = {}
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)

    class IdP(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def send(self, value, status=200, location=None):
            raw = json.dumps(value).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            if location:
                self.send_header("Location", location)
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            path = urlsplit(self.path).path
            if path.endswith("/.well-known/openid-configuration"):
                return self.send(metadata)
            if path == "/jwks/":
                return self.send(
                    {
                        "keys": [
                            {
                                **jwt.algorithms.RSAAlgorithm.to_jwk(
                                    signing.public_key(), as_dict=True
                                ),
                                "kid": "fixture",
                                "alg": "RS256",
                                "use": "sig",
                            }
                        ]
                    }
                )
            if path == "/authorize/":
                q = parse_qs(urlsplit(self.path).query)
                assert q["code_challenge_method"] == ["S256"] and q["client_id"] == [
                    "fixture-app"
                ]
                code = secrets.token_urlsafe(24)
                codebook[code] = q
                return self.send(
                    {},
                    302,
                    q["redirect_uri"][0]
                    + "?"
                    + urlencode({"code": code, "state": q["state"][0]}),
                )
            if (
                path == "/userinfo/"
                and self.headers.get("Authorization") == "Bearer synthetic-opaque"
            ):
                return self.send(
                    {
                        "sub": "fixture-user",
                        "preferred_username": "synthetic-operator",
                        **({"groups": ["Synthetic admins"]} if management else {}),
                    }
                )
            return self.send({}, 404)

        def do_POST(self):
            q = parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
            flow = codebook.pop(q.get("code", [""])[0], None)
            if not flow or q.get("client_secret") != ["synthetic-client-secret"]:
                return self.send({}, 401)
            challenge = (
                base64.urlsafe_b64encode(
                    hashlib.sha256(q["code_verifier"][0].encode()).digest()
                )
                .decode()
                .rstrip("=")
            )
            if (
                flow["code_challenge"] != [challenge]
                or q.get("redirect_uri") != flow["redirect_uri"]
            ):
                return self.send({}, 401)
            claims = {
                "iss": issuer,
                "aud": "fixture-app",
                "sub": "fixture-user",
                "nonce": flow["nonce"][0],
                "iat": int(time.time()),
                "exp": int(time.time()) + 300,
            }
            return self.send(
                {
                    "token_type": "Bearer",
                    "access_token": "synthetic-opaque",
                    "id_token": jwt.encode(
                        claims, signing, algorithm="RS256", headers={"kid": "fixture"}
                    ),
                }
            )

    provider = http.server.ThreadingHTTPServer(("127.0.0.1", 0), IdP)
    provider.socket = context.wrap_socket(provider.socket, server_side=True)
    issuer = "https://127.0.0.1:" + str(provider.server_port) + "/"
    metadata = {
        "issuer": issuer,
        "authorization_endpoint": issuer + "authorize/",
        "token_endpoint": issuer + "token/",
        "userinfo_endpoint": issuer + "userinfo/",
        "jwks_uri": issuer + "jwks/",
        "code_challenge_methods_supported": ["S256"],
    }
    store = Store(root / "memory.db", namespace="fixture", workspace="fixture")
    service = Service(store, require_principal=True)
    service.security.provision(
        "fixture", "fixture", "fixture", "read-write", token="synthetic-agent"
    )
    if management:
        service.security.provision(
            "fixture-admin", "fixture", "fixture", "admin", token="synthetic-admin"
        )
    remember_verified(
        store, "Cobalt SSO browser evidence.", "fixture", entities=["Cobalt"]
    )
    backend = EngineServer(
        ("127.0.0.1", 0),
        type(
            "OIDCFixtureAPI",
            (APIHandler,),
            {"service": service, "security": service.security},
        ),
    )
    viewer = Viewer(
        0,
        Backend("http://127.0.0.1:" + str(backend.server_port), "synthetic-agent"),
        root / "code",
        cert=cert,
        key=key,
        admin_backend=(
            Backend("http://127.0.0.1:" + str(backend.server_port), "synthetic-admin")
            if management
            else None
        ),
        admin_code_file=root / "management-code" if management else None,
    )
    origin = "https://127.0.0.1:" + str(viewer.server_port)
    viewer.oidc = OIDC(
        {
            "issuer": issuer,
            "client_id": "fixture-app",
            "client_secret": "synthetic-client-secret",
            "redirect_uri": origin + "/auth/callback",
            "allowed_subjects": ["fixture-user"],
            "session_seconds": 28800,
            **({"management_groups": ["Synthetic admins"]} if management else {}),
        }
    )
    original_finish = viewer.oidc.finish

    def fixture_finish(*args, **kwargs):
        try:
            return original_finish(*args, **kwargs)
        except Exception as exc:
            print(
                "SYNTHETIC_OIDC_FAILURE " + type(exc).__name__ + ": " + str(exc)[:200],
                file=sys.stderr,
                flush=True,
            )
            raise

    viewer.oidc.finish = fixture_finish
    threads = []
    try:
        for srv in (provider, backend, viewer):
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            thread.start()
            threads.append(thread)
        print(json.dumps({"origin": origin, "issuer": issuer}), flush=True)
        for line in sys.stdin:
            if line.strip() == "stop":
                break
    finally:
        for srv in (viewer, backend, provider):
            srv.shutdown()
            srv.server_close()
        for thread in threads:
            thread.join(3)


if __name__ == "__main__":
    main()
