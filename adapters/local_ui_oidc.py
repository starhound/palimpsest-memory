"""Optional code+PKCE OIDC login. No trusted proxy headers or browser tokens."""

from __future__ import annotations

import base64
import hashlib
import hmac
import http.client
import ipaddress
import json
import math
import os
import re
import secrets
import socket
import ssl
import stat
import threading
import time
import unicodedata
import urllib.request
from urllib.parse import urlencode, urlsplit

LIMIT = 65536
PENDING_TOTAL = 32
PENDING_PER_CLIENT = 8


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def https_url(value):
    if (
        not isinstance(value, str)
        or not 1 <= len(value) <= 2048
        or any(ord(c) < 33 or ord(c) > 126 for c in value)
    ):
        raise ValueError("invalid SSO URL")
    p = urlsplit(value)
    if (
        p.scheme != "https"
        or not p.hostname
        or p.username
        or p.password
        or p.query
        or p.fragment
        or p.port == 0
    ):
        raise ValueError("explicit HTTPS SSO URL required")
    return p


def load_config(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        s = os.fstat(fd)
        if (
            not stat.S_ISREG(s.st_mode)
            or s.st_uid != os.getuid()
            or s.st_nlink != 1
            or stat.S_IMODE(s.st_mode) != 0o600
            or s.st_size > 16384
        ):
            raise ValueError("SSO configuration requires an owned regular0600 file")
        with os.fdopen(fd, "r", closefd=False) as f:
            raw = f.read(16385)
        return json.loads(raw)
    finally:
        os.close(fd)


class OIDC:
    def __init__(self, config, *, request=None):
        import jwt

        self.jwt = jwt
        expected = {
            "issuer",
            "client_id",
            "client_secret",
            "redirect_uri",
            "allowed_subjects",
            "session_seconds",
        }
        if (
            not isinstance(config, dict)
            or not expected <= set(config)
            or set(config) - expected - {"connect_ip", "management_groups", "management_roles"}
        ):
            raise ValueError("invalid SSO configuration")
        self.config = dict(config)
        for field in ("management_groups", "management_roles"):
            values = config.get(field, [])
            if (
                not isinstance(values, list)
                or len(values) > 32
                or any(
                    not _valid_management_value(value, allow_wildcard=False)
                    for value in values
                )
                or len(set(values)) != len(values)
            ):
                raise ValueError(f"invalid SSO {field} mapping")
        self.connect_ip = config.get("connect_ip")
        if self.connect_ip is not None:
            ip = ipaddress.ip_address(self.connect_ip)
            if ip.version != 4 or ip.is_unspecified or ip.is_multicast:
                raise ValueError("invalid SSO connection address")
        self.issuer = https_url(config["issuer"])
        redirect = https_url(config["redirect_uri"])
        if not config["issuer"].endswith("/") or redirect.path != "/auth/callback":
            raise ValueError("invalid issuer/callback")
        for field in ("client_id", "client_secret"):
            v = config[field]
            if (
                not isinstance(v, str)
                or not 1 <= len(v) <= 4096
                or any(ord(c) < 33 or ord(c) > 126 for c in v)
            ):
                raise ValueError("invalid SSO credential")
        subjects = config["allowed_subjects"]
        if (
            not isinstance(subjects, list)
            or not 1 <= len(subjects) <= 32
            or any(
                not isinstance(s, str)
                or not 1 <= len(s) <= 256
                or any(ord(c) < 32 for c in s)
                for s in subjects
            )
        ):
            raise ValueError("explicit SSO subject allowlist required")
        if (
            type(config["session_seconds"]) is not int
            or not 300 <= config["session_seconds"] <= 28800
        ):
            raise ValueError("SSO sessions must last300..28800seconds")
        self.origin = f"{redirect.scheme}://{redirect.netloc}"
        self.lock = threading.Lock()
        self.pending = {}
        self.request = request or self._request

    def _request(self, url, form=None, bearer=None):
        self._endpoint(url)
        headers = {"Accept": "application/json"}
        if bearer:
            if (
                not isinstance(bearer, str)
                or not 1 <= len(bearer) <= 8192
                or any(ord(c) < 33 or ord(c) > 126 for c in bearer)
            ):
                raise ValueError("invalid SSO token")
            headers["Authorization"] = "Bearer " + bearer
        data = None
        if form is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
            data = urlencode(form).encode()
        p = urlsplit(url)
        deadline = time.monotonic() + 3
        conn = http.client.HTTPSConnection(
            p.hostname, p.port or 443, timeout=3, context=ssl.create_default_context()
        )
        if self.connect_ip:
            # Change TCP destination only. HTTPSConnection still wraps with the
            # issuer hostname as SNI and verifies its ordinary trusted TLS cert.
            address = self.connect_ip
            conn._create_connection = (
                lambda _target, timeout, source_address=None: socket.create_connection(
                    (address, p.port or 443), timeout, source_address
                )
            )
        timer = None
        try:
            conn.connect()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("SSO transport deadline")
            sock = conn.sock

            def expire():
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

            timer = threading.Timer(remaining, expire)
            timer.daemon = True
            timer.start()
            conn.request(
                "POST" if data is not None else "GET",
                p.path or "/",
                body=data,
                headers=headers,
            )
            response = conn.getresponse()
            if (
                response.status != 200
                or response.headers.get_content_type() != "application/json"
            ):
                raise ValueError("SSO transport refused")
            raw = bytearray()
            while True:
                if time.monotonic() >= deadline:
                    raise TimeoutError("SSO transport deadline")
                block = response.read1(min(8192, LIMIT + 1 - len(raw)))
                if not block:
                    break
                raw.extend(block)
                if len(raw) > LIMIT:
                    raise ValueError("SSO response budget")
            if time.monotonic() >= deadline:
                raise TimeoutError("SSO transport deadline")
        finally:
            if timer:
                timer.cancel()
            conn.close()
        if len(raw) > LIMIT:
            raise ValueError("SSO response budget")
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise ValueError("invalid SSO response")
        return value

    def _endpoint(self, url):
        p = https_url(url)
        if (p.hostname, p.port or 443) != (
            self.issuer.hostname,
            self.issuer.port or 443,
        ):
            raise ValueError("SSO endpoint must share pinned issuer origin")

    def metadata(self):
        d = self.request(self.config["issuer"] + ".well-known/openid-configuration")
        if not isinstance(d, dict) or d.get("issuer") != self.config["issuer"]:
            raise ValueError("SSO issuer mismatch")
        for key in (
            "authorization_endpoint",
            "token_endpoint",
            "userinfo_endpoint",
            "jwks_uri",
        ):
            self._endpoint(d.get(key))
        if "S256" not in d.get("code_challenge_methods_supported", []):
            raise ValueError("SSO PKCE S256 required")
        return d

    def begin(self, *, client_key=None):
        d = self.metadata()
        cookie = secrets.token_urlsafe(32)
        state = secrets.token_urlsafe(32)
        nonce = secrets.token_urlsafe(32)
        verifier = secrets.token_urlsafe(48)
        with self.lock:
            now = time.monotonic()
            self.pending = {
                k: v for k, v in self.pending.items() if v["expires"] > now
            }
            if client_key is not None:
                if not isinstance(client_key, str) or not 1 <= len(client_key) <= 64:
                    raise ValueError("invalid SSO client identity")
                owned = sum(
                    1 for v in self.pending.values() if v.get("client") == client_key
                )
                if owned >= PENDING_PER_CLIENT:
                    raise ValueError("SSO login capacity reached")
            if len(self.pending) >= PENDING_TOTAL:
                if client_key is None:
                    # Legacy direct callers keep the explicit capacity refusal.
                    raise ValueError("SSO login capacity reached")
                # The HTTP path always supplies a client key. Evicting the
                # oldest flow keeps one shared pool from denying every new
                # legitimate browser; total state stays bounded.
                self.pending.pop(next(iter(self.pending)), None)
            self.pending[state] = {
                "cookie": hashlib.sha256(cookie.encode()).hexdigest(),
                "client": client_key,
                "nonce": nonce,
                "verifier": verifier,
                "expires": time.monotonic() + 300,
                "metadata": d,
            }
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
            .decode()
            .rstrip("=")
        )
        return d["authorization_endpoint"] + "?" + urlencode(
            {
                "response_type": "code",
                "client_id": self.config["client_id"],
                "redirect_uri": self.config["redirect_uri"],
                "scope": "openid profile",
                "state": state,
                "nonce": nonce,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            }
        ), cookie

    def finish(self, query, cookie):
        if (
            not isinstance(query, dict)
            or set(query) - {"state", "code", "iss", "session_state"}
            or not {"state", "code"} <= set(query)
        ):
            raise ValueError("invalid SSO callback")
        if any(
            not isinstance(v, list)
            or len(v) != 1
            or not isinstance(v[0], str)
            or not 1 <= len(v[0]) <= 4096
            for v in query.values()
        ):
            raise ValueError("invalid SSO callback")
        if "iss" in query and query["iss"] != [self.config["issuer"]]:
            raise ValueError("callback issuer mismatch")
        state = query["state"][0]
        if (
            not re.fullmatch(r"[A-Za-z0-9_-]{43}", state)
            or not isinstance(cookie, str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{43}", cookie)
        ):
            raise ValueError("invalid SSO state")
        with self.lock:
            pending = self.pending.get(state)
            if (
                not pending
                or pending["expires"] <= time.monotonic()
                or not hmac.compare_digest(
                    pending["cookie"], hashlib.sha256(cookie.encode()).hexdigest()
                )
            ):
                raise ValueError("expired or mismatched SSO state")
            del self.pending[
                state
            ]  # Consume before network calls, never retry exchange.
        d = pending["metadata"]
        tokens = self.request(
            d["token_endpoint"],
            form={
                "grant_type": "authorization_code",
                "code": query["code"][0],
                "client_id": self.config["client_id"],
                "client_secret": self.config["client_secret"],
                "redirect_uri": self.config["redirect_uri"],
                "code_verifier": pending["verifier"],
            },
        )
        if (
            not isinstance(tokens, dict)
            or tokens.get("token_type", "").lower() != "bearer"
        ):
            raise ValueError("invalid SSO grant")
        encoded = tokens.get("id_token")
        if not isinstance(encoded, str) or not 1 <= len(encoded) <= 16384:
            raise ValueError("invalid identity token")
        header = self.jwt.get_unverified_header(encoded)
        if (
            header.get("alg") != "RS256"
            or not isinstance(header.get("kid"), str)
            or len(header["kid"]) > 256
        ):
            raise ValueError("unsupported identity signature")
        keys = self.request(d["jwks_uri"]).get("keys")
        if not isinstance(keys, list) or not 1 <= len(keys) <= 16:
            raise ValueError("invalid SSO signing keys")
        matches = [
            k
            for k in keys
            if isinstance(k, dict)
            and k.get("kid") == header["kid"]
            and k.get("kty") == "RSA"
            and k.get("use", "sig") == "sig"
            and k.get("alg", "RS256") == "RS256"
        ]
        if len(matches) != 1:
            raise ValueError("SSO signing key unavailable")
        if (
            not isinstance(matches[0].get("n"), str)
            or len(matches[0]["n"]) > 1400
            or not isinstance(matches[0].get("e"), str)
            or len(matches[0]["e"]) > 16
        ):
            raise ValueError("invalid RSA signing key")
        key = self.jwt.PyJWK.from_dict(matches[0], algorithm="RS256").key
        if not 2048 <= key.key_size <= 8192:
            raise ValueError("unsupported RSA key size")
        claims = self.jwt.decode(
            encoded,
            key,
            algorithms=["RS256"],
            audience=self.config["client_id"],
            issuer=self.config["issuer"],
            leeway=15,
            options={"require": ["iss", "aud", "sub", "exp", "iat", "nonce"]},
        )
        now = time.time()
        if (
            any(
                type(claims.get(k)) not in (int, float) or not math.isfinite(claims[k])
                for k in ("iat", "exp")
            )
            or now - claims["iat"] > 600
            or claims["exp"] - claims["iat"] > 86400
        ):
            raise ValueError("stale SSO identity")
        aud = claims["aud"]
        if (
            (isinstance(aud, list) and len(aud) != 1) or "azp" in claims
        ) and claims.get("azp") != self.config["client_id"]:
            raise ValueError("SSO authorized party mismatch")
        if not isinstance(claims["nonce"], str) or not hmac.compare_digest(
            claims["nonce"], pending["nonce"]
        ):
            raise ValueError("SSO nonce mismatch")
        if claims["sub"] not in self.config["allowed_subjects"]:
            raise PermissionError("SSO subject refused")
        access = tokens.get("access_token")
        if (
            not isinstance(access, str)
            or not 1 <= len(access) <= 8192
            or any(ord(c) < 33 or ord(c) > 126 for c in access)
        ):
            raise ValueError("invalid SSO access token")
        if "at_hash" in claims:
            if not isinstance(access, str):
                raise ValueError("invalid access token binding")
            digest = (
                base64.urlsafe_b64encode(hashlib.sha256(access.encode()).digest()[:16])
                .decode()
                .rstrip("=")
            )
            if not isinstance(claims["at_hash"], str) or not hmac.compare_digest(
                claims["at_hash"], digest
            ):
                raise ValueError("access token binding mismatch")
        user = self.request(d["userinfo_endpoint"], bearer=access)
        if not isinstance(user, dict) or user.get("sub") != claims["sub"]:
            raise ValueError("SSO user identity mismatch")
        result = {
            "subject": claims["sub"],
            "session_seconds": self.config["session_seconds"],
        }
        if self.config.get("management_groups") or self.config.get("management_roles"):
            result["management_authorized"] = (
                _matches_management_claim(self.config, user, claims, "groups")
                or _matches_management_claim(self.config, user, claims, "roles")
            )
        return result


def _matches_management_claim(config, userinfo, claims, claim_name):
    configured = config.get("management_" + claim_name, [])
    if not configured:
        return False
    # Userinfo is fetched over the pinned issuer TLS connection and its subject
    # is checked above. A present empty or malformed claim is authoritative and
    # must not fall back to potentially stale ID-token claims.
    source = userinfo if claim_name in userinfo else claims
    values = source.get(claim_name)
    if (
        not isinstance(values, list)
        or len(values) > 32
        or any(
            not _valid_management_value(value)
            for value in values
        )
    ):
        return False
    return any(value in configured for value in values)


def _valid_management_value(value, *, allow_wildcard=True):
    return bool(
        isinstance(value, str)
        and 1 <= len(value) <= 256
        and (allow_wildcard or "*" not in value)
        and all(unicodedata.category(char) != "Cc" for char in value)
    )
