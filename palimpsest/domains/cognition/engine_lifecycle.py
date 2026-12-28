"""Durable working sets and an incremental, policy-controlled maintenance lifecycle.

A working set is an explicit, exact pin of 1-32 source ``(id, revision)`` pairs
made by a confirmed ``bind``. It stores references only, never content. Every
read goes back to the authenticated source: ``output`` returns content only when
two consecutive exact snapshots agree with the pins, so a revoked, forgotten,
superseded or unreachable record yields no output. Revoked or changed evidence
invalidates the whole set permanently (no refresh, no silent re-pin); the caller
must forget and bind again.

Working-set records live in a ``WorkingSetStore``: ``SQLiteWorkingSets`` (private
local file) or ``OpenSearchWorkingSets`` (scoped CAS aggregates on a dedicated
index). Scheduling state (next due time, failure backoff, cursors, the hook queue)
is operational and always local SQLite. Nothing runs unless an explicit
``MaintenancePolicy`` names who authorized it and which actions are allowed.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
import threading
import time
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from palimpsest.authority_client import AuthorityClientError
from palimpsest.cognition import (
    Authority,
    Native,
    _Unavailable,
    _validate_bind_ids,
    validate_bind_selection,
)
from palimpsest.domains.cognition.materialization import Features, Materializer
from palimpsest.domains.review.candidate_adjudication import PersonalPolicy
from palimpsest.opensearch_aggregate import AggregateConflict, AggregateNotFound
from palimpsest.security import AuthenticationError

SCHEMA = "cognition-working-set-v1"
POLICY_VERSION = "cognition-maintenance-v1"
MAX_BACKOFF_S = 86400
MAX_INBOX = 4096
_CANDIDATE_ID = re.compile(r"candidate-[0-9a-f]{64}\Z")
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}\Z")
# Outages and unreadable authority state are not evidence of revocation.
_TRANSIENT = (AuthenticationError, AuthorityClientError, _Unavailable, TimeoutError,
              ConnectionError, sqlite3.Error)


class WorkingSetConflict(Exception):
    """A request id is bound to different content, or the record revision moved."""


class ScopeMismatch(Exception):
    """The configured source is not the scope that owns this working set."""


def _digest(*parts: Any) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True, allow_nan=False,
                                     separators=(",", ":")).encode()).hexdigest()


def _name(value: object, field: str) -> str:
    if not isinstance(value, str) or not _NAME.fullmatch(value):
        raise ValueError(f"invalid {field}")
    return value


def _ref(row: dict[str, Any]) -> dict[str, str]:
    return {"id": row["id"], "revision": row["revision"]}


# --------------------------------------------------------------------------------------
# Private local state
# --------------------------------------------------------------------------------------
def open_private_db(directory: str | os.PathLike, filename: str = "engine.db") -> sqlite3.Connection:
    """Open ``filename`` in a dedicated mode-0700 directory owned by this user."""
    root = Path(directory).absolute()
    root.mkdir(mode=0o700, exist_ok=True)
    info = root.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o700):
        raise PermissionError("private directory required")
    path = root / filename
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600):
            raise PermissionError("private regular file required")
    finally:
        os.close(fd)
    db = sqlite3.connect(path, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA trusted_schema=OFF")
    db.execute("PRAGMA secure_delete=ON")
    db.execute("PRAGMA temp_store=MEMORY")
    db.execute("PRAGMA busy_timeout=5000")
    return db


class State:
    """Local scheduling state: due times, backoff, cursors, hook queue, ref index."""

    def __init__(self, db: sqlite3.Connection):
        self.db = db
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS cog_lc_schedule(
              set_id TEXT PRIMARY KEY, owner TEXT NOT NULL, next_due REAL NOT NULL,
              failures INTEGER NOT NULL DEFAULT 0, last_status TEXT, last_checked REAL);
            CREATE TABLE IF NOT EXISTS cog_lc_refs(
              set_id TEXT NOT NULL, ref_id TEXT NOT NULL, PRIMARY KEY(set_id, ref_id));
            CREATE INDEX IF NOT EXISTS cog_lc_refs_by_ref ON cog_lc_refs(ref_id);
            CREATE TABLE IF NOT EXISTS cog_lc_cursor(
              job TEXT PRIMARY KEY, cursor TEXT, next_due REAL NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS cog_lc_queue(
              job TEXT NOT NULL, key TEXT NOT NULL, PRIMARY KEY(job, key));
            CREATE TABLE IF NOT EXISTS cog_lc_sets(
              set_id TEXT PRIMARY KEY, revision INTEGER NOT NULL, payload TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS cog_lc_requests(
              set_id TEXT NOT NULL, request_id TEXT NOT NULL, digest TEXT NOT NULL,
              revision INTEGER NOT NULL, PRIMARY KEY(set_id, request_id));
            CREATE TABLE IF NOT EXISTS cog_lc_meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS cog_lc_reviews(
              candidate_id TEXT PRIMARY KEY, revision INTEGER NOT NULL, policy TEXT NOT NULL,
              outcome TEXT NOT NULL, reviewed_at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS cog_lc_intents(
              candidate_id TEXT PRIMARY KEY, revision INTEGER NOT NULL, action TEXT NOT NULL,
              policy_digest TEXT NOT NULL, content_sha256 TEXT NOT NULL, target TEXT,
              outcome TEXT);
            """)

    def close(self) -> None:
        self.db.close()

    @contextmanager
    def _tx(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        self.db.execute("COMMIT")

    def register(self, set_id: str, owner: str, ref_ids: list[str], due: float) -> None:
        with self._tx():
            self.db.execute("DELETE FROM cog_lc_refs WHERE set_id=?", (set_id,))
            self.db.executemany("INSERT INTO cog_lc_refs VALUES(?,?)",
                                [(set_id, ident) for ident in ref_ids])
            self.db.execute(
                "INSERT INTO cog_lc_schedule(set_id, owner, next_due) VALUES(?,?,?) "
                "ON CONFLICT(set_id) DO UPDATE SET owner=excluded.owner, next_due=excluded.next_due,"
                " failures=0, last_status=NULL", (set_id, owner, due))

    def unregister(self, set_id: str) -> None:
        with self._tx():
            self.db.execute("DELETE FROM cog_lc_refs WHERE set_id=?", (set_id,))
            self.db.execute("DELETE FROM cog_lc_schedule WHERE set_id=?", (set_id,))

    def mark_due(self, ref_ids: list[str], now: float) -> list[str]:
        marked: list[str] = []
        with self._tx():
            for ident in ref_ids:
                for row in self.db.execute("SELECT set_id FROM cog_lc_refs WHERE ref_id=?", (ident,)):
                    if row[0] not in marked:
                        marked.append(row[0])
            for set_id in marked:
                self.db.execute("UPDATE cog_lc_schedule SET next_due=? WHERE set_id=?", (now, set_id))
        return marked

    def mark_all_due(self, now: float) -> None:
        with self._tx():
            self.db.execute("UPDATE cog_lc_schedule SET next_due=?", (now,))

    def due(self, owner: str, now: float, limit: int) -> list[str]:
        return [r[0] for r in self.db.execute(
            "SELECT set_id FROM cog_lc_schedule WHERE owner=? AND next_due<=? "
            "ORDER BY next_due, set_id LIMIT ?", (owner, now, limit))]

    def set_ids(self, owner: str | None = None) -> list[str]:
        if owner is None:
            return [r[0] for r in self.db.execute("SELECT set_id FROM cog_lc_schedule ORDER BY set_id")]
        return [r[0] for r in self.db.execute(
            "SELECT set_id FROM cog_lc_schedule WHERE owner=? ORDER BY set_id", (owner,))]

    def schedule(self, set_id: str) -> dict[str, Any] | None:
        row = self.db.execute("SELECT * FROM cog_lc_schedule WHERE set_id=?", (set_id,)).fetchone()
        return dict(row) if row else None

    def settle(self, set_id: str, status: str, now: float, interval: float) -> None:
        """Record one check. Failures back off exponentially up to a day."""
        with self._tx():
            row = self.db.execute("SELECT failures FROM cog_lc_schedule WHERE set_id=?",
                                  (set_id,)).fetchone()
            if row is None:
                return
            failed = status in ("unavailable", "error")
            failures = row[0] + 1 if failed else 0
            wait = min(interval * (2 ** failures), MAX_BACKOFF_S) if failed else interval
            self.db.execute(
                "UPDATE cog_lc_schedule SET next_due=?, failures=?, last_status=?, last_checked=? "
                "WHERE set_id=?", (now + wait, failures, status, now, set_id))

    def cursor(self, job: str) -> tuple[str | None, float]:
        row = self.db.execute("SELECT cursor, next_due FROM cog_lc_cursor WHERE job=?", (job,)).fetchone()
        return (row[0], row[1]) if row else (None, 0.0)

    def set_cursor(self, job: str, cursor: str | None, next_due: float) -> None:
        with self._tx():
            self.db.execute(
                "INSERT INTO cog_lc_cursor(job, cursor, next_due) VALUES(?,?,?) "
                "ON CONFLICT(job) DO UPDATE SET cursor=excluded.cursor, next_due=excluded.next_due",
                (job, cursor, next_due))

    def enqueue(self, job: str, key: str) -> None:
        with self._tx():
            self.db.execute("INSERT OR IGNORE INTO cog_lc_queue VALUES(?,?)", (job, key))

    def dequeue(self, job: str, limit: int) -> list[str]:
        return [r[0] for r in self.db.execute(
            "SELECT key FROM cog_lc_queue WHERE job=? ORDER BY key LIMIT ?", (job, limit))]

    def ack(self, job: str, key: str) -> None:
        with self._tx():
            self.db.execute("DELETE FROM cog_lc_queue WHERE job=? AND key=?", (job, key))

    # -- scope identity, review ledger and commit intents (durable per-scope recovery) --------
    def bind_identity(self, identity: str) -> bool:
        """Pin this state directory to one source identity; False when it already serves another."""
        with self._tx():
            row = self.db.execute("SELECT value FROM cog_lc_meta WHERE key='identity'").fetchone()
            if row is None:
                self.db.execute("INSERT INTO cog_lc_meta VALUES('identity',?)", (identity,))
                return True
            return row[0] == identity

    def reviewed(self, candidate_id: str, revision: int, policy: str, now: float, ttl: float) -> bool:
        """True when this exact revision was reviewed under this exact policy within ``ttl``."""
        row = self.db.execute("SELECT revision, policy, reviewed_at FROM cog_lc_reviews WHERE candidate_id=?",
                              (candidate_id,)).fetchone()
        return bool(row and row[0] == revision and row[1] == policy and now - row[2] < ttl)

    def record_review(self, candidate_id: str, revision: int, policy: str, outcome: str, now: float) -> None:
        with self._tx():
            self.db.execute("INSERT OR REPLACE INTO cog_lc_reviews VALUES(?,?,?,?,?)",
                            (candidate_id, revision, policy, outcome, now))

    def intent(self, candidate_id: str) -> dict[str, Any] | None:
        row = self.db.execute("SELECT * FROM cog_lc_intents WHERE candidate_id=?", (candidate_id,)).fetchone()
        return dict(row) if row else None

    def write_intent(self, candidate_id: str, revision: int, action: str, policy_digest: str,
                     content_sha256: str, target: str | None) -> dict[str, Any]:
        """Record the decision before any remote change; an existing intent is never replaced."""
        with self._tx():
            self.db.execute("INSERT OR IGNORE INTO cog_lc_intents VALUES(?,?,?,?,?,?,NULL)",
                            (candidate_id, revision, action, policy_digest, content_sha256, target))
        return self.intent(candidate_id)  # type: ignore[return-value]

    def open_intents(self, limit: int) -> list[tuple[str, int]]:
        """Decisions recorded but not yet completed, oldest identity first; resumed before new work."""
        return [(r[0], r[1]) for r in self.db.execute(
            "SELECT candidate_id, revision FROM cog_lc_intents WHERE outcome IS NULL "
            "ORDER BY candidate_id LIMIT ?", (limit,))]

    def finish_intent(self, candidate_id: str, outcome: dict[str, Any]) -> None:
        with self._tx():
            self.db.execute("UPDATE cog_lc_intents SET outcome=? WHERE candidate_id=?",
                            (json.dumps(outcome, sort_keys=True), candidate_id))

    def counts(self) -> dict[str, Any]:
        """Content-free local totals for operator status. No ids, names or text."""
        now_sets: dict[str, int] = {}
        for (payload,) in self.db.execute("SELECT payload FROM cog_lc_sets"):
            state = json.loads(payload).get("state", "unknown")
            now_sets[state] = now_sets.get(state, 0) + 1
        statuses: dict[str, int] = {}
        for status, count in self.db.execute(
                "SELECT COALESCE(last_status,'unchecked'), COUNT(*) FROM cog_lc_schedule GROUP BY 1"):
            statuses[status] = count
        reviews = {row[0]: row[1] for row in self.db.execute(
            "SELECT outcome, COUNT(*) FROM cog_lc_reviews GROUP BY 1")}
        return {
            "sets": now_sets, "schedule": statuses,
            "failing": self.db.execute("SELECT COUNT(*) FROM cog_lc_schedule WHERE failures>0").fetchone()[0],
            "queued": {row[0]: row[1] for row in self.db.execute(
                "SELECT job, COUNT(*) FROM cog_lc_queue GROUP BY 1")},
            "reviews": reviews,
            "intents": {"open": self.db.execute(
                "SELECT COUNT(*) FROM cog_lc_intents WHERE outcome IS NULL").fetchone()[0],
                        "done": self.db.execute(
                "SELECT COUNT(*) FROM cog_lc_intents WHERE outcome IS NOT NULL").fetchone()[0]},
        }


# --------------------------------------------------------------------------------------
# Working-set stores
# --------------------------------------------------------------------------------------
class SQLiteWorkingSets:
    """Revisioned, request-id-idempotent working-set records in the private state DB."""

    def __init__(self, state: State):
        self.db = state.db

    @staticmethod
    def _record(set_id: str, revision: int, payload: str) -> dict[str, Any]:
        return {**json.loads(payload), "set_id": set_id, "revision": revision}

    def get(self, set_id: str) -> dict[str, Any] | None:
        row = self.db.execute("SELECT revision, payload FROM cog_lc_sets WHERE set_id=?",
                              (set_id,)).fetchone()
        return self._record(set_id, row[0], row[1]) if row else None

    def create(self, set_id: str, payload: dict[str, Any], *, request_id: str) -> dict[str, Any]:
        digest = _digest("create", payload)
        self.db.execute("BEGIN IMMEDIATE")
        try:
            current = self.db.execute(
                "SELECT revision FROM cog_lc_sets WHERE set_id=?", (set_id,)).fetchone()
            if current:
                bound = self.db.execute(
                    "SELECT digest FROM cog_lc_requests WHERE set_id=? AND request_id=? AND revision=1",
                    (set_id, request_id)).fetchone()
                if not bound or bound[0] != digest:
                    raise WorkingSetConflict("create request is already bound")
            else:
                self.db.execute("INSERT INTO cog_lc_sets VALUES(?,?,?)",
                                (set_id, 1, json.dumps(payload, sort_keys=True)))
                self.db.execute("INSERT INTO cog_lc_requests VALUES(?,?,?,1)",
                                (set_id, request_id, digest))
            self.db.execute("COMMIT")
        except BaseException:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            raise
        return self.get(set_id)  # type: ignore[return-value]

    def update(self, set_id: str, *, expected_revision: int, changes: dict[str, Any],
               request_id: str) -> dict[str, Any]:
        digest = _digest("update", changes)
        self.db.execute("BEGIN IMMEDIATE")
        try:
            row = self.db.execute("SELECT revision, payload FROM cog_lc_sets WHERE set_id=?",
                                  (set_id,)).fetchone()
            if row is None:
                raise WorkingSetConflict("working set not available")
            bound = self.db.execute(
                "SELECT digest, revision FROM cog_lc_requests WHERE set_id=? AND request_id=?",
                (set_id, request_id)).fetchone()
            if bound:
                if bound[0] != digest or bound[1] != expected_revision + 1:
                    raise WorkingSetConflict("request id is already bound")
            else:
                if row[0] != expected_revision:
                    raise WorkingSetConflict("working set revision changed; inspect before retrying")
                merged = {**json.loads(row[1]), **changes}
                self.db.execute("UPDATE cog_lc_sets SET revision=?, payload=? WHERE set_id=?",
                                (expected_revision + 1, json.dumps(merged, sort_keys=True), set_id))
                self.db.execute("INSERT INTO cog_lc_requests VALUES(?,?,?,?)",
                                (set_id, request_id, digest, expected_revision + 1))
            self.db.execute("COMMIT")
        except BaseException:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            raise
        return self.get(set_id)  # type: ignore[return-value]


class OpenSearchWorkingSets:
    """Working-set records as pending scoped CAS aggregates on a dedicated index.

    Records are never marked ``reviewed`` (that status is immutable). The set name
    is hashed into the resource id so no caller-chosen text becomes an index key.
    """

    def __init__(self, aggregates: Any):
        self.aggregates = aggregates

    @staticmethod
    def _resource(set_id: str) -> str:
        return "cogws-" + hashlib.sha256(set_id.encode()).hexdigest()

    def _record(self, set_id: str, row: dict[str, Any]) -> dict[str, Any]:
        payload = row["payload"]
        if (payload.get("schema") != SCHEMA or payload.get("set_id") != set_id
                or row["resource_id"] != self._resource(set_id) or row["status"] != "pending"):
            raise RuntimeError("working-set readback did not match its scope")
        return {**payload, "revision": row["revision"]}

    def get(self, set_id: str) -> dict[str, Any] | None:
        try:
            return self._record(set_id, self.aggregates.get(self._resource(set_id)))
        except AggregateNotFound:
            return None

    def create(self, set_id: str, payload: dict[str, Any], *, request_id: str) -> dict[str, Any]:
        try:
            row = self.aggregates.create(self._resource(set_id), {**payload, "schema": SCHEMA,
                                                                   "set_id": set_id},
                                         request_id=request_id)
        except AggregateConflict as exc:
            raise WorkingSetConflict(str(exc)) from exc
        return self._record(set_id, row)

    def update(self, set_id: str, *, expected_revision: int, changes: dict[str, Any],
               request_id: str) -> dict[str, Any]:
        try:
            row = self.aggregates.update(self._resource(set_id), expected_revision=expected_revision,
                                         changes=changes, request_id=request_id)
        except AggregateConflict as exc:
            raise WorkingSetConflict(str(exc)) from exc
        except ValueError as exc:
            raise WorkingSetConflict("working set not available") from exc
        return self._record(set_id, row)


# --------------------------------------------------------------------------------------
# Policy
# --------------------------------------------------------------------------------------
_FEATURE_FLAGS = ("timeline", "episodes", "practice", "transitions", "prefetch")
_POLICY_KEYS = {"authorized_by", "recheck", "adjudicate", "approve_unique",
                "consolidate_duplicates", "personal_owner", "max_items", "interval_s",
                "expires_at", "prefetch_min_support", *_FEATURE_FLAGS}


@dataclass(frozen=True)
class MaintenancePolicy:
    """Explicit operator authorization. The absence of a policy means nothing runs."""

    authorized_by: str
    recheck: bool = False
    adjudicate: bool = False
    approve_unique: bool = False
    consolidate_duplicates: bool = False
    personal_owner: str | None = None
    max_items: int = 8
    interval_s: int = 300
    expires_at: float | None = None
    # Derivations of a bound working set's own evidence; each is off unless named here.
    timeline: bool = False
    episodes: bool = False
    practice: bool = False
    transitions: bool = False
    prefetch: bool = False
    prefetch_min_support: int = 2

    def __post_init__(self):
        _name(self.authorized_by, "authorized_by")
        for flag in ("recheck", "adjudicate", "approve_unique", "consolidate_duplicates",
                     *_FEATURE_FLAGS):
            if type(getattr(self, flag)) is not bool:
                raise ValueError(f"{flag} must be a boolean")
        if type(self.prefetch_min_support) is not int or not 2 <= self.prefetch_min_support <= 512:
            raise ValueError("prefetch_min_support must be an integer between 2 and 512")
        if (self.transitions or self.prefetch) and not self.episodes and not self.timeline:
            raise ValueError("transitions and prefetch need a time-ordered stage (timeline or episodes)")
        if type(self.max_items) is not int or not 1 <= self.max_items <= 64:
            raise ValueError("max_items must be an integer between 1 and 64")
        if type(self.interval_s) is not int or not 1 <= self.interval_s <= MAX_BACKOFF_S:
            raise ValueError("interval_s must be between 1 and 86400")
        if self.expires_at is not None and (isinstance(self.expires_at, bool)
                                            or not isinstance(self.expires_at, (int, float))):
            raise ValueError("expires_at must be epoch seconds")
        if self.approve_unique or self.consolidate_duplicates:
            if not self.adjudicate or not self.personal_owner:
                raise ValueError("candidate commits require adjudicate and an explicit personal_owner")
        if self.personal_owner is not None:
            _name(self.personal_owner, "personal_owner")

    @classmethod
    def from_mapping(cls, value: object) -> MaintenancePolicy:
        if not isinstance(value, dict) or not value.keys() <= _POLICY_KEYS:
            raise ValueError("invalid maintenance policy")
        try:
            return cls(**value)
        except TypeError:
            raise ValueError("invalid maintenance policy") from None

    @classmethod
    def from_file(cls, path: str | os.PathLike) -> MaintenancePolicy:
        """Read an operator-owned private regular JSON file; refuse anything else."""
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or info.st_mode & 0o077 or info.st_size > 4096):
                raise PermissionError("private policy file required")
            raw = os.read(fd, 4097)
        finally:
            os.close(fd)
        return cls.from_mapping(json.loads(raw))

    def active(self, now: float) -> bool:
        return self.expires_at is None or now < self.expires_at

    def features(self) -> Features:
        return Features(**{name: getattr(self, name) for name in _FEATURE_FLAGS})

    def personal(self) -> PersonalPolicy | None:
        if not (self.approve_unique or self.consolidate_duplicates):
            return None
        return PersonalPolicy(self.authorized_by, self.personal_owner or "",
                              approve_unique=self.approve_unique,
                              consolidate_duplicates=self.consolidate_duplicates)


# --------------------------------------------------------------------------------------
# Engine
# --------------------------------------------------------------------------------------
class Engine:
    """Explicit working-set operations plus bounded maintenance over one source scope."""

    def __init__(self, source: Any, store: Any, state: State, *, policy: MaintenancePolicy | None = None,
                 adjudicator: Any = None, clock=time.time,
                 default_interval_s: int = 300, materializer: Materializer | None = None,
                 review_ttl_s: int | None = None, context_ttl_s: int | None = None):
        if type(source) not in (Native, Authority):
            raise TypeError("trusted source adapter required")
        if review_ttl_s is not None and (type(review_ttl_s) is not int or review_ttl_s < 1):
            raise ValueError("review_ttl_s must be a positive integer")
        if context_ttl_s is not None and (type(context_ttl_s) is not int or context_ttl_s < 1):
            raise ValueError("context_ttl_s must be a positive integer")
        # When set, a pending candidate already reviewed at the same revision under the same
        # policy is not reviewed again until the TTL passes (durable in the private state).
        self.review_ttl_s = review_ttl_s
        self.context_ttl_s = context_ttl_s
        self.source, self.store, self.state = source, store, state
        self.policy, self.adjudicator, self.clock = policy, adjudicator, clock
        self.materializer = materializer
        self.interval = policy.interval_s if policy else default_interval_s
        # The private SQLite connection belongs to the constructing thread. Host callbacks
        # from other threads only append to this bounded inbox; the owner applies them.
        self.owner_thread = threading.get_ident()
        self._inbox: deque[tuple[str, Any]] = deque()
        self._inbox_lock = threading.Lock()
        self._inbox_overflow = False

    # -- identity ---------------------------------------------------------------------------
    def owner(self) -> str:
        scope, _ = self.source.snapshot([])
        return _digest(scope)

    def scope(self) -> tuple[str, str]:
        """(namespace, workspace) of the configured source; no source contact."""
        if type(self.source) is Native:
            return (self.source._store.namespace, self.source._store.workspace)
        return tuple(self.source._scope[:2])  # type: ignore[return-value]

    # -- host inbox (thread ownership) -------------------------------------------------------
    def defer(self, kind: str, value: Any) -> None:
        """Thread-safe: queue a hook notification for the owning thread's next ``drain``."""
        with self._inbox_lock:
            if len(self._inbox) >= MAX_INBOX:
                self._inbox_overflow = True  # every set becomes due; nothing is silently lost
                return
            self._inbox.append((kind, value))

    def drain(self) -> int:
        """Apply deferred notifications. Owning thread only; any other thread is a no-op."""
        if threading.get_ident() != self.owner_thread:
            return 0
        with self._inbox_lock:
            items, overflow = list(self._inbox), self._inbox_overflow
            self._inbox.clear()
            self._inbox_overflow = False
        applied = 0
        try:
            if overflow:
                self.state.mark_all_due(self.clock())
            for position, (kind, value) in enumerate(items):
                if kind == "evidence":
                    self.state.mark_due(list(value), self.clock())
                else:
                    self.state.enqueue("adjudicate", value)
                applied = position + 1
        except Exception:
            with self._inbox_lock:  # keep the unapplied rest; the periodic recheck still covers it
                remaining = items[applied:]
                room = max(0, MAX_INBOX - len(self._inbox))
                self._inbox.extendleft(reversed(remaining[:room]))
                self._inbox_overflow = self._inbox_overflow or overflow or len(remaining) > room
            raise
        return len(items)

    # -- explicit commands ------------------------------------------------------------------
    def bind(self, set_id: str, ids: list[str], *, confirm: bool, request_id: str,
             selection: dict[str, Any] | None = None) -> dict[str, Any]:
        if confirm is not True:
            raise PermissionError("explicit confirmation required")
        set_id, request_id = _name(set_id, "set id"), _name(request_id, "request id")
        _validate_bind_ids(ids)
        ids_digest = _digest(ids)
        current = self.store.get(set_id)
        if current is not None and current.get("bind_request_id") == request_id:
            # A replay reports stored truth and never re-reads (or re-pins) the source;
            # a forgotten generation's request id can never resurrect it.
            if current["state"] == "forgotten" or current.get("ids_digest") != ids_digest:
                raise WorkingSetConflict("bind request is already bound")
            if current["state"] == "active" and self.state.schedule(set_id) is None:
                # The record committed but the local schedule write was lost to a crash.
                self.state.register(set_id, current["owner"], [r["id"] for r in current["refs"]],
                                    self.clock() + self.interval)
            return self._summary(current)
        try:
            if selection is not None:
                scope, records = validate_bind_selection(self.source, ids, selection)
            else:
                scope, records = self.source.snapshot(ids)
            if self.source.snapshot(ids) != (scope, records):
                return {"status": "unavailable"}
        except _TRANSIENT:
            return {"status": "unavailable"}
        owner, refs = _digest(scope), [_ref(r) for r in records]
        current = self.store.get(set_id)
        if current is not None and self._expire_context(set_id, current):
            current = self.store.get(set_id)
        context_expires_at = (self.clock() + self.context_ttl_s
                             if self.context_ttl_s is not None else None)
        if current is None:
            payload = {"generation": 1, "owner": owner, "state": "active", "refs": refs,
                       "invalid": [], "bind_request_id": request_id, "ids_digest": ids_digest,
                       "context_expires_at": context_expires_at}
            record = self.store.create(set_id, payload, request_id=f"bind:1:{request_id}")
        else:
            if current["owner"] != owner:
                raise PermissionError("different working-set owner")
            if current["state"] not in ("forgotten", "expired"):
                raise WorkingSetConflict("forget or let the working context expire before binding")
            generation = current["generation"] + 1
            record = self.store.update(
                set_id, expected_revision=current["revision"], request_id=f"bind:{generation}:{request_id}",
                changes={"generation": generation, "state": "active", "refs": refs, "invalid": [],
                         "bind_request_id": request_id, "ids_digest": ids_digest,
                         "context_expires_at": context_expires_at})
        if record["state"] == "active":
            self._purge(set_id)  # nothing derived from an earlier generation survives a new pin
            self.state.register(set_id, owner, [r["id"] for r in record["refs"]],
                                self.clock() + self.interval)
        return self._summary(record)

    def _still_authorized(self, record: dict[str, Any]) -> bool:
        try:
            return self.owner() == record["owner"]
        except _TRANSIENT:
            return False

    def refresh(self, set_id: str, ids: list[str], *, expected_generation: int,
                confirm: bool, request_id: str) -> dict[str, Any]:
        """Replace pins only after explicit confirmation and a conditional generation check."""
        if confirm is not True:
            raise PermissionError("explicit confirmation required")
        set_id, request_id = _name(set_id, "set id"), _name(request_id, "request id")
        if type(expected_generation) is not int or expected_generation < 1:
            raise ValueError("expected_generation must be a positive integer")
        _validate_bind_ids(ids)
        ids_digest = _digest(ids)
        record = self.store.get(set_id)
        if record is None or record["state"] not in ("active", "invalidated"):
            raise WorkingSetConflict("working set not available")
        try:
            owner = self.owner()
        except _TRANSIENT:
            return {"status": "unavailable"}
        if owner != record["owner"]:
            raise PermissionError("different working-set owner")
        if self._expire_context(set_id, record):
            return {"status": "expired"}
        if record.get("refresh_request_id") == request_id:
            if (record.get("refresh_ids_digest") != ids_digest
                    or record.get("refresh_expected_generation") != expected_generation):
                raise WorkingSetConflict("refresh request is already bound")
            try:
                scope, rows = self.source.snapshot(ids)
                if self.source.snapshot(ids) != (scope, rows):
                    return {"status": "unavailable"}
            except _TRANSIENT:
                return {"status": "unavailable"}
            if _digest(scope) != record["owner"] or [_ref(row) for row in rows] != record["refs"]:
                return {"status": "unavailable"}
            if not self._still_authorized(record):
                return {"status": "unavailable"}
            latest = self.store.get(set_id)
            if latest is None or latest["revision"] != record["revision"]:
                raise WorkingSetConflict("working-set changed during refresh replay; inspect before retrying")
            if self._expire_context(set_id, latest):
                return {"status": "expired"}
            self._purge(set_id)
            self.state.register(set_id, owner, [ref["id"] for ref in record["refs"]],
                                self.clock() + self.interval)
            return self._summary(record)
        if record["generation"] != expected_generation:
            raise WorkingSetConflict("working-set generation changed; inspect before retrying")
        try:
            scope, rows = self.source.snapshot(ids)
            if self.source.snapshot(ids) != (scope, rows):
                return {"status": "unavailable"}
        except _TRANSIENT:
            return {"status": "unavailable"}
        owner, refs = _digest(scope), [_ref(row) for row in rows]
        if owner != record["owner"]:
            raise PermissionError("different working-set owner")
        if not self._still_authorized(record):
            return {"status": "unavailable"}
        # Selection may take long enough for the caller's task context to expire.
        # Re-check against the original expiry; a refresh must not renew stale context.
        latest = self.store.get(set_id)
        if latest is None or latest["revision"] != record["revision"]:
            raise WorkingSetConflict("working-set changed during refresh; inspect before retrying")
        if self._expire_context(set_id, latest):
            return {"status": "expired"}
        generation = expected_generation + 1
        context_expires_at = (self.clock() + self.context_ttl_s
                             if self.context_ttl_s is not None
                             else record.get("context_expires_at"))
        updated = self.store.update(
            set_id, expected_revision=record["revision"],
            request_id=f"refresh:{generation}:{request_id}",
            changes={"generation": generation, "state": "active", "refs": refs, "invalid": [],
                     "context_expires_at": context_expires_at,
                     "refresh_request_id": request_id, "refresh_ids_digest": ids_digest,
                     "refresh_expected_generation": expected_generation})
        self._purge(set_id)
        self.state.register(set_id, owner, [ref["id"] for ref in refs], self.clock() + self.interval)
        return self._summary(updated)

    @staticmethod
    def _summary(record: dict[str, Any]) -> dict[str, Any]:
        status = "bound" if record["state"] == "active" else record["state"]
        return {"status": status, "set_id": record["set_id"],
                "generation": record["generation"], "refs": record["refs"],
                "invalid": record.get("invalid", [])}

    def status(self, set_id: str) -> dict[str, Any]:
        """Stored state only; no source contact."""
        record = self.store.get(_name(set_id, "set id"))
        if record is None:
            return {"status": "not_found"}
        if (record.get("state") == "active" and record.get("context_expires_at") is not None
                and self.clock() >= record["context_expires_at"]):
            return {"status": "expired", "set_id": set_id, "generation": record["generation"],
                    "refs": [], "invalid": []}
        return {**self._summary({**record, "set_id": set_id}), "schedule": self.state.schedule(set_id)}

    def forget(self, set_id: str, *, confirm: bool, request_id: str) -> dict[str, Any]:
        if confirm is not True:
            raise PermissionError("explicit confirmation required")
        set_id, request_id = _name(set_id, "set id"), _name(request_id, "request id")
        record = self.store.get(set_id)
        if record is None:
            return {"status": "not_found"}
        if record["state"] != "forgotten":
            record = self.store.update(
                set_id, expected_revision=record["revision"], request_id=f"forget:{record['generation']}:{request_id}",
                changes={"state": "forgotten", "refs": [], "invalid": []})
        self.state.unregister(set_id)
        self._purge(set_id)
        return {"status": "forgotten", "set_id": set_id}

    def _purge(self, set_id: str) -> None:
        """Derived state never outlives the pins that justify it."""
        if self.materializer is not None:
            self.materializer.purge(set_id)

    def _expire_context(self, set_id: str, record: dict[str, Any]) -> bool:
        """Expire only the task's pins and derived state, never its source records."""
        expiry = record.get("context_expires_at")
        if record.get("state") == "expired":
            self.state.unregister(set_id)
            self._purge(set_id)
            return True
        if expiry is None or self.clock() < expiry:
            return False
        try:
            self.store.update(
                set_id, expected_revision=record["revision"],
                request_id=f"context-expire:{record['generation']}:{_digest(expiry)[:24]}",
                changes={"state": "expired", "refs": [], "invalid": []})
        except WorkingSetConflict:
            current = self.store.get(set_id)
            if current is None or current.get("state") != "expired":
                return False
        self.state.unregister(set_id)
        self._purge(set_id)
        return True

    # -- exact verification -----------------------------------------------------------------
    def _observe(self, record: dict[str, Any]):
        ids = [r["id"] for r in record["refs"]]
        scope, live = self.source.snapshot(ids, partial=True)
        if _digest(scope) != record["owner"]:
            raise ScopeMismatch
        current = {row["id"]: row for row in live}
        problems = []
        for ref in record["refs"]:
            row = current.get(ref["id"])
            if row is None:
                problems.append({"id_digest": _digest(ref["id"])[:16], "reason": "no_longer_eligible"})
            elif row["revision"] != ref["revision"]:
                problems.append({"id_digest": _digest(ref["id"])[:16], "reason": "revision_changed"})
        return problems, live

    def _verify(self, set_id: str, *, items: bool = False) -> dict[str, Any]:
        record = self.store.get(set_id)
        if record is None:
            return {"status": "not_found"}
        if self._expire_context(set_id, record):
            return {"status": "expired"}
        latest = self.store.get(set_id)
        if latest is None or latest["revision"] != record["revision"]:
            return {"status": "unavailable"}
        record = latest
        if record["state"] == "forgotten":
            return {"status": "forgotten"}
        if record["state"] == "invalidated":
            return {"status": "invalidated", "invalid": record["invalid"]}
        try:
            if self.owner() != record["owner"]:
                return {"status": "scope_mismatch"}
            first, live = self._observe(record)
            second, confirm = self._observe(record)
        except ScopeMismatch:
            return {"status": "scope_mismatch"}
        except _TRANSIENT:
            return {"status": "unavailable"}
        if first != second or live != confirm:
            return {"status": "unavailable"}  # skew between reads proves nothing
        # A concurrent withdrawal or replacement can leave both source reads unchanged.
        if not self._still_authorized(record):
            return {"status": "unavailable"}
        latest = self.store.get(set_id)
        if latest is None or latest["revision"] != record["revision"]:
            return {"status": "unavailable"}
        if self._expire_context(set_id, record):
            return {"status": "expired"}
        if first:
            return self._invalidate(set_id, record, first)
        result = {"status": "ok", "set_id": set_id, "refs": record["refs"]}
        if items:
            result["items"] = live
        return result

    def _invalidate(self, set_id: str, record: dict[str, Any], problems: list[dict[str, Any]]):
        try:
            self.store.update(set_id, expected_revision=record["revision"],
                              request_id=f"invalidate:{record['generation']}:{_digest(problems)[:32]}",
                              changes={"state": "invalidated", "refs": [], "invalid": problems})
        except WorkingSetConflict:
            latest = self.store.get(set_id)
            if latest is None or latest["state"] == "active":
                return {"status": "unavailable"}
            if latest["state"] == "forgotten":
                return {"status": "forgotten"}
            problems = latest["invalid"]
        self.state.unregister(set_id)
        self._purge(set_id)
        return {"status": "invalidated", "invalid": problems}

    def recheck(self, set_id: str) -> dict[str, Any]:
        set_id = _name(set_id, "set id")
        result = self._verify(set_id)
        if result["status"] in ("ok", "unavailable"):
            self.state.settle(set_id, result["status"], self.clock(), self.interval)
        return result

    def output(self, set_id: str) -> dict[str, Any]:
        """Content only when two exact consecutive snapshots match every pin."""
        set_id = _name(set_id, "set id")
        result = self._verify(set_id, items=True)
        if result["status"] in ("ok", "unavailable"):
            self.state.settle(set_id, result["status"], self.clock(), self.interval)
        return result

    # -- maintenance ------------------------------------------------------------------------
    def tick(self) -> dict[str, Any]:
        """One bounded maintenance pass. Does nothing without an active explicit policy."""
        try:
            self.drain()  # bookkeeping only: marks sets due / queues candidates, authorizes nothing
        except Exception:
            pass
        now = self.clock()
        policy = self.policy
        if policy is None or not policy.active(now):
            return {"status": "disabled"}
        report: dict[str, Any] = {"status": "ok", "recheck": [], "adjudicate": []}
        if policy.recheck:
            try:
                owner = self.owner()
            except _TRANSIENT:
                report["recheck_status"] = "unavailable"
            else:
                for set_id in self.state.due(owner, now, policy.max_items):
                    try:
                        status = self.recheck(set_id)["status"]
                    except Exception as exc:  # one set must never stop the others
                        self.state.settle(set_id, "error", now, self.interval)
                        status = "error:" + type(exc).__name__
                    report["recheck"].append({"set_id": set_id, "status": status})
        if policy.adjudicate and self.adjudicator is not None:
            report["adjudicate"] = self._adjudicate_batch(policy, now)
        if self.materializer is not None and policy.features().any():
            report["materialize"] = self._materialize_batch(policy, now)
        return report

    # -- derived state ----------------------------------------------------------------------
    def _materialize_batch(self, policy: MaintenancePolicy, now: float) -> list[dict[str, Any]]:
        """Bounded, fair pass over this owner's active sets; resumes after a restart."""
        mat = self.materializer
        try:
            owner = self.owner()
        except _TRANSIENT:
            return [{"status": "unavailable"}]
        mat.sweep(set(self.state.set_ids()))  # type: ignore[union-attr]
        sets = self.state.set_ids(owner)
        cursor, _ = self.state.cursor("materialize")
        ordered = [s for s in sets if cursor is None or s > cursor] or sets
        batch = ordered[:policy.max_items]
        results = []
        for set_id in batch:
            try:
                results.append({"set_id": set_id, **self._materialize_one(set_id, policy, now)})
            except Exception as exc:  # one set must never stop the others
                results.append({"set_id": set_id, "status": "error:" + type(exc).__name__})
        self.state.set_cursor("materialize", batch[-1] if batch else None, now)
        return results

    def _live(self, set_id: str) -> tuple[Any, dict[str, Any], list[dict[str, Any]], dict[str, Any]] | dict[str, Any]:
        """Exact live rows and their stored times, or the non-ok verification result."""
        verified = self._verify(set_id, items=True)
        if verified["status"] != "ok":
            return verified
        record = self.store.get(set_id)
        ids = [r["id"] for r in record["refs"]]  # type: ignore[index]
        times: dict[str, Any] = {}
        try:
            # A remote authority stamps an un-dated record's valid_from with its own write
            # instant, which is not an event time; only a native source's stored times are used.
            if type(self.source) is Native and hasattr(self.source, "snapshot_times"):
                scope, rows, times = self.source.snapshot_times(ids, partial=True)
            else:
                scope, rows = self.source.snapshot(ids, partial=True)
        except _TRANSIENT:
            return {"status": "unavailable"}
        if _digest(scope) != record["owner"] or rows != verified["items"]:  # type: ignore[index]
            return {"status": "unavailable"}  # skew between reads proves nothing
        return scope, record, rows, times  # type: ignore[return-value]

    def _materialize_one(self, set_id: str, policy: MaintenancePolicy, now: float) -> dict[str, Any]:
        live = self._live(set_id)
        if isinstance(live, dict):
            return {"status": live["status"]}  # invalidation already purged derived state
        scope, record, rows, times = live
        report = self.materializer.sync(  # type: ignore[union-attr]
            set_id, generation=record["generation"], scope=tuple(scope), items=rows, times=times,
            features=policy.features(), now=now, limit=policy.max_items,
            min_support=policy.prefetch_min_support)
        # A second exact read after the write: if evidence moved meanwhile, remove what was derived.
        after = self._verify(set_id)
        if after["status"] not in ("ok", "unavailable"):
            self._purge(set_id)
            return {"status": after["status"]}
        return report

    def derived(self, set_id: str) -> dict[str, Any]:
        """Counts of derived state, only for a set whose pins verify exactly. No content."""
        set_id = _name(set_id, "set id")
        verified = self._verify(set_id)
        if verified["status"] != "ok" or self.materializer is None:
            return {"status": verified["status"] if verified["status"] != "ok" else "unavailable"}
        return {"status": "ok", "set_id": set_id, **self.materializer.summary(set_id)}

    def _adjudicate_batch(self, policy: MaintenancePolicy, now: float) -> list[dict[str, Any]]:
        service = self.adjudicator.service  # type: ignore[union-attr]
        cursor, due = self.state.cursor("adjudicate")
        queued = self.state.dequeue("adjudicate", policy.max_items)
        personal = policy.personal()
        # A decision recorded before an interruption is finished first, whatever the cursor says.
        ledger_key = _digest("review", policy.adjudicate, policy.approve_unique,
                             policy.consolidate_duplicates, policy.personal_owner)
        resumed = self.state.open_intents(policy.max_items) if personal is not None else []
        if self.review_ttl_s is not None:  # a refused decision rests for the ledger window
            resumed = [(cid, rev) for cid, rev in resumed
                       if not self.state.reviewed(cid, rev, ledger_key, now, self.review_ttl_s)]
        if not queued and not resumed and due > now:
            return []
        results: list[dict[str, Any]] = []
        revisions: dict[str, Any] = dict(resumed)
        try:
            if queued:
                batch, next_after = queued, cursor
            elif len(resumed) >= policy.max_items:
                batch, next_after = [], cursor  # the window is spent on recovery; the cursor stays put
            else:
                page = service.list("pending", limit=min(policy.max_items - len(resumed), 50), after=cursor)
                batch, next_after = [c["id"] for c in page["candidates"]], page["next_after"]
                revisions.update({c["id"]: c.get("revision") for c in page["candidates"]})
        except Exception as exc:
            return [{"status": "error:" + type(exc).__name__}]
        resumed_ids = [cid for cid, _ in resumed]
        listing_spent = not queued and not batch and len(resumed) >= policy.max_items
        batch = resumed_ids + [cid for cid in batch if cid not in resumed_ids]
        for candidate_id in batch:
            revision = None if queued and candidate_id not in resumed_ids else revisions.get(candidate_id)
            if (self.review_ttl_s is not None and type(revision) is int
                    and self.state.reviewed(candidate_id, revision, ledger_key, now, self.review_ttl_s)):
                continue  # already reviewed at this revision under this policy; revisited after the TTL
            try:
                if personal is None:
                    outcome = {"status": "evaluated",
                               "recommendation": self.adjudicator.evaluate(candidate_id)["recommendation"]}  # type: ignore[union-attr]
                else:
                    done = self.adjudicator.adjudicate(candidate_id, personal)  # type: ignore[union-attr]
                    outcome = {"status": done["status"], "recommendation": done.get("recommendation"),
                               "reason": done.get("reason")}
            except Exception as exc:
                outcome = {"status": "error:" + type(exc).__name__}
            else:
                if queued:
                    self.state.ack("adjudicate", candidate_id)
                elif (self.review_ttl_s is not None and type(revision) is int
                      and outcome["status"] in ("evaluated", "held", "adjudicated")):
                    self.state.record_review(candidate_id, revision, ledger_key,
                                             outcome.get("recommendation") or outcome["status"], now)
            results.append({"candidate_id": candidate_id, **outcome})
        if not queued and not listing_spent:
            # Resume where the last bounded window stopped; rest a full interval after a full pass.
            self.state.set_cursor("adjudicate", next_after, now if next_after else now + policy.interval_s)
        return results


class Hooks:
    """Narrow callbacks for the host engine. They schedule work; they never grant consent.

    Callbacks may arrive on any thread (a Store caller, a capture worker). The engine's
    private SQLite state belongs to the thread that built it, so a call from another
    thread is deferred to the engine inbox and applied by the owner's next ``tick``.
    """

    def __init__(self, engine: Engine):
        self.engine = engine

    def evidence_changed(self, ids: list[str]) -> list[str]:
        """A memory was corrected, revoked or forgotten: make every set pinning it due now.

        Returns the sets marked due; ``[]`` when deferred from a non-owner thread.
        """
        clean = [i for i in ids if isinstance(i, str)]
        if threading.get_ident() != self.engine.owner_thread:
            self.engine.defer("evidence", tuple(clean))
            return []
        self.engine.drain()
        return self.engine.state.mark_due(clean, self.engine.clock())

    evidence_revoked = evidence_changed

    def candidate_captured(self, candidate_id: str) -> None:
        """Queue a candidate for evaluation. Whether anything is decided is policy-controlled."""
        candidate_id = _name(candidate_id, "candidate id")
        if threading.get_ident() != self.engine.owner_thread:
            self.engine.defer("candidate", candidate_id)
            return
        self.engine.drain()
        self.engine.state.enqueue("adjudicate", candidate_id)

    def guarded_output(self, set_id: str) -> dict[str, Any]:
        """The only way a host should obtain working-set content."""
        return self.engine.output(set_id)

    # -- operator-provisioned wiring -------------------------------------------------------
    def _check_store(self, store: Any) -> None:
        source = self.engine.source
        if type(source) is not Native:
            raise TypeError("store hooks need a native source")
        if getattr(store, "read_only", True) is not False:
            raise PermissionError("a writable Store is required")  # a read-only Store never changes evidence
        if (getattr(store, "namespace", None), getattr(store, "workspace", None)) != self.engine.scope():
            raise PermissionError("store scope does not match the engine source")
        if Path(store._path).resolve() != Path(source._store._path).resolve():
            raise PermissionError("store is not the engine source's database")

    def install(self, store: Any) -> Any:
        """Wrap ``store.forget`` / ``store.correct`` (this instance only) to call ``evidence_changed``.

        ``store`` must be the actual writable native Store of the engine's own source scope
        and database. Only a call that returned is reported (a refusal or failure changes
        nothing), for the id and for every id a cascading forget affected. The wrapped
        call's result and exceptions are unchanged; a failing hook is swallowed, because
        the periodic recheck still finds the change. Returns an idempotent teardown that
        restores exactly what this call replaced. Affects no other Store instance, process
        or class, and installing twice on one Store through the same Hooks is refused.
        """
        self._check_store(store)
        missing = object()
        installed: dict[str, tuple[Any, Any]] = {}
        active = [True]

        def wrap(name: str, method: Any):
            def hooked(*args, **kwargs):
                result = method(*args, **kwargs)
                if active[0]:
                    try:
                        ident = args[0] if args else kwargs.get("id")
                        ids = [ident]
                        if name == "forget" and isinstance(result, dict):
                            ids += [i for i in result.get("affected_ids") or ()
                                    if isinstance(i, str) and i != ident]
                        self.evidence_changed(ids)
                    except Exception:
                        pass
                return result
            hooked._lifecycle_hooks = self  # type: ignore[attr-defined]
            return hooked

        for name in ("forget", "correct"):
            if getattr(getattr(store, name), "_lifecycle_hooks", None) is self:
                raise RuntimeError("lifecycle hooks are already installed on this store")
        for name in ("forget", "correct"):
            prior = vars(store).get(name, missing)
            wrapper = wrap(name, getattr(store, name))
            setattr(store, name, wrapper)
            installed[name] = (prior, wrapper)

        def uninstall() -> None:
            active[0] = False
            for name, (prior, wrapper) in installed.items():
                if vars(store).get(name) is not wrapper:
                    continue  # someone wrapped on top; this layer is now an inert pass-through
                if prior is missing:
                    del store.__dict__[name]
                else:
                    setattr(store, name, prior)
            installed.clear()

        return uninstall

    def install_candidates(self, service: Any) -> Any:
        """Report successful captures of ``service`` (this instance only) as ``candidate_captured``.

        Needs an engine with a candidate adjudicator and a service in the same
        namespace/workspace as both it and the source. Only captures that passed the
        service's own consent admission and fully committed are reported, and an event whose
        scope differs is dropped. Reporting only queues the id; policy decides what follows.
        Returns an idempotent teardown.
        """
        adjudicator = self.engine.adjudicator
        add = getattr(service, "add_capture_observer", None)
        if adjudicator is None or add is None:
            raise TypeError("a candidate service and an engine adjudicator are required")
        scope = (service.aggregates.namespace, service.aggregates.workspace)
        held = adjudicator.service.aggregates
        if scope != self.engine.scope() or scope != (held.namespace, held.workspace):
            raise PermissionError("candidate service scope does not match the engine")

        def observe(event: dict[str, Any]) -> None:
            if (event.get("namespace"), event.get("workspace")) != scope:
                return
            for candidate_id in event.get("candidate_ids", ()):
                if isinstance(candidate_id, str) and _CANDIDATE_ID.match(candidate_id):
                    self.candidate_captured(candidate_id)

        return add(observe)


class LifecycleHost:
    """Operator-owned wiring of one engine into the host process.

    Nothing is enrolled by construction: the operator calls ``attach_store`` and
    ``attach_candidates`` for the exact objects it owns. Authorization and policy come only
    from the engine's ``MaintenancePolicy``; no tool argument reaches this class. ``tick`` and
    ``close`` belong to the thread that built the engine.
    """

    def __init__(self, engine: Engine):
        if not isinstance(engine, Engine):
            raise TypeError("lifecycle Engine required")
        self.engine, self.hooks = engine, Hooks(engine)
        self._teardowns: list[Any] = []
        self._closed = False

    def _require_open(self) -> None:
        if self._closed:
            raise RuntimeError("lifecycle host is closed")

    def attach_store(self, store: Any) -> LifecycleHost:
        self._require_open()
        self._teardowns.append(self.hooks.install(store))
        return self

    def attach_candidates(self, service: Any) -> LifecycleHost:
        self._require_open()
        self._teardowns.append(self.hooks.install_candidates(service))
        return self

    def tick(self) -> dict[str, Any]:
        self._require_open()
        if threading.get_ident() != self.engine.owner_thread:
            raise RuntimeError("tick must run on the thread that owns the engine state")
        return self.engine.tick()

    def close(self) -> None:
        """Remove every attachment this host made, newest first. Idempotent; never raises."""
        self._closed = True
        while self._teardowns:
            try:
                self._teardowns.pop()()
            except Exception:
                pass

    def __enter__(self) -> LifecycleHost:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


# --------------------------------------------------------------------------------------
# Command line
# --------------------------------------------------------------------------------------
_COMMANDS = ("bind", "status", "recheck", "output", "derived", "forget", "tick", "run")


def _build_source(args: argparse.Namespace):  # noqa: F821 - annotation only
    from palimpsest.store import Store

    token = os.environ["PALIMPSEST_COGNITION_TOKEN"]
    if args.native:
        store = Store(args.native, args.namespace, args.workspace, read_only=True, initialize=False)
        return Native(store, token)
    return Authority(args.authority, args.namespace, args.workspace, token)


def main(argv: list[str] | None = None) -> int:
    import argparse
    import sys

    parser = argparse.ArgumentParser(
        description="Working-set lifecycle. JSON object on stdin; PALIMPSEST_COGNITION_TOKEN in the environment.",
        allow_abbrev=False)
    parser.add_argument("command", choices=_COMMANDS)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--native", metavar="DB")
    group.add_argument("--authority", metavar="LOOPBACK_MCP_URL")
    parser.add_argument("--namespace", required=True)
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--state", required=True, metavar="PRIVATE_DIR")
    parser.add_argument("--policy", metavar="PRIVATE_JSON", help="maintenance policy for tick/run")
    parser.add_argument("--confirm", action="store_true", help="approve this one mutation")
    parser.add_argument("--max-ticks", type=int, default=1, help="run: passes before exit (1-1000)")
    args = parser.parse_args(argv)
    try:
        raw = sys.stdin.buffer.read(1048577)
        if len(raw) > 1048576:
            raise ValueError("request too large")
        payload = json.loads(raw or b"{}")
        if not isinstance(payload, dict):
            raise ValueError("object required")
        policy = MaintenancePolicy.from_file(args.policy) if args.policy else None
        state = State(open_private_db(args.state))
        try:
            engine = Engine(_build_source(args), SQLiteWorkingSets(state), state, policy=policy,
                            materializer=Materializer(args.state))
            if args.command == "bind":
                result = engine.bind(payload["set_id"], payload["ids"], confirm=args.confirm,
                                     request_id=payload["request_id"], selection=payload.get("selection"))
            elif args.command == "forget":
                result = engine.forget(payload["set_id"], confirm=args.confirm,
                                       request_id=payload["request_id"])
            elif args.command in ("status", "recheck", "output", "derived"):
                result = getattr(engine, args.command)(payload["set_id"])
            elif args.command == "tick":
                result = engine.tick()
            else:
                if not 1 <= args.max_ticks <= 1000:
                    raise ValueError("max-ticks must be 1-1000")
                passes = []
                for count in range(args.max_ticks):
                    passes.append(engine.tick())
                    if count + 1 < args.max_ticks:
                        time.sleep(min(engine.interval, 60))
                result = {"status": "ok", "passes": passes}
            output = json.dumps(result, allow_nan=False)
        finally:
            state.close()
    except Exception:
        # Paths, tokens and rejected inputs may be private.
        print("Lifecycle refused: check input, confirmation, credential, policy and private directory.",
              file=sys.stderr)
        return 2
    print(output)
    return 1 if result.get("status") in ("unavailable", "not_found", "invalidated", "scope_mismatch") else 0


if __name__ == "__main__":
    raise SystemExit(main())
