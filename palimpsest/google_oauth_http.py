"""Total-deadline, isolated transport for Google's OAuth token endpoint."""

from __future__ import annotations

import base64
import binascii
import json
import os
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path

from .knowledge_connectors import ConnectorError

TOKEN_URL = "https://oauth2.googleapis.com/token"
MAX_FORM_BYTES = 16 * 1024
MAX_RESPONSE_BYTES = 16 * 1024
MAX_PROTOCOL_BYTES = 24 * 1024
TIMEOUT_SECONDS = 12.0

_WORKER = Path(__file__).with_name("google_oauth_http_worker.py")
_PYTHON = sys.executable


def _form_grant(body: bytes) -> str:
    from urllib.parse import parse_qsl

    if not isinstance(body, bytes) or not 1 <= len(body) <= MAX_FORM_BYTES:
        raise ConnectorError("Google token request refused")
    try:
        fields = parse_qsl(
            body.decode("ascii"),
            keep_blank_values=True,
            strict_parsing=True,
            max_num_fields=8,
            encoding="utf-8",
            errors="strict",
        )
    except (UnicodeError, ValueError):
        raise ConnectorError("Google token request refused") from None
    names = [name for name, _ in fields]
    if len(names) != len(set(names)):
        raise ConnectorError("Google token request refused")
    values = dict(fields)
    grant = values.get("grant_type")
    if grant == "authorization_code":
        expected = {
            "client_id",
            "client_secret",
            "redirect_uri",
            "code",
            "grant_type",
            "code_verifier",
        }
    elif grant == "refresh_token":
        expected = {"client_id", "client_secret", "refresh_token", "grant_type"}
    else:
        raise ConnectorError("Google token request refused")
    if set(names) != expected or any(not value for value in values.values()):
        raise ConnectorError("Google token request refused")
    return grant


def _request_headers(headers):
    if headers is None:
        return "application/x-www-form-urlencoded"
    if not isinstance(headers, Mapping):
        raise ConnectorError("Google token request refused")
    items = list(headers.items())
    if len(items) != 1:
        raise ConnectorError("Google token request refused")
    name, value = items[0]
    if (
        not isinstance(name, str)
        or name.lower() != "content-type"
        or not isinstance(value, str)
        or value != "application/x-www-form-urlencoded"
    ):
        raise ConnectorError("Google token request refused")
    return value


def _minimal_environment():
    """Use this interpreter's libraries and CA overrides, never ambient secrets."""
    env = {}
    # Relocatable Python distributions (including actions/setup-python) need
    # their own libpython at startup. Derive that path from the interpreter;
    # inheriting LD_LIBRARY_PATH could load caller-controlled native libraries.
    runtime_lib = Path(sys.base_prefix).resolve() / "lib"
    if (
        sys.platform.startswith("linux")
        and runtime_lib.is_dir()
        and ":" not in str(runtime_lib)
    ):
        env["LD_LIBRARY_PATH"] = str(runtime_lib)
    for name in ("SSL_CERT_FILE", "SSL_CERT_DIR"):
        value = os.environ.get(name)
        if (
            value
            and len(value) <= 4096
            and not any(ord(char) < 32 or ord(char) == 127 for char in value)
        ):
            env[name] = value
    return env


def _json_no_duplicate_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate worker protocol key")
        result[key] = value
    return result


def _decode_worker_result(raw: bytes, response_limit: int):
    if not isinstance(raw, bytes) or len(raw) > MAX_PROTOCOL_BYTES:
        raise ConnectorError("Google token request failed")
    try:
        result = json.loads(raw, object_pairs_hook=_json_no_duplicate_keys)
    except (ValueError, UnicodeError, TypeError):
        raise ConnectorError("Google token request failed") from None
    if not isinstance(result, dict) or set(result) != {"ok", "status", "body_b64"}:
        raise ConnectorError("Google token request failed")
    if result["ok"] is not True:
        raise ConnectorError("Google token request failed")
    status = result["status"]
    encoded = result["body_b64"]
    if (
        type(status) is not int
        or not 100 <= status <= 599
        or not isinstance(encoded, str)
        or len(encoded) > ((response_limit + 2) // 3) * 4
    ):
        raise ConnectorError("Google token request failed")
    try:
        body = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error):
        raise ConnectorError("Google token request failed") from None
    if len(body) > response_limit or base64.b64encode(body).decode("ascii") != encoded:
        raise ConnectorError("Google token request failed")
    return status, {}, body


def google_oauth_http(
    method, url, headers=None, body=None, max_bytes=MAX_RESPONSE_BYTES
):
    """SafeHTTP-compatible callable restricted to one Google POST endpoint.

    A separate `python -I` process owns DNS, connect, TLS, and response reads.
    The caller's timeout kills and reaps that process, including if libc DNS or
    a peer that trickles a response blocks inside a standard-library call.
    """
    if (
        method != "POST"
        or url != TOKEN_URL
        or type(max_bytes) is not int
        or not 1 <= max_bytes <= MAX_RESPONSE_BYTES
    ):
        raise ConnectorError("Google token request refused")
    grant = _form_grant(body)
    content_type = _request_headers(headers)
    request = {
        "body_b64": base64.b64encode(body).decode("ascii"),
        "content_type": content_type,
        "grant_type": grant,
        "max_bytes": max_bytes,
    }
    raw_input = json.dumps(request, separators=(",", ":")).encode("ascii")
    if len(raw_input) > MAX_PROTOCOL_BYTES:
        raise ConnectorError("Google token request refused")
    try:
        completed = subprocess.run(
            [_PYTHON, "-I", "-S", str(_WORKER)],
            input=raw_input,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=TIMEOUT_SECONDS,
            check=False,
            close_fds=True,
            env=_minimal_environment(),
            cwd="/",
        )
    except subprocess.TimeoutExpired:
        # subprocess.run kills and waits for its child on timeout; no worker
        # thread or process can continue holding the OAuth request open.
        raise ConnectorError("Google token request timed out") from None
    except (OSError, ValueError):
        raise ConnectorError("Google token request failed") from None
    if completed.returncode != 0:
        raise ConnectorError("Google token request failed")
    return _decode_worker_result(completed.stdout, max_bytes)


__all__ = ["TOKEN_URL", "google_oauth_http"]
