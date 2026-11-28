"""Isolated stdlib-only worker for bounded Microsoft Entra OAuth POSTs."""
from __future__ import annotations

import base64
import http.client
import json
import re
import ssl
import sys
from urllib.parse import parse_qsl

HOST = "login.microsoftonline.com"
CONTENT_TYPE = "application/x-www-form-urlencoded"
SCOPES = "Files.Read offline_access"
MAX_FORM_BYTES = 16 * 1024
MAX_RESPONSE_BYTES = 16 * 1024
MAX_INPUT_BYTES = 24 * 1024
MAX_OUTPUT_BYTES = 24 * 1024
_TENANT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]{0,252}$")


def _valid_tenant(tenant):
    if not isinstance(tenant, str) or not _TENANT_RE.fullmatch(tenant):
        return False
    if tenant.lower() in {"common", "consumers", "organizations"}:
        return True
    if re.fullmatch(
        r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}",
        tenant,
    ):
        return True
    return len(tenant) <= 253 and all(
        re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label)
        for label in tenant.split(".")
    )


def _validate_form(body: bytes, tenant: str, endpoint: str, grant: str):
    if not isinstance(body, bytes) or not 1 <= len(body) <= MAX_FORM_BYTES or not _valid_tenant(tenant):
        raise ValueError
    pairs = parse_qsl(
        body.decode("ascii"), keep_blank_values=True, strict_parsing=True,
        max_num_fields=8, encoding="utf-8", errors="strict",
    )
    names = [key for key, _ in pairs]
    if len(names) != len(set(names)):
        raise ValueError
    values = dict(pairs)
    if endpoint == "devicecode" and grant == "device_authorization":
        expected = {"client_id", "scope"}
        if values.get("scope") != SCOPES:
            raise ValueError
    elif endpoint == "token" and grant == "device_code":
        expected = {"client_id", "device_code", "grant_type"}
        if values.get("grant_type") != "urn:ietf:params:oauth:grant-type:device_code":
            raise ValueError
    elif endpoint == "token" and grant == "refresh_token":
        expected = {"client_id", "refresh_token", "grant_type", "scope"}
        if values.get("grant_type") != "refresh_token" or values.get("scope") != SCOPES:
            raise ValueError
    else:
        raise ValueError
    if set(names) != expected or any(not value or len(value) > 8192 for value in values.values()):
        raise ValueError
    if any(any(ord(char) < 32 or ord(char) == 127 for char in value) for value in values.values()):
        raise ValueError


def perform(tenant: str, endpoint: str, grant: str, body: bytes, max_bytes: int):
    """Perform one strict HTTPS POST; 4xx JSON is retained for protocol state."""
    if endpoint not in {"devicecode", "token"} or type(max_bytes) is not int or not 1 <= max_bytes <= MAX_RESPONSE_BYTES:
        raise ValueError
    _validate_form(body, tenant, endpoint, grant)
    context = ssl.create_default_context()
    if not context.check_hostname or context.verify_mode != ssl.CERT_REQUIRED:
        raise ValueError
    connection = http.client.HTTPSConnection(HOST, 443, timeout=3, context=context)
    try:
        connection.request(
            "POST", f"/{tenant}/oauth2/v2.0/{endpoint}", body=body,
            headers={"Content-Type": CONTENT_TYPE, "Accept": "application/json", "Connection": "close"},
        )
        response = connection.getresponse()
        payload = response.read(max_bytes + 1)
        if len(payload) > max_bytes or 300 <= response.status < 400:
            raise ValueError
        return {"ok": True, "status": response.status, "body_b64": base64.b64encode(payload).decode("ascii")}
    finally:
        connection.close()


def _emit(value):
    raw = json.dumps(value, separators=(",", ":")).encode("ascii")
    if len(raw) > MAX_OUTPUT_BYTES:
        raw = b'{"ok":false,"error":"protocol_limit"}'
    sys.stdout.buffer.write(raw)
    sys.stdout.buffer.flush()


def _no_duplicate_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError
        result[key] = value
    return result


def main():
    try:
        raw = sys.stdin.buffer.read(MAX_INPUT_BYTES + 1)
        if len(raw) > MAX_INPUT_BYTES:
            raise ValueError
        request = json.loads(raw, object_pairs_hook=_no_duplicate_keys)
        expected = {"body_b64", "content_type", "endpoint", "grant", "max_bytes", "tenant"}
        if not isinstance(request, dict) or set(request) != expected or request["content_type"] != CONTENT_TYPE:
            raise ValueError
        encoded = request["body_b64"]
        if not isinstance(encoded, str) or len(encoded) > ((MAX_FORM_BYTES + 2) // 3) * 4:
            raise ValueError
        body = base64.b64decode(encoded, validate=True)
        if base64.b64encode(body).decode("ascii") != encoded:
            raise ValueError
        _emit(perform(request["tenant"], request["endpoint"], request["grant"], body, request["max_bytes"]))
    except BaseException:
        # Never copy provider diagnostics or request content into worker output.
        _emit({"ok": False, "error": "provider_request_failed"})


if __name__ == "__main__":
    main()
