"""Explicit, read-only field and item selection before v1 handoff hashing."""

from .session_handoff import (
    HANDOFF_FORMAT,
    HANDOFF_VERSION,
    MAX_DOCUMENT_BYTES,
    MAX_ITEM_BYTES,
    MAX_ITEMS,
    HandoffError,
    _canonical,
    _check_session_id,
    _digest,
    validate_document,
)

REDACTABLE_FIELDS = frozenset({"content", "source", "pinned"})


def _selection(value, name, *, allowed=None):
    if value is None:
        return None
    if (
        not isinstance(value, list)
        or len(value) > MAX_ITEMS
        or any(not isinstance(item, str) or not 1 <= len(item) <= 128 for item in value)
        or len(set(value)) != len(value)
        or (allowed is not None and not set(value) <= allowed)
    ):
        raise ValueError(f"invalid bounded {name} selection")
    return set(value)


def export_selected(
    store,
    session_id,
    limit=200,
    item_ids=None,
    redact_fields=None,
    include_pins=False,
    principal=None,
):
    """Return a self-contained redacted document; omitted content never leaves here.

    None selects all eligible items within the declared window; [] selects none.
    Redaction replaces whole fields, rather than claiming to detect all secrets.
    The result is already the read-only export preview and performs no import.
    """
    _check_session_id(session_id)
    if type(limit) is not int or not 1 <= limit <= MAX_ITEMS:
        raise ValueError("limit must be an integer from 1 to 1000")
    if type(include_pins) is not bool:
        raise ValueError("include_pins must be a boolean")
    selected = _selection(item_ids, "item_ids")
    fields = (
        _selection(redact_fields, "redact_fields", allowed=REDACTABLE_FIELDS) or set()
    )
    if principal is not None and principal.workspace != store.workspace:
        raise PermissionError("session is unavailable in this scope")
    counts = {
        key: 0
        for key in (
            "window_limit",
            "inaccessible",
            "pins_excluded",
            "not_selected",
            "item_limit",
            "oversized_item",
        )
    }
    scope = (store.namespace, store.workspace)
    with store.read_connection() as db:
        if not db.in_transaction:
            db.execute("BEGIN")
        session = db.execute(
            "SELECT * FROM sessions WHERE id=? AND namespace=? AND workspace=?",
            (session_id, *scope),
        ).fetchone()
        if session is None:
            raise KeyError("session not found")
        available = db.execute(
            "SELECT count(*) FROM working_memory w JOIN memories m ON m.id=w.memory_id "
            "WHERE w.session_id=? AND m.namespace=? AND m.workspace=? AND m.status='active'",
            (session_id, *scope),
        ).fetchone()[0]
        rows = db.execute(
            "SELECT m.id,m.created_at, "
            "CASE WHEN length(CAST(m.content AS BLOB))<=? THEN m.content END AS content, "
            "CASE WHEN length(CAST(m.source AS BLOB))<=? THEN m.source END AS source "
            "FROM working_memory w JOIN memories m ON m.id=w.memory_id "
            "WHERE w.session_id=? AND m.namespace=? AND m.workspace=? AND m.status='active' "
            "ORDER BY w.seq DESC LIMIT ?",
            (MAX_ITEM_BYTES, MAX_ITEM_BYTES, session_id, *scope, MAX_ITEMS),
        ).fetchall()
        counts["window_limit"] = max(0, available - len(rows))
        # Pins only describe already-authorized working items. Never export an
        # independent pin or use a matching content string to grant access.
        chosen = []
        for row in reversed(rows):
            if row["content"] is None or row["source"] is None:
                counts["oversized_item"] += 1
                continue
            try:
                store._get(db, row["id"], owning=True, principal=principal)
            except ValueError:
                counts["inaccessible"] += 1
                continue
            pinned = (
                db.execute(
                    "SELECT 1 FROM session_pins WHERE session_id=? AND content=?",
                    (session_id, row["content"]),
                ).fetchone()
                is not None
            )
            if pinned and not include_pins:
                counts["pins_excluded"] += 1
                continue
            if selected is not None and row["id"] not in selected:
                counts["not_selected"] += 1
                continue
            chosen.append(
                {
                    "content": "[redacted]" if "content" in fields else row["content"],
                    "source": "redacted"
                    if "source" in fields
                    else row["source"] or "session",
                    "created_at": row["created_at"],
                    "pinned": False if "pinned" in fields else pinned,
                }
            )
        counts["item_limit"] = max(0, len(chosen) - limit)
        chosen = chosen[-limit:]
        body = {
            "format": HANDOFF_FORMAT,
            "version": HANDOFF_VERSION,
            "scope": {"namespace": store.namespace, "workspace": store.workspace},
            "session": {
                "session_id": session_id,
                **{key: session[key] for key in ("status", "created_at", "closed_at")},
            },
            "items": [dict(item, seq=i) for i, item in enumerate(chosen, 1)],
        }
    document = dict(body, sha256=_digest(body))
    encoded = _canonical(document)
    if len(encoded) > MAX_DOCUMENT_BYTES:
        raise HandoffError("selected handoff exceeds byte limit; narrow the selection")
    validate_document(document)
    return {
        "status": "read_only_export",
        "document": document,
        "bytes": len(encoded),
        "item_count": len(chosen),
        "available_item_count": available,
        "hash_semantics": "integrity_only_not_authentication",
        "manifest": {
            "version": "selective-session-export-v1",
            "omitted_reason_counts": counts,
            "redacted_fields": sorted(fields),
            "redacted_field_count": len(fields) * len(chosen),
            "scan_window_limit": MAX_ITEMS,
            "content_detection": "explicit_field_redaction_only",
        },
        "durable_facts_created": 0,
        "harness_writes": 0,
    }
