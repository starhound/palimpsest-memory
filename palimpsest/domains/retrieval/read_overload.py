"""Explicit retry advice, never retry execution or mutation acknowledgement."""

import json
from urllib.error import HTTPError

READ_OPERATIONS = frozenset(
    (
        "health",
        "search_hybrid",
        "context_packet",
        "bsc_association_recall",
        "bsc_sequence_recall",
    )
)
MAX_REFUSAL_BYTES = 256


class RetryableReadOverload(HTTPError):
    """An exact server admission refusal for a supported read-only client call."""

    retry_safe = True

    def __str__(self):
        return "read not admitted; caller may retry"


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate refusal key")
        result[key] = value
    return result


def raise_read_overload(error):
    """Inspect only 503 responses; other HTTP errors retain caller ownership."""
    if error.code != 503:
        raise error
    try:
        raw = error.read(MAX_REFUSAL_BYTES + 1)
        if len(raw) > MAX_REFUSAL_BYTES:
            raise ValueError("oversize refusal")
        payload = json.loads(raw, object_pairs_hook=_unique_object)
        if payload != {
            "error": {"code": "overloaded", "message": "request not admitted"}
        }:
            raise ValueError("unrecognized refusal")
    except Exception:
        raise error from None
    finally:
        error.close()
    classified = RetryableReadOverload(
        error.url, 503, "read not admitted", error.headers, None
    )
    classified.close()
    raise classified from None
