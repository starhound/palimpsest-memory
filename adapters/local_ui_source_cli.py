"""One-use, browser-owned pairing for an official local CLI OAuth helper."""

import hashlib
import hmac
import re
import secrets
import shlex
import threading
import time
from urllib.parse import urlsplit

PATH = "/api/source-cli-pairing"
DOWNLOAD_PATH = "/source-connect-helper.py"
SCOPES = {
    "google_drive": ("https://www.googleapis.com/auth/drive.readonly",),
    "onedrive": ("Files.Read", "offline_access"),
}


class PairingRefused(ValueError):
    """No credential or nonce is included in the public error."""


class Pairings:
    def __init__(self, clock=time.monotonic, capacity=128):
        self.clock = clock
        self.capacity = capacity
        self.lock = threading.Lock()
        self.flows = {}

    def _prune(self):
        now = self.clock()
        self.flows = {
            key: flow for key, flow in self.flows.items() if flow["deadline"] > now
        }

    def begin(self, *, session_key, origin, authorization_id, provider, scopes):
        parsed = urlsplit(origin)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path
            or parsed.query
            or parsed.fragment
            or provider not in SCOPES
            or not isinstance(scopes, list)
            or set(scopes) != set(SCOPES[provider])
            or not isinstance(authorization_id, str)
            or not re.fullmatch(r"auth:[0-9a-f]{32}", authorization_id)
        ):
            raise PairingRefused("unsupported local authorization method")
        with self.lock:
            self._prune()
            # A fresh user action supersedes the previous unredeemed pairing.
            self.flows = {
                key: flow
                for key, flow in self.flows.items()
                if flow["session_key"] != session_key
            }
            if len(self.flows) >= self.capacity:
                raise PairingRefused("source connection capacity reached")
            ident, code = secrets.token_hex(16), secrets.token_urlsafe(32)
            self.flows[ident] = {
                "code_hash": hashlib.sha256(code.encode()).digest(),
                "session_key": session_key,
                "origin": origin,
                "authorization_id": authorization_id,
                "provider": provider,
                "scopes": list(SCOPES[provider]),
                "deadline": self.clock() + 600,
                "claimed": False,
            }
        return {
            "pairing_id": ident,
            "pairing_code": code,
            "pairing_expires_in": 600,
            "helper_command": shlex.join(
                [
                    "python",
                    "-m",
                    "palimpsest.source_connect_cli",
                    "--dashboard",
                    origin,
                    "--pairing-id",
                    ident,
                ]
            ),
            "helper_download_url": DOWNLOAD_PATH,
            "standalone_helper_command": shlex.join(
                [
                    "python",
                    "palimpsest-source-connect.py",
                    "--dashboard",
                    origin,
                    "--pairing-id",
                    ident,
                ]
            ),
        }

    def lookup(self, ident, code, *, claim=False):
        if (
            not isinstance(ident, str)
            or not re.fullmatch(r"[0-9a-f]{32}", ident)
            or not isinstance(code, str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{43}", code)
        ):
            raise PairingRefused("source pairing unavailable")
        with self.lock:
            self._prune()
            flow = self.flows.get(ident)
            if (
                not flow
                or flow["claimed"]
                or not hmac.compare_digest(
                    flow["code_hash"], hashlib.sha256(code.encode()).digest()
                )
            ):
                raise PairingRefused("source pairing unavailable")
            if claim:
                flow["claimed"] = True
            return dict(flow)


def bind(handler, result, session_key):
    from .local_ui_source_auth import _manager, metadata

    if not handler.server.tls or not _manager(handler, session_key):
        raise PairingRefused("source management requires an HTTPS admin session")
    fields = handler.server.source_cli_pairings.begin(
        session_key=session_key,
        origin=metadata(handler)["dashboard_origin"],
        authorization_id=result.get("authorization_id"),
        provider=result.get("provider"),
        scopes=result.get("scopes"),
    )
    return dict(result, **fields)


def download(handler):
    """Return the standalone stdlib-only helper, never configuration or tokens."""
    from pathlib import Path

    from palimpsest import source_connect_cli

    from .local_ui_source_auth import _manager, _session_key

    if not handler.authorized() or not _manager(handler, _session_key(handler)):
        return handler.send(403, {"error": "source management session required"})
    raw = Path(source_connect_cli.__file__).read_bytes()
    handler.send_response(200)
    handler.send_header("Content-Type", "text/x-python; charset=utf-8")
    handler.send_header(
        "Content-Disposition", 'attachment; filename="palimpsest-source-connect.py"'
    )
    handler.send_header("Content-Length", str(len(raw)))
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.send_header("Content-Security-Policy", "default-src 'none'; sandbox")
    handler.end_headers()
    handler.wfile.write(raw)


def handle(handler):
    """Only this exact, bounded route accepts a pairing instead of a cookie."""
    from .http_admission import BodyReadTimeout, DispatchOverloaded
    from .local_ui_source_auth import _manager, read_secret_body, request_origin

    if not handler.server.tls:
        handler.close_connection = True
        return handler.send(403, {"error": "source pairing requires HTTPS"})
    try:
        body = read_secret_body(handler, require_manager=False)
        action = body.get("action")
        fields = {"action", "pairing_id", "code"}
        if action == "complete":
            fields.add("credential_json")
        elif action != "describe":
            raise PairingRefused("invalid source pairing request")
        if set(body) != fields:
            raise PairingRefused("invalid source pairing request")
        registry = handler.server.source_cli_pairings
        flow = registry.lookup(body["pairing_id"], body["code"])
        if flow["origin"] != request_origin(handler) or not _manager(
            handler, flow["session_key"]
        ):
            raise PairingRefused("source pairing unavailable")
        if action == "describe":
            return handler.send(
                200,
                {
                    "provider": flow["provider"],
                    "scopes": flow["scopes"],
                    "expires_in": max(0, int(flow["deadline"] - registry.clock())),
                },
            )
        credential = body["credential_json"]
        if (
            not isinstance(credential, str)
            or not 0 < len(credential.encode("utf-8")) <= 8192
        ):
            raise PairingRefused("invalid source authorization response")
        if not handler.server.slots.acquire(blocking=False):
            raise DispatchOverloaded()
        try:
            flow = registry.lookup(body["pairing_id"], body["code"], claim=True)
            result = handler.server.admin_backend.source_secret(
                "/v1/source-authorization-complete",
                {
                    "authorization_id": flow["authorization_id"],
                    "credential_json": credential,
                },
            )
            if (
                not _manager(handler, flow["session_key"])
                or not isinstance(result, dict)
                or result.get("state") != "connected"
                or not isinstance(result.get("account_id"), str)
            ):
                raise PairingRefused("source authorization was not confirmed")
            return handler.send(
                200, {"state": "connected", "account_id": result["account_id"]}
            )
        finally:
            handler.server.slots.release()
    except BodyReadTimeout:
        handler.close_connection = True
        return handler.send(408, {"error": "source pairing body deadline exceeded"})
    except DispatchOverloaded:
        handler.close_connection = True
        return handler.send(503, {"error": "viewer busy"})
    except Exception:
        handler.close_connection = True
        return handler.send(
            400, {"error": "Source connection was not confirmed; start a new sign-in."}
        )
