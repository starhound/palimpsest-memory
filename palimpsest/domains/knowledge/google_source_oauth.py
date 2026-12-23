"""Owner-bound Google Drive OAuth; secrets remain outside Service dispatch/audits."""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import re
import secrets
import threading
import time
from urllib.parse import urlencode, urlsplit

from palimpsest.google_oauth_http import google_oauth_http
from .knowledge_accounts import AccountError, FileCredentialVault, KnowledgeAccounts

CALLBACK_PATH = "/auth/source/google/callback"
DRIVE_SCOPE = "https://www.googleapis.com/auth/drive.readonly"
TOKEN_URL = "https://oauth2.googleapis.com/token"


def validate_redirect_uri(uri):
    if not isinstance(uri, str) or len(uri) > 2048:
        raise AccountError("invalid Google callback URL")
    try:
        parsed = urlsplit(uri)
        host = parsed.hostname or ""
        port = parsed.port
    except ValueError:
        raise AccountError("invalid Google callback URL") from None
    if (
        parsed.scheme != "https"
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or parsed.path != CALLBACK_PATH
        or not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?", host)
        or "." not in host
        or len(host) > 253
        or port == 0
        or any(
            not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label)
            for label in host.split(".")
        )
    ):
        raise AccountError(
            "Google requires a dashboard HTTPS hostname and exact callback path"
        )
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return uri
    raise AccountError("Google requires a dashboard hostname rather than an IP address")


class GoogleSourceOAuth:
    def __init__(
        self, root, vault, on_connected, *, transport=None, clock=None,
        identity_lookup=None,
    ):
        self.apps = FileCredentialVault(root / "google-oauth-apps" / "credentials.json")
        self.vault = vault
        self.on_connected = on_connected
        self.transport = transport or google_oauth_http
        self.clock = clock or time.time
        self.identity_lookup = identity_lookup
        self.lock = threading.RLock()
        self.flows = {}
        self.refreshing = set()

    def _app(self, principal):
        owner = KnowledgeAccounts.owner_key(principal)
        found = [
            row
            for row in self.apps._load().values()
            if row.get("owner_key") == owner
            and row.get("provider") == "google_drive_app"
        ]
        if not found:
            return None
        try:
            return json.loads(max(found, key=lambda r: r["created_at"])["token"])
        except (ValueError, KeyError, TypeError):
            raise AccountError("Google OAuth configuration unavailable") from None

    def configure(self, principal, client_id, client_secret, redirect_uri):
        if not isinstance(client_id, str) or not re.fullmatch(
            r"[A-Za-z0-9_-]{1,180}\.apps\.googleusercontent\.com", client_id
        ):
            raise AccountError("invalid Google OAuth client ID")
        if (
            not isinstance(client_secret, str)
            or not 8 <= len(client_secret) <= 512
            or any(ord(c) < 33 or ord(c) == 127 for c in client_secret)
        ):
            raise AccountError("invalid Google OAuth client secret")
        validate_redirect_uri(redirect_uri)
        owner = KnowledgeAccounts.owner_key(principal)
        config = dict(
            client_id=client_id, client_secret=client_secret, redirect_uri=redirect_uri
        )
        with self.lock, self.apps._locked():
            if any(
                flow["owner"] == owner and flow["state"] == "exchanging"
                for flow in self.flows.values()
            ):
                raise AccountError(
                    "Google sign-in is finishing; wait before changing its configuration"
                )
            data = self.apps._load(create=True)
            data = {
                key: row for key, row in data.items() if row.get("owner_key") != owner
            }
            if len(data) >= 256:
                raise AccountError("Google OAuth application capacity reached")
            data["app:" + secrets.token_hex(24)] = {
                "owner_key": owner,
                "provider": "google_drive_app",
                "created_at": self.clock(),
                "token": json.dumps(config, separators=(",", ":")),
            }
            self.apps._save(data)
            self.flows = {
                key: flow for key, flow in self.flows.items() if flow["owner"] != owner
            }
        return self.status(principal)

    def status(self, principal):
        app = self._app(principal)
        return {
            "configured": bool(app),
            "authorization_method": "google-oauth2-pkce",
            "callback_path": CALLBACK_PATH,
            **(
                {"client_id": app["client_id"], "redirect_uri": app["redirect_uri"]}
                if app
                else {}
            ),
        }

    def begin(self, principal):
        app = self._app(principal)
        if not app:
            raise AccountError(
                "Set up a Google OAuth application before connecting Drive"
            )
        owner, now = KnowledgeAccounts.owner_key(principal), self.clock()
        with self.lock:
            if any(
                flow["owner"] == owner and flow["state"] == "exchanging"
                for flow in self.flows.values()
            ):
                raise AccountError("Google sign-in is finishing")
            self.flows = {
                key: flow
                for key, flow in self.flows.items()
                if flow["expires_at"] > now and flow["owner"] != owner
            }
            if len(self.flows) >= 128:
                raise AccountError("provider authorization capacity reached")
            ident = "google:" + secrets.token_urlsafe(32)
            verifier = secrets.token_urlsafe(48)
            state = secrets.token_urlsafe(32)
            self.flows[ident] = {
                "owner": owner,
                "principal": principal,
                "expires_at": now + 600,
                "deadline_monotonic": time.monotonic() + 600,
                "verifier": verifier,
                "state_token": state,
                "state": "pending",
                "app": app,
            }
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
            .rstrip(b"=")
            .decode()
        )
        uri = "https://accounts.google.com/o/oauth2/v2/auth?" + urlencode(
            {
                "client_id": app["client_id"],
                "redirect_uri": app["redirect_uri"],
                "response_type": "code",
                "scope": DRIVE_SCOPE,
                "access_type": "offline",
                "prompt": "consent",
                "state": state,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            }
        )
        return {
            "authorization_id": ident,
            "provider": "google_drive",
            "state": "pending",
            "authorization_uri": uri,
            "expires_in": 600,
            "authorization_expires_in_ms": 600_000,
            "scopes": [DRIVE_SCOPE],
        }

    def _flow(self, principal, ident):
        if not isinstance(ident, str) or len(ident) > 128:
            raise AccountError("provider authorization unavailable")
        flow = self.flows.get(ident)
        if not flow or flow["owner"] != KnowledgeAccounts.owner_key(principal):
            raise AccountError("provider authorization unavailable")
        if (
            flow["expires_at"] <= self.clock()
            or flow["deadline_monotonic"] <= time.monotonic()
        ):
            flow["state"] = "expired"
        return flow

    def poll(self, principal, ident):
        with self.lock:
            flow = self._flow(principal, ident)
            return {
                "authorization_id": ident,
                "provider": "google_drive",
                "state": flow["state"],
                **(
                    {
                        "authorization_expires_in_ms": max(
                            0,
                            int(min(
                                flow["expires_at"] - self.clock(),
                                flow["deadline_monotonic"] - time.monotonic(),
                            ) * 1000),
                        )
                    }
                    if flow["state"] == "pending"
                    else {}
                ),
                **(
                    {"account_id": flow["account_id"]} if flow.get("account_id") else {}
                ),
            }

    def _exchange(self, params):
        try:
            status, _, body = self.transport(
                "POST",
                TOKEN_URL,
                {"Content-Type": "application/x-www-form-urlencoded"},
                urlencode(params).encode(),
                16384,
            )
            if status != 200 or len(body) > 16384:
                raise ValueError()
            value = json.loads(body)
            if not isinstance(value, dict):
                raise ValueError()
            token = value.get("access_token")
            expiry = value.get("expires_in")
            if (
                not isinstance(token, str)
                or not token
                or not token.isascii()
                or len(token) > 4096
                or any(ord(c) < 33 or ord(c) == 127 for c in token)
                or type(expiry) is not int
                or not 1 <= expiry <= 86400
                or value.get("token_type", "Bearer").lower() != "bearer"
            ):
                raise ValueError()
            if "scope" in value and DRIVE_SCOPE not in str(value["scope"]).split():
                raise ValueError()
            refresh = value.get("refresh_token")
            if refresh is not None and (
                not isinstance(refresh, str)
                or not refresh.isascii()
                or not 1 <= len(refresh) <= 4096
                or any(ord(c) < 33 or ord(c) == 127 for c in refresh)
            ):
                raise ValueError()
            return value
        except Exception:
            raise AccountError(
                "Google authorization could not be completed; start a new sign-in"
            ) from None

    def complete(self, principal, ident, code, state):
        if (
            not isinstance(code, str)
            or not 1 <= len(code) <= 8192
            or not isinstance(state, str)
            or not 1 <= len(state) <= 256
        ):
            raise AccountError("invalid Google authorization callback")
        with self.lock:
            flow = self._flow(principal, ident)
            if flow["state"] != "pending" or not hmac.compare_digest(
                state, flow["state_token"]
            ):
                raise AccountError("Google authorization callback refused")
            if self._app(principal) != flow["app"]:
                raise AccountError(
                    "Google OAuth configuration changed; start a new sign-in"
                )
            flow["state"] = "exchanging"
            app = flow["app"]
        ref = None
        try:
            response = self._exchange(
                {
                    "client_id": app["client_id"],
                    "client_secret": app["client_secret"],
                    "redirect_uri": app["redirect_uri"],
                    "code": code,
                    "grant_type": "authorization_code",
                    "code_verifier": flow["verifier"],
                }
            )
            refresh = response.get("refresh_token")
            if (
                not isinstance(refresh, str)
                or not refresh.isascii()
                or not 1 <= len(refresh) <= 4096
                or any(ord(c) < 33 for c in refresh)
            ):
                raise AccountError(
                    "Google offline access was not granted; reconnect and approve access"
                )
            bundle = {
                "kind": "google-oauth2-token",
                "access_token": response["access_token"],
                "refresh_token": refresh,
                "expires_at": self.clock() + response["expires_in"],
                "client_id": app["client_id"],
            }
            provider_identity = None
            if self.identity_lookup is not None:
                try:
                    provider_identity = self.identity_lookup(
                        principal, response["access_token"]
                    )
                except Exception:
                    # Identity is a safety gate for source association, not a
                    # reason to claim an unverified label or widen consent.
                    provider_identity = None
            with self.lock:
                if (
                    self._flow(principal, ident) is not flow
                    or flow["state"] != "exchanging"
                ):
                    raise AccountError("Google authorization expired")
                ref = self.vault.store(
                    principal,
                    json.dumps(bundle, separators=(",", ":")),
                    {"provider": "google_drive"},
                )
                account_id = self.on_connected(
                    principal,
                    ref,
                    {
                        "provider": "google_drive",
                        "method": "google-oauth2-pkce",
                        "scopes": [DRIVE_SCOPE],
                        "provider_identity": provider_identity,
                    },
                )
                flow.update(state="connected", account_id=account_id)
            return self.poll(principal, ident)
        except Exception:
            if ref:
                self.vault.delete(ref, principal)
            with self.lock:
                flow["state"] = "failed"
            raise AccountError(
                "Google authorization failed; start a new sign-in"
            ) from None

    def resolve_access_token(self, ref, principal):
        raw = self.vault.resolve(ref, principal)
        if not raw:
            return None
        try:
            bundle = json.loads(raw)
        except ValueError:
            return raw  # Existing operator/GitHub plain-token profile.
        if not isinstance(bundle, dict) or bundle.get("kind") != "google-oauth2-token":
            return raw
        with self.lock:
            latest = self.vault.resolve(ref, principal)
            if not latest:
                return None
            bundle = json.loads(latest)
            app = self._app(principal)
            if not app or app["client_id"] != bundle.get("client_id"):
                raise AccountError("Google account requires reauthorization")
            if bundle["expires_at"] > self.clock() + 60:
                return bundle["access_token"]
            if ref in self.refreshing:
                raise AccountError(
                    "Google credential refresh is in progress; try again shortly"
                )
            self.refreshing.add(ref)
        try:
            # Never hold the shared owner/flow lock across provider I/O.
            value = self._exchange(
                {
                    "client_id": app["client_id"],
                    "client_secret": app["client_secret"],
                    "refresh_token": bundle["refresh_token"],
                    "grant_type": "refresh_token",
                }
            )
            bundle.update(
                access_token=value["access_token"],
                expires_at=self.clock() + value["expires_in"],
            )
            if value.get("refresh_token"):
                bundle["refresh_token"] = value["refresh_token"]
            with self.lock, self.vault._locked():
                data = self.vault._load()
                if (
                    not data.get(ref)
                    or data[ref]["owner_key"] != KnowledgeAccounts.owner_key(principal)
                    or data[ref]["token"] != latest
                    or self._app(principal) != app
                ):
                    raise AccountError(
                        "Google account changed during credential refresh"
                    )
                data[ref]["token"] = json.dumps(bundle, separators=(",", ":"))
                self.vault._save(data)
            return bundle["access_token"]
        finally:
            with self.lock:
                self.refreshing.discard(ref)
