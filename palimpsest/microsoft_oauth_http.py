"""Bounded isolated transport for Microsoft Entra device and refresh grants."""
from __future__ import annotations

import base64
import binascii
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

from .knowledge_connectors import ConnectorError

HOST = "login.microsoftonline.com"
SCOPES = "Files.Read offline_access"
MAX_FORM_BYTES = 16 * 1024
MAX_RESPONSE_BYTES = 16 * 1024
MAX_PROTOCOL_BYTES = 24 * 1024
TIMEOUT_SECONDS = 12.0
_TENANT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]{0,252}$")
_WORKER = Path(__file__).with_name("microsoft_oauth_http_worker.py")
_PYTHON = sys.executable


def _valid_tenant(tenant: str) -> bool:
    if not isinstance(tenant, str) or not _TENANT_RE.fullmatch(tenant):
        return False
    if tenant.lower() in {"common", "consumers", "organizations"}:
        return True
    if re.fullmatch(
        r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}",
        tenant,
    ):
        return True
    labels = tenant.split(".")
    return len(tenant) <= 253 and all(
        re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label)
        for label in labels
    )


def _form_request(body: bytes, endpoint: str) -> str:
    if not isinstance(body, bytes) or not 1 <= len(body) <= MAX_FORM_BYTES:
        raise ConnectorError("Microsoft authorization request refused")
    try:
        pairs = parse_qsl(
            body.decode("ascii"), keep_blank_values=True, strict_parsing=True,
            max_num_fields=8, encoding="utf-8", errors="strict",
        )
    except (UnicodeError, ValueError):
        raise ConnectorError("Microsoft authorization request refused") from None
    names = [name for name, _ in pairs]
    if len(names) != len(set(names)):
        raise ConnectorError("Microsoft authorization request refused")
    values = dict(pairs)
    grant = values.get("grant_type")
    if endpoint == "devicecode":
        expected = {"client_id", "scope"}
        grant_name = "device_authorization"
        if values.get("scope") != SCOPES:
            raise ConnectorError("Microsoft authorization request refused")
    elif endpoint == "token" and grant == "urn:ietf:params:oauth:grant-type:device_code":
        expected = {"client_id", "device_code", "grant_type"}
        grant_name = "device_code"
    elif endpoint == "token" and grant == "refresh_token":
        expected = {"client_id", "refresh_token", "grant_type", "scope"}
        grant_name = "refresh_token"
        if values.get("scope") != SCOPES:
            raise ConnectorError("Microsoft authorization request refused")
    else:
        raise ConnectorError("Microsoft authorization request refused")
    if set(names) != expected or any(not value for value in values.values()):
        raise ConnectorError("Microsoft authorization request refused")
    for value in values.values():
        if len(value) > 8192 or any(ord(char) < 32 or ord(char) == 127 for char in value):
            raise ConnectorError("Microsoft authorization request refused")
    if not _valid_tenant(values.get("tenant", "common")):
        raise ConnectorError("Microsoft authorization request refused")
    return grant_name


def _tenant_from_url(url: str, endpoint: str) -> str:
    if not isinstance(url, str) or len(url) > 2048:
        raise ConnectorError("Microsoft authorization request refused")
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        raise ConnectorError("Microsoft authorization request refused") from None
    parts = parsed.path.split("/")
    if (
        parsed.scheme != "https" or parsed.hostname != HOST or port is not None
        or parsed.username or parsed.password or parsed.query or parsed.fragment
        or len(parts) != 5 or parts[0] != "" or parts[2:] != ["oauth2", "v2.0", endpoint]
        or not _valid_tenant(parts[1])
    ):
        raise ConnectorError("Microsoft authorization request refused")
    return parts[1]


def _minimal_environment():
    env = {}
    runtime_lib = Path(sys.base_prefix).resolve() / "lib"
    if sys.platform.startswith("linux") and runtime_lib.is_dir() and ":" not in str(runtime_lib):
        env["LD_LIBRARY_PATH"] = str(runtime_lib)
    for name in ("SSL_CERT_FILE", "SSL_CERT_DIR"):
        value = os.environ.get(name)
        if value and len(value) <= 4096 and not any(ord(c) < 32 or ord(c) == 127 for c in value):
            env[name] = value
    return env


def _no_duplicate_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate worker protocol key")
        result[key] = value
    return result


def _decode_result(raw: bytes, response_limit: int):
    if not isinstance(raw, bytes) or len(raw) > MAX_PROTOCOL_BYTES:
        raise ConnectorError("Microsoft authorization request failed")
    try:
        result = json.loads(raw, object_pairs_hook=_no_duplicate_keys)
    except (ValueError, UnicodeError, TypeError):
        raise ConnectorError("Microsoft authorization request failed") from None
    if not isinstance(result, dict) or set(result) != {"ok", "status", "body_b64"} or result["ok"] is not True:
        raise ConnectorError("Microsoft authorization request failed")
    status, encoded = result["status"], result["body_b64"]
    if type(status) is not int or not 100 <= status <= 599 or 300 <= status < 400 or not isinstance(encoded, str) or len(encoded) > ((response_limit + 2) // 3) * 4:
        raise ConnectorError("Microsoft authorization request failed")
    try:
        body = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error):
        raise ConnectorError("Microsoft authorization request failed") from None
    if len(body) > response_limit or base64.b64encode(body).decode("ascii") != encoded:
        raise ConnectorError("Microsoft authorization request failed")
    return status, {}, body


def microsoft_oauth_http(method, url, headers=None, body=None, max_bytes=MAX_RESPONSE_BYTES):
    """SafeHTTP-compatible POST restricted to Microsoft v2 device/token endpoints.

    A separate isolated Python process performs DNS, TLS, and bounded response
    reads. The parent kills and reaps it after a total wall-clock deadline.
    """
    if method != "POST" or type(max_bytes) is not int or not 1 <= max_bytes <= MAX_RESPONSE_BYTES:
        raise ConnectorError("Microsoft authorization request refused")
    endpoint = "devicecode" if isinstance(url, str) and url.endswith("/devicecode") else "token"
    tenant = _tenant_from_url(url, endpoint)
    grant = _form_request(body, endpoint)
    if headers is not None:
        if not isinstance(headers, dict) or len(headers) != 1 or headers.get("Content-Type") != "application/x-www-form-urlencoded":
            raise ConnectorError("Microsoft authorization request refused")
    request = {
        "body_b64": base64.b64encode(body).decode("ascii"),
        "content_type": "application/x-www-form-urlencoded",
        "endpoint": endpoint,
        "grant": grant,
        "max_bytes": max_bytes,
        "tenant": tenant,
    }
    raw_input = json.dumps(request, separators=(",", ":")).encode("ascii")
    if len(raw_input) > MAX_PROTOCOL_BYTES:
        raise ConnectorError("Microsoft authorization request refused")
    try:
        completed = subprocess.run(
            [_PYTHON, "-I", "-S", str(_WORKER)], input=raw_input,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=TIMEOUT_SECONDS, check=False, close_fds=True,
            env=_minimal_environment(), cwd="/",
        )
    except subprocess.TimeoutExpired:
        raise ConnectorError("Microsoft authorization request timed out") from None
    except (OSError, ValueError):
        raise ConnectorError("Microsoft authorization request failed") from None
    if completed.returncode != 0:
        raise ConnectorError("Microsoft authorization request failed")
    return _decode_result(completed.stdout, max_bytes)


__all__ = ["SCOPES", "microsoft_oauth_http"]
