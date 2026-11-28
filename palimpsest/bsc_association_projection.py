"""Opt-in derived literal-role cache; source evidence still governs every recall."""

import hashlib
import json
import sqlite3

from . import holographic

TABLE = "native_bsa_projection"
DDL = """CREATE TABLE native_bsa_projection (
    fact_id TEXT PRIMARY KEY, identity TEXT NOT NULL,
    binding BLOB NOT NULL, value_vector BLOB NOT NULL, payload_sha256 TEXT NOT NULL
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
        _name = f"native_bsa_{_table}_{_event.lower()}"
        _delete = " ".join(
            f"DELETE FROM {TABLE} WHERE fact_id={r}.{_key};" for r in _refs
        )
        TRIGGERS[_name] = (
            f"CREATE TRIGGER {_name} AFTER {_event} ON {_table} BEGIN {_delete} END"
        )


def _present(db):
    expected = {TABLE: DDL, **TRIGGERS}
    actual = {
        r[0]: r[1]
        for r in db.execute(
            "SELECT name,sql FROM sqlite_master WHERE sql IS NOT NULL "
            "AND (lower(name) GLOB 'native_bsa_*' OR lower(tbl_name)='native_bsa_projection')"
        )
    }
    if not actual:
        return False
    if set(actual) != set(expected) or any(
        " ".join(actual[n].split()) != " ".join(sql.split())
        for n, sql in expected.items()
    ):
        raise ValueError("incompatible native BSC association projection")
    return True


def _identity(store, db, row):
    from .bsc_association import VERSION
    from .bsc_projection import _identity as source_identity

    return json.dumps([VERSION, source_identity(store, db, row)], separators=(",", ":"))


def prepare(store, db, rows):
    """Compute within explicit rebuild's transaction, before its final source check."""
    from .bsc_association import _atom, _field

    prepared = []
    for row in rows:
        parts = row["content"].split(" | ")
        if len(parts) != 3:
            continue
        try:
            subject, relation, value = [_field(p) for p in parts]
        except ValueError:
            continue
        key = holographic.bind(_atom("subject", subject), _atom("relation", relation))
        value_vector = _atom("value", value)
        binding = holographic.bind(key, value_vector)
        payload = [
            v.to_bytes(holographic.DEFAULT_DIMENSIONS // 8, "big")
            for v in (binding, value_vector)
        ]
        prepared.append(
            (
                row["id"],
                _identity(store, db, row),
                *payload,
                hashlib.sha256(b"".join(payload)).hexdigest(),
            )
        )
    return prepared


def publish(db, prepared):
    """Join the caller-owned rebuild transaction; no commits or read-time writes."""
    present = _present(db)
    if not prepared:
        return
    if not present:
        db.execute(DDL)
        for statement in TRIGGERS.values():
            db.execute(statement)
    for record in prepared:
        db.execute(
            "INSERT OR REPLACE INTO native_bsa_projection VALUES(?,?,?,?,?)", record
        )
        saved = db.execute(
            "SELECT * FROM native_bsa_projection WHERE fact_id=?", (record[0],)
        ).fetchone()
        if saved is None or tuple(saved) != record:
            raise ValueError("native BSC association projection readback failed")


def lookup(store, candidates):
    """Only exact identities for already-authorized candidates; no admission authority."""
    result = {}
    try:
        with store.read_connection() as db:
            if not _present(db):
                return result
            # Reject malformed persisted fields inside SQLite, before Python
            # materializes a payload. Read-time repair remains forbidden.
            for candidate in candidates:
                row = db.execute(
                    "SELECT identity,binding,value_vector,payload_sha256 FROM native_bsa_projection "
                    "WHERE fact_id=? AND identity=? AND "
                    "typeof(binding)='blob' AND length(binding)=? AND typeof(value_vector)='blob' AND length(value_vector)=? "
                    "AND typeof(payload_sha256)='text' AND length(CAST(payload_sha256 AS BLOB))=64",
                    (
                        candidate["id"],
                        _identity(store, db, candidate),
                        holographic.DEFAULT_DIMENSIONS // 8,
                        holographic.DEFAULT_DIMENSIONS // 8,
                    ),
                ).fetchone()
                if (
                    row is not None
                    and row[0] == _identity(store, db, candidate)
                    and all(
                        isinstance(v, bytes)
                        and len(v) == holographic.DEFAULT_DIMENSIONS // 8
                        for v in row[1:3]
                    )
                    and hashlib.sha256(row[1] + row[2]).hexdigest() == row[3]
                ):
                    result[candidate["id"]] = tuple(
                        int.from_bytes(v, "big") for v in row[1:3]
                    )
    except (sqlite3.Error, ValueError, TypeError, KeyError):
        return {}
    return result
