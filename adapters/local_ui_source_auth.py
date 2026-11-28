"""Browser-bound provider setup and cross-site OAuth return handling."""

import hashlib
import hmac
import json
import secrets
import time
from http.cookies import SimpleCookie
from urllib.parse import parse_qs, urlsplit

CALLBACK_PATH = "/auth/source/google/callback"
UI_SECRET_PATHS = {
    "/api/source-oauth-configure": "/v1/source-oauth-configure",
    "/api/source-authorization-complete": "/v1/source-authorization-complete",
}


def request_origin(handler):
    return ("https://" if handler.server.tls else "http://") + handler.headers.get(
        "Host", ""
    )


def _session_key(handler):
    jar = SimpleCookie(handler.headers.get("Cookie", ""))
    sid = jar["pm_session"].value if "pm_session" in jar else ""
    return hashlib.sha256(sid.encode()).hexdigest()


def _manager(handler, key):
    now = time.monotonic()
    with handler.server.lock:
        return bool(
            handler.server.admin_backend
            and handler.server.sessions.get(key, 0) > now
            and handler.server.admin_sessions.get(key, 0) > now
        )


def metadata(handler):
    origin = getattr(handler.server, "public_origin", None) or request_origin(handler)
    oidc = (
        getattr(handler.server, "public_oidc", None)
        if getattr(handler.server, "public_origin", None) == request_origin(handler)
        else getattr(handler.server, "oidc", None)
    )
    config = getattr(oidc, "config", {})
    sso_management = bool(
        getattr(handler.server, "admin_backend", None)
        and (config.get("management_groups") or config.get("management_roles"))
    )
    return {
        "dashboard_origin": origin,
        "google_oauth_redirect_uri": origin + CALLBACK_PATH,
        "management_authentication": (
            "sso"
            if sso_management
            else "local_code"
            if getattr(handler.server, "admin_backend", None)
            else "unavailable"
        ),
        **({"management_login_url": "/auth/login"} if sso_management else {}),
    }


def read_secret_body(handler, *, require_manager=True):
    """Admit authenticated management before reading a bounded, timed body."""
    from adapters.http_admission import BodyReadTimeout, DispatchOverloaded

    if require_manager and (
        not handler.authorized() or not _manager(handler, _session_key(handler))
    ):
        raise PermissionError()
    lengths = handler.headers.get_all("Content-Length", [])
    if (
        len(lengths) != 1
        or handler.headers.get_all("Transfer-Encoding")
        or not lengths[0].isascii()
        or not lengths[0].isdecimal()
        or len(lengths[0]) > 8
        or not 0 < int(lengths[0]) <= 16384
        or handler.headers.get_content_type() != "application/json"
    ):
        raise ValueError()
    if not handler.server.slots.acquire(blocking=False):
        raise DispatchOverloaded()
    previous = handler.connection.gettimeout()
    deadline = time.monotonic() + getattr(handler.server, "source_body_timeout", 5.0)
    remaining_bytes, raw = int(lengths[0]), bytearray()
    try:
        while remaining_bytes:
            remaining_time = deadline - time.monotonic()
            if remaining_time <= 0:
                raise BodyReadTimeout()
            handler.connection.settimeout(remaining_time)
            try:
                chunk = handler.rfile.read1(remaining_bytes)
            except TimeoutError:
                raise BodyReadTimeout() from None
            if not chunk or time.monotonic() > deadline:
                raise BodyReadTimeout()
            raw.extend(chunk)
            remaining_bytes -= len(chunk)
        body = json.loads(raw)
        if not isinstance(body, dict):
            raise ValueError()
        return body
    finally:
        handler.connection.settimeout(previous)
        handler.server.slots.release()


def dispatch(handler, body):
    key = _session_key(handler)
    if not _manager(handler, key):
        return handler.send(
            403, {"error": "Unlock source management before configuring a provider."}
        )
    if not handler.server.tls:
        return handler.send(403, {"error": "Provider authorization requires HTTPS."})
    if (
        handler.path == "/api/source-oauth-configure"
        and body.get("provider") == "google_drive"
        and body.get("redirect_uri") != metadata(handler)["google_oauth_redirect_uri"]
    ):
        return handler.send(
            400, {"error": "Use the exact callback URL shown in this dashboard."}
        )
    if not handler.server.slots.acquire(blocking=False):
        return handler.send(503, {"error": "viewer busy"})
    try:
        result = handler.server.admin_backend.source_secret(
            UI_SECRET_PATHS[handler.path], body
        )
        if not _manager(handler, key):
            return handler.send(
                403,
                {"error": "management session expired; reload current provider state"},
            )
        return handler.send(200, result)
    except Exception:
        return handler.send(
            400,
            {
                "error": "Provider authorization was not confirmed. Review the setup and start a new sign-in."
            },
        )
    finally:
        handler.server.slots.release()


def bind_google_flow(handler, result, session_key):
    """Only the browser that began this flow can redeem its cross-site return."""
    uri = urlsplit(result.get("authorization_uri", ""))
    params = parse_qs(uri.query, strict_parsing=True)
    if (
        uri.scheme != "https"
        or uri.netloc != "accounts.google.com"
        or len(params.get("state", [])) != 1
        or len(params.get("redirect_uri", [])) != 1
    ):
        raise ValueError("invalid provider authorization")
    redirect = urlsplit(params["redirect_uri"][0])
    if request_origin(handler) != redirect.scheme + "://" + redirect.netloc:
        raise ValueError("Open the named dashboard before signing in to Google")
    cookie = secrets.token_urlsafe(32)
    with handler.server.lock:
        now = time.monotonic()
        flows = handler.server.source_oauth_flows
        for key, flow in list(flows.items()):
            if flow["expires"] <= now or flow["session_key"] == session_key:
                del flows[key]
        if len(flows) >= 128:
            raise ValueError("provider authorization capacity reached")
        flows[hashlib.sha256(cookie.encode()).hexdigest()] = {
            "session_key": session_key,
            "expires": now + 600,
            "state_hash": hashlib.sha256(params["state"][0].encode()).hexdigest(),
            "authorization_id": result["authorization_id"],
            "origin": request_origin(handler),
        }
    return {
        "Set-Cookie": "pm_source_oauth="
        + cookie
        + "; HttpOnly; SameSite=Lax; Secure; Path=/auth/source; Max-Age=600"
    }


def callback(handler):
    cleared = {
        "Set-Cookie": "pm_source_oauth=; HttpOnly; SameSite=Lax; Secure; Path=/auth/source; Max-Age=0"
    }
    failed = b'<!doctype html><html lang="en"><meta charset="utf-8"><title>Google authorization</title><h1>Google sign-in was not completed.</h1><p>Return to Integrations and start a new sign-in.</p></html>'
    try:
        if len(handler.path) > 12288 or not handler.server.tls:
            raise ValueError()
        params = parse_qs(
            urlsplit(handler.path).query,
            keep_blank_values=True,
            strict_parsing=True,
            max_num_fields=12,
        )
        if (
            len(params.get("state", [])) != 1
            or len(params.get("code", [])) != 1
            or "error" in params
        ):
            raise ValueError()
        jar = SimpleCookie(handler.headers.get("Cookie", ""))
        cookie = jar["pm_source_oauth"].value if "pm_source_oauth" in jar else ""
        with handler.server.lock:
            flow = handler.server.source_oauth_flows.get(
                hashlib.sha256(cookie.encode()).hexdigest()
            )
        if (
            not flow
            or flow["expires"] <= time.monotonic()
            or not _manager(handler, flow["session_key"])
            or request_origin(handler) != flow["origin"]
            or not hmac.compare_digest(
                hashlib.sha256(params["state"][0].encode()).hexdigest(),
                flow["state_hash"],
            )
        ):
            raise ValueError()
        if not handler.server.slots.acquire(blocking=False):
            return handler.send(503, failed)
        try:
            with handler.server.lock:
                # One-use browser redemption also fences simultaneous callbacks.
                if (
                    handler.server.source_oauth_flows.pop(
                        hashlib.sha256(cookie.encode()).hexdigest(), None
                    )
                    is not flow
                ):
                    raise ValueError()
            result = handler.server.admin_backend.source_secret(
                "/v1/source-oauth-callback",
                {
                    "authorization_id": flow["authorization_id"],
                    "code": params["code"][0],
                    "state": params["state"][0],
                },
            )
            if result.get("state") != "connected" or not _manager(
                handler, flow["session_key"]
            ):
                raise ValueError()
            return handler.send(
                200,
                b'<!doctype html><html lang="en"><meta charset="utf-8"><title>Google Drive connected</title><h1>Google Drive connected.</h1><p>Return to the Integrations tab to select your folders and documents. You can close this window.</p></html>',
                cleared,
            )
        finally:
            handler.server.slots.release()
    except Exception:
        return handler.send(403, failed, cleared)
