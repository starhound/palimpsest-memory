"""Explicit derived BSC projection. SQLite facts alone authorize every read."""

import hashlib
import json
import sqlite3

from . import holographic
from .native_hms import (
    MAX_CANDIDATES,
    MAX_TEXT_CHARACTERS,
    MAX_TOTAL_CHARACTERS,
    VERSION,
)
from palimpsest.retrieval import support_decision

TABLE = "native_bsc_projection"
DDL = """CREATE TABLE native_bsc_projection (
    fact_id TEXT PRIMARY KEY, identity TEXT NOT NULL, vector BLOB NOT NULL, vector_sha256 TEXT NOT NULL
)"""

TRIGGERS = {}
for _table, _key in (("memories", "id"), ("retention", "fact_id")):
    for _event in ("INSERT", "UPDATE", "DELETE"):
        _refs = (
            ["NEW"]
            if _event == "INSERT"
            else ["OLD"]
            if _event == "DELETE"
            else ["OLD", "NEW"]
        )
        _name = f"native_bsc_{_table}_{_event.lower()}"
        _delete = " ".join(
            f"DELETE FROM native_bsc_projection WHERE fact_id={r}.{_key};"
            for r in _refs
        )
        TRIGGERS[_name] = (
            f"CREATE TRIGGER {_name} AFTER {_event} ON {_table} BEGIN {_delete} END"
        )


def _identity(store, db, row):
    database_id = db.execute(
        "SELECT value FROM schema_meta WHERE key='database_id'"
    ).fetchone()[0]
    return json.dumps(
        [
            VERSION,
            holographic.DEFAULT_DIMENSIONS,
            database_id,
            store.namespace,
            row["workspace"],
            row["id"],
            hashlib.sha256(row["content"].encode()).hexdigest(),
            row.get("visibility"),
            row.get("owner_agent"),
            row.get("owner_deployment"),
        ],
        separators=(",", ":"),
    )


def _present(db):
    expected = {TABLE: DDL, **TRIGGERS}
    actual = {
        r[0]: r[1]
        for r in db.execute(
            "SELECT name,sql FROM sqlite_master WHERE sql IS NOT NULL "
            "AND (lower(name) GLOB 'native_bsc_*' OR lower(tbl_name)='native_bsc_projection')"
        )
    }
    if not actual:
        return False
    if set(actual) != set(expected) or any(
        " ".join(actual[n].split()) != " ".join(sql.split())
        for n, sql in expected.items()
    ):
        raise ValueError("incompatible native BSC projection")
    return True


def rebuild(store, fact_ids, principal=None):
    if (
        not isinstance(fact_ids, list)
        or not 1 <= len(fact_ids) <= MAX_CANDIDATES
        or any(not isinstance(i, str) or not i or len(i) > 128 for i in fact_ids)
        or len(set(fact_ids)) != len(fact_ids)
    ):
        raise ValueError("fact_ids must be 1..200 distinct identifiers")
    with store.transaction() as db:
        rows = [store._get(db, i, owning=False, principal=principal) for i in fact_ids]
        now = store.clock(db)
        for row in rows:
            temporal = db.execute(
                "SELECT m.id FROM memories m WHERE m.id=? AND "
                + store._temporal_eligibility_sql(),
                (row["id"], now, now, now),
            ).fetchone()
            if (
                not support_decision(row, threshold=store.support_threshold).supported
                or temporal is None
                or row.get("source") == "canary"
                or (
                    row.get("memory_type") == "preference"
                    and row.get("preference_state") != "active"
                )
            ):
                raise ValueError("native BSC projection requires eligible evidence")
        if (
            any(len(r["content"]) > MAX_TEXT_CHARACTERS for r in rows)
            or sum(len(r["content"]) for r in rows) > MAX_TOTAL_CHARACTERS
        ):
            raise ValueError("native BSC projection budget exceeded")
        identities = [_identity(store, db, r) for r in rows]
        vectors = [holographic.encode_text(r["content"]) for r in rows]
        from . import bsc_association_projection

        associations = bsc_association_projection.prepare(store, db, rows)
        from . import bsc_sequence_projection

        sequences = bsc_sequence_projection.prepare(store, db, rows)
        # Nested callbacks share this transaction; do not certify stale work.
        if any(
            store._get(db, r["id"], owning=False, principal=principal) != r
            for r in rows
        ):
            raise ValueError("native BSC projection source changed")
        # Time can invalidate an unchanged row while encoding runs. Recheck the
        # complete selected batch at one fresh instant before publishing any
        # derived table or row; source equality alone cannot detect expiry.
        now = store.clock(db)
        for row in rows:
            if (
                db.execute(
                    "SELECT m.id FROM memories m WHERE m.id=? AND "
                    + store._temporal_eligibility_sql(),
                    (row["id"], now, now, now),
                ).fetchone()
                is None
            ):
                raise ValueError("native BSC projection requires eligible evidence")
        if not _present(db):
            db.execute(DDL)
            for statement in TRIGGERS.values():
                db.execute(statement)
        records = [
            (
                row["id"],
                identity,
                vector.to_bytes(holographic.DEFAULT_DIMENSIONS // 8, "big"),
                hashlib.sha256(
                    vector.to_bytes(holographic.DEFAULT_DIMENSIONS // 8, "big")
                ).hexdigest(),
            )
            for row, vector, identity in zip(rows, vectors, identities, strict=True)
        ]
        for record in records:
            db.execute(
                "INSERT OR REPLACE INTO native_bsc_projection VALUES(?,?,?,?)", record
            )
        bsc_association_projection.publish(db, associations)
        bsc_sequence_projection.publish(db, sequences)
        def verify_published():
            # Check the complete batch after all publication callbacks: a later
            # write can invalidate an earlier row. Never acknowledge intended data.
            for record in records:
                saved = db.execute(
                    "SELECT fact_id,identity,vector,vector_sha256 FROM native_bsc_projection WHERE fact_id=?",
                    (record[0],),
                ).fetchone()
                if saved is None or tuple(saved) != record:
                    raise ValueError("native BSC projection readback failed")
            # Individual publisher readbacks cannot detect later writes damaging an
            # earlier row or another projection. Certify the final derived batch.
            for table, prepared in (
                (bsc_association_projection.TABLE, associations),
                (bsc_sequence_projection.TABLE, sequences),
            ):
                for record in prepared:
                    saved = db.execute(
                        f"SELECT fact_id,identity,binding,value_vector,payload_sha256 FROM {table} WHERE fact_id=?",
                        (record[0],),
                    ).fetchone()
                    if saved is None or tuple(saved) != record:
                        raise ValueError("native BSC derived projection readback failed")

        verify_published()
        # Publishing and verifying derived rows also takes time. A successful
        # readback is not authority to certify evidence that expired meanwhile.
        # Sample once for the whole batch at the final acknowledgement boundary.
        now = store.clock(db)
        for row in rows:
            if (
                db.execute(
                    "SELECT m.id FROM memories m WHERE m.id=? AND "
                    + store._temporal_eligibility_sql(),
                    (row["id"], now, now, now),
                ).fetchone()
                is None
            ):
                raise ValueError("native BSC projection requires eligible evidence")
        # A final clock/lifecycle callback can invalidate verified rows.
        # Preserve the expiry sample after the first readback, then certify
        # the exact final rows rather than acknowledging earlier observations.
        verify_published()
        return {"version": VERSION, "projected": len(rows)}


def lookup(store, candidates):
    """Return only exact identities for already-authorized candidates; never write."""
    result = {}
    try:
        with store.read_connection() as db:
            if not _present(db):
                return result
            # Reject malformed persisted fields inside SQLite, before Python
            # materializes a payload. Read-time repair remains forbidden.
            for candidate in candidates:
                row = db.execute(
                    "SELECT identity,vector,vector_sha256 FROM native_bsc_projection "
                    "WHERE fact_id=? AND identity=? AND "
                    "typeof(vector)='blob' AND length(vector)=? "
                    "AND typeof(vector_sha256)='text' AND length(CAST(vector_sha256 AS BLOB))=64",
                    (
                        candidate["id"],
                        _identity(store, db, candidate),
                        holographic.DEFAULT_DIMENSIONS // 8,
                    ),
                ).fetchone()
                if (
                    row is not None
                    and row[0] == _identity(store, db, candidate)
                    and isinstance(row[1], bytes)
                    and len(row[1]) == holographic.DEFAULT_DIMENSIONS // 8
                    and hashlib.sha256(row[1]).hexdigest() == row[2]
                ):
                    result[candidate["content"]] = int.from_bytes(row[1], "big")
    except (sqlite3.Error, ValueError, TypeError, KeyError):
        return {}
    return result


def enabled(store):
    if not callable(getattr(store, "read_connection", None)):
        return False
    try:
        with store.read_connection() as db:
            return _present(db)
    except (sqlite3.Error, ValueError):
        return False
