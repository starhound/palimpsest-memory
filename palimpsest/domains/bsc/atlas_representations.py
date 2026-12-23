"""Bounded read-only BSC vectors for authorized active inventory records."""

import hashlib
import json

from . import holographic

MAX_ITEMS = 32
MAX_TEXT_CHARACTERS = 4096
MAX_TOTAL_CHARACTERS = 32768


def memory_representations(store, fact_ids, *, principal):
    """Encode exact stored content without retrieval, truncation, or persistence.

    Authorization and current-source admission happen before any content hash
    or representation is returned. Invalid, foreign, superseded, and canary IDs
    fail the whole request; authorized active records outside temporal/content
    eligibility remain visible as unavailable without being encoded.
    """
    from palimpsest.domains.storage.security import CredentialRegistry

    CredentialRegistry.require(principal, "agent", store.workspace)
    if (
        not isinstance(fact_ids, list)
        or not 1 <= len(fact_ids) <= MAX_ITEMS
        or any(not isinstance(value, str) or not 0 < len(value) <= 128 for value in fact_ids)
        or len(set(fact_ids)) != len(fact_ids)
        or sum(len(value.encode("utf-8")) for value in fact_ids) > 4096
    ):
        raise ValueError("fact_ids must contain 1..32 distinct identifiers")

    def is_representation_eligible(db, row, now):
        return db.execute(
            "SELECT m.id FROM memories m WHERE m.id=? AND "
            "m.status='active' AND m.source!='canary' AND m.category NOT IN "
            "('secret','prompt_injection','do_not_remember','deleted','query_negative') "
            "AND (m.memory_type!='preference' OR m.preference_state='active') AND "
            + store._temporal_eligibility_sql(),
            (row["id"], now, now, now),
        ).fetchone() is not None

    rows = []
    eligible_by_id = {}
    with store.read_connection() as db:
        now = store.clock(db)
        for ident in fact_ids:
            try:
                row = store._get(db, ident, owning=False, principal=principal)
            except (ValueError, KeyError):
                raise ValueError("memory representation unavailable") from None
            if row.get("status") != "active" or row.get("source") == "canary":
                raise ValueError("memory representation unavailable")
            rows.append(row)
            eligible_by_id[ident] = is_representation_eligible(db, row, now)

        # A valid explicit projection may be reused. lookup validates its exact
        # database/scope/content identity and treats malformed or absent cache
        # material as a miss; it performs no repair or write.
        from .bsc_projection import lookup

        saved = lookup(store, rows)

    # Do CPU work outside SQLite's snapshot/lock. The separate final read below
    # observes revocation, source replacement, expiry, and eligibility changes.
    items = []
    total_chars = 0
    for row in rows:
        content = row["content"]
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
        item = {"memory_id": row["id"], "content_sha256": digest}
        if not eligible_by_id[row["id"]]:
            item["status"] = "unavailable"
        elif not content or not any(character.isalnum() for character in content):
            item["status"] = "empty"
        elif len(content) > MAX_TEXT_CHARACTERS:
            item["status"] = "source_limit"
        elif total_chars + len(content) > MAX_TOTAL_CHARACTERS:
            item["status"] = "batch_limit"
        else:
            vector = saved.get(content)
            if vector is None:
                vector = holographic.encode_text(content)
            item.update(status="encoded", vector_hex=format(vector, "02048x"))
            total_chars += len(content)
        items.append(item)

    # Re-read every identity and eligibility in a fresh read connection. Never
    # acknowledge a vector for content that changed or was revoked while encoded.
    with store.read_connection() as db:
        final_now = store.clock(db)
        for row in rows:
            try:
                current = store._get(db, row["id"], owning=False, principal=principal)
            except (ValueError, KeyError):
                raise ValueError("memory representation unavailable") from None
            if (current != row or current.get("status") != "active"
                    or current.get("source") == "canary"
                    or is_representation_eligible(db, current, final_now)
                    != eligible_by_id[row["id"]]):
                raise ValueError("memory representation unavailable")

    result = {
        "version": "atlas-representations-v1",
        "encoding": "bsc-encode-text-v1",
        "dimensions": holographic.DEFAULT_DIMENSIONS,
        "basis": "derived_from_current_authorized_content",
        "retrieval_used": False,
        "items": items,
    }
    if len(json.dumps(result, separators=(",", ":")).encode("utf-8")) > 80 * 1024:
        raise ValueError("memory representation response exceeds limit")
    return result
