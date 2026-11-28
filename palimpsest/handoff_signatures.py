"""Verify detached Ed25519 signatures using operator-configured public keys.

No signing keys, caller-supplied trust roots, import authority or persistent
authentication receipts live here. Each verification rereads key revocation.
"""

import base64
import hashlib
import json
import os
import re
import stat

from .session_handoff import (
    _canonical,
    _digest,
    _refuse_duplicate_keys,
    _refuse_nonfinite_constant,
    validate_document,
)

PREFIX = b"palimpsest-session-handoff-signature-v1\x00"
MAX_TRUST_BYTES = 65536
MAX_KEYS = 64
_KEY_ID = re.compile(r"[0-9a-f]{64}")
_ENVELOPE_KEYS = {
    "format",
    "version",
    "canonical_payload",
    "algorithm",
    "key_id",
    "signature_b64",
}


class HandoffSignatureError(ValueError):
    code = "handoff_signature_refused"


def _refuse():
    raise HandoffSignatureError(
        "handoff signature is unavailable or invalid; no authority granted"
    )


def _decode(value, length):
    if not isinstance(value, str) or len(value) > 128:
        _refuse()
    try:
        raw = base64.b64decode(value, validate=True)
    except (ValueError, UnicodeError):
        _refuse()
    if len(raw) != length:
        _refuse()
    return raw


def _trusted_keys():
    # This path is server/operator configuration, never a canonical argument.
    path = os.environ.get("PALIMPSEST_HANDOFF_TRUST_KEYS")
    if not path or len(path) > 4096:
        _refuse()
    descriptor = None
    try:
        parent = os.stat(os.path.dirname(os.path.abspath(path)))
        if parent.st_uid not in {0, os.getuid()} or parent.st_mode & 0o022:
            _refuse()
        descriptor = os.open(
            path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
        )
        info = os.fstat(descriptor)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid not in {0, os.getuid()}
            or info.st_mode & 0o022
            or info.st_size > MAX_TRUST_BYTES
        ):
            _refuse()
        with os.fdopen(descriptor, "rb") as stream:
            descriptor = None
            data = stream.read(MAX_TRUST_BYTES + 1)
        if len(data) > MAX_TRUST_BYTES:
            _refuse()
        value = json.loads(
            data,
            object_pairs_hook=_refuse_duplicate_keys,
            parse_constant=_refuse_nonfinite_constant,
        )
        if (
            not isinstance(value, dict)
            or set(value) != {"format", "version", "keys"}
            or value["format"] != "palimpsest-handoff-trust"
            or type(value["version"]) is not int
            or value["version"] != 1
            or not isinstance(value["keys"], dict)
            or len(value["keys"]) > MAX_KEYS
        ):
            _refuse()
        for key_id, key in value["keys"].items():
            if (
                not _KEY_ID.fullmatch(key_id)
                or not isinstance(key, dict)
                or set(key) != {"algorithm", "public_key_b64", "revoked"}
                or key["algorithm"] != "Ed25519"
                or type(key["revoked"]) is not bool
            ):
                _refuse()
            raw = _decode(key["public_key_b64"], 32)
            if hashlib.sha256(raw).hexdigest() != key_id:
                _refuse()
        return value["keys"]
    except (OSError, ValueError, TypeError, RecursionError):
        _refuse()
    finally:
        if descriptor is not None:
            os.close(descriptor)


def read_input(path, maximum):
    """Read an explicit untrusted CLI input, with no FIFO/symlink or unbounded allocation."""
    descriptor = os.open(
        path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
    )
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > maximum:
            _refuse()
        data = stream.read(maximum + 1)
    if len(data) > maximum:
        _refuse()
    return json.loads(
        data,
        object_pairs_hook=_refuse_duplicate_keys,
        parse_constant=_refuse_nonfinite_constant,
    )


def verify(document, signature=None):
    """Check supplied content only. A result is not an import authorization token."""
    body = validate_document(document)
    payload = dict(body, sha256=_digest(body))
    receipt = {
        "version": "handoff-signature-verification-v1",
        "document_sha256": payload["sha256"],
        "canonical_payload": "session-handoff-canonical-v1",
        "grants_scope_or_promotion_authority": False,
        "durable_facts_created": 0,
        "database_writes": 0,
    }
    if signature is None:
        return dict(receipt, signature_status="unsigned_untrusted", signer_key_id=None)
    if (
        not isinstance(signature, dict)
        or len(signature) != len(_ENVELOPE_KEYS)
        or set(signature) != _ENVELOPE_KEYS
        or signature["format"] != "palimpsest-session-signature"
        or type(signature["version"]) is not int
        or signature["version"] != 1
        or signature["canonical_payload"] != "session-handoff-canonical-v1"
        or signature["algorithm"] != "Ed25519"
        or not isinstance(signature["key_id"], str)
        or not _KEY_ID.fullmatch(signature["key_id"])
    ):
        _refuse()
    encoded_signature = _decode(signature["signature_b64"], 64)
    key = _trusted_keys().get(signature["key_id"])
    if key is None or key["revoked"]:
        _refuse()
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    except ImportError:
        raise HandoffSignatureError(
            "Ed25519 verification requires the audit extra"
        ) from None
    try:
        Ed25519PublicKey.from_public_bytes(_decode(key["public_key_b64"], 32)).verify(
            encoded_signature, PREFIX + _canonical(payload)
        )
    except Exception:
        _refuse()
    return dict(
        receipt,
        signature_status="configured_key_signature_valid",
        signer_key_id=signature["key_id"],
        algorithm="Ed25519",
    )
