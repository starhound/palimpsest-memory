"""Owner-authorized refresh scheduling shared by engine processes.

Attaching a source records a recurring delegation. Jobs recheck the originating
credential and serialize refreshes through SQLite leases; provider tokens never
enter the job table. Constructors and reads do not initialize schema.
"""

import json
import os
import secrets
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone

from contracts.operations import IdempotencyConflict

from palimpsest.domains.storage.security import Principal

_CONTEXT = threading.local()
LEASE_SECONDS = 300
DEFAULT_INTERVAL = 120
HISTORY_LIMIT = 50


def _writes_enabled(service):
    check = getattr(service, "writes_enabled", None)
    return check() if callable(check) else not getattr(service.store, "read_only", False)


def _exists(db):
    return bool(
        db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='source_refresh_jobs'"
        ).fetchone()
    )


def register_refresh_job(db, source_id, principal, interval_seconds=DEFAULT_INTERVAL):
    if not db.in_transaction:
        raise ValueError("refresh registration requires a transaction")
    if type(interval_seconds) is not int or (
        interval_seconds not in (0,) and not 15 <= interval_seconds <= 86400
    ):
        raise ValueError("refresh interval must be zero or 15 to 86400 seconds")
    if getattr(principal, "role", None) not in {"read-write", "admin"}:
        raise PermissionError("source refresh delegation requires write permission")
    credential = getattr(principal, "credential_id", None)
    if not isinstance(credential, str) or not credential:
        raise PermissionError("source refresh requires a registry credential")
    db.execute("""CREATE TABLE IF NOT EXISTS source_refresh_jobs(
        source_id TEXT PRIMARY KEY, credential_id TEXT NOT NULL,
        interval_seconds INTEGER NOT NULL, next_due REAL NOT NULL,
        lease_id TEXT, lease_until REAL, last_attempt REAL, last_success REAL,
        last_error TEXT, failures INTEGER NOT NULL DEFAULT 0)""")
    db.execute(
        "CREATE INDEX IF NOT EXISTS source_refresh_due ON source_refresh_jobs(next_due,lease_until)"
    )
    db.execute(
        """INSERT INTO source_refresh_jobs(source_id,credential_id,interval_seconds,next_due)
        VALUES(?,?,?,?) ON CONFLICT(source_id) DO UPDATE SET
        credential_id=excluded.credential_id,interval_seconds=excluded.interval_seconds""",
        (source_id, credential, interval_seconds, time.time() + interval_seconds),
    )


def record_refresh_success(db, source_id, principal):
    """Called in the same transaction that publishes source data and its cursor."""
    if not _exists(db):
        return
    held = getattr(_CONTEXT, "lease", None)
    row = db.execute(
        "SELECT lease_id,interval_seconds FROM source_refresh_jobs WHERE source_id=?",
        (source_id,),
    ).fetchone()
    if row is None:
        return
    if row["lease_id"] and held != (source_id, row["lease_id"]):
        raise IdempotencyConflict("source refresh lease changed")
    now = time.time()
    db.execute(
        """UPDATE source_refresh_jobs SET credential_id=?,last_success=?,
        next_due=?,last_error=NULL,failures=0 WHERE source_id=?""",
        (principal.credential_id, now, now + row["interval_seconds"], source_id),
    )


def _renew(store, source_id, lease_id, stop):
    while not stop.wait(30):
        try:
            with store.transaction() as db:
                changed = db.execute(
                    "UPDATE source_refresh_jobs SET lease_until=? WHERE source_id=? AND lease_id=?",
                    (time.time() + LEASE_SECONDS, source_id, lease_id),
                ).rowcount
            if not changed:
                return
        except Exception:
            return  # Publication still checks exact lease ownership.


@contextmanager
def refresh_lease(store, source_id, principal):
    previous = getattr(_CONTEXT, "lease", None)
    if previous is not None:
        if previous[0] != source_id:
            raise IdempotencyConflict("another source refresh is active")
        yield
        return
    lease_id = secrets.token_hex(16)
    now = time.time()
    with store.transaction() as db:
        if (
            not _exists(db)
            or not db.execute(
                "SELECT 1 FROM source_refresh_jobs WHERE source_id=?", (source_id,)
            ).fetchone()
        ):
            register_refresh_job(db, source_id, principal)
        row = db.execute(
            "SELECT lease_id,lease_until FROM source_refresh_jobs WHERE source_id=?",
            (source_id,),
        ).fetchone()
        if row["lease_id"] and (row["lease_until"] or 0) > now:
            raise IdempotencyConflict("source refresh already in progress")
        db.execute(
            "UPDATE source_refresh_jobs SET lease_id=?,lease_until=?,last_attempt=? WHERE source_id=?",
            (lease_id, now + LEASE_SECONDS, now, source_id),
        )
    _CONTEXT.lease = (source_id, lease_id)
    stopped = threading.Event()
    heartbeat = threading.Thread(
        target=_renew, args=(store, source_id, lease_id, stopped), daemon=True
    )
    heartbeat.start()
    failed = True
    try:
        yield
        failed = False
    finally:
        stopped.set()
        heartbeat.join(1)
        _CONTEXT.lease = previous
        with store.transaction() as db:
            if failed:
                row = db.execute(
                    "SELECT failures,interval_seconds FROM source_refresh_jobs WHERE source_id=? AND lease_id=?",
                    (source_id, lease_id),
                ).fetchone()
                if row:
                    delay = min(
                        3600,
                        max(15, row["interval_seconds"]) * 2 ** min(row["failures"], 5),
                    )
                    db.execute(
                        "UPDATE source_refresh_jobs SET failures=failures+1,last_error='refresh_failed',next_due=? WHERE source_id=? AND lease_id=?",
                        (time.time() + delay, source_id, lease_id),
                    )
            db.execute(
                "UPDATE source_refresh_jobs SET lease_id=NULL,lease_until=NULL WHERE source_id=? AND lease_id=?",
                (source_id, lease_id),
            )


def _stamp(value):
    return (
        datetime.fromtimestamp(value, timezone.utc).isoformat()
        if value is not None
        else None
    )


def refresh_status(db, source_ids):
    if not source_ids or not _exists(db):
        return {}
    output = {}
    for source_id in source_ids:
        row = db.execute(
            "SELECT * FROM source_refresh_jobs WHERE source_id=?", (source_id,)
        ).fetchone()
        if row is not None:
            output[source_id] = {
                "mode": "scheduled" if row["interval_seconds"] else "manual",
                "interval_seconds": row["interval_seconds"],
                "next_due": _stamp(row["next_due"]),
                "last_attempt": _stamp(row["last_attempt"]),
                "last_success": _stamp(row["last_success"]),
                "state": "running"
                if row["lease_id"] and (row["lease_until"] or 0) > time.time()
                else "error"
                if row["last_error"]
                else "waiting",
                "error_code": row["last_error"],
            }
    return output


def _ensure_history(db):
    db.execute(
        """CREATE TABLE IF NOT EXISTS source_refresh_runs(
            run_id TEXT PRIMARY KEY, source_id TEXT NOT NULL,
            started_at REAL NOT NULL, finished_at REAL NOT NULL,
            state TEXT NOT NULL CHECK(state IN ('completed','partial','failed')),
            revision TEXT, metrics_json TEXT NOT NULL,
            failure_code TEXT, failure_stage TEXT, failure_reason TEXT)"""
    )
    db.execute(
        "CREATE INDEX IF NOT EXISTS source_refresh_runs_recent ON source_refresh_runs(source_id,finished_at DESC,run_id DESC)"
    )


def _safe_metrics(metrics):
    allowed = {
        "new_chunks",
        "reused_chunks",
        "withdrawn_documents",
        "skipped_items",
        "withdrawn_skipped_items",
        "policy_withdrawals",
    }
    safe = {
        key: value
        for key, value in metrics.items()
        if key in allowed and type(value) is int and 0 <= value <= 1_000_000
    } if isinstance(metrics, dict) else {}
    coverage = metrics.get("coverage") if isinstance(metrics, dict) else None
    if coverage in {"full_inventory", "incremental", "partial"}:
        safe["coverage"] = coverage
    return safe


def record_refresh_run(
    db,
    source_id,
    *,
    started_at,
    finished_at=None,
    state,
    revision=None,
    metrics=None,
    failure=None,
):
    """Persist a content-free, bounded receipt for an actual refresh attempt."""
    if not db.in_transaction:
        raise ValueError("refresh history requires a transaction")
    if state not in {"completed", "partial", "failed"}:
        raise ValueError("invalid refresh history state")
    if not isinstance(source_id, str) or not source_id or len(source_id) > 256:
        raise ValueError("invalid refresh history source")
    if type(started_at) not in {int, float} or started_at < 0:
        raise ValueError("invalid refresh history start time")
    finished_at = time.time() if finished_at is None else finished_at
    if type(finished_at) not in {int, float} or finished_at < started_at:
        finished_at = max(time.time(), started_at)
    if not isinstance(revision, str) or not revision or len(revision) > 256:
        revision = None
    failure = failure if isinstance(failure, dict) else {}
    code = failure.get("code")
    stage = failure.get("stage")
    reason = failure.get("reason")
    code = code if code in {
        "provider_unavailable", "provider_access_lost", "source_parse_failed",
        "source_changed", "refresh_in_progress", "refresh_failed",
    } else None
    stage = stage if stage in {"fetch", "parse", "publish"} else None
    reason = reason if reason in {
        "invalid_text_encoding", "no_extractable_text", "parser_unavailable",
        "parser_timeout", "parser_failed", "unsupported_format",
        "document_limit", "invalid_document", "document_parse_failed",
    } else None
    _ensure_history(db)
    db.execute(
        "INSERT INTO source_refresh_runs(run_id,source_id,started_at,finished_at,state,revision,metrics_json,failure_code,failure_stage,failure_reason) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (
            secrets.token_hex(16), source_id, float(started_at), float(finished_at),
            state, revision, json.dumps(_safe_metrics(metrics), sort_keys=True),
            code, stage, reason,
        ),
    )
    db.execute(
        "DELETE FROM source_refresh_runs WHERE source_id=? AND run_id NOT IN (SELECT run_id FROM source_refresh_runs WHERE source_id=? ORDER BY finished_at DESC,run_id DESC LIMIT ?)",
        (source_id, source_id, HISTORY_LIMIT),
    )


def refresh_history(db, source_id, limit=10):
    """Read a bounded run window; never creates history schema on a read."""
    if type(limit) is not int or not 1 <= limit <= 20:
        raise ValueError("refresh history limit must be between 1 and 20")
    running = False
    if _exists(db):
        job = db.execute(
            "SELECT lease_id,lease_until FROM source_refresh_jobs WHERE source_id=?",
            (source_id,),
        ).fetchone()
        running = bool(
            job and job["lease_id"] and (job["lease_until"] or 0) > time.time()
        )
    exists = bool(
        db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='source_refresh_runs'"
        ).fetchone()
    )
    if not exists:
        return {
            "source_id": source_id,
            "history_state": "unavailable",
            "history_window": "History is unavailable before this engine began recording outcomes",
            "runs": [],
            "total_runs": None,
            "truncated": None,
            "running": running,
        }
    total = db.execute(
        "SELECT count(*) FROM source_refresh_runs WHERE source_id=?", (source_id,)
    ).fetchone()[0]
    rows = db.execute(
        "SELECT * FROM source_refresh_runs WHERE source_id=? ORDER BY finished_at DESC,run_id DESC LIMIT ?",
        (source_id, limit),
    ).fetchall()
    return {
        "source_id": source_id,
        "history_state": "available",
        "history_window": "Most recent 50 retained runs; older dropped count unavailable",
        "runs": [
            {
                "run_id": row["run_id"],
                "started_at": _stamp(row["started_at"]),
                "finished_at": _stamp(row["finished_at"]),
                "state": row["state"],
                "revision": row["revision"],
                "metrics": json.loads(row["metrics_json"]),
                "failure": {
                    key: row[column]
                    for key, column in (
                        ("code", "failure_code"),
                        ("stage", "failure_stage"),
                        ("reason", "failure_reason"),
                    )
                    if row[column] is not None
                } or None,
            }
            for row in rows
        ],
        "total_runs": total,
        "truncated": total > len(rows),
        "running": running,
    }


class SourceRefreshScheduler:
    def __init__(self, service):
        self.service = service
        self.stop_event = threading.Event()
        self.thread = None

    def _due(self):
        store = self.service.store
        with store._connection() as db:
            if not _exists(db):
                return None
            return db.execute(
                """SELECT j.source_id,j.credential_id,s.generation FROM source_refresh_jobs j
                JOIN knowledge_sources s ON s.id=j.source_id
                WHERE s.namespace=? AND s.workspace=? AND s.state='active' AND j.interval_seconds>0
                AND j.next_due<=? AND (j.lease_id IS NULL OR j.lease_until<=?)
                ORDER BY j.next_due,j.source_id LIMIT 1""",
                (store.namespace, store.workspace, time.time(), time.time()),
            ).fetchone()

    def _principal(self, credential_id):
        store = self.service.store
        with store._connection() as db:
            row = db.execute(
                """SELECT p.id,p.agent,p.deployment,p.role,c.id credential_id
                FROM credentials c JOIN principals p ON p.id=c.principal_id
                JOIN principal_workspaces w ON w.principal_id=p.id
                WHERE c.id=? AND c.revoked_at IS NULL AND p.revoked_at IS NULL
                AND w.workspace=? AND p.role IN ('read-write','admin')""",
                (credential_id, store.workspace),
            ).fetchone()
        return (
            Principal(
                row["id"],
                row["agent"],
                row["deployment"],
                store.workspace,
                row["role"],
                row["credential_id"],
            )
            if row
            else None
        )

    def run_once(self):
        if not _writes_enabled(self.service):
            return False
        job = self._due()
        if job is None:
            return False
        principal = self._principal(job["credential_id"])
        if principal is None:
            with self.service.store.transaction() as db:
                db.execute(
                    "UPDATE source_refresh_jobs SET last_error='authorization_revoked',next_due=? WHERE source_id=?",
                    (time.time() + 3600, job["source_id"]),
                )
            return False
        try:
            with refresh_lease(self.service.store, job["source_id"], principal):
                self.service.dispatch(
                    "source_refresh",
                    {
                        "source_id": job["source_id"],
                        "expected_generation": job["generation"],
                    },
                    principal=principal,
                )
            return True
        except Exception:
            return False  # Lease context records a fixed error, never provider diagnostics.

    def start(self):
        if self.thread is not None or not _writes_enabled(self.service):
            return

        def work():
            while not self.stop_event.is_set():
                try:
                    worked = self.run_once()
                except Exception:
                    worked = False
                if not worked:
                    self.stop_event.wait(5)

        self.thread = threading.Thread(
            target=work, name="palimpsest-source-refresh", daemon=True
        )
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        if self.thread is not None:
            self.thread.join(2)


def start_source_refresh(service):
    # Read-only startup has no background writer capability; avoid even
    # constructing a scheduler (and leave missing extension schemas absent).
    if not _writes_enabled(service):
        return None
    value = os.environ.get("PALIMPSEST_SOURCE_REFRESH_ENABLED", "1").lower()
    if value not in {"0", "1", "false", "true", "no", "yes"}:
        raise ValueError("PALIMPSEST_SOURCE_REFRESH_ENABLED must be a boolean")
    scheduler = SourceRefreshScheduler(service)
    if value in {"1", "true", "yes"}:
        scheduler.start()
    return scheduler
