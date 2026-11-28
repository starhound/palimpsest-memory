"""Mutation fences and cleanup obligations in the existing #9 outbox.

No backend discovery, model calls, worker daemon, or evidence deletion here.
"""

import uuid


def initialize(db):
    # Publish fences and their schema together; concurrent writers cannot slip
    # between adding revisions and installing the invalidation triggers.
    # Admission ordering: with no active transaction, BEGIN IMMEDIATE takes
    # the write lock before the schema reads in _initialize. A bare SAVEPOINT
    # opens a deferred transaction whose read snapshot can go stale while a
    # concurrent Store startup commits; the first write upgrade below then
    # fails with an immediate SQLITE_BUSY that busy_timeout cannot retry.
    if db.in_transaction:
        db.execute("SAVEPOINT vector_invalidation_schema")
        try:
            _initialize(db)
        except BaseException:
            db.execute("ROLLBACK TO vector_invalidation_schema")
            db.execute("RELEASE vector_invalidation_schema")
            raise
        db.execute("RELEASE vector_invalidation_schema")
        return
    db.execute("BEGIN IMMEDIATE")
    try:
        _initialize(db)
    except BaseException:
        db.execute("ROLLBACK")
        raise
    db.execute("COMMIT")


def _initialize(db):
    columns = {r[1] for r in db.execute("PRAGMA table_info(memories)")}
    if "vector_revision" not in columns:
        db.execute(
            "ALTER TABLE memories ADD COLUMN vector_revision TEXT NOT NULL DEFAULT ''"
        )
    columns = {r[1] for r in db.execute("PRAGMA table_info(forget_cleanup_jobs)")}
    for name, definition in (
        ("generation", "TEXT NOT NULL DEFAULT ''"),
        ("not_before", "TEXT"),
        ("unknown_target", "INTEGER NOT NULL DEFAULT 1 CHECK(unknown_target IN (0,1))"),
    ):
        if name not in columns:
            db.execute(
                f"ALTER TABLE forget_cleanup_jobs ADD COLUMN {name} {definition}"
            )
    db.execute(
        "CREATE TABLE IF NOT EXISTS embeddings (fact_id TEXT PRIMARY KEY, vector TEXT, model TEXT)"
    )
    db.execute("""CREATE TABLE IF NOT EXISTS vector_materializations (
        fact_id TEXT NOT NULL, target_id TEXT NOT NULL,
        write_generation TEXT NOT NULL, satisfied_generation TEXT NOT NULL DEFAULT '',
        PRIMARY KEY(fact_id,target_id))""")
    db.execute(
        "INSERT OR IGNORE INTO schema_meta(key,value) VALUES('vector_mutation_generation','0')"
    )
    fields = (
        "id",
        "content",
        "namespace",
        "workspace",
        "status",
        "source",
        "category",
        "memory_type",
        "preference_state",
        "t_valid",
        "t_invalid",
        "parent_id",
        "document_name",
        "chain_root",
        "created_at",
        "stale_checked_at",
        "superseded_by",
        "visibility",
        "owner_agent",
        "owner_deployment",
        "provenance_status",
        "provenance_complete",
        "provenance_ref",
        "provenance_hash",
        "provenance_version",
        "stale_status",
        "stale_source_hash",
        "stale_source_version",
        "conflict_status",
        "conflict_group",
        "filtered_reason",
        "support_score",
        "threshold_version",
        "rejection_reason",
    )
    changed = " OR ".join(f"OLD.{f} IS NOT NEW.{f}" for f in fields)

    def enqueue(prefix):
        return f"""INSERT INTO forget_cleanup_jobs
            (job_id,namespace,workspace,fact_id,resource,created_at,updated_at,generation,unknown_target)
            VALUES(lower(hex(randomblob(16))),{prefix}.namespace,{prefix}.workspace,
                   {prefix}.id,'vector_store',strftime('%Y-%m-%dT%H:%M:%fZ','now'),
                   strftime('%Y-%m-%dT%H:%M:%fZ','now'),lower(hex(randomblob(16))),
                   COALESCE((SELECT MAX(unknown_target) FROM forget_cleanup_jobs WHERE fact_id={prefix}.id),1))
            ON CONFLICT(namespace,workspace,fact_id,resource) DO UPDATE SET
                status='pending',generation=excluded.generation,not_before=NULL,
                last_error=NULL,completed_at=NULL,updated_at=excluded.updated_at;"""

    # Revision changes cannot be restored by restoring the source bytes (ABA).
    # Insert revisions also distinguish deletion followed by ID reuse.
    db.executescript(f"""
        CREATE TRIGGER IF NOT EXISTS vector_source_insert AFTER INSERT ON memories BEGIN
            UPDATE memories SET vector_revision=lower(hex(randomblob(16))) WHERE id=NEW.id;
            UPDATE schema_meta SET value=CAST(value AS INTEGER)+1 WHERE key='vector_mutation_generation';
        END;
        CREATE TRIGGER IF NOT EXISTS vector_source_update AFTER UPDATE OF {",".join(fields)}
            ON memories WHEN {changed} BEGIN
            UPDATE memories SET vector_revision=lower(hex(randomblob(16))) WHERE id=NEW.id;
            DELETE FROM embeddings WHERE fact_id=OLD.id;
            {enqueue("NEW")}
            UPDATE schema_meta SET value=CAST(value AS INTEGER)+1 WHERE key='vector_mutation_generation';
        END;
        CREATE TRIGGER IF NOT EXISTS vector_source_delete AFTER DELETE ON memories BEGIN
            DELETE FROM embeddings WHERE fact_id=OLD.id;
            {enqueue("OLD")}
            UPDATE schema_meta SET value=CAST(value AS INTEGER)+1 WHERE key='vector_mutation_generation';
        END;
        CREATE TRIGGER IF NOT EXISTS vector_source_id_change AFTER UPDATE OF id ON memories
            WHEN OLD.id IS NOT NEW.id BEGIN
            {enqueue("OLD")}
        END;
    """)
    for operation, prefix in (("INSERT", "NEW"), ("UPDATE", "NEW"), ("DELETE", "OLD")):
        db.executescript(f"""
            CREATE TRIGGER IF NOT EXISTS vector_retention_{operation.lower()}
                AFTER {operation} ON retention BEGIN
                UPDATE memories SET vector_revision=lower(hex(randomblob(16)))
                    WHERE id={prefix}.fact_id;
                INSERT INTO forget_cleanup_jobs
                    (job_id,namespace,workspace,fact_id,resource,created_at,updated_at,generation)
                SELECT lower(hex(randomblob(16))),namespace,workspace,id,'vector_store',
                    strftime('%Y-%m-%dT%H:%M:%fZ','now'),strftime('%Y-%m-%dT%H:%M:%fZ','now'),
                    lower(hex(randomblob(16))) FROM memories WHERE id={prefix}.fact_id
                ON CONFLICT(namespace,workspace,fact_id,resource) DO UPDATE SET
                    status='pending',generation=excluded.generation,not_before=NULL,
                    last_error=NULL,completed_at=NULL,updated_at=excluded.updated_at;
                DELETE FROM embeddings WHERE fact_id={prefix}.fact_id;
                UPDATE schema_meta SET value=CAST(value AS INTEGER)+1 WHERE key='vector_mutation_generation';
            END;
        """)


def enqueue(store, db, fact_id, target_id=None, unknown_prior=False):
    """Bind the known destination atomically with durable write intent.

    Existing unknown obligations are sticky. Neither current configuration nor
    successful enrichment is a reviewed adoption of historical destinations.
    """
    now = store._now(db)
    generation = uuid.uuid4().hex
    db.execute(
        """INSERT INTO forget_cleanup_jobs
        (job_id,namespace,workspace,fact_id,resource,created_at,updated_at,generation,unknown_target)
        VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(namespace,workspace,fact_id,resource)
        DO UPDATE SET status='pending',generation=excluded.generation,not_before=NULL,
            unknown_target=MAX(forget_cleanup_jobs.unknown_target,excluded.unknown_target),
            completed_at=NULL,last_error=NULL,updated_at=excluded.updated_at""",
        (
            uuid.uuid4().hex,
            store.namespace,
            store.workspace,
            fact_id,
            "vector_store",
            now,
            now,
            generation,
            int(not target_id or unknown_prior),
        ),
    )
    if target_id:
        db.execute(
            """INSERT INTO vector_materializations(fact_id,target_id,write_generation)
            VALUES(?,?,?) ON CONFLICT(fact_id,target_id) DO UPDATE SET
            write_generation=excluded.write_generation,satisfied_generation='' """,
            (fact_id, target_id, generation),
        )
    return generation


def acknowledge(store, db, job, target_id):
    """Satisfy only this destination in the still-current cleanup generation."""
    current = db.execute(
        "SELECT * FROM forget_cleanup_jobs WHERE job_id=? AND generation=? AND status='pending'",
        (job["job_id"], job["generation"]),
    ).fetchone()
    if current is None:
        return False
    db.execute(
        "UPDATE vector_materializations SET satisfied_generation=? WHERE fact_id=? AND target_id=?",
        (job["generation"], job["fact_id"], target_id),
    )
    return finish(store, db, current)


def finish(store, db, job):
    bindings = db.execute(
        "SELECT satisfied_generation FROM vector_materializations WHERE fact_id=?",
        (job["fact_id"],),
    ).fetchall()
    if (
        job["unknown_target"]
        or not bindings
        or any(r[0] != job["generation"] for r in bindings)
    ):
        return False
    # A successful delete today does not discharge tomorrow's expiry obligation.
    expiry = db.execute(
        "SELECT expires_at FROM retention WHERE fact_id=?", (job["fact_id"],)
    ).fetchone()
    now = store._now(db)
    future = (
        expiry
        and expiry[0]
        and db.execute(
            "SELECT palimpsest_instant(?) > palimpsest_instant(?)", (expiry[0], now)
        ).fetchone()[0]
    )
    changed = db.execute(
        """UPDATE forget_cleanup_jobs SET status=?,not_before=?,last_error=NULL,
        updated_at=?,completed_at=? WHERE job_id=? AND generation=? AND status='pending'""",
        (
            "pending" if future else "complete",
            expiry[0] if future else None,
            now,
            None if future else now,
            job["job_id"],
            job["generation"],
        ),
    )
    return bool(changed.rowcount)


def due_sql(column="not_before"):
    """One fail-closed due predicate; only fixed internal column names allowed."""
    if column not in {"not_before", "j.not_before"}:
        raise ValueError("unsupported cleanup due column")
    return (
        f"({column} IS NULL OR palimpsest_instant({column}) IS NULL "
        f"OR palimpsest_instant({column})<=palimpsest_instant("
        "strftime('%Y-%m-%dT%H:%M:%fZ','now')))"
    )


def retry(store, db, job, reason):
    """Record a failed attempt only on the exact still-pending generation."""
    return db.execute(
        "UPDATE forget_cleanup_jobs SET retry_count=retry_count+1,last_error=?,updated_at=? "
        "WHERE job_id=? AND generation=? AND status='pending'",
        (reason, store.clock(db), job["job_id"], job["generation"]),
    ).rowcount


def candidate_jobs(db, candidate_ids):
    """Request-local facts/obligations; caller has already bounded eligibility."""
    if not candidate_ids:
        return set(), set()
    marks = ",".join("?" for _ in candidate_ids)
    jobs = db.execute(
        f"SELECT fact_id, status, {due_sql()} AS due "
        f"FROM forget_cleanup_jobs WHERE fact_id IN ({marks})",
        candidate_ids,
    ).fetchall()
    return (
        {job["fact_id"] for job in jobs},
        {job["fact_id"] for job in jobs if job["status"] == "pending" and job["due"]},
    )


def pending(db, fact_id):
    return (
        db.execute(
            "SELECT 1 FROM forget_cleanup_jobs WHERE fact_id=? AND status='pending' AND "
            + due_sql()
            + " LIMIT 1",
            (fact_id,),
        ).fetchone()
        is not None
    )


def unexpired(db, fact_id, as_of=None):
    return (
        db.execute(
            """SELECT 1 FROM retention WHERE fact_id=? AND expires_at IS NOT NULL
        AND (palimpsest_instant(expires_at) IS NULL OR palimpsest_instant(expires_at)
             <=palimpsest_instant(COALESCE(?,strftime('%Y-%m-%dT%H:%M:%fZ','now'))))""",
            (fact_id, as_of),
        ).fetchone()
        is None
    )
