"""Isolated stdlib-only worker for one bounded Google OAuth POST."""

from __future__ import annotations

import base64
import http.client
import json
import ssl
import sys
from urllib.parse import parse_qsl

HOST = "oauth2.googleapis.com"
PATH = "/token"
CONTENT_TYPE = "application/x-www-form-urlencoded"
MAX_FORM_BYTES = 16 * 1024
MAX_RESPONSE_BYTES = 16 * 1024
MAX_INPUT_BYTES = 24 * 1024
MAX_OUTPUT_BYTES = 24 * 1024


def _validate_form(body: bytes, grant_type: str):
    if not 1 <= len(body) <= MAX_FORM_BYTES:
        raise ValueError
    fields = parse_qsl(
        body.decode("ascii"),
        keep_blank_values=True,
        strict_parsing=True,
        max_num_fields=8,
        encoding="utf-8",
        errors="strict",
    )
    names = [key for key, _ in fields]
    if len(names) != len(set(names)):
        raise ValueError
    values = dict(fields)
    if values.get("grant_type") != grant_type:
        raise ValueError
    if grant_type == "authorization_code":
        expected = {
            "client_id",
            "client_secret",
            "redirect_uri",
            "code",
            "grant_type",
            "code_verifier",
        }
    elif grant_type == "refresh_token":
        expected = {"client_id", "client_secret", "refresh_token", "grant_type"}
    else:
        raise ValueError
    if set(names) != expected or any(not value for value in values.values()):
        raise ValueError


def perform(body: bytes, grant_type: str, max_bytes: int):
    """Perform one HTTPS request; never follow redirects or expose headers."""
    if (
        not isinstance(body, bytes)
        or type(max_bytes) is not int
        or not 1 <= max_bytes <= MAX_RESPONSE_BYTES
        or grant_type not in {"authorization_code", "refresh_token"}
    ):
        raise ValueError
    _validate_form(body, grant_type)
    context = ssl.create_default_context()
    if not context.check_hostname or context.verify_mode != ssl.CERT_REQUIRED:
        raise ValueError
    connection = http.client.HTTPSConnection(HOST, 443, timeout=3, context=context)
    try:
        connection.request(
            "POST",
            PATH,
            body=body,
            headers={
                "Content-Type": CONTENT_TYPE,
                "Accept": "application/json",
                "Connection": "close",
            },
        )
        response = connection.getresponse()
        payload = response.read(max_bytes + 1)
        if len(payload) > max_bytes:
            raise ValueError
        # http.client does not follow 3xx responses. Treat a redirect as a
        # failed transport rather than returning a Location to another host.
        if 300 <= response.status < 400:
            raise ValueError
        return {
            "ok": True,
            "status": response.status,
            "body_b64": base64.b64encode(payload).decode("ascii"),
        }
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
        if (
            not isinstance(request, dict)
            or set(request) != {"body_b64", "content_type", "grant_type", "max_bytes"}
            or request["content_type"] != CONTENT_TYPE
        ):
            raise ValueError
        encoded = request["body_b64"]
        if (
            not isinstance(encoded, str)
            or len(encoded) > ((MAX_FORM_BYTES + 2) // 3) * 4
        ):
            raise ValueError
        body = base64.b64decode(encoded, validate=True)
        if base64.b64encode(body).decode("ascii") != encoded:
            raise ValueError
        result = perform(body, request["grant_type"], request["max_bytes"])
        _emit(result)
    except BaseException:
        # Child diagnostics and request contents are never sent to stdout.
        _emit({"ok": False, "error": "provider_request_failed"})


if __name__ == "__main__":
    main()
