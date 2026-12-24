"""Optional exact-content snapshots for explicitly linked experimental BSC rows.

Derived integrity metadata, not source authenticity or semantic entailment.
Only explicit projection producers create this table. Reads never adopt old rows.
"""

import hashlib

TABLE = "bsc_source_bindings_v1"
DDL = """CREATE TABLE bsc_source_bindings_v1 (
    projection_id TEXT PRIMARY KEY,
    database_id TEXT NOT NULL,
    namespace TEXT NOT NULL,
    workspace TEXT NOT NULL,
    memory_id TEXT NOT NULL,
    content_sha256 TEXT NOT NULL CHECK(length(content_sha256)=64)
)"""


def _present(db, *, create=False):
    row = db.execute(
        "SELECT type,sql FROM sqlite_master WHERE name=?", (TABLE,)
    ).fetchone()
    if row is None and create:
        db.execute(DDL)
        return True
    if row is None:
        return False
    if row[0] != "table" or " ".join(row[1].split()) != " ".join(DDL.split()):
        raise ValueError("incompatible experimental BSC source binding schema")
    return True


def capture(store, db, projection_id, memory_id):
    """Persist the source snapshot in the projection producer's transaction."""
    if memory_id is None:
        return
    row = db.execute(
        "SELECT id,content FROM memories WHERE id=? AND namespace=? AND workspace=?",
        (memory_id, store.namespace, store.workspace),
    ).fetchone()
    if row is None:
        return
    _present(db, create=True)
    database_id = db.execute(
        "SELECT value FROM schema_meta WHERE key='database_id'"
    ).fetchone()[0]
    db.execute(
        "INSERT INTO bsc_source_bindings_v1 VALUES(?,?,?,?,?,?)",
        (
            projection_id,
            database_id,
            store.namespace,
            store.workspace,
            memory_id,
            hashlib.sha256(row["content"].encode("utf-8")).hexdigest(),
        ),
    )
    if not matches(store, db, projection_id, row):
        raise ValueError("experimental BSC source binding not retained")


def matches(store, db, projection_id, source):
    """Require the original exact snapshot after independent source admission."""
    if not _present(db):
        return False
    database_id = db.execute(
        "SELECT value FROM schema_meta WHERE key='database_id'"
    ).fetchone()[0]
    return (
        db.execute(
            "SELECT 1 FROM bsc_source_bindings_v1 WHERE projection_id=? AND database_id=? "
            "AND namespace=? AND workspace=? AND memory_id=? AND content_sha256=?",
            (
                projection_id,
                database_id,
                store.namespace,
                store.workspace,
                source["id"],
                hashlib.sha256(source["content"].encode("utf-8")).hexdigest(),
            ),
        ).fetchone()
        is not None
    )


def purge_expired(store, db):
    """Retire scoped derived snapshots inside the caller's write transaction."""
    present = _present(db)
    scope = (store.namespace, store.workspace)
    targets = db.execute(
        "SELECT id,memory_id FROM bsc_projections WHERE namespace=? AND workspace=? "
        "AND (status='invalidated' OR (expires_at IS NOT NULL AND expires_at <= strftime('%Y-%m-%dT%H:%M:%fZ', 'now')))",
        scope,
    ).fetchall()
    if present:
        database_id = db.execute(
            "SELECT value FROM schema_meta WHERE key='database_id'"
        ).fetchone()[0]
        # Refuse ambiguous ownership before retiring any selected binding.
        for row in targets:
            binding = db.execute(
                "SELECT database_id,namespace,workspace,memory_id FROM bsc_source_bindings_v1 WHERE projection_id=?",
                (row["id"],),
            ).fetchone()
            if binding is not None and tuple(binding) != (
                database_id,
                *scope,
                row["memory_id"],
            ):
                raise ValueError("BSC projection retirement identity mismatch")
        for row in targets:
            db.execute(
                "DELETE FROM bsc_source_bindings_v1 WHERE projection_id=? AND database_id=? AND namespace=? AND workspace=? AND memory_id=?",
                (row["id"], database_id, *scope, row["memory_id"]),
            )
    for row in targets:
        db.execute(
            "DELETE FROM bsc_projections WHERE id=? AND namespace=? AND workspace=?",
            (row["id"], *scope),
        )
    for row in targets:
        if db.execute(
            "SELECT 1 FROM bsc_projections WHERE id=?", (row["id"],)
        ).fetchone() is not None or (
            present
            and db.execute(
                "SELECT 1 FROM bsc_source_bindings_v1 WHERE projection_id=?",
                (row["id"],),
            ).fetchone()
            is not None
        ):
            raise ValueError("BSC projection retirement not retained")
    return len(targets)
