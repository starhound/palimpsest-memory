"""Palimpsest transactional store v0.2: bi-temporal, freshness-resolving, entity-linked, episodic (stdlib only)."""
import base64
import hashlib
import json
import os
import re
import sqlite3
import time
import threading
import uuid
from contextlib import contextmanager, nullcontext
from pathlib import Path

from contracts.operations import IdempotencyConflict

from .document_entries import split_document_content
from .freshness import FreshnessPolicy
from .retrieval import (
    entity_match,
    provenance_decision,
    query_support_clauses,
    query_support_decision,
    query_support_tokens,
    relation_query,
    support_decision,
)
from .vector_invalidation import due_sql


class SearchCapacityError(ValueError):
    """An exhaustive snapshot must refuse rather than silently truncate."""

def validate_string(val, name, allow_none=False, min_len=1):
    if allow_none and val is None:
        return
    if not isinstance(val, str):
        raise ValueError(f"{name} must be a string, got {type(val)}")
    if len(val.strip()) < min_len:
        raise ValueError(f"{name} cannot be empty or blank")

_ISO = re.compile(r"^\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)?$")
PROVENANCE_POLICY_VERSION = "provenance-v1"
PROVENANCE_CLASSIFICATION_VERSION = "provenance-classification-v1"
PERMANENTLY_INELIGIBLE_CATEGORIES = {"secret", "prompt_injection", "do_not_remember", "deleted", "query_negative"}

def validate_time(val, name):
    if val is None:
        return
    if not isinstance(val, str) or not _ISO.match(val.strip()):
        raise ValueError(f"{name} must be an ISO 8601 string or None")

_CAP_WORD = re.compile(r"\b[A-Z][a-zA-Z0-9-]{1,}(?:\s+[A-Z][a-zA-Z0-9-]{1,})*\b")
_ALLCAPS = re.compile(r"\b[A-Z][A-Z0-9-]{1,}\b")
_IPV4 = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b")
_HOST = re.compile(r"(?<![\w.])(?:[a-z0-9][a-z0-9-]*\.)+[a-z0-9-]{2,}(?![\w.])")
_PATH = re.compile(r"(?<![\w])(/[A-Za-z0-9_.\-]+(?:/[A-Za-z0-9_.\-]+)*)")
_STOPCAPS = {
    "The","A","An","And","But","If","When","This","That","These","Those","It","Its","We","You",
    "They","He","She","No","Yes","So","For","Not","All","Any","Can","Will","Do","Does","Did",
    "Has","Have","Had","Was","Were","Is","Are","User","Cloud","Home","Memory","Use","With",
    "From","Into","Only","Also","Then","Now","New","Every","Each","Some","Most","More","Less",
    "Best","Better","Next","Last","First","Second","Both","Either","Neither","Because","While",
    "Until","Since","After","Before","About","Over","Under","Between","Through","During",
    "Without","Within","There","Their","Here","What","Which","Who","How","Why","Don","Should",
    "Would","Could","May","Might","Must","Shall","Let","Get","Got","Make","Made","Run","Set",
}

def extract_entities(text):
    """Deterministic, dependency-free entity extraction: IPs, hostnames, paths, proper nouns, acronyms."""
    found = []
    for rx in (_IPV4, _HOST, _PATH):
        for m in rx.finditer(text):
            found.append(m.group(0))
    for m in _CAP_WORD.finditer(text):
        w = m.group(0)
        if w.split()[0] not in _STOPCAPS:
            found.append(w)
    for m in _ALLCAPS.finditer(text):
        found.append(m.group(0))
    seen, out = set(), []
    for e in found:
        k = e.lower()
        if k not in seen and len(k) >= 2:
            seen.add(k)
            out.append(e)
    return out[:16]

def _tokens(s):
    return set(re.findall(r"\w+", (s or "").lower()))

def _jaccard(a, b):
    if not a and not b:
        return 0.0
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)

def _overlap(a, b):
    if not a or not b:
        return 0.0
    return len(a & b) / min(len(a), len(b))

def same_claim(fact_a, fact_b, entity_threshold=0.5, content_threshold=0.4, strong_content=0.65):
    """Deterministic counterpart test (same subject+claim, possibly corrected value).

    Content-token Jaccard is the primary signal. Entity sets guard the ambiguous middle
    band only: a moderate content match with ZERO entity overlap means different subjects
    (e.g. 'media host ...' vs 'node-b host ...'). A strong content match overrides an
    entity swap, because corrections often change exactly the entity (IP, path, provider)."""
    ca, cb = _tokens(fact_a.get("content")), _tokens(fact_b.get("content"))
    sim = _jaccard(ca, cb)
    if sim < content_threshold:
        return False
    if sim >= strong_content:
        return True
    ea, eb = {e.lower() for e in (fact_a.get("entities") or [])}, {e.lower() for e in (fact_b.get("entities") or [])}
    if ea and eb and _overlap(ea, eb) == 0.0:
        return False  # moderate text match but disjoint entities: different subjects
    return True

def freshness_resolve(results):
    """Preserve candidates; timestamps and textual similarity confer no authority.

    Explicit conflict states are gated by support_decision before this step.
    Similarity alone is not proof of contradiction, nor permission to hide a claim.
    """
    return [dict(row) for row in results]

class _TransactionalConnection(sqlite3.Connection):
    def executescript(self, script):
        """Execute scripts without sqlite3's implicit commit inside a transaction."""
        if not self.in_transaction:
            return super().executescript(script)
        statement = ""
        cursor = self.cursor()
        for char in script:
            statement += char
            if char == ";" and sqlite3.complete_statement(statement):
                cursor.execute(statement)
                statement = ""
        if statement.strip():
            cursor.execute(statement)
        return cursor


class Store:
    def __init__(self, path, namespace="cloud-hermes/default", workspace="global", freshness_policy=None, read_only=False, initialize=True, *, schema_migration=None, expected_database_id=None, service_mode_path=None):
        validate_string(namespace, "namespace")
        validate_string(workspace, "workspace")
        self._path = str(Path(path))
        from .operator_mode import default_path
        self._service_mode_path = Path(service_mode_path or os.environ.get("PALIMPSEST_SERVICE_MODE_FILE")) if service_mode_path or os.environ.get("PALIMPSEST_SERVICE_MODE_FILE") else default_path(self._path)
        self._namespace = namespace
        self._workspace = workspace
        if freshness_policy is None and os.environ.get("PALIMPSEST_FRESHNESS_POLICY"):
            freshness_policy = json.loads(os.environ["PALIMPSEST_FRESHNESS_POLICY"])
        self.freshness_policy = FreshnessPolicy(freshness_policy)
        self._transaction_state = threading.local()
        # Request-scoped read session (see read_session): one schema-validated
        # connection whose read transaction stays open across every read of
        # the request, so all of them see exactly the validated snapshot. It
        # is opened and closed explicitly by the request boundary, never idle.
        self._read_session_state = threading.local()
        self.read_only = read_only
        self._existing_only = not initialize
        self._schema_bootstrap = True
        self.support_threshold=float(os.environ.get('PALIMPSEST_SUPPORT_THRESHOLD','0.5'))
        self.threshold_version=os.environ.get('PALIMPSEST_THRESHOLD_VERSION','support-v1')
        if not initialize and not Path(self._path).is_file():
            raise FileNotFoundError('existing memory database required')
        if read_only or not initialize:
            if schema_migration is not None or expected_database_id is not None:
                from .schema import SchemaCompatibilityError
                raise SchemaCompatibilityError('schema migration requires explicit writable initialization')
            self._schema_bootstrap = False
            # Existing schema only: diagnostics must not migrate/backfill or
            # create a database merely by opening the CLI.
            with self._connection() as db:
                db.execute('SELECT id FROM memories LIMIT 0')
            return
        with self._connection(write=True) as db:

            # Admission ordering for concurrent startup: take the write lock
            # before any schema read. Per-statement autocommit and the
            # deferred SAVEPOINT in vector_invalidation.initialize let a
            # second Store startup interleave its schema reads with this
            # one's writes; that connection's read snapshot then failed its
            # first write upgrade with an immediate SQLITE_BUSY that
            # busy_timeout cannot retry. One immediate transaction serializes
            # concurrent startups through the busy handler and makes the
            # startup schema change atomic: either the complete schema
            # commits or nothing does.
            try:
                from . import schema
                admission = schema.admit(db, schema_migration, expected_database_id)
                if admission == 'current':
                    db.execute('COMMIT')
                    self._schema_bootstrap = False
                    return
                identity = expected_database_id if admission == 'adopt' else str(uuid.uuid4())
                schema.begin(db, identity, schema.BASELINE if admission == 'adopt' else schema.EMPTY)
                if admission == 'adopt':
                    schema.finish(db)
                    db.execute('COMMIT')
                    self._schema_bootstrap = False
                    return
                db.executescript("""
                CREATE TABLE IF NOT EXISTS memories (
                    id TEXT PRIMARY KEY, namespace TEXT NOT NULL, workspace TEXT NOT NULL,
                    content TEXT NOT NULL, source TEXT NOT NULL, category TEXT NOT NULL,
                    memory_type TEXT NOT NULL DEFAULT 'fact',
                    preference_state TEXT,
                    status TEXT NOT NULL DEFAULT 'active',
                    parent_id TEXT, superseded_by TEXT, document_name TEXT,
                    t_valid TEXT, t_invalid TEXT, chain_root TEXT,
                    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
                );
                CREATE INDEX IF NOT EXISTS scope_status ON memories(namespace,workspace,status);
                CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(content);
                CREATE TRIGGER IF NOT EXISTS memory_insert AFTER INSERT ON memories BEGIN
                    INSERT INTO memory_fts(rowid,content) VALUES(new.rowid,new.content);
                END;
                CREATE TABLE IF NOT EXISTS requests (
                    request_id TEXT PRIMARY KEY, operation TEXT NOT NULL, payload_hash TEXT NOT NULL,
                    result_json TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
                );
                CREATE TABLE IF NOT EXISTS stale_revalidation_events (
                    event_id TEXT PRIMARY KEY, namespace TEXT NOT NULL, workspace TEXT NOT NULL,
                    fact_id TEXT NOT NULL, prior_state TEXT NOT NULL, new_state TEXT NOT NULL,
                    evidence_json TEXT NOT NULL, actor TEXT NOT NULL, request_id TEXT,
                    payload_hash TEXT, policy_version TEXT NOT NULL,
                    created_at TEXT NOT NULL, result_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS stale_revalidation_fact
                    ON stale_revalidation_events(namespace,workspace,fact_id,created_at,event_id);
                CREATE UNIQUE INDEX IF NOT EXISTS stale_revalidation_request
                    ON stale_revalidation_events(namespace,workspace,request_id)
                    WHERE request_id IS NOT NULL;
                CREATE TRIGGER IF NOT EXISTS stale_revalidation_no_update
                    BEFORE UPDATE ON stale_revalidation_events BEGIN
                    SELECT RAISE(ABORT, 'stale revalidation events are immutable');
                END;
                CREATE TRIGGER IF NOT EXISTS stale_revalidation_no_delete
                    BEFORE DELETE ON stale_revalidation_events BEGIN
                    SELECT RAISE(ABORT, 'stale revalidation events are immutable');
                END;
                CREATE TABLE IF NOT EXISTS retention (fact_id TEXT PRIMARY KEY, expires_at TEXT, policy TEXT);
                CREATE TABLE IF NOT EXISTS correction_events (
                    event_id TEXT PRIMARY KEY, namespace TEXT NOT NULL, workspace TEXT NOT NULL,
                    old_fact_id TEXT NOT NULL, new_fact_id TEXT NOT NULL, old_source TEXT,
                    source_ref TEXT NOT NULL, old_content_sha256 TEXT NOT NULL,
                    new_content_sha256 TEXT NOT NULL, actor TEXT NOT NULL, request_id TEXT,
                    policy_version TEXT NOT NULL, effective_at TEXT NOT NULL, created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS correction_events_old ON correction_events(namespace,workspace,old_fact_id,created_at);
                CREATE INDEX IF NOT EXISTS correction_events_new ON correction_events(namespace,workspace,new_fact_id,created_at);
                CREATE TRIGGER IF NOT EXISTS correction_events_no_update BEFORE UPDATE ON correction_events BEGIN SELECT RAISE(ABORT, 'correction events are immutable'); END;
                CREATE TRIGGER IF NOT EXISTS correction_events_no_delete BEFORE DELETE ON correction_events BEGIN SELECT RAISE(ABORT, 'correction events are immutable'); END;
                CREATE TABLE IF NOT EXISTS conflict_events (
                    event_id TEXT PRIMARY KEY, namespace TEXT NOT NULL, workspace TEXT NOT NULL,
                    conflict_group TEXT NOT NULL, left_id TEXT NOT NULL, right_id TEXT NOT NULL,
                    winner_id TEXT NOT NULL, authority TEXT NOT NULL, rationale TEXT NOT NULL,
                    citations_json TEXT NOT NULL, source_snapshot_json TEXT NOT NULL,
                    actor TEXT NOT NULL, request_id TEXT, policy_version TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS conflict_events_pair ON conflict_events(namespace,workspace,left_id,right_id,created_at);
                CREATE TRIGGER IF NOT EXISTS conflict_events_no_update BEFORE UPDATE ON conflict_events BEGIN SELECT RAISE(ABORT, 'conflict events are immutable'); END;
                CREATE TRIGGER IF NOT EXISTS conflict_events_no_delete BEFORE DELETE ON conflict_events BEGIN SELECT RAISE(ABORT, 'conflict events are immutable'); END;
                CREATE TABLE IF NOT EXISTS documents (
                    name TEXT PRIMARY KEY, content TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 0,
                    sha256 TEXT NOT NULL, updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
                );
                CREATE TABLE IF NOT EXISTS entities (name TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS memory_entities (
                    memory_id TEXT NOT NULL, entity_name TEXT NOT NULL,
                    PRIMARY KEY (memory_id, entity_name)
                );
                CREATE INDEX IF NOT EXISTS me_entity ON memory_entities(entity_name);
                CREATE TABLE IF NOT EXISTS retrieval_log (
                    fact_id TEXT NOT NULL, workspace TEXT NOT NULL,
                    query TEXT, at TEXT
                );
                CREATE INDEX IF NOT EXISTS rl_fact ON retrieval_log(fact_id);
                CREATE TABLE IF NOT EXISTS fact_rehearsal (
                    fact_id TEXT PRIMARY KEY,
                    count INTEGER NOT NULL DEFAULT 0,
                    last_at TEXT,
                    last_source TEXT
                );
                CREATE TABLE IF NOT EXISTS fact_rehearsal_events (
                    id TEXT PRIMARY KEY, fact_id TEXT NOT NULL, source TEXT NOT NULL,
                    request_id TEXT UNIQUE, created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS fre_fact ON fact_rehearsal_events(fact_id, created_at);
                CREATE TABLE IF NOT EXISTS fact_trust (
                    fact_id TEXT PRIMARY KEY,
                    trust REAL NOT NULL DEFAULT 0.0,
                    evidence_count INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT
                );
                CREATE TABLE IF NOT EXISTS fact_trust_events (
                    id TEXT PRIMARY KEY, fact_id TEXT NOT NULL, episode_id TEXT NOT NULL,
                    positive INTEGER NOT NULL, magnitude REAL NOT NULL,
                    trust_before REAL NOT NULL, trust_after REAL NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS fte_fact ON fact_trust_events(fact_id, created_at);
                CREATE TABLE IF NOT EXISTS citations (
                    episode_id TEXT NOT NULL, fact_id TEXT NOT NULL,
                    PRIMARY KEY (episode_id, fact_id)
                );
                CREATE TABLE IF NOT EXISTS canaries (
                    id TEXT PRIMARY KEY, namespace TEXT NOT NULL, workspace TEXT NOT NULL,
                    token TEXT NOT NULL, planted_at TEXT
                );
                CREATE TABLE IF NOT EXISTS episodes (
                    id TEXT PRIMARY KEY, namespace TEXT NOT NULL, workspace TEXT NOT NULL,
                    kind TEXT NOT NULL, content TEXT NOT NULL, event_time TEXT,
                    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
                );
                CREATE TABLE IF NOT EXISTS working_memory (
                    session_id TEXT NOT NULL, seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    memory_id TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS working_memory_session ON working_memory(session_id, seq);
                CREATE TABLE IF NOT EXISTS semantic_candidates (
                    id TEXT PRIMARY KEY, namespace TEXT NOT NULL, workspace TEXT NOT NULL,
                    content TEXT NOT NULL, source TEXT NOT NULL, category TEXT NOT NULL DEFAULT 'general',
                    status TEXT NOT NULL DEFAULT 'pending', agent TEXT, deployment TEXT, session TEXT, provenance TEXT, source_turn_id TEXT, claim_type TEXT, proposed_scope TEXT,
                    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
                    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
                    retry_count INTEGER NOT NULL DEFAULT 0, error TEXT, embedding TEXT, embedding_provider TEXT,
                    memory_id TEXT UNIQUE, expires_at TEXT, idempotency_key TEXT UNIQUE,
                    CHECK(status IN ('pending','approved','rejected','failed','expired'))
                );
                CREATE INDEX IF NOT EXISTS semantic_candidates_scope_status ON semantic_candidates(namespace,workspace,status,created_at);
                CREATE INDEX IF NOT EXISTS semantic_candidates_memory ON semantic_candidates(memory_id);
                CREATE TABLE IF NOT EXISTS source_turns (id TEXT PRIMARY KEY, namespace TEXT NOT NULL, workspace TEXT NOT NULL, conversation_id TEXT NOT NULL, session_id TEXT NOT NULL, turn_id TEXT NOT NULL, actor TEXT NOT NULL, observed_at TEXT NOT NULL, content_hash TEXT NOT NULL, redacted_content TEXT NOT NULL, retention TEXT NOT NULL, extractor_version TEXT NOT NULL, status TEXT NOT NULL, redaction TEXT NOT NULL, candidate_id TEXT, created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')), UNIQUE(namespace,workspace,conversation_id,session_id,turn_id));
                CREATE INDEX IF NOT EXISTS source_turn_scope ON source_turns(namespace,workspace,conversation_id,session_id);
                CREATE TRIGGER IF NOT EXISTS source_turns_no_update BEFORE UPDATE ON source_turns BEGIN SELECT RAISE(ABORT, 'source turns are immutable'); END;
                CREATE TRIGGER IF NOT EXISTS source_turns_no_delete BEFORE DELETE ON source_turns BEGIN SELECT RAISE(ABORT, 'source turns are immutable'); END;
                CREATE TABLE IF NOT EXISTS promotion_events (id TEXT PRIMARY KEY, namespace TEXT NOT NULL, workspace TEXT NOT NULL, candidate_id TEXT NOT NULL, memory_id TEXT NOT NULL, source_turn_id TEXT, actor TEXT NOT NULL, scope TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')), UNIQUE(candidate_id));
                CREATE TRIGGER IF NOT EXISTS promotion_events_no_update BEFORE UPDATE ON promotion_events BEGIN SELECT RAISE(ABORT, 'promotion events are immutable'); END;
                CREATE TRIGGER IF NOT EXISTS promotion_events_no_delete BEFORE DELETE ON promotion_events BEGIN SELECT RAISE(ABORT, 'promotion events are immutable'); END;
                CREATE TRIGGER IF NOT EXISTS promotion_events_no_replace BEFORE INSERT ON promotion_events WHEN EXISTS (SELECT 1 FROM promotion_events WHERE id=NEW.id OR candidate_id=NEW.candidate_id) BEGIN SELECT RAISE(ABORT, 'promotion events are immutable'); END;
                CREATE TABLE IF NOT EXISTS schema_meta (
                    key TEXT PRIMARY KEY, value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS forget_events (
                    event_id TEXT PRIMARY KEY, namespace TEXT NOT NULL, workspace TEXT NOT NULL,
                    fact_id TEXT NOT NULL, affected_ids_json TEXT NOT NULL,
                    actor TEXT NOT NULL, request_id TEXT, policy_version TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TRIGGER IF NOT EXISTS forget_events_no_update BEFORE UPDATE ON forget_events BEGIN SELECT RAISE(ABORT, 'forget events are immutable'); END;
                CREATE TRIGGER IF NOT EXISTS forget_events_no_delete BEFORE DELETE ON forget_events BEGIN SELECT RAISE(ABORT, 'forget events are immutable'); END;
                CREATE TABLE IF NOT EXISTS forget_cleanup_jobs (
                    job_id TEXT PRIMARY KEY, namespace TEXT NOT NULL, workspace TEXT NOT NULL,
                    fact_id TEXT NOT NULL, resource TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
                    retry_count INTEGER NOT NULL DEFAULT 0, last_error TEXT,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, completed_at TEXT,
                    UNIQUE(namespace,workspace,fact_id,resource)
                );
                CREATE INDEX IF NOT EXISTS forget_cleanup_pending ON forget_cleanup_jobs(namespace,workspace,status,created_at);
                                CREATE TABLE IF NOT EXISTS bsc_projections (
                    id TEXT PRIMARY KEY,
                    namespace TEXT NOT NULL,
                    workspace TEXT NOT NULL,
                    version INTEGER NOT NULL DEFAULT 1,
                    kind TEXT NOT NULL,
                    dimensions INTEGER NOT NULL DEFAULT 8192,
                    vector_hex TEXT NOT NULL,
                    subject TEXT,
                    relation TEXT,
                    value TEXT,
                    role TEXT,
                    sequence_json TEXT,
                    memory_id TEXT,
                    document_name TEXT,
                    status TEXT NOT NULL DEFAULT 'active',
                    expires_at TEXT,
                    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
                    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
                    CHECK(status IN ('active', 'invalidated', 'expired')),
                    CHECK(kind IN ('association', 'sequence', 'document'))
                );
                CREATE INDEX IF NOT EXISTS bsc_proj_scope_status ON bsc_projections(namespace, workspace, status, kind);
                CREATE INDEX IF NOT EXISTS bsc_proj_memory ON bsc_projections(memory_id);
                CREATE INDEX IF NOT EXISTS bsc_proj_subj_rel ON bsc_projections(namespace, workspace, subject, relation);
                CREATE TABLE IF NOT EXISTS audit_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    namespace TEXT NOT NULL, workspace TEXT NOT NULL,
                    request_id TEXT, principal TEXT NOT NULL, operation TEXT NOT NULL,
                    resource TEXT NOT NULL, outcome TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
                );
                CREATE INDEX IF NOT EXISTS audit_scope ON audit_events(namespace,workspace,id);
                CREATE TRIGGER IF NOT EXISTS audit_events_no_update BEFORE UPDATE ON audit_events
                    BEGIN SELECT RAISE(ABORT, 'audit events are append-only'); END;
                CREATE TRIGGER IF NOT EXISTS audit_events_no_delete BEFORE DELETE ON audit_events
                    BEGIN SELECT RAISE(ABORT, 'audit events are append-only'); END;
                CREATE TABLE IF NOT EXISTS backup_metadata (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source TEXT NOT NULL, destination TEXT NOT NULL,
                    status TEXT NOT NULL, integrity TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
                    verified_at TEXT
                );
                """)
                self._migrate(db)
                db.execute("INSERT OR IGNORE INTO schema_meta(key,value) VALUES('schema_version','2')")
                db.execute("INSERT OR IGNORE INTO schema_meta(key,value) VALUES('migration_id','p2-operations-reliability-1')")
                db.execute("INSERT OR IGNORE INTO schema_meta(key,value) VALUES('database_id',?)", (identity,))
                # The four Store initializers join this same admitted writer.
                # No pre/post checkpoint can commit around a partial initializer.
                self._transaction_state.connection = db
                try:
                    from .audit import initialize
                    initialize(self)
                    from .retention import initialize as initialize_retention
                    initialize_retention(self)
                    from .source_turns import initialize as initialize_source_turns
                    initialize_source_turns(self)
                    from .capture_consent import (
                        initialize as initialize_capture_consent,
                    )
                    initialize_capture_consent(self)
                    schema.finish(db)
                finally:
                    del self._transaction_state.connection
            except BaseException:
                try:
                    db.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            db.execute("COMMIT")
        self._schema_bootstrap = False

    def schema_status(self):
        """Content-free compatibility status, not authorization to migrate."""
        from .schema import validate
        with self._connection() as db:
            if not db.in_transaction:
                db.execute('BEGIN')
            return validate(db)

    def retention_preview(self, now=None, policy_version='retention-purge-v1', principal=None):
        from .retention import preview
        return preview(self, now, policy_version, principal)

    def retention_execute(self, now, policy_version, preview_hash, confirmed, request_id, principal=None):
        from .retention import execute
        return execute(self, now, policy_version, preview_hash, confirmed, request_id, principal)

    def retention_receipt(self, request_id, principal=None):
        from .retention import receipt
        return receipt(self, request_id, principal)

    def _migrate(self, db):
        cols = {r[1] for r in db.execute("PRAGMA table_info(memories)")}
        pre_existing = bool(cols)
        for col in ("t_valid", "t_invalid", "chain_root", "support_score", "provenance_complete", "threshold_version", "rejection_reason"):
            if col not in cols:
                db.execute(f"ALTER TABLE memories ADD COLUMN {col} TEXT")
        if "visibility" not in cols:
            db.execute("ALTER TABLE memories ADD COLUMN visibility TEXT NOT NULL DEFAULT 'global'")
        for col in ("owner_agent", "owner_deployment"):
            if col not in cols:
                db.execute(f"ALTER TABLE memories ADD COLUMN {col} TEXT")
                cols.add(col)
        if "memory_type" not in cols:
            db.execute("ALTER TABLE memories ADD COLUMN memory_type TEXT NOT NULL DEFAULT 'fact'")
        if "preference_state" not in cols:
            db.execute("ALTER TABLE memories ADD COLUMN preference_state TEXT")
        for col in ("source_turn_id", "claim_type", "proposed_scope"):
            ccols = {r[1] for r in db.execute("PRAGMA table_info(semantic_candidates)")}
            if col not in ccols: db.execute(f"ALTER TABLE semantic_candidates ADD COLUMN {col} TEXT")
        mcols = {r[1] for r in db.execute("PRAGMA table_info(memories)")}
        for col, typ in (("provenance_status", "TEXT NOT NULL DEFAULT 'legacy'"), ("provenance_ref", "TEXT"), ("provenance_hash", "TEXT"), ("provenance_version", "TEXT"), ("stale_status", "TEXT NOT NULL DEFAULT 'current'"), ("stale_checked_at", "TEXT"), ("stale_source_hash", "TEXT"), ("stale_source_version", "TEXT"), ("conflict_status", "TEXT"), ("conflict_group", "TEXT"), ("filtered_reason", "TEXT")):
            if col not in mcols: db.execute(f"ALTER TABLE memories ADD COLUMN {col} {typ}")
        db.execute("UPDATE memories SET provenance_status=CASE WHEN provenance_complete=1 THEN 'verified' ELSE 'legacy' END WHERE provenance_status IS NULL OR provenance_status='legacy'")
        from .vector_invalidation import initialize as initialize_vector_invalidation
        initialize_vector_invalidation(db)
        db.execute("CREATE INDEX IF NOT EXISTS chain_idx ON memories(chain_root)")
        db.execute("CREATE INDEX IF NOT EXISTS memory_type_idx ON memories(namespace, workspace, memory_type, preference_state)")
        if pre_existing:
            # Backfill FTS for rows inserted before this store version (no trigger fired for them)
            db.execute("INSERT INTO memory_fts(rowid, content) "
                       "SELECT m.rowid, m.content FROM memories m "
                       "WHERE m.status NOT IN ('deleted','tombstoned') AND m.rowid NOT IN (SELECT rowid FROM memory_fts)")

    @property
    def namespace(self):
        return self._namespace

    @property
    def workspace(self):
        return self._workspace

    @contextmanager
    def principal_scope(self, principal):
        """Retain authenticated source access for legacy internal read helpers."""
        previous = getattr(self._transaction_state, 'principal', None)
        self._transaction_state.principal = principal if principal is not None else previous
        try:
            yield
        finally:
            self._transaction_state.principal = previous

    @contextmanager
    def _connection(self, write=False, deadline=None):
        if write and self.read_only:
            raise PermissionError('read-only Store')
        active = getattr(self._transaction_state, "connection", None)
        if active is not None:
            # Nested operations participate in the service transaction. Savepoints
            # also preserve rollback when a caller catches a nested write failure.
            savepoint = "nested_" + uuid.uuid4().hex if write else None
            if savepoint:
                active.execute("SAVEPOINT " + savepoint)
            try:
                yield active
                if savepoint:
                    active.execute("RELEASE SAVEPOINT " + savepoint)
            except BaseException:
                if savepoint:
                    active.execute("ROLLBACK TO SAVEPOINT " + savepoint)
                    active.execute("RELEASE SAVEPOINT " + savepoint)
                raise
            return
        session = self._session_state()
        if write:
            # A write never joins a read snapshot. Ending this thread's idle
            # session first also keeps a rollback-journal database from
            # blocking the new writer on our own shared lock; reads after the
            # write open fresh, revalidated connections and see the commit.
            if getattr(session, 'depth', 0) == 0:
                self._end_read_session(session, commit=True)
        elif getattr(session, 'db', None) is not None:
            # Every read of the request shares the session's single validated
            # read transaction: the schema was validated inside this exact
            # snapshot, and no commit by any connection or process can enter
            # it. There is no window between validation and the caller's
            # queries, and multi-statement reads are mutually consistent.
            db = session.db
            session.depth += 1
            try:
                yield db
            except BaseException:
                if session.depth == 1:
                    self._end_read_session(session, commit=False)
                raise
            else:
                if session.depth == 1:
                    if db.in_transaction:
                        # The next read of the request must not carry this
                        # caller's SQL work budget.
                        db.set_progress_handler(None, 0)
                    else:
                        # The caller ended the validated snapshot itself; no
                        # later read may reuse the connection unvalidated.
                        self._end_read_session(session, commit=False)
            finally:
                session.depth -= 1
            return
        if write:
            from .operator_mode import writer_lease

            lease = (writer_lease(self._service_mode_path) if deadline is None
                     else writer_lease(self._service_mode_path, deadline=deadline))
        else:
            lease = nullcontext()
        with lease:
            db = self._open_connection()
            try:
                if deadline is not None:
                    self._set_busy_timeout_for_deadline(db, deadline)
                admitted = not self._schema_bootstrap
                if write or admitted:
                    db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                if admitted:
                    from .schema import validate
                    validate(db)
                    if not write:
                        # Read callers may establish their own bounded snapshot;
                        # preserve that contract for the vector migration operator.
                        db.commit()
                yield db
                if write or admitted:
                    effective_deadline = getattr(self._transaction_state, "deadline", deadline)
                    if effective_deadline is not None:
                        self._set_busy_timeout_for_deadline(db, effective_deadline)
                    db.commit()
            except BaseException:
                db.rollback()
                raise
            finally:
                db.close()

    @staticmethod
    def _set_busy_timeout_for_deadline(db, deadline):
        """Bound only this connection's SQLite lock wait by a monotonic deadline."""
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise sqlite3.OperationalError("database is locked")
        timeout_ms = int(remaining * 1000) + 1
        db.execute(f"PRAGMA busy_timeout={timeout_ms}")

    def _open_connection(self):
        existing = self.read_only or self._existing_only
        target = Path(self._path).resolve().as_uri() + ('?mode=ro' if self.read_only else '?mode=rw') if existing else self._path
        db = sqlite3.connect(target, timeout=30, isolation_level=None, uri=existing,
                             factory=_TransactionalConnection)
        try:
            db.row_factory = sqlite3.Row
            from .temporal import instant_value
            db.create_function("palimpsest_instant", 1, instant_value, deterministic=True)
            db.execute("PRAGMA busy_timeout=30000")
        except BaseException:
            # Ownership transfers only after initialization succeeds. Callers
            # cannot close a handle that this method never returned to them.
            db.close()
            raise
        return db

    def _session_state(self):
        state = self.__dict__.get('_read_session_state')
        if state is None:
            state = self._read_session_state = threading.local()
        return state

    @staticmethod
    def _end_read_session(session, *, commit):
        db = getattr(session, 'db', None)
        session.db = None
        if db is None:
            return
        try:
            if db.in_transaction:
                if commit:
                    try:
                        db.commit()
                    except sqlite3.Error:
                        db.rollback()
                        raise
                else:
                    db.rollback()
        finally:
            db.close()

    @contextmanager
    def read_session(self):
        """Pin one validated read snapshot for every read on this thread until exit.

        Opens a single connection, begins a read transaction, runs the full
        schema validation inside it, and keeps that transaction open: every
        _connection() read until exit reuses the connection and therefore
        queries exactly the validated snapshot (SQLite isolation, not a
        counter). Admission is unchanged: a schema that fails validation at
        session start is refused here, and a commit made by anyone after
        validation is invisible to this session and is validated by the next
        one. A nested session, an active write transaction, or an unadmitted
        store makes this a no-op. A write request ends the session early; the
        connection is always closed on exit, so nothing idles between
        requests.
        """
        session = self._session_state()
        if (getattr(session, 'db', None) is not None or self._schema_bootstrap
                or getattr(self._transaction_state, 'connection', None) is not None):
            yield
            return
        from .schema import validate
        db = self._open_connection()
        try:
            db.execute('BEGIN')
            validate(db)
        except BaseException:
            try:
                db.rollback()
            finally:
                # Admission never transferred ownership to the session. Even
                # a refused rollback must relinquish this connection.
                db.close()
            raise
        session.db, session.depth = db, 0
        try:
            yield
        except BaseException:
            self._end_read_session(session, commit=False)
            raise
        else:
            # Same exit contract as a fresh read connection: commit whatever a
            # caller wrote through it (the canary tripwire log), never leave
            # the snapshot open.
            self._end_read_session(session, commit=True)

    @contextmanager
    def transaction(self, *, deadline=None):
        """Join store operations into one thread-local, atomic write transaction."""
        state = self._transaction_state
        if getattr(state, "connection", None) is not None:
            previous_deadline = getattr(state, "deadline", None)
            if deadline is not None:
                state.deadline = (
                    deadline if previous_deadline is None
                    else min(previous_deadline, deadline)
                )
            try:
                with self._connection(write=True) as db:
                    yield db
            except BaseException:
                # A failed nested savepoint has discarded its own writes, so
                # its budget must not poison an outer transaction that catches
                # the error and continues. Successful nested work keeps the
                # tighter deadline through the outer transaction's commit.
                if deadline is not None:
                    if previous_deadline is None:
                        if hasattr(state, "deadline"):
                            del state.deadline
                    else:
                        state.deadline = previous_deadline
                raise
            return
        try:
            connection = (self._connection(write=True) if deadline is None
                          else self._connection(write=True, deadline=deadline))
            with connection as db:
                state.connection = db
                if deadline is not None:
                    state.deadline = deadline
                yield db
        finally:
            if getattr(state, "connection", None) is not None:
                del state.connection
            if hasattr(state, "deadline"):
                del state.deadline

    @contextmanager
    def unit_of_work(self, *, deadline=None):
        """Named extension write boundary: join transactions with savepoint safety."""
        transaction = (self.transaction() if deadline is None
                       else self.transaction(deadline=deadline))
        with transaction as db:
            yield db

    @contextmanager
    def read_connection(self):
        """Named extension read boundary with current schema/snapshot admission."""
        with self._connection() as db:
            yield db

    def clock(self, db=None):
        """Use SQLite's UTC clock, optionally within an existing unit."""
        return self._now(db)

    def _link_entities(self, db, ident, entities):
        for e in entities:
            db.execute("INSERT OR IGNORE INTO entities(name) VALUES(?)", (e,))
            db.execute("INSERT OR IGNORE INTO memory_entities(memory_id, entity_name) VALUES(?,?)", (ident, e))

    def _entities_of(self, db, idents):
        out = {i: [] for i in idents}
        if not idents:
            return out
        marks = ",".join("?" * len(idents))
        for row in db.execute(f"SELECT memory_id, entity_name FROM memory_entities WHERE memory_id IN ({marks})", idents):
            out[row["memory_id"]].append(row["entity_name"])
        return out

    def _insert(self, db, content, source, category, parent_id=None, document_name=None,
                t_valid=None, entities=None, visibility="global", memory_type="fact", preference_state=None, owner_agent=None, owner_deployment=None, support_score=1.0, provenance_complete=True, threshold_version='support-v1', rejection_reason=None,
                provenance_status='legacy', provenance_ref=None, provenance_hash=None, provenance_version=None, t_invalid=None):
        ident = str(uuid.uuid4())
        now = self._now(db)
        valid = t_valid or now
        if entities is None:
            entities = extract_entities(content)
        validate_entities = entities if isinstance(entities, list) else None
        if validate_entities is None or not all(isinstance(e, str) and e.strip() for e in validate_entities):
            raise ValueError("entities must be a list of non-empty strings")
        chain_root = None
        if parent_id:
            prow = db.execute("SELECT id, chain_root FROM memories WHERE id=?", (parent_id,)).fetchone()
            chain_root = (prow["chain_root"] or prow["id"]) if prow else None
        # Provenance is bound in the INSERT itself: an UPDATE after insert fires
        # the vector_source_update trigger, which enqueues an unknown-target
        # cleanup obligation for a row that was never materialized anywhere and
        # that no backend can ever acknowledge (forget_cleanup_process stays
        # retry_pending forever).
        db.execute("""INSERT INTO memories(id,namespace,workspace,content,source,category,memory_type,preference_state,visibility,owner_agent,owner_deployment,
                      parent_id,document_name,t_valid,chain_root,support_score,provenance_complete,threshold_version,rejection_reason,
                      provenance_status,provenance_ref,provenance_hash,provenance_version,t_invalid)
                      VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                   (ident, self.namespace, self.workspace, content, source, category, memory_type, preference_state, visibility,
                    owner_agent, owner_deployment, parent_id, document_name, valid, chain_root, support_score, int(bool(provenance_complete)), threshold_version, rejection_reason,
                    provenance_status, provenance_ref, provenance_hash, provenance_version, t_invalid))
        self._link_entities(db, ident, entities)
        row = dict(db.execute("SELECT * FROM memories WHERE id=?", (ident,)).fetchone())
        row["entities"] = entities
        return row

    def _now(self, db=None):
        if db is not None:
            return db.execute("SELECT strftime('%Y-%m-%dT%H:%M:%fZ','now')").fetchone()[0]
        with self._connection() as d:
            return d.execute("SELECT strftime('%Y-%m-%dT%H:%M:%fZ','now')").fetchone()[0]

    def _check_idempotency(self, db, operation, payload, request_id):
        if not request_id:
            return None
        payload_hash = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
        row = db.execute("SELECT * FROM requests WHERE request_id=?", (request_id,)).fetchone()
        if row:
            if row["operation"] != operation or row["payload_hash"] != payload_hash:
                raise IdempotencyConflict("idempotency key conflict")
            return self._redact_forgotten_result(db, json.loads(row["result_json"]))
        return payload_hash

    def _save_idempotent_result(self, db, request_id, operation, payload_hash, result):
        if not request_id:
            return
        db.execute("""INSERT INTO requests(request_id,operation,payload_hash,result_json)
                      VALUES(?,?,?,?)""", (request_id, operation, payload_hash, json.dumps(result)))

    def remember(self, content, source, category="general", request_id=None, t_valid=None, entities=None, visibility="global",
                 memory_type="fact", preference_state=None, owner_agent=None, owner_deployment=None):
        validate_string(content, "content")
        validate_string(source, "source")
        validate_string(category, "category")
        validate_string(visibility, "visibility")
        if visibility not in {"private", "agent", "workspace", "global"}: raise ValueError("invalid visibility")
        validate_string(memory_type, "memory_type")
        if memory_type not in {"fact", "preference", "episode", "procedure", "task", "working"}: raise ValueError("invalid memory_type")
        if preference_state is None and memory_type == "preference": preference_state = 'active'
        if preference_state is not None:
            validate_string(preference_state, "preference_state")
            if preference_state not in {'active', "superseded", "revoked", 'expired'}: raise ValueError("invalid preference_state")
        elif memory_type != "preference": preference_state = None
        validate_string(request_id, "request_id", allow_none=True)
        validate_time(t_valid, "t_valid")
        if entities is not None and (not isinstance(entities, list) or
                                     not all(isinstance(e, str) and e.strip() for e in entities)):
            raise ValueError("entities must be a list of non-empty strings")
        payload = {"content": content, "source": source, "category": category, "t_valid": t_valid,
                   "entities": entities, "visibility": visibility, "memory_type": memory_type, "preference_state": preference_state, "owner_agent": owner_agent, "owner_deployment": owner_deployment}
        with self._connection(write=True) as db:
            idem = self._check_idempotency(db, "remember", payload, request_id)
            if idem and isinstance(idem, dict):
                return idem
            res = self._insert(db, content, source, category, t_valid=t_valid, entities=entities, visibility=visibility,
                               memory_type=memory_type, preference_state=preference_state, owner_agent=owner_agent, owner_deployment=owner_deployment)
            self._save_idempotent_result(db, request_id, "remember", idem, res)
            return res

    def preference_observe(self, content, source="user", category="preference"):
        return self.remember(content, source, category=category, memory_type="preference", preference_state='active')

    def preference_list(self, state='active'):
        with self._connection() as db:
            knowledge, params = self._knowledge_access_sql(db)
            rows=db.execute("SELECT * FROM memories m WHERE namespace=? AND workspace=? AND memory_type='preference' AND preference_state=? AND " + knowledge + " ORDER BY created_at DESC,id", (self.namespace,self.workspace,state,*params)).fetchall()
            return [dict(r) for r in rows]

    def preference_promote(self, id):
        return self.update_preference(id, 'active')

    def preference_activate(self, id):
        return self.update_preference(id, 'active')

    def preference_inspect(self, id):
        return self.inspect(id)

    def preference_expire(self, id):
        return self.update_preference(id, 'expired')

    def update_preference(self, id, state, principal=None):
        validate_string(id,"id"); validate_string(state,"state")
        if state not in {'active',"superseded","revoked",'expired'}: raise ValueError("invalid preference state")
        with self._connection(write=True) as db:
            try:
                row = self._get(db, id, owning=True, principal=principal)
            except ValueError:
                raise ValueError("preference not found") from None
            if row["memory_type"] != "preference": raise ValueError("preference not found")
            db.execute("UPDATE memories SET preference_state=? WHERE id=?",(state,id)); return dict(db.execute("SELECT * FROM memories WHERE id=?",(id,)).fetchone())

    # Sessions. ``sessions.id`` is a global primary key shared by every
    # namespace/workspace of one database, and ``session_pins`` /
    # ``working_memory`` carry only the session id. Every session operation
    # therefore resolves the owning sessions row on the same connection as its
    # writes (one BEGIN IMMEDIATE, or the caller's transaction):
    #   no row        -> only session_open (and the open inside put/pin) creates
    #                    one; the direct working_memory_* calls keep working on
    #                    this scope's own memories without creating a row;
    #   row in scope  -> proceed, every write bound to namespace/workspace;
    #   row elsewhere -> mutations refuse with PermissionError before any write;
    #                    reads are scoped SQL and return nothing foreign.
    _SESSION_TABLES = (
        "CREATE TABLE IF NOT EXISTS sessions (id TEXT PRIMARY KEY, namespace TEXT, workspace TEXT, status TEXT NOT NULL DEFAULT 'open', created_at TEXT DEFAULT CURRENT_TIMESTAMP, closed_at TEXT)",
        "CREATE TABLE IF NOT EXISTS session_pins (session_id TEXT, content TEXT, PRIMARY KEY(session_id,content))",
        "CREATE TABLE IF NOT EXISTS working_memory (session_id TEXT NOT NULL, seq INTEGER PRIMARY KEY AUTOINCREMENT, memory_id TEXT NOT NULL)",
    )
    _OWN_PIN = "EXISTS (SELECT 1 FROM sessions s WHERE s.id=session_pins.session_id AND s.namespace=? AND s.workspace=?)"

    def _owned_session(self, db, session_id, write=False):
        """The sessions row for ``session_id`` if this scope owns it; None if no row exists.

        Raises PermissionError when the row belongs to another namespace/workspace.
        Must run on the connection that performs the dependent writes."""
        validate_string(session_id, "session_id")
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sessions'").fetchone():
            if not write:
                return None
            for sql in self._SESSION_TABLES:
                db.execute(sql)
        row = db.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone()
        if row is None:
            return None
        if (row["namespace"], row["workspace"]) != (self.namespace, self.workspace):
            raise PermissionError("session not available in this scope")
        return dict(row)

    def _own_session_row(self, db, session_id):
        row = dict(db.execute("SELECT * FROM sessions WHERE id=? AND namespace=? AND workspace=?", (session_id, self.namespace, self.workspace)).fetchone())
        row["session_id"] = row["id"]
        return row

    def session_open(self, session_id):
        from .improvements import MemoryImprovements
        MemoryImprovements(self); validate_string(session_id, "session_id")
        with self._connection(write=True) as db:
            if self._owned_session(db, session_id, write=True) is None:
                db.execute("INSERT INTO sessions(id,namespace,workspace,status) VALUES(?,?,?,'open')", (session_id, self.namespace, self.workspace))
            else:
                db.execute("UPDATE sessions SET status='open', closed_at=NULL WHERE id=? AND namespace=? AND workspace=?", (session_id, self.namespace, self.workspace))
            return self._own_session_row(db, session_id)
    def session_put(self, session_id, content, source="session", limit=20):
        with self.transaction():
            self.session_open(session_id); return self.working_memory_add(session_id, content, source, limit)
    def session_list(self, limit=50, session_id=None):
        from .improvements import MemoryImprovements
        MemoryImprovements(self)
        if session_id is not None: validate_string(session_id, "session_id")
        with self._connection() as db:
            rows = [dict(r) for r in db.execute("SELECT * FROM sessions WHERE namespace=? AND workspace=? ORDER BY created_at DESC,id LIMIT ?", (self.namespace,self.workspace,limit))]
            if session_id is not None: rows = [row for row in rows if row["id"] == session_id]
            for row in rows: row["session_id"] = row["id"]
            return rows
    def session_get(self, session_id, limit=20): return self.working_memory_get(session_id, limit)
    def session_pin(self, session_id, content):
        validate_string(content, "content")
        with self.transaction() as db:
            self.session_open(session_id)
            db.execute("INSERT OR IGNORE INTO session_pins(session_id,content) VALUES(?,?)", (session_id, content))
            return self.working_memory_add(session_id, content, source="pinned", limit=1000)
    def session_unpin(self, session_id, content):
        with self._connection(write=True) as db:
            if self._owned_session(db, session_id, write=True) is not None:
                db.execute(f"DELETE FROM session_pins WHERE session_id=? AND content=? AND {self._OWN_PIN}", (session_id, content, self.namespace, self.workspace))
            return {"session_id":session_id,"content":content,"pinned":False}
    def session_delete(self, session_id):
        with self.transaction() as db:
            owned = self._owned_session(db, session_id, write=True)
            self.working_memory_clear(session_id)
            if owned is not None:
                # Pins carry no scope column: remove them with the session so a
                # later owner of the same id never inherits them.
                db.execute(f"DELETE FROM session_pins WHERE session_id=? AND {self._OWN_PIN}", (session_id, self.namespace, self.workspace))
                db.execute("DELETE FROM sessions WHERE id=? AND namespace=? AND workspace=?", (session_id, self.namespace, self.workspace))
            return {"session_id":session_id,"deleted":True}
    def session_clear(self, session_id): return self.working_memory_clear(session_id)
    def session_close(self, session_id):
        with self._connection(write=True) as db:
            if self._owned_session(db, session_id, write=True) is None: raise ValueError("session not found")
            db.execute("UPDATE sessions SET status='closed', closed_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE id=? AND namespace=? AND workspace=?",(session_id,self.namespace,self.workspace))
            return self._own_session_row(db, session_id)
    def session_expire(self, session_id):
        with self._connection(write=True) as db:
            if self._owned_session(db, session_id, write=True) is None: raise ValueError("session not found")
            db.execute("UPDATE sessions SET status='expired' WHERE id=? AND namespace=? AND workspace=?",(session_id,self.namespace,self.workspace)); return {"session_id":session_id,"status":'expired'}
    def session_promote(self, session_id, content=None, source="session-promote"):
        with self.transaction() as db:
            self._owned_session(db, session_id, write=True)
            rows=self.session_get(session_id); rows=[r for r in rows if content is None or r.get("content")==content]
            return {"session_id":session_id,"promoted":[self.remember(r["content"],source,category="session_promoted") for r in rows]}
    def working_memory_add(self, session_id, content, source="session", limit=20):
        validate_string(session_id,"session_id"); validate_string(content,"content"); validate_string(source,"source")
        if not isinstance(limit,int) or isinstance(limit,bool) or limit<1 or limit>1000: raise ValueError("limit must be between 1 and 1000")
        with self._connection(write=True) as db:
            self._owned_session(db, session_id, write=True)
            row=self._insert(db,content,source,"working",visibility="private",memory_type="working")
            db.execute("INSERT INTO working_memory(session_id,memory_id) VALUES(?,?)",(session_id,row["id"]))
            stale=db.execute("SELECT w.memory_id FROM working_memory w JOIN memories m ON m.id=w.memory_id WHERE w.session_id=? AND m.namespace=? AND m.workspace=? ORDER BY w.seq DESC LIMIT -1 OFFSET ?",(session_id,self.namespace,self.workspace,limit)).fetchall()
            if stale:
                self._expire_working(db, session_id, [r[0] for r in stale])
            return row

    def _expire_working(self, db, session_id, ids):
        marks=",".join("?" for _ in ids)
        db.execute(f"DELETE FROM working_memory WHERE session_id=? AND memory_id IN ({marks})",(session_id,*ids))
        db.execute(f"UPDATE memories SET status='expired' WHERE namespace=? AND workspace=? AND id IN ({marks})",(self.namespace,self.workspace,*ids))

    def working_memory_get(self, session_id, limit=20):
        validate_string(session_id,"session_id")
        if not isinstance(limit,int) or isinstance(limit,bool) or limit<1 or limit>1000: raise ValueError("limit must be between 1 and 1000")
        with self._connection() as db:
            rows=db.execute("SELECT m.* FROM working_memory w JOIN memories m ON m.id=w.memory_id WHERE w.session_id=? AND m.namespace=? AND m.workspace=? AND m.status='active' ORDER BY w.seq",(session_id,self.namespace,self.workspace)).fetchall(); return [dict(r) for r in rows[-limit:]]

    def working_memory_clear(self, session_id):
        validate_string(session_id,"session_id")
        with self._connection(write=True) as db:
            self._owned_session(db, session_id, write=True)
            ids=[r[0] for r in db.execute("SELECT w.memory_id FROM working_memory w JOIN memories m ON m.id=w.memory_id WHERE w.session_id=? AND m.namespace=? AND m.workspace=?",(session_id,self.namespace,self.workspace))]
            if ids:
                self._expire_working(db, session_id, ids)
            return {"session_id":session_id,"cleared":len(ids)}

    @staticmethod
    def _temporal_eligibility_sql(overlap=False):
        """One read-time window/retention gate for direct and linked candidates.

        FreshnessPolicy supplies the canonical UTC parsing policy, including
        legacy date-only values and compact offsets. Compare integer microsecond
        instants, not timestamp text or rounded SQLite Julian-day floats.
        Point reads bind one effective read time to all three placeholders.
        Overlap reads bind upper/lower open bounds and the live retention time.
        """
        def instant(column):
            return f"palimpsest_instant({column})"
        validity = (f"{instant('m.t_valid')} <= {instant('?')} "
                    f"AND (m.t_invalid IS NULL OR {instant('m.t_invalid')} > {instant('?')}) ")
        if overlap:
            # Bind upper, lower, then retention reference. Null bounds are open,
            # not guessed calendar dates. Invalid stored endpoints fail closed.
            validity = (f"{instant('m.t_valid')} < COALESCE({instant('?')}, 1e20) "
                        f"AND (m.t_invalid IS NULL OR {instant('m.t_invalid')} > COALESCE({instant('?')}, -1e20)) "
                        f"AND (m.t_invalid IS NULL OR {instant('m.t_invalid')} > {instant('m.t_valid')}) ")
        return (validity +
                "AND NOT EXISTS (SELECT 1 FROM retention ret WHERE ret.fact_id=m.id "
                f"AND ret.expires_at IS NOT NULL AND ({instant('ret.expires_at')} IS NULL "
                f"OR {instant('ret.expires_at')} <= {instant('?')}))")

    @staticmethod
    def _candidate_state_sql():
        return """(m.status='active' OR (m.status='superseded'
                AND m.t_invalid IS NOT NULL AND EXISTS (
                    SELECT 1 FROM memories successor WHERE successor.id=m.superseded_by
                    AND successor.parent_id=m.id AND successor.namespace=m.namespace
                    AND successor.workspace=m.workspace)))"""

    def _knowledge_access_sql(self, db, principal=None, *, memory_alias='m', require_current=True):
        if principal is None:
            principal = getattr(self._transaction_state, 'principal', None)
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='knowledge_schema'").fetchone():
            from .knowledge_sources import memory_access_clause
            return memory_access_clause(db, principal, memory_alias=memory_alias,
                                        require_current=require_current)
        # A dangling source provenance marker never becomes ordinary evidence.
        if memory_alias not in ('m', 'memories'):
            raise ValueError('unsupported memory alias')
        return f"COALESCE({memory_alias}.provenance_ref,'') NOT LIKE 'knowledge-proposal:%'", ()

    def _candidate_scope_sql(self, principal=None):
        with self._connection() as db:
            knowledge, knowledge_params = self._knowledge_access_sql(db, principal)
        return ("""m.namespace=? AND m.workspace IN (?, 'global')
            AND (m.visibility='global'
                 OR (m.visibility='workspace' AND m.workspace IN (?, 'global'))
                 OR (m.visibility='agent' AND m.owner_agent=? AND m.owner_deployment=?)
                 OR (m.visibility='private' AND m.owner_agent=? AND m.owner_deployment=?)) AND """ + knowledge,
                (self.namespace, self.workspace, principal.workspace if principal else self.workspace,
                 principal.agent if principal else '', principal.deployment if principal else '',
                 principal.agent if principal else '', principal.deployment if principal else '') + knowledge_params)

    @staticmethod
    def _candidate_policy_stages(state, temporal):
        # Ordered stages, not independently counted global inventories. SQL NULL
        # fails a gate just as it does in the retrieval WHERE clause.
        return (('state', state), ('temporal', temporal),
                ('category', "m.category NOT IN ('secret','prompt_injection','do_not_remember','deleted','query_negative')"),
                ('preference', "(m.memory_type!='preference' OR m.preference_state='active')"),
                ('source', "m.source!='canary'"),
                ('prefetch', "(?=0 OR m.category!='operational')"))

    def retrieval_diagnostics(self, scan_limit=200, prefetch=False, as_of=None, *,
                              principal=None, trusted_local=False, query=None, limit=5):
        from .filter_diagnostics import diagnose, diagnose_query
        if query is not None:
            return diagnose_query(self, query, scan_limit, limit, prefetch, as_of,
                                  principal=principal, trusted_local=trusted_local)
        return diagnose(self, scan_limit, prefetch, as_of,
                        principal=principal, trusted_local=trusted_local)

    def _search_with_filter_diagnostics(self, query, *, observer, scan_limit, limit,
                                        prefetch, as_of, principal, version):
        from .filter_diagnostics import QUERY_VERSION, DiagnosticError
        if version != QUERY_VERSION:
            raise DiagnosticError('unsupported query diagnostic version')
        if relation_query(query):
            raise DiagnosticError('relationship query diagnostics are not supported')
        # Only the authorized/audited boundary calls this server-owned hook.
        # It joins its transaction and never returns rows to the collector.
        self._search(query, limit=limit, prefetch=prefetch, as_of=as_of,
                     principal=principal, _filter_observer=observer,
                     _diagnostic_scan_limit=scan_limit)

    def _diagnostic_candidates(self, db, match, scope, scope_params, state,
                               temporal, temporal_params, prefetch, observer, scan_limit):
        from .filter_diagnostics import SQL_REASONS
        # Scope precedes both sampling and lookahead. No corpus-influenced BM25
        # ordering, global match total, or pre-policy content/metadata loading.
        sample = db.execute(f'''SELECT m.rowid FROM memory_fts
            JOIN memories m ON m.rowid=memory_fts.rowid
            WHERE memory_fts MATCH ? AND {scope}
            ORDER BY m.rowid LIMIT ?''',
            (match, *scope_params, scan_limit + 1)).fetchall()
        observer.begin(min(len(sample), scan_limit), truncated=len(sample) > scan_limit)
        rowids = [row[0] for row in sample[:scan_limit]]
        gates = self._candidate_policy_stages(state, temporal)
        flags = ', '.join(f'(({expression}) IS TRUE) AS gate_{name}'
                          for name, expression in gates)
        marks = ','.join('?' for _ in rowids)
        rows = db.execute(f'''SELECT m.rowid, {flags} FROM memories m
            WHERE m.rowid IN ({marks}) ORDER BY m.rowid''',
            (*temporal_params, int(prefetch), *rowids)).fetchall() if rowids else []
        for (name, _), reason in zip(gates, SQL_REASONS):
            passed = [row for row in rows if row['gate_' + name]]
            rejected = len(rows) - len(passed)
            observer.stage(name, rejected, {reason: rejected})
            rows = passed
        rowids = [row['rowid'] for row in rows]
        if not rowids:
            return []
        marks = ','.join('?' for _ in rowids)
        # Refuse oversized surviving payloads, never truncate text and then
        # assert a policy decision about that truncated text. Excluded SQL-gate
        # rows never need their content loaded. Bound entity work as well.
        columns = ('id', 'content', 'source', 'category', 'created_at', 'support_score',
                   'provenance_complete', 'provenance_status', 'status', 'stale_status', 'conflict_status')
        size = ' + '.join(f'COALESCE(length(CAST(m.{name} AS BLOB)), 0)' for name in columns)
        bounds = db.execute(f'''SELECT max({size}), sum({size}) FROM memories m
            WHERE m.rowid IN ({marks})''', rowids).fetchone()
        entity_bounds = db.execute(f'''SELECT count(*), max(length(CAST(e.entity_name AS BLOB))),
            sum(length(CAST(e.entity_name AS BLOB))) FROM memory_entities e
            JOIN memories m ON m.id=e.memory_id WHERE m.rowid IN ({marks})''', rowids).fetchone()
        if (bounds[0] > 65536 or bounds[1] > 4194304 or entity_bounds[0] > 4096 or
                (entity_bounds[1] or 0) > 1024 or (entity_bounds[2] or 0) > 1048576):
            from .filter_diagnostics import DiagnosticError
            raise DiagnosticError('diagnostic payload work limit exceeded')
        selected = ', '.join('m.' + name for name in columns)
        return db.execute(f'''SELECT {selected}, 0.0 AS score FROM memories m
            WHERE m.rowid IN ({marks}) ORDER BY m.rowid''', rowids).fetchall()

    def search(self, query, limit=5, prefetch=False, as_of=None, resolve=True, principal=None,
               overlap_start=None, overlap_end=None, relationship_policy=None, diversity_policy=None,
               normalization_policy=None, typo_policy=None, expansion_policy=None, subject_id=None):
        if subject_id is not None:
            validate_string(subject_id, "subject_id")
            if len(subject_id.encode('utf-8')) > 256:
                raise ValueError('subject_id exceeds 256 bytes')
            if any(p is not None for p in (normalization_policy, typo_policy, expansion_policy,
                                           diversity_policy)):
                raise ValueError('subject_id composes only with lexical or relationship search')
        if expansion_policy is not None:
            from .query_expansion import search
            if any(p is not None for p in (normalization_policy, typo_policy, diversity_policy,
                                          relationship_policy, overlap_start, overlap_end)):
                raise ValueError('expansion_policy does not support other policies or interval joins')
            return search(self, query, expansion_policy, limit=limit, prefetch=prefetch,
                          as_of=as_of, resolve=resolve, principal=principal)
        if typo_policy is not None:
            from .typo_fallback import search
            if any(p is not None for p in (normalization_policy, diversity_policy, relationship_policy,
                                            overlap_start, overlap_end)):
                raise ValueError('typo_policy does not support normalization, diversity, multihop or interval joins')
            return search(self, query, typo_policy, limit=limit, prefetch=prefetch,
                          as_of=as_of, resolve=resolve, principal=principal)
        if normalization_policy is not None:
            from .multilingual_normalization import MAX_SQL_STEPS, validate_policy
            policy = validate_policy(normalization_policy, query, limit)
            if any(p is not None for p in (diversity_policy, relationship_policy, overlap_start, overlap_end)):
                raise ValueError('normalization_policy does not support diversity, multihop or interval joins')
            with self._connection() as db:
                previous = getattr(self._transaction_state, 'connection', None)
                self._transaction_state.connection = db
                own_snapshot = not db.in_transaction
                if own_snapshot:
                    db.execute('BEGIN')
                steps = 0
                def progress():
                    nonlocal steps
                    steps += 100
                    return int(steps >= MAX_SQL_STEPS)
                db.set_progress_handler(progress, 100)
                try:
                    return self._search(query, limit=limit, prefetch=prefetch, as_of=as_of,
                                        resolve=resolve, principal=principal, _normalization_policy=policy)
                except sqlite3.OperationalError as exc:
                    if steps < MAX_SQL_STEPS or str(exc) != 'interrupted':
                        raise
                    raise ValueError('normalization search exceeded SQL work budget') from None
                finally:
                    db.set_progress_handler(None, 0)
                    self._transaction_state.connection = previous
                    if own_snapshot:
                        db.rollback()
        if diversity_policy is not None:
            from .result_diversity import MAX_SQL_STEPS, validate_policy
            policy = validate_policy(diversity_policy, limit)
            if relationship_policy is not None or overlap_start is not None or overlap_end is not None:
                raise ValueError('diversity_policy does not support multihop or interval joins')
            validate_string(query, 'query')
            if len(query.encode('utf-8')) > 8192:
                raise ValueError('query exceeds 8192 bytes')
            with self._connection() as db:
                previous = getattr(self._transaction_state, 'connection', None)
                self._transaction_state.connection = db
                own_snapshot = not db.in_transaction
                if own_snapshot:
                    db.execute('BEGIN')
                steps = 0
                def progress():
                    nonlocal steps
                    steps += 100
                    return int(steps >= MAX_SQL_STEPS)
                db.set_progress_handler(progress, 100)
                try:
                    return self._search(query, limit=limit, prefetch=prefetch, as_of=as_of,
                                        resolve=resolve, principal=principal, _diversity_policy=policy)
                except sqlite3.OperationalError as exc:
                    if steps < MAX_SQL_STEPS or str(exc) != 'interrupted':
                        raise
                    raise ValueError('diversity search exceeded SQL work budget') from None
                finally:
                    db.set_progress_handler(None, 0)
                    self._transaction_state.connection = previous
                    if own_snapshot:
                        db.rollback()
        if relationship_policy is None:
            return self._search(query, limit=limit, prefetch=prefetch, as_of=as_of,
                                resolve=resolve, principal=principal,
                                overlap_start=overlap_start, overlap_end=overlap_end,
                                _subject_id=subject_id)
        from .relationship_policy import Budget, RelationshipResults, validate_policy
        policy = validate_policy(relationship_policy, overlap_start, overlap_end)
        interval_bounds = None
        if policy['version'] == 'relationship-interval-v1':
            from .temporal import overlap_bounds
            interval_bounds = overlap_bounds(overlap_start, overlap_end, as_of=as_of)
        budget = Budget(policy)
        # Use the same connection and read snapshot for direct hits and every
        # edge. Never let a concurrent correction mix revisions across a path.
        with self._connection() as db:
            previous = getattr(self._transaction_state, 'connection', None)
            self._transaction_state.connection = db
            own_snapshot = not db.in_transaction
            if own_snapshot:
                db.execute('BEGIN')
            db.set_progress_handler(budget.progress, 1)
            try:
                rows = self._search(query, limit=limit, prefetch=prefetch, as_of=as_of,
                                    resolve=resolve, principal=principal,
                                    overlap_start=overlap_start if interval_bounds is not None else None,
                                    overlap_end=overlap_end if interval_bounds is not None else None,
                                    _relationship_budget=budget, _subject_id=subject_id)
            except sqlite3.OperationalError as exc:
                if 'sql_step_limit' not in budget.reasons or str(exc) != 'interrupted':
                    raise
                # Do not return partially authorized chains after interrupted SQL.
                rows = []
            finally:
                db.set_progress_handler(None, 0)
                self._transaction_state.connection = previous
                if own_snapshot:
                    db.rollback()
        return RelationshipResults(rows, budget.metadata())

    @staticmethod
    def _relationship_edge_overlap(source, target, bounds):
        """Return the query-clipped half-open overlap shared by both endpoints."""
        from datetime import datetime, timedelta, timezone
        from .temporal import instant_value, iso

        def interval(row):
            start = instant_value(row.get('t_valid'))
            end = instant_value(row.get('t_invalid')) if row.get('t_invalid') is not None else None
            if start is None or (end is not None and start >= end):
                return None
            return start, end

        left, right = interval(source), interval(target)
        if left is None or right is None:
            return None
        query_start = instant_value(bounds[0]) if bounds and bounds[0] is not None else None
        query_end = instant_value(bounds[1]) if bounds and bounds[1] is not None else None
        starts = [value for value in (left[0], right[0], query_start) if value is not None]
        ends = [value for value in (left[1], right[1], query_end) if value is not None]
        start = max(starts)
        end = min(ends) if ends else None
        if end is not None and start >= end:
            return None
        epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
        return {'start': iso(epoch + timedelta(microseconds=start)),
                'end': iso(epoch + timedelta(microseconds=end)) if end is not None else None,
                'bounds': '[start,end)'}

    def _bounded_relationships(self, db, query, seeds, *, budget, limit, principal,
                               prefetch, as_of, resolve, state, temporal, temporal_params,
                               subject_id=None, interval_bounds=None, token_fn=None):
        """Bounded paths over the existing memory_entities index, no backend.

        Only one simple, subject-rooted chain can support a clause. Siblings
        cannot pool predicates; connectivity itself never supplies query terms.
        """
        from collections import deque
        tokens = token_fn or query_support_tokens
        policy = budget.policy
        seeds = self.freshness_policy.apply(seeds, as_of=as_of)
        if resolve and as_of is None:
            seeds = freshness_resolve(seeds)
        seed_entities = self._entities_of(db, [r['id'] for r in seeds])
        sequence = tokens(query)
        clauses = query_support_clauses(query)
        anchors = []
        for row in seeds:
            for name in sorted(seed_entities[row['id']]):
                if not budget.charge():
                    break
                terms = tokens(name)
                for index in range(len(sequence) - len(terms) + 1):
                    if not budget.charge():
                        break
                    if terms and sequence[index:index + len(terms)] == terms:
                        anchors.append((index, -len(terms), name))
                        break
        anchor = tokens(min(anchors)[2]) if anchors else None
        # Without a query-mentioned entity there is no justified graph subject.
        # Independent direct support remains available, but no expansion occurs.
        can_expand = bool(anchor and relation_query(query))
        cache = {}
        admitted = {}
        scope, scope_params = self._candidate_scope_sql(principal)
        policy_sql = ' AND '.join(expression for _, expression in self._candidate_policy_stages(state, temporal))

        def neighbors(entity, source_id, include_lexical=True):
            cache_key = (source_id, entity)
            if cache_key in cache:
                return cache[cache_key]
            remaining = policy['max_expansions'] - budget.expansions
            if remaining <= 0:
                budget.truncate('expansion_limit')
                return []
            # The same scope/state/temporal SQL as direct/legacy one-hop reads.
            # Fetch at most the remaining budget; hitting it is conservatively
            # reported as truncated rather than spending an uncounted lookahead.
            raw = []
            if include_lexical:
                raw = db.execute(f"""SELECT m.* FROM memories m
                    JOIN memory_entities me ON me.memory_id=m.id
                    WHERE me.entity_name=? AND {scope} AND {policy_sql}
                    ORDER BY m.id LIMIT ?""",
                    (entity, *scope_params, *temporal_params, int(prefetch), remaining)).fetchall()
            identity_raw = []
            if len(raw) < remaining:
                from .entity_identity import identity_neighbors
                identity_raw = identity_neighbors(
                    self, db, source_id, entity, scope=scope, scope_params=scope_params,
                    policy_sql=policy_sql, temporal_params=temporal_params,
                    prefetch=prefetch, limit=remaining - len(raw))
            total_expansions = len(raw) + len(identity_raw)
            budget.expansions += total_expansions
            if total_expansions == remaining:
                budget.truncate('expansion_limit')
            eligible = []
            for raw_row in [*raw, *identity_raw]:
                if not budget.charge():
                    break
                row = dict(raw_row)
                target_entity = row.pop('_identity_target_entity', entity)
                canonical_id = row.pop('_identity_canonical_entity_id', None)
                review_hash = row.pop('_identity_review_hash', None)
                decision = support_decision(row, threshold=self.support_threshold,
                                            threshold_version=self.threshold_version,
                                            applicable_revision=True)
                if not decision.supported:
                    continue
                # Entity metadata alone is not an edge in the evidence text.
                if not set(query_support_tokens(target_entity)) <= set(query_support_tokens(row['content'])):
                    continue
                row.update(support_score=decision.support_score,
                           provenance_complete=decision.provenance_complete,
                           threshold_version=decision.threshold_version,
                           rejection_reasons=list(decision.rejection_reasons), lexical_match_score=0.0)
                if canonical_id is not None:
                    row['identity_provenance'] = [{
                        'version': 'entity-identity-v1', 'kind': 'reviewed_identity',
                        'canonical_entity_id': canonical_id, 'review_hash': review_hash,
                        'source_memory_id': source_id, 'source_entity_name': entity,
                        'target_memory_id': row['id'], 'target_entity_name': target_entity,
                    }]
                eligible.append(row)
            eligible = self.freshness_policy.apply(eligible, as_of=as_of)
            if resolve and as_of is None:
                eligible = freshness_resolve(eligible)
            cache[cache_key] = eligible
            return eligible

        for seed in seeds:
            if not budget.charge():
                break
            seed_terms = set(query_support_tokens(seed['content']))
            if anchor and not set(anchor) <= seed_terms:
                continue
            if len(clauses) > 1 and not clauses[0] <= seed_terms:
                continue
            queue = deque([([seed], [])])
            while queue:
                if not budget.charge():
                    break
                path, edges = queue.popleft()
                decision = query_support_decision(query, [row['content'] for row in path])
                # A path extension must add substantive support; an intermediate
                # with no requested predicate is kept only if needed to reach it.
                previous = query_support_decision(query, [row['content'] for row in path[:-1]]) if edges else None
                newly_supported = set(decision.supported_clauses) - set(previous.supported_clauses if previous else ())
                if newly_supported:
                    ids = [row['id'] for row in path]
                    chain = {'revision_ids': ids, 'edges': edges,
                             'scope': {'namespace': self.namespace, 'workspace': self.workspace},
                             'policy_version': budget.version,
                             'policy_as_of': temporal_params[-1],
                             'citations': [self._retrieval_citation(row) for row in path],
                             'supported_clauses': sorted(newly_supported),
                             'evidence_policy': 'lexical_chain_not_entailment',
                             'unsupported_joins': (['predicate_entailment']
                                                   if budget.version == 'relationship-interval-v1'
                                                   else ['predicate_entailment', 'temporal_interval_join'])}
                    if interval_bounds is not None:
                        chain['requested_overlap'] = {
                            'start': interval_bounds[0], 'end': interval_bounds[1],
                            'bounds': '[start,end)',
                        }
                    for index, row in enumerate(path):
                        if row['id'] not in admitted:
                            admitted[row['id']] = dict(row, relationship_chain=chain,
                                query_support_version=decision.threshold_version,
                                query_supported_clauses=sorted(newly_supported),
                                query_support_evidence_ids=ids, retrieval_metadata_version='retrieval-v2',
                                retrieval_path='direct' if index == 0 else 'entity-neighbor',
                                **({'entity_bridge': edges[index-1]['entity']} if index else {}))
                    if len(decision.supported_clauses) == len(clauses):
                        continue
                if len(edges) >= policy['max_hops'] or not can_expand:
                    if can_expand and policy['max_hops'] > 0 and len(edges) >= policy['max_hops']:
                        budget.truncate('hop_limit')
                    continue
                last = path[-1]
                names = self._entities_of(db, [last['id']])[last['id']]
                last_terms = set(query_support_tokens(last['content']))
                for entity in sorted(names):
                    if not budget.charge():
                        break
                    if (query_support_tokens(entity) in {query_support_tokens(edge['entity']) for edge in edges}
                            or not set(query_support_tokens(entity)) <= last_terms):
                        continue
                    for row in neighbors(entity, last['id'], include_lexical=(
                            subject_id is not None or not entity_match(query, [entity]))):
                        if not budget.charge():
                            break
                        if row['id'] in {r['id'] for r in path}:
                            continue
                        edge_overlap = None
                        if interval_bounds is not None:
                            edge_overlap = self._relationship_edge_overlap(last, row, interval_bounds)
                            if edge_overlap is None:
                                continue
                        # One chain, never a union of independently reached facts.
                        edge = {'from_revision': last['id'], 'to_revision': row['id'],
                                'entity': entity}
                        if edge_overlap is not None:
                            edge['valid_overlap'] = edge_overlap
                        if row.get('identity_provenance'):
                            edge['identity_provenance'] = row['identity_provenance'][0]
                        queue.append((path + [row], edges + [edge]))
        cap = min(limit, policy['max_results'])
        if len(admitted) > cap:
            budget.truncate('result_limit')
        results = list(admitted.values())[:cap]
        from .relationship_policy import MAX_SERIALIZED_EVIDENCE_BYTES, serialized_json_size
        trust = self._trust_details_of(db, [row['id'] for row in results])
        entities = self._entities_of(db, [row['id'] for row in results])
        for row in results:
            row['trust'] = trust[row['id']]['trust']
            row['trust_evidence_count'] = trust[row['id']]['evidence_count']
            row['entities'] = entities[row['id']]
            row['citation'] = self._retrieval_citation(row)
        serialized = 2
        bounded_results = []
        for row in results:
            separator_bytes = 1 if bounded_results else 0
            # Reserve room for the response's omitted-revision handles and
            # completeness flag, which are filled after this byte pass.
            remaining = MAX_SERIALIZED_EVIDENCE_BYTES - serialized - separator_bytes - 512
            row_bytes = serialized_json_size(row, remaining) if remaining > 0 else None
            if row_bytes is None:
                budget.truncate('serialized_evidence_limit')
                continue
            bounded_results.append(row)
            serialized += separator_bytes + row_bytes
        results = bounded_results
        returned_ids = {item['id'] for item in results}
        for row in results:
            omitted = [ident for ident in row['relationship_chain']['revision_ids'] if ident not in returned_ids]
            row['relationship_chain'] = dict(row['relationship_chain'],
                                             omitted_revision_ids=omitted,
                                             evidence_complete_in_response=not omitted)
        actual_serialized = 2
        for row in results:
            separator_bytes = 1 if actual_serialized > 2 else 0
            row_bytes = serialized_json_size(
                row, MAX_SERIALIZED_EVIDENCE_BYTES - actual_serialized - separator_bytes)
            if row_bytes is None:
                budget.truncate('serialized_evidence_limit')
                return []
            actual_serialized += separator_bytes + row_bytes
        budget.serialized_evidence_bytes = actual_serialized
        return results

    def _search(self, query, limit=5, prefetch=False, as_of=None, resolve=True, principal=None,
                overlap_start=None, overlap_end=None, _relationship_budget=None, _diversity_policy=None,
                _normalization_policy=None, _typo_view=None, _policy_time=None, _exhaustive_limit=None,
                _work_check=None, _filter_observer=None, _diagnostic_scan_limit=None,
                _literal_query=False, _subject_id=None):
        from . import retrieval
        query_support_tokens = retrieval.query_support_tokens
        query_support_clauses = retrieval.query_support_clauses
        query_candidate_tokens = retrieval.query_candidate_tokens
        query_support_decision = retrieval.query_support_decision
        view = None
        if _normalization_policy is not None:
            from .multilingual_normalization import QueryView
            view = QueryView(query, _normalization_policy)
        if _typo_view is not None:
            view = _typo_view
        if view is not None:
            query_support_tokens = view.tokens
            query_support_clauses = view.clauses
            query_candidate_tokens = view.candidates
            query_support_decision = view.decision
        validate_string(query, "query")
        if not isinstance(limit, int) or isinstance(limit, bool):
            raise ValueError("limit must be an integer")
        if limit <= 0 or limit > 1000:
            raise ValueError("limit must be between 1 and 1000")
        if not isinstance(prefetch, bool):
            raise ValueError("prefetch must be a boolean")
        if not isinstance(resolve, bool):
            raise ValueError("resolve must be a boolean")
        validate_time(as_of, "as_of")
        from .temporal import overlap_bounds
        bounds = overlap_bounds(overlap_start, overlap_end, as_of=as_of)
        support_query = query
        literal_has_candidates = bool(
            _literal_query and (view is not None or query_candidate_tokens(query)))
        if view is None:
            # Only ordinary search opts into query preparation. Keep the raw
            # request for identity/audit and never pass evidence through it.
            prepare = (not _literal_query and _relationship_budget is None and
                       _diversity_policy is None and
                       not getattr(self._transaction_state, 'literal_bsc_lookup', False))
            support = (retrieval.LiteralQuerySupport(query) if _literal_query
                       else retrieval.RequestQuerySupport(query, prepare=prepare))
            support_query = support.query
            query_candidate_tokens = support.tokens if _literal_query else support.candidates
            query_support_tokens = support.tokens
            query_support_clauses = support.clauses
            query_support_decision = support.decision
            query_support_terms = support.terms
        else:
            # Views charge repeated work and enforce literal/name policy. Do not
            # cache across (or bypass) their policy-specific computation.
            query_support_terms = lambda text: frozenset(query_support_tokens(text))
        if literal_has_candidates:
            raise ValueError('literal fallback requires function-word-only fields')
        # Expand declared aliases before FTS too: a support gate cannot recover
        # sqlite3/db/ownership evidence that candidate generation never admitted.
        tokens = query_candidate_tokens(support_query)[:64]
        if not tokens:
            if _filter_observer is not None:
                from .filter_diagnostics import QUERY_STAGES
                _filter_observer.begin(0, truncated=False)
                for name, _ in QUERY_STAGES:
                    _filter_observer.stage(name, 0, {})
                return None
            return []
        # quoted prefix phrases: "report*" matches reports/reported; quoting keeps
        # operator-like words (OR/NOT/AND) and punctuation safely literal
        # FTS5 prefix syntax is "word"* (star AFTER the closing quote);
        # quoting keeps operator-like words (OR/NOT/AND) and punctuation safely literal
        match = " OR ".join('"' + tok.replace('"', '""') + '"' + ('*' if len(tok) >= 4 else '')
                            for tok in tokens)
        if _typo_view is not None and _typo_view.fallback:
            match = _typo_view.match(query)
        with self._connection() as db:
            # Freeze one effective instant for this read, including one-hop
            # expansion. Historical reads never bypass permanent exclusions.
            effective_at = FreshnessPolicy._timestamp(_policy_time or as_of or self._now(db))
            if effective_at is None:
                raise ValueError("as_of must be a valid ISO 8601 timestamp")
            effective_at = effective_at.isoformat()
            temporal = self._temporal_eligibility_sql(overlap=bounds is not None)
            temporal_params = (bounds[1], bounds[0], effective_at) if bounds is not None else (effective_at,) * 3
            # Supersession is not a permanent exclusion: the predecessor remains
            # applicable before the correction boundary, including scheduled edits.
            # Require an actual scoped successor, not any inactive legacy row.
            state = self._candidate_state_sql()
            scope, scope_params = self._candidate_scope_sql(principal)
            policy_sql = ' AND '.join(expression for _, expression in self._candidate_policy_stages(state, temporal))
            if _typo_view is not None:
                policy_sql += ' AND length(m.content)<=16384'
            if _filter_observer is not None:
                rows = self._diagnostic_candidates(
                    db, match, scope, scope_params, state, temporal, temporal_params,
                    prefetch, _filter_observer, _diagnostic_scan_limit)
            else:
                rows = db.execute(f"""SELECT m.*, -bm25(memory_fts) AS score FROM memory_fts
                JOIN memories m ON m.rowid=memory_fts.rowid
                WHERE memory_fts MATCH ? AND {scope} AND {policy_sql}
                ORDER BY score DESC, m.id LIMIT ?""",
                (match, *scope_params, *temporal_params, int(prefetch),
                 _exhaustive_limit + 1 if _exhaustive_limit is not None else
                 _typo_view.policy['candidate_limit'] if _typo_view is not None else
                 _diversity_policy['candidate_limit'] if _diversity_policy else
                 256 if view else 64 if _relationship_budget else min(1000, max(64, limit * 4)))).fetchall()
            if _exhaustive_limit is not None and len(rows) > _exhaustive_limit:
                raise SearchCapacityError('search snapshot candidate capacity exceeded; narrow query')
            if _relationship_budget and len(rows) == 64:
                _relationship_budget.truncate('candidate_limit')
            results = [dict(r) for r in rows]
            filtered=[]
            if _typo_view is not None:
                _typo_view.candidate_count = len(rows)
            query_terms = query_support_terms(support_query)
            lexical_rejected = support_rejected = 0
            support_reasons = {}
            for r in results:
                if _work_check is not None:
                    _work_check()
                content_terms = query_support_terms(r.get("content", ""))
                lexical_score = len(query_terms & content_terms) / max(1, len(query_terms))
                ok = bool(query_terms & content_terms)
                if ok:
                    r["lexical_match_score"] = lexical_score
                    decision=support_decision(r, threshold=self.support_threshold, threshold_version=self.threshold_version,
                                              applicable_revision=True)
                    r["support_score"] = decision.support_score
                    r["provenance_complete"] = decision.provenance_complete
                    r["threshold_version"] = decision.threshold_version
                    r["rejection_reasons"] = list(decision.rejection_reasons)
                    if decision.supported:
                        filtered.append(r)
                    elif _filter_observer is not None:
                        support_rejected += 1
                        for reason in decision.rejection_reasons:
                            support_reasons[reason] = support_reasons.get(reason, 0) + 1
                elif _filter_observer is not None:
                    lexical_rejected += 1
            if _filter_observer is not None:
                _filter_observer.stage('lexical', lexical_rejected,
                                       {'lexical_mismatch': lexical_rejected})
                _filter_observer.stage('support', support_rejected, support_reasons)
            results = filtered
            # Subject choices can only name an already returned, policy-visible
            # direct hit. This keeps an opaque selection token from becoming a
            # workspace or principal access path.
            clauses = query_support_clauses(support_query)
            is_relation_query = relation_query(support_query)
            subject_seeds = [row for row in results if not is_relation_query or
                             not clauses or clauses[0] <= set(query_support_tokens(row.get('content', '')))]
            candidate_subjects = subject_seeds[:16]
            subject_entities = self._entities_of(db, [row['id'] for row in candidate_subjects])
            shared_bridges = {}
            if is_relation_query:
                for row in candidate_subjects:
                    for entity in subject_entities.get(row['id'], []):
                        shared_bridges.setdefault(entity, []).append(row['id'])
            ambiguous_subject = any(len(set(ids)) > 1 for ids in shared_bridges.values())
            candidate_ids = [row['id'] for row in candidate_subjects]
            if _subject_id is not None:
                if not is_relation_query:
                    raise ValueError('subject_id requires a relational search')
                if _subject_id not in candidate_ids:
                    return []
                results = [row for row in results if row['id'] == _subject_id]
                if not results:
                    # Unknown, out-of-scope, and non-candidate IDs are
                    # indistinguishable and never cause an additional lookup.
                    return []
            selection = {'version': 'subject-selection-v1',
                         'candidate_ids': candidate_ids,
                         'candidates_truncated': len(subject_seeds) > len(candidate_subjects),
                         'selected_id': _subject_id,
                         'selection_required': bool(
                             is_relation_query and
                             (ambiguous_subject or len(subject_seeds) > len(candidate_subjects))
                             and _subject_id is None)}
            for row in results:
                if is_relation_query:
                    row['subject_disambiguation'] = selection
                    row.setdefault('retrieval_path', 'direct')
                    row.setdefault('retrieval_metadata_version', 'retrieval-v2')
            if _relationship_budget is not None:
                if (is_relation_query and _subject_id is None
                        and (ambiguous_subject or len(subject_seeds) > len(candidate_subjects))):
                    from .relationship_policy import RelationshipResults
                    return RelationshipResults(results, _relationship_budget.metadata())
                related_results = self._bounded_relationships(
                    db, query, results, budget=_relationship_budget, limit=limit,
                    principal=principal, prefetch=prefetch, as_of=as_of, resolve=resolve,
                    state=state, temporal=temporal, temporal_params=temporal_params,
                    subject_id=_subject_id, interval_bounds=bounds,
                    token_fn=query_support_tokens)
                for row in related_results:
                    row['subject_disambiguation'] = selection
                return related_results
            # Relation questions often need one linked fact beyond the direct lexical hit
            # (e.g. "Who owns X and which team is that owner in?"). Expand only through
            # a non-query entity on an already-authorized result, and only one hop.
            direct_ids = {row["id"] for row in results}
            direct_entities = self._entities_of(db, list(direct_ids))
            if (results and is_relation_query and not (
                    _subject_id is None and (ambiguous_subject or len(subject_seeds) > len(candidate_subjects)))
                    and bounds is None and not (_typo_view is not None and _typo_view.fallback)):
                for row in results:
                    row["retrieval_path"] = "direct"
                    row["retrieval_metadata_version"] = "retrieval-v2"

                bridges = []
                for row in results:
                    for entity in direct_entities.get(row["id"], []):
                        if (_subject_id is not None or not entity_match(support_query, [entity])) and entity not in bridges:
                            bridges.append(entity)
                if _exhaustive_limit is None:
                    bridges = bridges[:8]
                elif len(bridges) > _exhaustive_limit:
                    raise SearchCapacityError('search snapshot relationship capacity exceeded; narrow query')
                if bridges:
                    marks = ",".join("?" for _ in bridges)
                    id_marks = ",".join("?" for _ in direct_ids)
                    related = db.execute(f"""SELECT m.*, me.entity_name AS _entity_bridge
                        FROM memories m JOIN memory_entities me ON me.memory_id=m.id
                        WHERE me.entity_name IN ({marks})
                          AND m.id NOT IN ({id_marks})
                          AND {scope} AND {policy_sql}
                        ORDER BY CASE me.entity_name {" ".join(f"WHEN ? THEN {i}" for i, _ in enumerate(bridges))} ELSE 99 END,
                                 m.created_at DESC, m.id
                        LIMIT ?""",
                        [*bridges, *direct_ids, *scope_params,
                         *temporal_params, int(prefetch), *bridges,
                         128 if _exhaustive_limit is None else _exhaustive_limit + 1]).fetchall()
                    if _exhaustive_limit is not None and len(related) > _exhaustive_limit:
                        raise SearchCapacityError('search snapshot relationship capacity exceeded; narrow query')
                    added = set()
                    for raw in related:
                        neighbor = dict(raw)
                        bridge = neighbor.pop("_entity_bridge", None)
                        if neighbor["id"] in direct_ids or neighbor["id"] in added:
                            continue
                        decision = support_decision(neighbor, threshold=self.support_threshold,
                                                    threshold_version=self.threshold_version,
                                                    applicable_revision=True)
                        if not decision.supported:
                            continue
                        neighbor.update({"support_score": decision.support_score,
                                         "provenance_complete": decision.provenance_complete,
                                         "threshold_version": decision.threshold_version,
                                         "rejection_reasons": list(decision.rejection_reasons),
                                         "lexical_match_score": 0.0,
                                         "retrieval_path": "entity-neighbor",
                                         "retrieval_metadata_version": "retrieval-v2",
                                         "entity_bridge": bridge,
                                         "identity_provenance": [{
                                             'kind': 'lexical_bridge',
                                             'entity_name': bridge,
                                         }],
                                         "subject_disambiguation": selection})
                        results.append(neighbor)
                        added.add(neighbor["id"])
                # Explicit reviewed identity links are a distinct evidence
                # path from literal-label bridges. Both ends still pass the
                # same scoped candidate, freshness, and support gates.
                from .entity_identity import identity_neighbors
                identity_budget = 128
                identity_mentions = 0
                present = {row['id']: row for row in results}
                for source in results[:8]:
                    for entity in direct_entities.get(source['id'], [])[:8]:
                        if identity_budget <= 0 or identity_mentions >= 32:
                            break
                        identity_mentions += 1
                        linked_rows = identity_neighbors(
                            self, db, source['id'], entity, scope=scope,
                            scope_params=scope_params, policy_sql=policy_sql,
                            temporal_params=temporal_params, prefetch=prefetch,
                            limit=identity_budget)
                        identity_budget -= len(linked_rows)
                        for raw in linked_rows:
                            neighbor = dict(raw)
                            target_entity = neighbor.pop('_identity_target_entity')
                            canonical_id = neighbor.pop('_identity_canonical_entity_id')
                            review_hash = neighbor.pop('_identity_review_hash')
                            if (neighbor['id'] == source['id'] or
                                    not set(query_support_tokens(target_entity)) <=
                                    set(query_support_tokens(neighbor['content']))):
                                continue
                            decision = support_decision(
                                neighbor, threshold=self.support_threshold,
                                threshold_version=self.threshold_version,
                                applicable_revision=True)
                            if not decision.supported:
                                continue
                            provenance = {
                                'version': 'entity-identity-v1',
                                'kind': 'reviewed_identity',
                                'canonical_entity_id': canonical_id,
                                'review_hash': review_hash,
                                'source_memory_id': source['id'],
                                'source_entity_name': entity,
                                'target_memory_id': neighbor['id'],
                                'target_entity_name': target_entity,
                            }
                            if neighbor['id'] in present:
                                current = present[neighbor['id']]
                                paths = current.setdefault('identity_provenance', [])
                                if provenance not in paths:
                                    paths.append(provenance)
                                continue
                            neighbor.update({
                                'support_score': decision.support_score,
                                'provenance_complete': decision.provenance_complete,
                                'threshold_version': decision.threshold_version,
                                'rejection_reasons': list(decision.rejection_reasons),
                                'lexical_match_score': 0.0,
                                'retrieval_path': 'entity-neighbor',
                                'retrieval_metadata_version': 'retrieval-v2',
                                'entity_bridge': entity,
                                'identity_provenance': [provenance],
                                'subject_disambiguation': selection,
                            })
                            results.append(neighbor)
                            present[neighbor['id']] = neighbor
            # Apply freshness BEFORE using a row as query evidence. Otherwise an
            # expired neighbor could authorize an unsupported surviving seed.
            freshness_input = len(results)
            results = self.freshness_policy.apply(
                results, as_of=effective_at if _filter_observer is not None else _policy_time or as_of)
            freshness_expired = freshness_input - len(results)
            freshness_before_resolve = len(results)
            if resolve and as_of is None:
                results = freshness_resolve(results)
            if _filter_observer is not None:
                superseded = freshness_before_resolve - len(results)
                _filter_observer.stage('freshness', freshness_expired + superseded,
                                       {'freshness_expired': freshness_expired,
                                        'freshness_superseded': superseded})
            seeds = [row for row in results if row["id"] in direct_ids]
            admitted = {}
            clauses = query_support_clauses(support_query)
            entities = self._entities_of(db, [row["id"] for row in results])
            query_sequence = query_support_tokens(support_query)
            anchors = []
            for names in direct_entities.values():
                for name in names:
                    name_terms = query_support_tokens(name)
                    for index in range(len(query_sequence) - len(name_terms) + 1):
                        if name_terms and query_sequence[index:index + len(name_terms)] == name_terms:
                            anchors.append((index, -len(name_terms), name))
                            break
            anchor = query_support_tokens(min(anchors)[2]) if anchors else None
            # Every clause term a neighbor could contribute. A row joins a seed's
            # packet only when it adds one of these beyond the seed's own terms.
            clause_terms = frozenset().union(*clauses)
            for seed in seeds:
                if _work_check is not None:
                    _work_check()
                seed_terms = query_support_terms(seed["content"])
                # Root the hop at the requested subject. A middle row must not
                # combine two of its neighbors into a two-hop answer about X.
                if anchor and not set(anchor) <= seed_terms:
                    continue
                # Later anaphoric clauses are about the first clause's subject,
                # not every unrelated team/owner returned by the FTS OR query.
                if len(clauses) > 1 and not clauses[0] <= seed_terms:
                    continue
                # Each packet is one seed plus its explicit one-hop neighbors,
                # never the union of unrelated FTS hits. FTS direct hits may also
                # be neighbors, but their entity edge still has to be present.
                bridges = [entity for entity in direct_entities.get(seed["id"], [])
                           if _subject_id is not None or not entity_match(support_query, [entity])]
                packet = [seed]
                packet_bridges = {}
                if is_relation_query and bounds is None and not (_typo_view is not None and _typo_view.fallback):
                    # Terms the seed still lacks; usually empty or tiny.
                    needed = clause_terms - seed_terms
                    bridge_set = set(bridges)
                    for row in results:
                        if _work_check is not None:
                            _work_check()
                        if row["id"] == seed["id"]:
                            continue
                        row_terms = query_support_terms(row["content"])
                        # A row that adds no missing clause term is never admitted
                        # below (contribution & clauses is empty), so skip the
                        # per-pair bridge/entity work. Same decision, O(rows) cost.
                        if row_terms.isdisjoint(needed):
                            continue
                        shared = sorted(entity for entity in bridge_set & set(entities.get(row["id"], []))
                                        if query_support_terms(entity) <= seed_terms & row_terms)
                        reviewed_identity = any(
                            path.get('kind') == 'reviewed_identity'
                            and path.get('source_memory_id') == seed['id']
                            and path.get('target_memory_id') == row['id']
                            for path in row.get('identity_provenance', []))
                        if reviewed_identity:
                            shared.append('reviewed_identity')
                        contribution = row_terms - seed_terms
                        if shared and any(contribution & terms for terms in clauses):
                            packet.append(row)
                            packet_bridges[row["id"]] = shared[0]
                decision = query_support_decision(support_query, [row["content"] for row in packet])
                if view is not None and not view.names_supported(
                        query, [name for row in packet for name in entities.get(row['id'], [])]):
                    continue
                if not decision.supported:
                    continue
                # Keep only neighbors contributing to a supported clause. A
                # supported owner request must not drag in unrelated predicates.
                supported_terms = set().union(*(clauses[i] for i in decision.supported_clauses))
                witnesses = [row for row in packet if row is seed or
                             (query_support_terms(row["content"]) - seed_terms) & supported_terms]
                for row in witnesses:
                    supported_row = dict(row, query_support_version=decision.threshold_version,
                                         query_supported_clauses=list(decision.supported_clauses),
                                         query_support_evidence_ids=[witness["id"] for witness in witnesses])
                    if row is not seed:
                        supported_row.update(retrieval_path="entity-neighbor",
                                             retrieval_metadata_version="retrieval-v2",
                                             entity_bridge=packet_bridges[row["id"]])
                    admitted.setdefault(row["id"], supported_row)
            if _normalization_policy is not None:
                for row in admitted.values():
                    evidence = [item['content'] for item in results
                                if item['id'] in row['query_support_evidence_ids']]
                    exact = retrieval.query_support_decision(query, evidence).supported and view.literals_supported(evidence)
                    row['normalization'] = dict(_normalization_policy, exact_support=exact)
                admitted = dict(sorted(admitted.items(), key=lambda item: (
                    not item[1]['normalization']['exact_support'],
                    -(item[1].get('score') or 0), item[0])))
            if _filter_observer is not None:
                rejected = len(seeds) - len(admitted)
                reason = 'query_predicate_unsupported' if clauses else 'no_query_signal'
                _filter_observer.stage('query_support', rejected, {reason: rejected})
                rejected = max(0, len(admitted) - limit)
                _filter_observer.stage('result_limit', rejected, {'result_limit': rejected})
                return None
            if _diversity_policy is not None:
                from .result_diversity import select
                results = select(list(admitted.values()), limit, _diversity_policy)
                for row in results:
                    row['diversity_evidence_citations'] = [self._retrieval_citation(admitted[ident])
                        for ident in row['query_support_evidence_ids']]
            elif _exhaustive_limit is not None:
                if len(admitted) > _exhaustive_limit:
                    raise SearchCapacityError('search snapshot result capacity exceeded; narrow query')
                results = list(admitted.values())
            else:
                results = list(admitted.values())[:limit]
            trust_map = self._trust_details_of(db, [r["id"] for r in results])
            for r in results:
                r["trust"] = trust_map[r["id"]]["trust"]
                r["trust_evidence_count"] = trust_map[r["id"]]["evidence_count"]
            ents = self._entities_of(db, [r["id"] for r in results])
            for r in results:
                r["entities"] = ents[r["id"]]
                r["citation"] = self._retrieval_citation(r)
                if bounds is not None:
                    r["temporal_filter"] = {"overlap_start": bounds[0], "overlap_end": bounds[1],
                                            "bounds": "[start,end)", "retention_as_of": effective_at,
                                            "evidence_policy": "independent_fact"}
            # Audit log is the canary tripwire's data source: log ONLY when a canary
            # row is (erroneously) returned. Normal searches write nothing.
            canary_ids = {row[0] for row in db.execute("SELECT id FROM canaries")}
            if canary_ids & {r["id"] for r in results}:
                if self.read_only:
                    # A read-only incident cannot append the tripwire audit.
                    # Refuse the suspicious result before returning it rather
                    # than returning it silently or attempting a hidden write.
                    raise PermissionError('canary tripwire unavailable in read-only mode')
                now = self._now(db)
                for r in results:
                    if r["id"] in canary_ids:
                        db.execute("INSERT INTO retrieval_log(fact_id, workspace, query, at) VALUES(?,?,?,?)",
                                   (r["id"], self.workspace, query[:200], now))
        return results

    @contextmanager
    def _literal_bsc_lookup(self):
        # Literal BSC routes reuse ordinary lexical admission for substantive
        # fields. Keep their lookup text and support policy unchanged.
        state = self._transaction_state
        previous = getattr(state, 'literal_bsc_lookup', False)
        state.literal_bsc_lookup = True
        try:
            yield
        finally:
            state.literal_bsc_lookup = previous

    def bsc_sequence_recall(self, episode, limit=32, prefetch=False, principal=None, from_position=0):
        from .bsc_sequence import recall
        with self._literal_bsc_lookup():
            return recall(self, episode, limit=limit, prefetch=prefetch, principal=principal, from_position=from_position)

    def bsc_association_recall(self, subject, relation, limit=5, prefetch=False, principal=None):
        from .bsc_association import recall
        with self._literal_bsc_lookup():
            return recall(self, subject, relation, limit=limit, prefetch=prefetch, principal=principal)

    def bsc_rebuild(self, fact_ids, principal=None):
        from .bsc_projection import rebuild
        return rebuild(self, fact_ids, principal=principal)

    def search_hybrid(self, query, limit=5, resolve=True, prefetch=False, principal=None, as_of=None,
                      overlap_start=None, overlap_end=None, relationship_policy=None, diversity_policy=None,
                      normalization_policy=None, typo_policy=None, expansion_policy=None, subject_id=None):
        """Fused retrieval: FTS5 lexical + BSC holographic structural + entity match. No LLM."""
        if subject_id is not None and any(p is not None for p in (
                expansion_policy, typo_policy, normalization_policy, diversity_policy)):
            raise ValueError('subject_id composes only with lexical or relationship search')
        if expansion_policy is not None:
            return self.search(query, limit=limit, resolve=resolve, prefetch=prefetch,
                               principal=principal, as_of=as_of, overlap_start=overlap_start,
                               overlap_end=overlap_end, relationship_policy=relationship_policy,
                               diversity_policy=diversity_policy, normalization_policy=normalization_policy,
                               typo_policy=typo_policy, expansion_policy=expansion_policy, subject_id=subject_id)
        if typo_policy is not None:
            return self.search(query, limit=limit, resolve=resolve, prefetch=prefetch,
                               principal=principal, as_of=as_of, overlap_start=overlap_start,
                               overlap_end=overlap_end, relationship_policy=relationship_policy,
                               diversity_policy=diversity_policy, normalization_policy=normalization_policy,
                               typo_policy=typo_policy, subject_id=subject_id)
        if normalization_policy is not None:
            return self.search(query, limit=limit, resolve=resolve, prefetch=prefetch,
                               principal=principal, as_of=as_of, overlap_start=overlap_start,
                               overlap_end=overlap_end, relationship_policy=relationship_policy,
                               diversity_policy=diversity_policy, normalization_policy=normalization_policy)
        if diversity_policy is not None:
            # No optional provider may ignore or rerank this versioned contract.
            return self.search(query, limit=limit, resolve=resolve, prefetch=prefetch,
                               principal=principal, as_of=as_of, overlap_start=overlap_start,
                               overlap_end=overlap_end, relationship_policy=relationship_policy,
                               diversity_policy=diversity_policy)
        if relationship_policy is not None:
            return self.search(query, limit=limit, resolve=resolve, prefetch=prefetch,
                               principal=principal, as_of=as_of, overlap_start=overlap_start,
                               overlap_end=overlap_end, relationship_policy=relationship_policy,
                               subject_id=subject_id)
        if overlap_start is not None or overlap_end is not None:
            return [dict(row, retrieval_method="deterministic-interval") for row in self.search(
                query, limit=limit, resolve=resolve, prefetch=prefetch, principal=principal,
                as_of=as_of, overlap_start=overlap_start, overlap_end=overlap_end)]
        if subject_id is not None:
            return self.search(query, limit=limit, resolve=resolve, prefetch=prefetch,
                               principal=principal, as_of=as_of, subject_id=subject_id)
        base = self.search(query, limit=min(limit * 4, 200), resolve=False, prefetch=prefetch,
                           principal=principal, as_of=as_of)
        if not base:
            return []
        from .native_hms import score_candidates
        from .retrieval import normalize_query_support_input
        ranking_query = (query if getattr(self._transaction_state, 'literal_bsc_lookup', False)
                         else normalize_query_support_input(query))
        base = score_candidates(ranking_query, base, store=self)
        if base[0]['native_hms_status'] != 'scored':
            # An unavailable core signal is not evidence of neutral similarity.
            out = base[:limit]
            if resolve and as_of is None:
                out = freshness_resolve(out)
            return self._filter_forgotten_candidates(out, principal=principal)
        holo_scores = [r['bsc_similarity'] for r in base]
        max_lex = max((r.get("score") or 0.0) for r in base) or 1.0
        qtokens = _tokens(ranking_query)
        out = []
        for r, hs in zip(base, holo_scores):
            lex = (r.get("score") or 0.0) / max_lex
            holo_n = (hs + 1.0) / 2.0
            ent_names = {e.lower() for e in r.get("entities") or []}
            ent_hit = sum(1 for t in qtokens if entity_match(t, ent_names))
            ent = (ent_hit / len(qtokens)) if qtokens else 0.0
            fused = 0.5 * lex + 0.35 * holo_n + 0.15 * ent
            r2 = dict(r)
            r2["lex_score"], r2["holo_score"], r2["entity_score"] = round(lex, 4), round(holo_n, 4), round(ent, 4)
            rehearsal = 0.0
            with self._connection() as rdb:
                rr = rdb.execute("SELECT count FROM fact_rehearsal WHERE fact_id=?", (r["id"],)).fetchone()
                rehearsal = min((rr["count"] if rr else 0) / 10.0, 1.0)
            r2["rehearsal_score"] = round(rehearsal, 4)
            r2["rehearsal_count"] = rr["count"] if rr else 0
            r2["score"] = round(0.95 * fused + 0.05 * rehearsal, 4)
            out.append(r2)
        out.sort(key=lambda r: (-r["score"], r["id"]))
        out = out[:limit]
        if resolve and as_of is None:
            out = freshness_resolve(out)
        return self._filter_forgotten_candidates(out, principal=principal)

    def _filter_forgotten_candidates(self, rows, principal=None):
        """Recheck authoritative IDs after optional/slow ranking, never vectors."""
        with self._connection() as db:
            output = []
            for row in rows:
                ids = {row['id'], *row.get('query_support_evidence_ids', [])}
                try:
                    current = [self._get(db, ident, owning=False, principal=principal) for ident in ids]
                except ValueError:
                    continue
                # Optional rankers/fallbacks must not return a snapshot whose
                # authoritative evidence became ineligible while they ran.
                # Initial Store SQL already attested historical applicability.
                if all(support_decision(item, threshold=self.support_threshold,
                                        applicable_revision=True).supported for item in current):
                    output.append(row)
            return output

    def conflict_review(self, limit=50, principal=None):
        """Deterministic review queue using an entity inverted index."""
        if not isinstance(limit, int) or limit < 1 or limit > 200:
            raise ValueError("limit must be between 1 and 200")
        with self._connection() as db:
            visibility = "" if principal is None else """ AND (m.visibility='global'
                OR (m.visibility='workspace' AND m.workspace IN (?, 'global'))
                OR (m.visibility IN ('agent','private') AND m.owner_agent=? AND m.owner_deployment=?))"""
            params = (self.namespace, self.workspace) + ((principal.workspace, principal.agent, principal.deployment) if principal else ())
            knowledge, knowledge_params = self._knowledge_access_sql(db, principal)
            rows = db.execute("""SELECT m.* FROM memories m
                WHERE m.namespace=? AND m.workspace IN (?, 'global')
                  AND m.status='active'
                  AND m.category NOT IN ('secret','prompt_injection','do_not_remember','deleted','query_negative')
                  AND m.source!='canary'""" + visibility + " AND " + knowledge + " ORDER BY m.created_at DESC, m.id LIMIT 150", params + knowledge_params).fetchall()
            facts = {r['id']:dict(r) for r in rows}
            ent = self._entities_of(db, list(facts))
        buckets={}
        for ident,names in ent.items():
            for name in names: buckets.setdefault(name.lower(),[]).append(ident)
        pairs=[]; seen=set()
        for shared, ids in buckets.items():
            ids = ids[:30]
            for i,a_id in enumerate(ids):
                for b_id in ids[i+1:]:
                    key=tuple(sorted((a_id,b_id)))
                    if key in seen: continue
                    seen.add(key); a=facts[a_id]; b=facts[b_id]
                    if a['content']==b['content']: continue
                    wa=set(re.findall(r"\w+", a['content'].lower())); wb=set(re.findall(r"\w+", b['content'].lower()))
                    similarity=len(wa & wb)/max(1,len(wa | wb))
                    if similarity >= 0.18:
                        shared_names=set(x.lower() for x in ent.get(a_id,[])) & set(x.lower() for x in ent.get(b_id,[]))
                        pairs.append({'left':a_id,'right':b_id,'shared_entities':sorted(shared_names),
                                      'similarity':round(similarity,4),'left_content':a['content'],'right_content':b['content']})
        pairs.sort(key=lambda x:(-len(x['shared_entities']),-x['similarity'],x['left'],x['right']))
        return pairs[:limit]

    def _get(self, db, ident, owning=True, principal=None, require_current=True):
        workspace_clause = "workspace=?" if owning else "workspace IN (?, 'global')"
        visibility_clause = "" if principal is None else " AND (visibility='global' OR (visibility='workspace' AND workspace IN (?, 'global')) OR (visibility='agent' AND owner_agent=? AND owner_deployment=?) OR (visibility='private' AND owner_agent=? AND owner_deployment=?))"
        params = (ident, self.namespace, self.workspace) + ((principal.workspace, principal.agent, principal.deployment, principal.agent, principal.deployment) if principal else ())
        knowledge, knowledge_params = self._knowledge_access_sql(db, principal, require_current=require_current)
        row = db.execute(f"SELECT * FROM memories m WHERE id=? AND namespace=? AND {workspace_clause}{visibility_clause} AND {knowledge}", params + knowledge_params).fetchone()
        if row is None:
            raise ValueError("memory not available")
        result = dict(row)
        if not require_current and str(result.get('provenance_ref') or '').startswith('knowledge-proposal:'):
            current, current_params = self._knowledge_access_sql(db, principal, require_current=True)
            admitted = db.execute(f'SELECT 1 FROM memories m WHERE m.id=? AND {current}',
                                  (ident, *current_params)).fetchone()
            result['source_revision_state'] = 'current' if admitted else 'stale'
        return result

    def inspect(self, id, principal=None):
        validate_string(id, "id")
        with self._connection() as db:
            entry = self._get(db, id, owning=True, principal=principal, require_current=False)
            history = []
            curr_id = entry.get("parent_id")
            seen = {id}
            while curr_id and curr_id not in seen:
                seen.add(curr_id)
                try:
                    p_dict = self._get(db, curr_id, owning=True, principal=principal, require_current=False)
                except ValueError:
                    break
                history.append(p_dict)
                curr_id = p_dict.get("parent_id")
            history.reverse()
            history.append(dict(entry))
            entry["history"] = history
            ents = self._entities_of(db, [entry["id"]])
            entry["entities"] = ents[entry["id"]]
            return entry

    def correction_request(self, source_turn_id, target_id=None, confirmed=False, review_hash=None, request_id=None, principal=None):
        from .explicit_corrections import request
        return request(self, source_turn_id, target_id=target_id, confirmed=confirmed,
                       review_hash=review_hash, request_id=request_id, principal=principal)

    def correct(self, id, content, source, request_id=None, t_valid=None, principal=None, event_request_id=None):
        validate_string(id, "id")
        validate_string(content, "content")
        validate_string(source, "source")
        validate_string(request_id, "request_id", allow_none=True)
        validate_string(event_request_id, "event_request_id", allow_none=True)
        validate_time(t_valid, "t_valid")
        payload = {"id": id, "content": content, "source": source, "t_valid": t_valid,
                   "namespace": self.namespace, "workspace": self.workspace,
                   "actor": [getattr(principal, key, None) for key in ("agent", "deployment", "workspace")]}
        with self._connection(write=True) as db:
            parent = self._get(db, id, owning=True, principal=principal)
            if str(parent.get("provenance_ref") or "").startswith("knowledge-proposal:"):
                raise ValueError("source-derived changes require fresh evidence review")
            idem = self._check_idempotency(db, "correct", payload, request_id)
            if idem and isinstance(idem, dict):
                return idem
            now = self._now(db)
            valid = t_valid or now
            if parent["status"] != 'active' or parent.get("superseded_by"):
                raise ValueError("correction requires the active leaf revision")
            if (not support_decision(parent, threshold=self.support_threshold).supported
                    or parent.get("source") == "canary"
                    or (parent.get("memory_type") == "preference" and parent.get("preference_state") != 'active')):
                raise ValueError("memory is not eligible for correction")
            start = FreshnessPolicy._timestamp(parent.get("t_valid"))
            end = FreshnessPolicy._timestamp(parent.get("t_invalid"))
            effective = FreshnessPolicy._timestamp(valid)
            if (start is None or effective is None or effective < start
                    or (parent.get("t_invalid") is not None and end is None)
                    or (end is not None and effective >= end)):
                raise ValueError("correction effective time must fall within the parent validity interval")
            old_hash = hashlib.sha256(parent["content"].encode()).hexdigest()
            new_hash = hashlib.sha256(content.encode()).hexdigest()
            db.execute("UPDATE memories SET status='superseded', t_invalid=? WHERE id=?", (valid, id))
            # Bind the successor's provenance to the correction itself, never to the
            # parent's evidence: the parent hash attests the OLD content, so inheriting
            # it would let stale evidence revalidate the new text. The successor is
            # attested by the immutable correction event (ref), the new content hash
            # (the same digest the event records) and the lineage policy version.
            # Bound in the INSERT: a post-insert UPDATE would enqueue an undischargeable
            # unknown-target vector cleanup job for a row that has no vector write.
            event_id = str(uuid.uuid4())
            new_entry = self._insert(db, content, source, parent["category"], parent_id=id, t_valid=valid, visibility=parent["visibility"], owner_agent=parent["owner_agent"], owner_deployment=parent["owner_deployment"],
                                     provenance_status='verified', provenance_ref="correction-event:" + event_id, provenance_hash=new_hash, provenance_version="correction-lineage-v1",
                                     t_invalid=parent.get("t_invalid"), memory_type=parent["memory_type"], preference_state=parent.get("preference_state"))
            db.execute("UPDATE memories SET superseded_by=? WHERE id=?", (new_entry["id"], id))
            # Correction must not shed retention, validity end or preference gates.
            db.execute("INSERT INTO retention(fact_id,expires_at,policy) SELECT ?,expires_at,policy FROM retention WHERE fact_id=?",
                       (new_entry["id"], id))
            # This UUID was inserted inside this still-uncommitted transaction:
            # it has never been visible to a materializer. Inheriting a retention
            # rule may create a synthetic unknown-destination job; remove only
            # that fresh, unmaterialized successor's artifact. Parent/history jobs
            # and all later mutations remain protected by the existing triggers.
            db.execute("DELETE FROM forget_cleanup_jobs WHERE fact_id=? AND NOT EXISTS (SELECT 1 FROM vector_materializations WHERE fact_id=?)",
                       (new_entry["id"], new_entry["id"]))
            actor = str(getattr(principal,"agent","anonymous"))+":"+str(getattr(principal,"deployment","direct")) if principal is not None else "direct"
            recorded_request_id = event_request_id or request_id
            db.execute("INSERT INTO correction_events(event_id,namespace,workspace,old_fact_id,new_fact_id,old_source,source_ref,old_content_sha256,new_content_sha256,actor,request_id,policy_version,effective_at,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (event_id,self.namespace,self.workspace,id,new_entry["id"],parent.get("source"),source,old_hash,new_hash,actor,recorded_request_id,"correction-lineage-v1",valid,now))
            new_entry["correction_event_id"] = event_id
            self._save_idempotent_result(db, request_id, "correct", idem, new_entry)
            return new_entry

    def correction_history(self, id, limit=50, principal=None):
        validate_string(id, "id")
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 500:
            raise ValueError("limit must be between 1 and 500")
        with self._connection() as db:
            row = self._get(db, id, owning=True, principal=principal)
            chain_root = row.get("chain_root") or row["id"]
            # Walk the actual edges: UUID/time ordering is not causal ordering
            # when several corrections share a database clock tick.
            events = []
            current, seen = chain_root, set()
            while current and current not in seen:
                seen.add(current)
                try:
                    revision = self._get(db, current, owning=True, principal=principal)
                except ValueError:
                    break
                successor = revision.get("superseded_by")
                if not successor:
                    break
                try:
                    child = self._get(db, successor, owning=True, principal=principal)
                except ValueError:
                    break
                if child.get("parent_id") != current:
                    break
                event = db.execute("SELECT * FROM correction_events WHERE namespace=? AND workspace=? AND old_fact_id=? AND new_fact_id=?",
                                   (self.namespace, self.workspace, current, successor)).fetchone()
                if event:
                    item = dict(event)
                    if len(events) < limit:
                        from .correction_diff import field_diff
                        now = FreshnessPolicy._timestamp(self._now(db))
                        retained = (now is not None
                                    and hashlib.sha256(revision["content"].encode("utf-8")).hexdigest() == item["old_content_sha256"]
                                    and hashlib.sha256(child["content"].encode("utf-8")).hexdigest() == item["new_content_sha256"])
                        for expiry in db.execute("SELECT expires_at FROM retention WHERE fact_id IN (?,?) AND expires_at IS NOT NULL", (current, successor)):
                            expires = FreshnessPolicy._timestamp(expiry["expires_at"])
                            retained = retained and expires is not None and expires > now
                        item["field_diff"] = field_diff(revision, child, retained=retained)
                    events.append(item)
                current = successor
            return {"contract_version": "correction-lineage-v1", "fact_id": id, "chain_root": chain_root,
                    "scope": {"namespace": self.namespace, "workspace": self.workspace},
                    "events": events[:limit], "event_count": len(events), "truncated": len(events) > limit}

    def forget(self, id, principal=None, request_id=None):
        validate_string(id, "id")
        validate_string(request_id, "request_id", allow_none=True)
        payload = {"id": id, "namespace": self.namespace, "workspace": self.workspace,
                   "actor": [getattr(principal, key, None) for key in ("agent", "deployment", "workspace")]}
        with self.transaction() as db:
            self._get(db, id, owning=True, principal=principal)
            idem = self._check_idempotency(db, "forget", payload, request_id)
            if isinstance(idem, dict):
                return idem
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            # Follow actual revision edges, including corrections of derived gists.
            # Scope every edge before it can enter the closure. Authorization of
            # the selected fact does not authorize returning private dependents.
            affected, frontier = set(), [(id, "selected")]
            while frontier:
                current, edge_kind = frontier.pop()
                if current in affected:
                    continue
                row = db.execute("SELECT * FROM memories WHERE id=? AND namespace=? AND workspace=?",
                                 (current, self.namespace, self.workspace)).fetchone()
                if row is None:
                    continue
                source_derived = str(row["provenance_ref"] or "").startswith("knowledge-proposal:")
                if source_derived or edge_kind in {"selected", "ancestor"}:
                    try:
                        self._get(db, current, owning=True, principal=principal)
                    except ValueError:
                        # Ancestors can define whether the selected row remains
                        # admissible. Never forget through an inaccessible edge.
                        raise ValueError("memory not available") from None
                affected.add(current)
                for value in (row['parent_id'], row['superseded_by']):
                    if value and value not in affected:
                        frontier.append((value, "ancestor"))
                frontier.extend((r[0], "dependent") for r in db.execute(
                    "SELECT id FROM memories WHERE namespace=? AND workspace=? AND (parent_id=? OR superseded_by=?)",
                    (self.namespace, self.workspace, current, current)) if r[0] not in affected)
                if 'gist_sources' in tables:
                    frontier.extend((r[0], "dependent") for r in db.execute(
                        "SELECT gs.gist_id FROM gist_sources gs JOIN memories gm ON gm.id=gs.gist_id WHERE gs.fact_id=? AND gm.namespace=? AND gm.workspace=?",
                        (current, self.namespace, self.workspace)) if r[0] not in affected)
            now = self._now(db)
            visible = []
            for fact_id in sorted(affected):
                try:
                    self._get(db, fact_id, owning=True, principal=principal)
                    visible.append(fact_id)
                except ValueError:
                    pass
                db.execute("UPDATE memories SET status='deleted',t_invalid=?,conflict_status='forgotten' WHERE id=? AND (status!='deleted' OR conflict_status IS NOT 'forgotten')",
                           (now, fact_id))
                # Rebuildable local material is removed in the tombstone transaction.
                db.execute("DELETE FROM memory_fts WHERE rowid=(SELECT rowid FROM memories WHERE id=?)", (fact_id,))
                for table, column in (('embeddings', 'fact_id'), ('gists', 'id'), ('uncertainty', 'fact_id')):
                    if table in tables:
                        db.execute(f"DELETE FROM {table} WHERE {column}=?", (fact_id,))
                if 'graph_edges' in tables:
                    db.execute("DELETE FROM graph_edges WHERE src=? OR dst=?", (fact_id, fact_id))
                if 'code_memory_links' in tables:
                    db.execute("UPDATE code_memory_links SET status='invalidated',invalidated_at=?,invalidation_reason='forgotten' WHERE memory_id=? AND namespace=? AND workspace=?",
                               (now, fact_id, self.namespace, self.workspace))
                db.execute("INSERT OR IGNORE INTO forget_cleanup_jobs(job_id,namespace,workspace,fact_id,resource,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                           (str(uuid.uuid4()), self.namespace, self.workspace, fact_id, 'vector_store', now, now))
            event_id = str(uuid.uuid4())
            actor = ':'.join(str(getattr(principal, key, 'anonymous')) for key in ('agent', 'deployment')) if principal else 'direct'
            db.execute("INSERT INTO forget_events VALUES(?,?,?,?,?,?,?,?,?)",
                       (event_id, self.namespace, self.workspace, id, json.dumps(sorted(affected)), actor, request_id, 'cascade-forget-v1', now))
            # Audit/evidence/correction ledgers and historical source material are
            # intentionally retained. They are not recall candidates.
            self.audit_event(request_id, actor, 'forget', id, 'ok', details={'event_id': event_id})
            result = {'id': id, 'status': 'deleted', 'affected_ids': visible,
                      'event_id': event_id, 'policy_version': 'cascade-forget-v1',
                      'cleanup': {'status': 'queued', 'resource': 'vector_store'}}
            self._save_idempotent_result(db, request_id, 'forget', idem, result)
            return result

    def forget_cleanup_jobs(self, limit=100, status='pending', principal=None):
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 1000:
            raise ValueError('limit must be between 1 and 1000')
        if status not in {'pending', 'complete'}:
            raise ValueError('invalid cleanup status')
        with self._connection() as db:
            rows = db.execute("SELECT j.* FROM forget_cleanup_jobs j WHERE j.namespace=? AND j.workspace=? AND j.status=? AND "+due_sql("j.not_before")+" ORDER BY j.created_at,j.job_id",
                              (self.namespace, self.workspace, status))
            jobs = []
            for row in rows:
                try:
                    if principal is not None:
                        self._get(db, row['fact_id'], owning=True, principal=principal)
                except ValueError:
                    continue
                jobs.append(dict(row))
                if len(jobs) == limit:
                    break
            return jobs

    def _redact_forgotten_result(self, db, result, principal=None):
        """Replay records are retained evidence, not an alternate recall index."""
        if isinstance(result, list):
            return [self._redact_forgotten_result(db, item, principal) for item in result]
        if not isinstance(result, dict):
            return result
        ident = result.get('id')
        if ident:
            row = db.execute("SELECT * FROM memories WHERE id=? AND namespace=? AND workspace=?",
                             (ident, self.namespace, self.workspace)).fetchone()
            if row and str(row['provenance_ref'] or '').startswith('knowledge-proposal:'):
                try:
                    self._get(db, ident, owning=True, principal=principal)
                except ValueError:
                    return {'status': 'unavailable'}
            if row and row['status'] in {'deleted', 'tombstoned'} and 'content' in result:
                self._get(db, ident, owning=True, principal=principal)
                return {'id': ident, 'status': 'deleted'}
        cleaned = {}
        for key, value in result.items():
            if key == 'affected_ids' and isinstance(value, list):
                visible = []
                for linked_id in value:
                    linked = db.execute(
                        "SELECT provenance_ref FROM memories WHERE id=? AND namespace=? AND workspace=?",
                        (linked_id, self.namespace, self.workspace),
                    ).fetchone()
                    if linked and str(linked['provenance_ref'] or '').startswith('knowledge-proposal:'):
                        try:
                            self._get(db, linked_id, owning=True, principal=principal)
                        except ValueError:
                            continue
                    visible.append(linked_id)
                cleaned[key] = visible
            else:
                cleaned[key] = self._redact_forgotten_result(db, value, principal)
        return cleaned

    def list_facts(self, principal=None):
        """Active inspection inventory; principal-free calls are trusted local exports."""
        if principal is not None and principal.workspace != self.workspace:
            raise PermissionError("workspace not permitted")
        visibility_clause = ""
        params = (self.namespace, self.workspace)
        if principal is not None:
            visibility_clause = """ AND (visibility='global'
                OR (visibility='workspace' AND workspace IN (?, 'global'))
                OR (visibility IN ('agent','private') AND owner_agent=? AND owner_deployment=?))"""
            params += (principal.workspace, principal.agent, principal.deployment)
        with self._connection() as db:
            knowledge, knowledge_params = self._knowledge_access_sql(db, principal)
            rows = db.execute("""SELECT * FROM memories m WHERE namespace=? AND workspace=?
                                 AND status='active' AND source!='canary'"""
                              + visibility_clause + " AND " + knowledge + " ORDER BY created_at, id", params + knowledge_params).fetchall()
            results = [dict(r) for r in rows]
            ents = self._entities_of(db, [r["id"] for r in results])
            for r in results:
                r["entities"] = ents[r["id"]]
            return results

    def entity_facts(self, name):
        """Hub-and-spoke: all active facts linked to an entity."""
        validate_string(name, "name")
        with self._connection() as db:
            knowledge, params = self._knowledge_access_sql(db)
            rows = db.execute("""SELECT m.* FROM memories m
                JOIN memory_entities me ON me.memory_id=m.id
                WHERE me.entity_name=? AND m.namespace=? AND m.workspace=?
                  AND m.status='active' AND """ + knowledge + " ORDER BY m.created_at, m.id",
                (name, self.namespace, self.workspace,*params)).fetchall()
            return [dict(r) for r in rows]

    def entity_identity_preview(self, mentions, principal=None):
        from .entity_identity import preview
        return preview(self, mentions, principal=principal)

    def entity_identity_link(self, mentions, canonical_entity_id, review_hash, confirmed, principal=None):
        from .entity_identity import link
        return link(self, mentions, canonical_entity_id, review_hash, confirmed, principal=principal)

    def entity_identity_revoke(self, link_id, reason, confirmed, principal=None):
        from .entity_identity import revoke
        return revoke(self, link_id, reason, confirmed, principal=principal)

    def episode(self, kind, content, event_time=None, source="session"):
        validate_string(kind, "kind")
        validate_string(content, "content")
        validate_string(source, "source")
        validate_time(event_time, "event_time")
        ident = str(uuid.uuid4())
        with self._connection(write=True) as db:
            now = self._now(db)
            db.execute("""INSERT INTO episodes(id,namespace,workspace,kind,content,event_time)
                          VALUES(?,?,?,?,?,?)""",
                       (ident, self.namespace, self.workspace, kind, content, event_time or now))
            return dict(db.execute("SELECT * FROM episodes WHERE id=?", (ident,)).fetchone())

    def episodes(self, limit=20, kind=None):
        if not isinstance(limit, int) or isinstance(limit, bool) or limit <= 0 or limit > 1000:
            raise ValueError("limit must be an integer between 1 and 1000")
        with self._connection() as db:
            if kind is None:
                rows = db.execute("""SELECT * FROM episodes WHERE namespace=? AND workspace=?
                                     ORDER BY created_at DESC, id DESC LIMIT ?""",
                                  (self.namespace, self.workspace, limit)).fetchall()
            else:
                rows = db.execute("""SELECT * FROM episodes WHERE namespace=? AND workspace=? AND kind=?
                                     ORDER BY created_at DESC, id DESC LIMIT ?""",
                                  (self.namespace, self.workspace, kind, limit)).fetchall()
            return [dict(r) for r in rows]

    # ---- original methodology #2: outcome-grounded trust backpropagation ----
    # Decisions cite facts; user feedback on the outcome propagates trust along citations.
    def decide(self, action, outcome_note, cited_fact_ids, kind="decision", event_time=None):
        """Record a decision episode and the fact IDs it drew on (citations)."""
        validate_string(action, "action")
        if not isinstance(cited_fact_ids, list) or not all(isinstance(x, str) for x in cited_fact_ids):
            raise ValueError("cited_fact_ids must be a list of fact id strings")
        ep = self.episode(kind, action + " -> " + outcome_note, event_time=event_time,
                          source="decision")
        with self._connection(write=True) as db:
            for fid in cited_fact_ids:
                db.execute("INSERT OR IGNORE INTO citations(episode_id, fact_id) VALUES(?,?)",
                           (ep["id"], fid))
        ep["cited_facts"] = cited_fact_ids
        return ep

    def outcome_feedback(self, episode_id, positive=True, magnitude=0.1, request_id=None):
        """Feedback on a decision outcome propagates trust to every cited fact.
        Positive outcomes raise trust; negative lower it (bounded, floor at -1).
        Trust never deletes or hides a fact — it informs ranking and health only."""
        if not isinstance(positive, bool):
            raise ValueError("positive must be a boolean")
        if not isinstance(magnitude, (int, float)) or isinstance(magnitude, bool) or not (0 < magnitude <= 1):
            raise ValueError("magnitude must be in (0, 1]")
        with self._connection(write=True) as db:
            payload = {"episode_id": episode_id, "positive": positive, "magnitude": magnitude}
            idem = self._check_idempotency(db, "outcome_feedback", payload, request_id)
            if idem is not None and not isinstance(idem, str):
                return idem
            cited = [r[0] for r in db.execute(
                "SELECT fact_id FROM citations WHERE episode_id=?", (episode_id,))]
            if not cited:
                raise ValueError("episode not found or has no citations")
            now = self._now(db)
            for fid in cited:
                cur = db.execute("SELECT trust FROM fact_trust WHERE fact_id=?", (fid,)).fetchone()
                trust = (cur["trust"] if cur else 0.0) + (magnitude if positive else -magnitude)
                trust = round(max(-1.0, min(1.0, trust)), 4)
                before = cur["trust"] if cur else 0.0
                db.execute("""INSERT INTO fact_trust(fact_id, trust, evidence_count, updated_at)
                              VALUES(?,?,1,?)
                              ON CONFLICT(fact_id) DO UPDATE SET trust=?, evidence_count=evidence_count+1, updated_at=?""",
                           (fid, trust, now, trust, now))
                db.execute("INSERT INTO fact_trust_events(id,fact_id,episode_id,positive,magnitude,trust_before,trust_after,created_at) VALUES(?,?,?,?,?,?,?,?)",
                           (str(uuid.uuid4()), fid, episode_id, int(positive), magnitude, before, trust, now))
            result = {"episode_id": episode_id, "affected_facts": len(cited),
                      "positive": positive, "magnitude": magnitude}
            self._save_idempotent_result(db, request_id, "outcome_feedback", idem, result)
            return result

    def rehearse(self, fact_id, source="explicit", request_id=None):
        """Record explicit usefulness feedback; retrieval alone never creates an event."""
        validate_string(fact_id, "fact_id"); validate_string(source, "source")
        with self._connection(write=True) as db:
            row = self._get(db, fact_id, owning=False)
            existing = db.execute("SELECT * FROM fact_rehearsal_events WHERE request_id=?", (request_id,)).fetchone() if request_id else None
            if existing:
                if existing["fact_id"] != fact_id or existing["source"] != source:
                    raise ValueError("idempotency key conflict")
                current = db.execute("SELECT * FROM fact_rehearsal WHERE fact_id=?", (fact_id,)).fetchone()
                return {"fact_id": fact_id, "count": current["count"], "last_at": current["last_at"], "last_source": current["last_source"], "content": row["content"], "event_id": existing["id"]}
            now = self._now(db); event_id = str(uuid.uuid4())
            db.execute("INSERT INTO fact_rehearsal_events(id,fact_id,source,request_id,created_at) VALUES(?,?,?,?,?)", (event_id, fact_id, source, request_id, now))
            db.execute("INSERT INTO fact_rehearsal(fact_id,count,last_at,last_source) VALUES(?,?,?,?) ON CONFLICT(fact_id) DO UPDATE SET count=count+1,last_at=?,last_source=?", (fact_id, 1, now, source, now, source))
            current = db.execute("SELECT * FROM fact_rehearsal WHERE fact_id=?", (fact_id,)).fetchone()
            return {"fact_id": fact_id, "count": current["count"], "last_at": current["last_at"], "last_source": current["last_source"], "content": row["content"], "event_id": event_id}

    def belief_audit(self, fact_id):
        """Explain a belief's provenance, temporal state, alternatives, trust, and rehearsal."""
        validate_string(fact_id, "fact_id")
        with self._connection() as db:
            entry = self._get(db, fact_id, owning=False)
            history=[]; cur=entry.get("parent_id")
            while cur:
                try:
                    row = self._get(db, cur, owning=False, require_current=False)
                except ValueError:
                    if history:
                        history[-1]["parent_id"] = None
                    else:
                        entry["parent_id"] = None
                    break
                history.append(row); cur=row["parent_id"]
            children=[]
            child_ids = db.execute("SELECT id FROM memories WHERE parent_id=? AND namespace=? ORDER BY created_at,id", (fact_id,self.namespace)).fetchall()
            for child in child_ids:
                try:
                    row = self._get(db, child["id"], owning=False, require_current=False)
                    successor = row.get("superseded_by")
                    if successor:
                        try:
                            self._get(db, successor, owning=False, require_current=False)
                        except ValueError:
                            row["superseded_by"] = None
                    children.append(row)
                except ValueError:
                    continue
            successor = entry.get("superseded_by")
            if successor and not any(child["id"] == successor for child in children):
                try:
                    self._get(db, successor, owning=False, require_current=False)
                except ValueError:
                    entry["superseded_by"] = None
            trust=self._trust_of(db,[fact_id])[fact_id]
            rehearsal=db.execute("SELECT * FROM fact_rehearsal WHERE fact_id=?",(fact_id,)).fetchone()
            rehearsal_events=[dict(r) for r in db.execute("SELECT id,fact_id,source,request_id,created_at FROM fact_rehearsal_events WHERE fact_id=? ORDER BY created_at,id",(fact_id,)).fetchall()]
            citations=[dict(r) for r in db.execute("SELECT c.episode_id,e.kind,e.content,e.event_time FROM citations c LEFT JOIN episodes e ON e.id=c.episode_id WHERE c.fact_id=?",(fact_id,)).fetchall()]
            trust_events=[dict(r) for r in db.execute("SELECT id,fact_id,episode_id,positive,magnitude,trust_before,trust_after,created_at FROM fact_trust_events WHERE fact_id=? ORDER BY created_at,id",(fact_id,)).fetchall()]
            return {"fact":entry,"history":history,"successors":children,"trust":trust,
                    "trust_evidence":len(trust_events),"citations":citations,"trust_events":trust_events,
                    "rehearsal":dict(rehearsal) if rehearsal else {"fact_id":fact_id,"count":0},
                    "rehearsal_events":rehearsal_events,
                    "temporal":{"valid_from":entry.get("t_valid"),"invalid_at":entry.get("t_invalid"),"learned_at":entry.get("created_at")},
                    "alternatives":([entry["superseded_by"]]
                                    if entry.get("superseded_by") and any(
                                        child["id"] == entry["superseded_by"] for child in children
                                    ) else [])}

    def fact_trust(self, fact_id):
        with self._connection() as db:
            self._get(db, fact_id, owning=False)
            row = db.execute("SELECT * FROM fact_trust WHERE fact_id=?", (fact_id,)).fetchone()
            return dict(row) if row else {"fact_id": fact_id, "trust": 0.0, "evidence_count": 0}

    def _trust_details_of(self, db, idents):
        out = {i: {"trust": 0.0, "evidence_count": 0} for i in idents}
        if not idents:
            return out
        marks = ",".join("?" * len(idents))
        for row in db.execute(f"SELECT fact_id, trust, evidence_count FROM fact_trust WHERE fact_id IN ({marks})", idents):
            out[row["fact_id"]] = {"trust": row["trust"], "evidence_count": row["evidence_count"]}
        return out

    def _trust_of(self, db, idents):
        return {fact_id: details["trust"] for fact_id, details in self._trust_details_of(db, idents).items()}

    # ---- original methodology #3: canary facts (scope honeytokens) ----
    def plant_canary(self, workspace=None):
        """Plant a per-workspace canary fact. Any foreign-scope retrieval returning it
        is a privacy tripwire. Returns the canary record (token never shown in search)."""
        ws = workspace or self.workspace
        with self._connection(write=True) as db:
            token = "canary-" + str(uuid.uuid4())
            ident = str(uuid.uuid4())
            now = self._now(db)
            db.execute("""INSERT INTO canaries(id, namespace, workspace, token, planted_at)
                          VALUES(?,?,?,?,?)""",
                       (ident, self.namespace, ws, token, now))
            # the canary's memory row uses the token as content, category operational
            db.execute("""INSERT INTO memories(id, namespace, workspace, content, source, category, document_name)
                          VALUES(?,?,?,?,?,?,?)""",
                       (ident, self.namespace, ws, token, "canary", "operational", None))
            return {"id": ident, "workspace": ws, "planted_at": now}

    def canary_alerts(self):
        """Scan retrieval audit log for canary leaks. Returns list of leak records."""
        with self._connection() as db:
            rows = db.execute("""SELECT l.workspace, l.query, l.at, c.workspace AS canary_ws, l.fact_id
                FROM retrieval_log l JOIN canaries c ON l.fact_id = c.id
                WHERE l.workspace != c.workspace""").fetchall()
            return [dict(r) for r in rows]

    def canaries(self):
        with self._connection() as db:
            rows = db.execute("SELECT id, namespace, workspace, planted_at FROM canaries").fetchall()
            return [dict(r) for r in rows]

    def provenance_migrate_imports(self, limit=1000, confirm=False, request_id=None, principal=None):
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1 or limit > 10000:
            raise ValueError("limit must be between 1 and 10000")
        if confirm is not True:
            raise ValueError("explicit confirmation is required")
        with self._connection(write=True) as db:
            rows=db.execute("SELECT id,source,content FROM memories WHERE namespace=? AND workspace=? AND status='active' AND provenance_status='legacy' AND source LIKE 'hms-import:%' AND category NOT IN ('secret','prompt_injection','do_not_remember','deleted','query_negative') ORDER BY created_at,id LIMIT ?", (self.namespace,self.workspace,limit)).fetchall()
            ids=[]
            for row in rows:
                digest=hashlib.sha256(row["content"].encode()).hexdigest()
                db.execute("UPDATE memories SET provenance_status='imported', provenance_complete=1, provenance_ref=?, provenance_hash=?, provenance_version='hms-import-v1' WHERE id=?", (row["source"],digest,row["id"]))
                ids.append(row["id"])
            return {"status":"migrated","policy_version":"provenance-v1","source_policy":"hms-import:*","migrated":len(ids),"ids":ids,"limit":limit}

    def _retrieval_citation(self, row):
        """Content-free handles for an admitted revision; never copy raw sources.

        A correction's canonical chain root identifies the fact; each stored row
        is an immutable-content revision. The source handle resolves through the
        existing authorized inspect API, not a user-supplied URL or source text.
        Classification describes provenance, not proof of an external claim.
        """
        provenance = self._provenance_classification(row)
        root = row.get("chain_root") or row["id"]
        try:
            if str(uuid.UUID(root)) != root:
                root = row["id"]
        except (ValueError, TypeError, AttributeError):
            root = row["id"]
        return {"version": "citation-v1", "fact_id": root, "revision_id": row["id"],
                "source": {"operation": "inspect", "id": row["id"]},
                "provenance": {key: provenance[key] for key in ("status", "classification", "complete")}}

    def _provenance_classification(self, row):
        # Reuse the support contract's normalization (legacy SQLite columns may
        # contain TEXT '0'); Python truthiness would incorrectly mark it complete.
        provenance = provenance_decision(row)
        complete, status, stale = provenance.complete, provenance.status, provenance.stale
        permanent = (row.get("category") in PERMANENTLY_INELIGIBLE_CATEGORIES
                     or row.get("status") in {"deleted", "tombstoned"}
                     or row.get("source") == "canary")
        if permanent:
            classification, reason = "permanently_ineligible", "permanent_policy_exclusion"
            remediation = {"action": "none"}
        elif status == "superseded" or stale == "superseded" or row.get("status") == "superseded" or row.get("superseded_by"):
            classification, reason = "superseded", "evidence_superseded"
            remediation = {"action": "inspect_revision_history", "operation": "inspect"}
        elif (set(provenance.rejection_reasons) - {"provenance_incomplete", "provenance_legacy"}
              or row.get("status") != 'active'):
            classification, reason = "unverifiable", "source_evidence_unverifiable"
            remediation = {"action": "inspect_then_match_source_evidence", "operation": "stale_inspect"}
        elif provenance.rejection_reasons:
            classification, reason = "repairable", "legacy_or_incomplete_provenance"
            remediation = {"action": "provide_source_evidence_or_user_confirmation", "operation": "provenance_repair"}
        else:
            classification, reason = "verified", "provenance_complete"
            remediation = {"action": "none"}
        eligible = classification == "verified"
        # An allowlist, never a copy of the row: source locators/hashes/versions
        # can themselves contain protected text. Explicit inspect remains scoped.
        return {"contract_version": PROVENANCE_CLASSIFICATION_VERSION,
                "policy_version": PROVENANCE_POLICY_VERSION, "id": row["id"],
                "status": status if status in {"legacy", "verified", "imported", "unverifiable", "superseded"} else "unknown",
                "classification": classification, "reason_code": reason,
                "complete": complete, "eligible": eligible, "provenance_eligible": eligible,
                "repairable": classification == "repairable", "permanently_ineligible": permanent,
                "remediation": remediation}

    def provenance_inspect(self, id, principal=None):
        validate_string(id, "id")
        with self._connection() as db:
            return self._provenance_classification(self._get(db, id, owning=True, principal=principal))

    def provenance_repair(self, id, source_ref=None, source_hash=None, source_version=None, user_confirmed=False, request_id=None, principal=None):
        validate_string(id, "id")
        validate_string(request_id, "request_id", allow_none=True)
        if not isinstance(user_confirmed, bool): raise ValueError("user_confirmed must be boolean")
        if source_ref is not None: validate_string(source_ref, "source_ref")
        if source_hash is not None: validate_string(source_hash, "source_hash")
        if source_version is not None: validate_string(source_version, "source_version")
        payload = {"id": id, "source_ref": source_ref, "source_hash": source_hash,
                   "source_version": source_version, "user_confirmed": user_confirmed,
                   "namespace": self.namespace, "workspace": self.workspace,
                   "actor": [getattr(principal, key, None) for key in ("agent", "deployment", "workspace")]}
        with self._connection(write=True) as db:
            row=self._get(db,id,owning=True,principal=principal)
            idem = self._check_idempotency(db, "provenance_repair", payload, request_id)
            if isinstance(idem, dict):
                return idem
            result = self._provenance_classification(row)
            result["repair_applied"] = False
            if not result["repairable"]:
                result["reason_code"] = "repair_blocked_" + result["classification"]
            elif not (source_ref or source_hash or source_version or user_confirmed):
                result["reason_code"] = "evidence_or_confirmation_required"
            else:
                db.execute("UPDATE memories SET provenance_status='verified',provenance_complete=1,provenance_ref=?,provenance_hash=?,provenance_version=? WHERE id=?",(source_ref,source_hash,source_version,id))
                result = self._provenance_classification(self._get(db, id, owning=True, principal=principal))
                result.update(repair_applied=True, reason_code="repaired", preserved_content=True)
            self._save_idempotent_result(db, request_id, "provenance_repair", idem, result)
            return result

    def freshness_scan(self, limit=100, as_of=None, principal=None):
        # Return bounded findings without fact content or lifecycle mutations.
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 500:
            raise ValueError("limit must be between 1 and 500")
        validate_time(as_of, "as_of")
        with self._connection() as db:
            effective_as_of = as_of or self._now(db)
            principal_workspace = principal.workspace if principal else self.workspace
            owner_agent = principal.agent if principal else ""
            owner_deployment = principal.deployment if principal else ""
            knowledge, knowledge_params = self._knowledge_access_sql(db, principal)
            rows = db.execute("SELECT m.id,m.namespace,m.workspace,m.category,m.source,m.status,m.t_valid,m.t_invalid,m.created_at,m.provenance_ref,m.provenance_hash,m.provenance_version,m.stale_status,m.stale_checked_at,m.stale_source_hash,m.stale_source_version,m.visibility,m.owner_agent,m.owner_deployment FROM memories m WHERE m.namespace=? AND m.workspace IN (?, 'global') AND (m.visibility='global' OR (m.visibility='workspace' AND m.workspace IN (?, 'global')) OR (m.visibility IN ('agent','private') AND m.owner_agent=? AND m.owner_deployment=?)) AND m.category NOT IN ('secret','prompt_injection','do_not_remember','deleted','query_negative') AND m.status NOT IN ('deleted','tombstoned') AND m.source!='canary' AND " + knowledge + " ORDER BY m.created_at,m.id", (self.namespace,self.workspace,principal_workspace,owner_agent,owner_deployment,*knowledge_params)).fetchall()
            reference = FreshnessPolicy._timestamp(effective_as_of)
            findings = []
            for raw in rows:
                row = dict(raw)
                assessment = self.freshness_policy.assess(row, as_of=effective_as_of)
                reasons = []
                stale_status = row.get("stale_status") or "current"
                if stale_status not in {"current", "revalidated"}:
                    reasons.append("source_evidence_" + stale_status if stale_status in {"superseded", "unverifiable"} else "stale_state")
                invalid = FreshnessPolicy._timestamp(row.get("t_invalid"))
                if invalid is not None and reference is not None and invalid <= reference:
                    reasons.append("validity_window_ended")
                if assessment["freshness_status"] == "review":
                    reasons.append("age_threshold_review")
                elif assessment["freshness_status"] == "suppressed":
                    reasons.append("age_threshold_suppressed")
                if not reasons:
                    continue
                findings.append({
                    "fact_id": row["id"],
                    "scope": {"namespace": row["namespace"], "workspace": row["workspace"]},
                    "reasons": reasons,
                    "evidence_refs": {
                        "source_ref": row.get("provenance_ref"),
                        "source_hash": row.get("provenance_hash"),
                        "source_version": row.get("provenance_version"),
                        "observed_source_hash": row.get("stale_source_hash"),
                        "observed_source_version": row.get("stale_source_version"),
                        "last_checked_at": row.get("stale_checked_at"),
                        "valid_from": row.get("t_valid"),
                        "valid_until": row.get("t_invalid"),
                    },
                    "policy_version": assessment["freshness_policy_version"],
                    "freshness_status": assessment["freshness_status"],
                    "age_days": assessment["freshness_age_days"],
                    "content_included": False,
                })
            return {"contract_version":"freshness-scan-v1",
                    "scope":{"namespace":self.namespace,"workspace":self.workspace},
                    "policy_version":self.freshness_policy.version,
                    "as_of":effective_as_of,"dry_run":True,"deterministic":True,
                    "content_included":False,"findings":findings[:limit],
                    "finding_count":len(findings),"truncated":len(findings)>limit}

    def stale_inspect(self, id, principal=None):
        with self._connection() as db:
            r=self._get(db,id,owning=True,principal=principal); return {"id":id,"status":r.get("stale_status"),"checked_at":r.get("stale_checked_at"),"eligible":r.get("stale_status")=="revalidated"}

    def stale_revalidate(self, id, source_ref=None, source_hash=None, source_version=None, request_id=None, principal=None):
        if not source_ref and not source_hash and not source_version:
            raise ValueError("source reference, hash, or version is required")
        validate_string(id, "id")
        validate_string(source_ref, "source_ref", allow_none=True)
        validate_string(source_hash, "source_hash", allow_none=True)
        validate_string(source_version, "source_version", allow_none=True)
        validate_string(request_id, "request_id", allow_none=True)
        policy_version = "stale-revalidation-v2"
        payload = {"id":id,"source_ref":source_ref,"source_hash":source_hash,"source_version":source_version}
        payload_hash = hashlib.sha256(json.dumps(payload,sort_keys=True,separators=(",",":")).encode()).hexdigest()
        with self._connection(write=True) as db:
            row = self._get(db, id, owning=True, principal=principal)
            if request_id:
                prior = db.execute("SELECT payload_hash,result_json FROM stale_revalidation_events WHERE namespace=? AND workspace=? AND request_id=?", (self.namespace,self.workspace,request_id)).fetchone()
                if prior:
                    if prior["payload_hash"] != payload_hash:
                        raise IdempotencyConflict("idempotency key conflict")
                    return json.loads(prior["result_json"])
            old_hash = row.get("provenance_hash") or row.get("stale_source_hash")
            old_version = row.get("provenance_version") or row.get("stale_source_version")
            old_ref = row.get("provenance_ref")
            old_stale_hash = row.get("stale_source_hash")
            old_stale_version = row.get("stale_source_version")
            prior_state = row.get("stale_status") or "current"
            ref_conflict = bool(source_ref and old_ref and source_ref != old_ref)
            if source_hash:
                if not old_hash:
                    outcome = "unverifiable"
                elif source_hash != old_hash:
                    outcome = "superseded"
                elif ref_conflict:
                    outcome = "unverifiable"
                else:
                    outcome = "revalidated"
            elif source_version:
                if not old_version:
                    outcome = "unverifiable"
                elif source_version != old_version:
                    outcome = "superseded"
                elif ref_conflict:
                    outcome = "unverifiable"
                else:
                    outcome = "revalidated"
            else:
                outcome = "unverifiable"
            now = self._now(db)
            db.execute("UPDATE memories SET stale_status=?, stale_checked_at=?, stale_source_hash=COALESCE(?, stale_source_hash), stale_source_version=COALESCE(?, stale_source_version) WHERE id=?", (outcome, now, source_hash, source_version, id))
            event_id = str(uuid.uuid4())
            result = {"id":id,"outcome":outcome,"eligible":outcome=="revalidated","stale_suppressed":outcome!="revalidated","event_id":event_id,"policy_version":policy_version}
            evidence = {
                "before":{"provenance_ref":old_ref,"provenance_hash":row.get("provenance_hash"),"provenance_version":row.get("provenance_version"),"stale_source_hash":old_stale_hash,"stale_source_version":old_stale_version},
                "supplied":{"source_ref":source_ref,"source_hash":source_hash,"source_version":source_version},
                "comparison":{"reference_conflict":ref_conflict,"hash_matched":bool(source_hash and old_hash and source_hash==old_hash),"version_matched":bool(source_version and old_version and source_version==old_version),"outcome":outcome},
                "after":{"stale_source_hash":source_hash or old_stale_hash,"stale_source_version":source_version or old_stale_version},
            }
            actor = (str(getattr(principal,"agent","anonymous"))+":"+str(getattr(principal,"deployment","direct"))) if principal is not None else "direct"
            db.execute("INSERT INTO stale_revalidation_events(event_id,namespace,workspace,fact_id,prior_state,new_state,evidence_json,actor,request_id,payload_hash,policy_version,created_at,result_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", (event_id,self.namespace,self.workspace,id,prior_state,outcome,json.dumps(evidence,sort_keys=True),actor,request_id,payload_hash if request_id else None,policy_version,now,json.dumps(result,sort_keys=True)))
            return result

    def stale_revalidation_events(self, id, limit=50, principal=None):
        validate_string(id,"id")
        if not isinstance(limit,int) or isinstance(limit,bool) or not 1<=limit<=500:
            raise ValueError("limit must be between 1 and 500")
        with self._connection() as db:
            self._get(db,id,owning=True,principal=principal)
            rows=db.execute("SELECT * FROM stale_revalidation_events WHERE namespace=? AND workspace=? AND fact_id=? ORDER BY created_at DESC,event_id DESC LIMIT ?",(self.namespace,self.workspace,id,limit+1)).fetchall()
            events=[]
            for raw in rows[:limit]:
                row=dict(raw)
                row["evidence"]=json.loads(row.pop("evidence_json"))
                row["result"]=json.loads(row.pop("result_json"))
                row.pop("payload_hash",None)
                events.append(row)
            total=db.execute("SELECT COUNT(*) FROM stale_revalidation_events WHERE namespace=? AND workspace=? AND fact_id=?",(self.namespace,self.workspace,id)).fetchone()[0]
            return {"fact_id":id,"policy_version":"stale-revalidation-v2","events":events,"event_count":total,"truncated":total>limit}

    def _conflict_source_evidence(self, row):
        evidence = {key: row.get(key) for key in (
            "source", "provenance_ref", "provenance_hash", "provenance_version",
            "provenance_status", "stale_status", "stale_source_hash", "stale_source_version")}
        evidence["source_ref"] = row.get("provenance_ref") or row.get("source")
        evidence["content_hash"] = hashlib.sha256(row["content"].encode()).hexdigest()
        evidence["evidence_hash"] = hashlib.sha256(json.dumps(evidence, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        return evidence

    def conflict_resolve(self, left, right, winner, authority, confirmed, reason='', request_id=None,
                         principal=None, citations=None, source_hashes=None, event_request_id=None):
        for value, name in ((left, "left"), (right, "right"), (winner, "winner"), (authority, "authority"), (reason, "reason")):
            validate_string(value, name)
            if not value.strip():
                raise ValueError(name + " must not be blank")
        validate_string(request_id, "request_id", allow_none=True)
        validate_string(event_request_id, "event_request_id", allow_none=True)
        if confirmed is not True:
            raise ValueError("explicit authority and boolean confirmation are required")
        if not (event_request_id or request_id) or not (event_request_id or request_id).strip():
            raise ValueError("request_id is required for conflict decisions")
        if left == right or winner not in (left, right):
            raise ValueError("winner must be one of two distinct claims")
        if not isinstance(citations, list) or not citations or not all(isinstance(x, str) and x.strip() for x in citations):
            raise ValueError("citations must be a non-empty list of non-empty strings")
        if not isinstance(source_hashes, dict) or set(source_hashes) != {left, right} or not all(isinstance(v, str) and v for v in source_hashes.values()):
            raise ValueError("source_hashes must include reviewed evidence hashes for both claims")
        payload = {"left":left, "right":right, "winner":winner, "authority":authority,
                   "confirmed":confirmed, "reason":reason, "citations":citations, "source_hashes":source_hashes,
                   "namespace":self.namespace, "workspace":self.workspace,
                   "actor":[getattr(principal, key, None) for key in ("agent", "deployment", "workspace")]}
        with self._connection(write=True) as db:
            a = self._get(db, left, owning=True, principal=principal)
            b = self._get(db, right, owning=True, principal=principal)
            idem = self._check_idempotency(db, "conflict_resolve", payload, request_id)
            if isinstance(idem, dict):
                return idem
            snapshot = {left:self._conflict_source_evidence(a), right:self._conflict_source_evidence(b)}
            for ident, expected in source_hashes.items():
                if snapshot[ident]["evidence_hash"] != expected:
                    raise ValueError("source evidence changed; refresh conflict review")
            now = self._now(db)
            for row in (a, b):
                # Resolution changes only conflict state, never lifecycle eligibility.
                decision = support_decision(dict(row, conflict_status=None), threshold=self.support_threshold,
                                            threshold_version=self.threshold_version)
                eligible = db.execute("SELECT m.id FROM memories m WHERE m.id=? AND " + self._temporal_eligibility_sql(),
                                      (row["id"], now, now, now)).fetchone()
                if not decision.supported or not eligible or row.get("source") == "canary" or (row.get("memory_type") == "preference" and row.get("preference_state") != 'active'):
                    raise ValueError("conflict claim is not eligible; use its explicit lifecycle repair path")
                if row.get("conflict_group"):
                    members = {r[0] for r in db.execute("SELECT id FROM memories WHERE namespace=? AND workspace=? AND conflict_group=?", (self.namespace, self.workspace, row["conflict_group"]))}
                    if not members <= {left, right}:
                        raise ValueError("review the complete conflict group before resolving")
            import uuid
            group = str(uuid.uuid4())
            event_id = str(uuid.uuid4())
            db.execute("UPDATE memories SET conflict_status=CASE WHEN id=? THEN 'resolved_winner' ELSE 'resolved_alternative' END,conflict_group=? WHERE id IN (?,?)", (winner, group, left, right))
            actor = principal.agent + ":" + principal.deployment if principal is not None else "direct"
            db.execute("INSERT INTO conflict_events VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (event_id, self.namespace, self.workspace, group, left, right, winner, authority,
                        reason, json.dumps(citations), json.dumps(snapshot, sort_keys=True), actor,
                        event_request_id or request_id, "authority-conflict-v1", now))
            result = {"status":"resolved", "winner":winner, "alternatives":[left,right], "authority":authority,
                      "reason":reason, "citations":citations, "conflict_group":group, "event_id":event_id,
                      "automatic_selection":False}
            self._save_idempotent_result(db, request_id, "conflict_resolve", idem, result)
            return result

    def conflict_history(self, left, right, limit=50, principal=None):
        validate_string(left, "left")
        validate_string(right, "right")
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 500:
            raise ValueError("limit must be between 1 and 500")
        with self._connection() as db:
            self._get(db, left, owning=True, principal=principal)
            self._get(db, right, owning=True, principal=principal)
            params = (self.namespace, self.workspace, left, right, right, left)
            where = "namespace=? AND workspace=? AND ((left_id=? AND right_id=?) OR (left_id=? AND right_id=?))"
            rows = db.execute("SELECT * FROM conflict_events WHERE " + where + " ORDER BY created_at,rowid LIMIT ?", (*params, limit)).fetchall()
            total = db.execute("SELECT COUNT(*) FROM conflict_events WHERE " + where, params).fetchone()[0]
            events = []
            for row in rows:
                event = dict(row)
                event["citations"] = json.loads(event.pop("citations_json"))
                event["source_snapshot"] = json.loads(event.pop("source_snapshot_json"))
                events.append(event)
            return {"contract_version":"authority-conflict-v1", "scope":{"namespace":self.namespace,"workspace":self.workspace},
                    "events":events, "event_count":total, "truncated":total > limit}

    def filtered_audit(self, category=None, limit=50):
        allowed={'secret','prompt_injection','do_not_remember','deleted','query_negative'}
        if category is not None and category not in allowed: raise ValueError("unknown filtered category")
        with self._connection() as db:
            q="SELECT id,category,status,source,created_at,filtered_reason FROM memories WHERE namespace=? AND workspace=? AND category IN (?,?,?,?,?)"; p=[self.namespace,self.workspace,*sorted(allowed)]
            if category: q+=" AND category=?"; p.append(category)
            q+=" ORDER BY created_at DESC LIMIT ?"; p.append(min(max(int(limit),1),200)); return [{k:r[k] for k in ('id','category','status','source','created_at','filtered_reason')} for r in db.execute(q,p).fetchall()]

    def audit_event(self, request_id, principal, operation, resource, outcome, details=None):
        """Append a scoped lifecycle/security event without payload or secret values."""
        for value, name in ((principal, "principal"), (operation, "operation"), (resource, "resource"), (outcome, "outcome")):
            validate_string(str(value), name)
        with self._connection(write=True) as db:
            details_json = json.dumps(details or {}, sort_keys=True, separators=(",", ":"), allow_nan=False)
            cursor = db.execute("""INSERT INTO audit_events(namespace,workspace,request_id,principal,operation,resource,outcome,details_json)
                          VALUES(?,?,?,?,?,?,?,?)""", (self.namespace, self.workspace, request_id, str(principal), operation, str(resource), outcome, details_json))
            from .audit import append
            event = db.execute("SELECT * FROM audit_events WHERE id=?", (cursor.lastrowid,)).fetchone()
            return dict(append(db, event), id=cursor.lastrowid)

    def audit_verify(self, checkpoint=None, public_key=None):
        from .audit import verify
        return verify(self, checkpoint=checkpoint, public_key=public_key)

    def audit_checkpoint(self):
        from .audit import checkpoint
        key_path = os.environ.get("PALIMPSEST_AUDIT_SIGNING_KEY")
        if not key_path:
            raise ValueError("PALIMPSEST_AUDIT_SIGNING_KEY must name an operator-managed Ed25519 key")
        return checkpoint(self, Path(key_path).read_bytes())

    def audit_list(self, limit=100, since=None, operation=None):
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1 or limit > 1000:
            raise ValueError("limit must be between 1 and 1000")
        clauses=["namespace=?", "workspace=?"]; params=[self.namespace, self.workspace]
        if since is not None:
            validate_string(since, "since"); clauses.append("created_at>=?"); params.append(since)
        if operation is not None:
            validate_string(operation, "operation"); clauses.append("operation=?"); params.append(operation)
        params.append(limit)
        with self._connection() as db:
            rows=db.execute("SELECT id,request_id,principal,operation,resource,outcome,created_at,details_json FROM audit_events WHERE " + " AND ".join(clauses) + " ORDER BY id DESC LIMIT ?", params).fetchall()
            return [dict(r, details=json.loads(r['details_json'])) for r in rows]

    def health(self):
        with self._connection() as db:
            result = db.execute("PRAGMA quick_check").fetchone()[0]
            counts = db.execute("""SELECT
                (SELECT COUNT(*) FROM memories WHERE status='active'),
                (SELECT COUNT(*) FROM episodes),
                (SELECT COUNT(*) FROM entities)""").fetchone()
            low_trust = db.execute("SELECT COUNT(*) FROM fact_trust WHERE trust < -0.05").fetchone()[0]
            canary_leaks = db.execute("""SELECT COUNT(*) FROM retrieval_log l
                JOIN canaries c ON l.fact_id = c.id WHERE l.workspace != c.workspace""").fetchone()[0]
            meta={r["key"]: r["value"] for r in db.execute("SELECT key,value FROM schema_meta")}
            audit_count=db.execute("SELECT COUNT(*) FROM audit_events WHERE namespace=? AND workspace=?", (self.namespace,self.workspace)).fetchone()[0]
            pending=0
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='prospective_memory'").fetchone():
                pending=db.execute("SELECT COUNT(*) FROM prospective_memory WHERE namespace=? AND workspace=? AND status='pending'", (self.namespace,self.workspace)).fetchone()[0]
            backups=db.execute("SELECT COUNT(*), SUM(status='verified') FROM backup_metadata").fetchone()
            return {"status": "ok" if result == "ok" else "error", "schema_version": meta.get("schema_version","unknown"), "migration_id": meta.get("migration_id"), "database_identity": meta.get("database_id"), "namespace": self.namespace,
                    "workspace": self.workspace, "journal_mode": db.execute("PRAGMA journal_mode").fetchone()[0],
                    "active_facts": counts[0], "episodes": counts[1], "entities": counts[2],
                    "bi_temporal": True, "freshness": "deterministic", "integrity_check": result,
                    "trust_backprop": True, "low_trust_facts": low_trust,
                    "canaries_planted": db.execute("SELECT COUNT(*) FROM canaries").fetchone()[0],
                    "canary_leaks": canary_leaks,
                    "audit": {"events": audit_count, "append_only": True},
                    "pending_work": pending, "backups": {"total": backups[0] or 0, "verified": backups[1] or 0},
                    "relay": {"mode": "offline", "connected": False, "deterministic_reads": True}}

    def lifecycle_integrity(self, principal=None):
        """Inspect one SQL snapshot; never fetch external vectors or repair state.

        Findings are per (reason, authorized memory), not per hidden resource.
        Missing and inaccessible targets are intentionally indistinguishable.
        Unanchored events/vectors cannot be safely attributed and are excluded.
        """
        reasons = ('orphan_revision', 'revision_cycle', 'invalid_status',
                   'invalid_transition', 'missing_provenance',
                   'stale_vector_reference', 'broken_event_link')
        findings = {}
        with self._connection() as db:
            own_snapshot = not db.in_transaction
            if own_snapshot:
                db.execute('BEGIN')
            try:
                ids = db.execute('SELECT id FROM memories WHERE namespace=? AND workspace=? ORDER BY id',
                                 (self.namespace, self.workspace)).fetchall()
                rows = {}
                for item in ids:
                    try:
                        row = self._get(db, item['id'], owning=True, principal=principal)
                    except ValueError:
                        continue
                    rows[row['id']] = row

                def add(reason, ident, operation=None):
                    findings[(reason, ident)] = {
                        'reason_code': reason, 'memory_id': ident,
                        'repair': {'status': 'explicit_operation' if operation else 'nonrepairable',
                                   'operation': operation}}

                for ident, row in rows.items():
                    parent = rows.get(row['parent_id'])
                    successor = rows.get(row['superseded_by'])
                    if any(row[key] and row[key] not in rows
                           for key in ('parent_id', 'chain_root', 'superseded_by')):
                        add('orphan_revision', ident)
                    seen, current = {ident}, row
                    while current.get('parent_id') in rows:
                        key = current['parent_id']
                        if key in seen:
                            add('revision_cycle', ident)
                            break
                        seen.add(key)
                        current = rows[key]
                    if (row['status'] not in {'active', 'superseded', 'deleted', 'expired', 'tombstoned'}
                            or row['provenance_status'] not in {'legacy', 'verified', 'imported', 'unverifiable', 'superseded'}
                            or row['stale_status'] not in {'current', 'revalidated', 'unverifiable', 'superseded'}):
                        add('invalid_status', ident)
                    # Document sync supersedes rows without a correction successor;
                    # forget tombstones both ends but deliberately retains lineage.
                    if ((row['status'] == 'active' and row['superseded_by'])
                            or (parent and parent['superseded_by'] != ident)
                            or (successor and successor['parent_id'] != ident)
                            or (parent and row['chain_root'] != (parent['chain_root'] or parent['id']))
                            or (row['status'] == 'superseded' and row['superseded_by']
                                and not row['t_invalid'])):
                        add('invalid_transition', ident)
                    classification = self._provenance_classification(row)
                    if not classification['complete'] or row['provenance_status'] == 'legacy':
                        add('missing_provenance', ident,
                            'provenance_repair' if classification['repairable'] else None)

                tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if 'embeddings' in tables:
                    from .vector_invalidation import unexpired
                    for ref in db.execute('SELECT fact_id FROM embeddings'):
                        row = rows.get(ref['fact_id'])
                        if row and (row['status'] != 'active' or not unexpired(db, row['id'])):
                            add('stale_vector_reference', row['id'])
                # Pending cleanup is a known external reference risk, not proof
                # of backend contents. Only the inherited cleanup operation can
                # retry it; this report performs no network/backend reads.
                for job in db.execute("SELECT fact_id FROM forget_cleanup_jobs WHERE namespace=? AND workspace=? AND status='pending' AND resource='vector_store' AND "+due_sql(),
                                      (self.namespace, self.workspace)):
                    if (job['fact_id'] in rows
                            and ('stale_vector_reference', job['fact_id']) not in findings):
                        add('stale_vector_reference', job['fact_id'], 'forget_cleanup_process')

                # Content-free operator summary of cleanup obligations. Scope
                # is anchored to memories already admitted above; hidden IDs,
                # provider error text, and opaque destination tokens never
                # leave this transaction.
                materialization_columns = (
                    {r['name'] for r in db.execute('PRAGMA table_info(vector_materializations)')}
                    if 'vector_materializations' in tables else set()
                )
                inflight_observable = {
                    'fact_id', 'target_id', 'write_generation'
                }.issubset(materialization_columns)
                cleanup_columns = {
                    r['name'] for r in db.execute('PRAGMA table_info(forget_cleanup_jobs)')
                }
                unknown_target = (
                    'COALESCE(j.unknown_target,1)'
                    if 'unknown_target' in cleanup_columns else '1'
                )
                cleanup_backlog = {
                    'counts_by_state': {'pending': 0, 'complete': 0, 'other': 0},
                    'pending_age_buckets': {
                        'under_1h': 0, '1h_to_24h': 0, '1d_to_7d': 0,
                        'over_7d': 0, 'unknown': 0,
                    },
                    'pending_due_count': 0,
                    'pending_not_due_count': 0,
                    'pending_unknown_destination_count': 0,
                    'pending_potentially_uncertain_outcome_count': 0,
                    'pending_prior_failure_count': 0,
                    'uncertain_outcome_coverage': (
                        'inflight_and_failed_remote_attempt_markers'
                        if inflight_observable else 'unavailable'
                    ),
                    'automatic_retry': False,
                    'uncertainty_semantics': (
                        'inflight write markers or failed remote cleanup attempts; '
                        'possible unresolved outcome, not proof of success'
                    ),
                }
                uncertain = (
                    "EXISTS (SELECT 1 FROM vector_materializations v "
                    "WHERE v.fact_id=j.fact_id AND ("
                    "v.write_generation LIKE 'opensearch-inflight:%' OR "
                    "(v.target_id LIKE 'opensearch-instance-v1:%' "
                    "AND (j.retry_count>0 OR j.last_error IS NOT NULL))))"
                    if inflight_observable else '0'
                )
                for job in db.execute(
                    "SELECT j.fact_id,j.status,j.created_at,j.retry_count,j.last_error,"
                    + unknown_target + " unknown_target,"
                    + due_sql('j.not_before')
                    + " due," + uncertain + " uncertain,"
                    "(palimpsest_instant(strftime('%Y-%m-%dT%H:%M:%fZ','now'))-"
                    "palimpsest_instant(j.created_at))/86400000000.0 age_days "
                    "FROM forget_cleanup_jobs j WHERE j.namespace=? AND j.workspace=?",
                    (self.namespace, self.workspace),
                ):
                    if job['fact_id'] not in rows:
                        continue
                    state = job['status'] if job['status'] in {'pending', 'complete'} else 'other'
                    cleanup_backlog['counts_by_state'][state] += 1
                    if state != 'pending':
                        continue
                    if job['due']:
                        cleanup_backlog['pending_due_count'] += 1
                    else:
                        cleanup_backlog['pending_not_due_count'] += 1
                    if job['unknown_target']:
                        cleanup_backlog['pending_unknown_destination_count'] += 1
                    if job['uncertain']:
                        cleanup_backlog['pending_potentially_uncertain_outcome_count'] += 1
                    if job['retry_count'] > 0 or job['last_error']:
                        cleanup_backlog['pending_prior_failure_count'] += 1
                    age = job['age_days']
                    if age is None or age < 0:
                        bucket = 'unknown'
                    elif age < 1 / 24:
                        bucket = 'under_1h'
                    elif age < 1:
                        bucket = '1h_to_24h'
                    elif age < 7:
                        bucket = '1d_to_7d'
                    else:
                        bucket = 'over_7d'
                    cleanup_backlog['pending_age_buckets'][bucket] += 1

                event_specs = (
                    ('correction_events', ('old_fact_id', 'new_fact_id')),
                    ('conflict_events', ('left_id', 'right_id', 'winner_id')),
                    ('stale_revalidation_events', ('fact_id',)),
                    ('forget_events', ('fact_id',)),
                    ('promotion_events', ('memory_id',)),
                )
                for table, columns in event_specs:
                    for event in db.execute('SELECT * FROM ' + table + ' WHERE namespace=? AND workspace=?',
                                            (self.namespace, self.workspace)):
                        anchors = {event[col] for col in columns if event[col] in rows}
                        if not anchors:
                            continue
                        broken = any(event[col] not in rows for col in columns)
                        if table == 'correction_events' and not broken:
                            old, new = (rows[event[col]] for col in columns)
                            broken = old['superseded_by'] != new['id'] or new['parent_id'] != old['id']
                        if table == 'conflict_events':
                            broken |= event['winner_id'] not in {event['left_id'], event['right_id']}
                        if table == 'forget_events':
                            try:
                                affected = json.loads(event['affected_ids_json'])
                                broken |= not isinstance(affected, list) or not affected
                                if isinstance(affected, list):
                                    broken |= any(not isinstance(x, str) or x not in rows for x in affected)
                            except (ValueError, TypeError):
                                broken = True
                        if table == 'promotion_events':
                            candidate = db.execute('SELECT memory_id,source_turn_id FROM semantic_candidates WHERE id=? AND namespace=? AND workspace=?',
                                                   (event['candidate_id'], self.namespace, self.workspace)).fetchone()
                            broken |= (candidate is None or candidate['memory_id'] != event['memory_id']
                                       or candidate['source_turn_id'] != event['source_turn_id'])
                            if event['source_turn_id']:
                                source = db.execute('SELECT candidate_id FROM source_turns WHERE id=? AND namespace=? AND workspace=?',
                                                    (event['source_turn_id'], self.namespace, self.workspace)).fetchone()
                                broken |= source is None or source['candidate_id'] != event['candidate_id']
                        if broken:
                            for ident in anchors:
                                add('broken_event_link', ident)
                        if table == 'stale_revalidation_events':
                            # Revalidation changes stale state, not memory.status.
                            if (event['new_state'] not in {'revalidated', 'unverifiable', 'superseded'}
                                    or event['prior_state'] not in {'current', 'revalidated', 'unverifiable', 'superseded'}):
                                for ident in anchors:
                                    add('invalid_transition', ident)
                for event in db.execute('SELECT fact_id,episode_id FROM fact_trust_events'):
                    if event['fact_id'] in rows:
                        episode = db.execute('SELECT 1 FROM episodes WHERE id=? AND namespace=? AND workspace=?',
                                             (event['episode_id'], self.namespace, self.workspace)).fetchone()
                        if episode is None:
                            add('broken_event_link', event['fact_id'])
                ordered = [findings[key] for key in sorted(findings)]
                return {'contract_version': 'lifecycle-integrity-v1',
                        'scope': {'namespace': self.namespace, 'workspace': self.workspace},
                        'counts': {reason: sum(f['reason_code'] == reason for f in ordered) for reason in reasons},
                        'finding_count': len(ordered), 'findings': ordered,
                        'cleanup_backlog': cleanup_backlog,
                        'automatic_mutation': False,
                        'coverage': 'authorized_memory_anchors_local_sql_only'}
            finally:
                if own_snapshot:
                    db.rollback()

    def lifecycle_summary(self):
        """Return scoped aggregate lifecycle state without memory payloads."""
        with self._connection() as db:
            def count(where="1=1"):
                return db.execute("SELECT COUNT(*) FROM memories WHERE namespace=? AND workspace=? AND " + where, (self.namespace, self.workspace)).fetchone()[0]
            rows=db.execute("SELECT provenance_status,COUNT(*) n FROM memories WHERE namespace=? AND workspace=? GROUP BY provenance_status", (self.namespace,self.workspace)).fetchall()
            prov={r["provenance_status"] or "unknown":r["n"] for r in rows}
            stale_rows=db.execute("SELECT stale_status,COUNT(*) n FROM memories WHERE namespace=? AND workspace=? GROUP BY stale_status", (self.namespace,self.workspace)).fetchall()
            stale={r["stale_status"] or "unknown":r["n"] for r in stale_rows}
            conflict_rows=db.execute("SELECT COALESCE(conflict_status,'none') state,COUNT(*) n FROM memories WHERE namespace=? AND workspace=? GROUP BY conflict_status", (self.namespace,self.workspace)).fetchall()
            conflicts={r["state"]:r["n"] for r in conflict_rows}
            trust_events=db.execute("SELECT COUNT(*) FROM fact_trust_events e JOIN memories m ON m.id=e.fact_id WHERE m.namespace=? AND m.workspace=?", (self.namespace,self.workspace)).fetchone()[0]
            rehearsals=db.execute("SELECT COUNT(*) FROM fact_rehearsal_events e JOIN memories m ON m.id=e.fact_id WHERE m.namespace=? AND m.workspace=?", (self.namespace,self.workspace)).fetchone()[0]
            learning_events=0
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='learning_events'").fetchone():
                learning_events=db.execute("SELECT COUNT(*) FROM learning_events WHERE namespace=? AND workspace=?", (self.namespace,self.workspace)).fetchone()[0]
            candidates=0
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='semantic_candidates'").fetchone(): candidates=db.execute("SELECT COUNT(*) FROM semantic_candidates WHERE namespace=? AND workspace=? AND status='pending'", (self.namespace,self.workspace)).fetchone()[0]
            return {"contract_version":"lifecycle-v1","scope":{"namespace":self.namespace,"workspace":self.workspace},"counts":{'active':count("status='active'"),"all":count()},"provenance":prov,"stale":stale,"conflicts":conflicts,"evidence":{"trust_events":trust_events,"rehearsal_events":rehearsals,"learning_events":learning_events},"candidates":{"pending":candidates},"maintenance":{"legacy":prov.get("legacy",0),"unresolved_conflicts":conflicts.get("unresolved",0),"stale_suppressed":sum(v for k,v in stale.items() if k not in {"current","revalidated"})}}

    def conflict_explain(self, left, right, principal=None):
        with self._connection() as db:
            a=self._get(db,left,owning=False,principal=principal); b=self._get(db,right,owning=False,principal=principal)
            aw=set(re.findall(r"\w+", a["content"].lower())); bw=set(re.findall(r"\w+", b["content"].lower()))
            shared=sorted(aw & bw); only_left=sorted(aw-bw); only_right=sorted(bw-aw)
            status="resolved" if a.get("conflict_group") and a.get("conflict_status","").startswith("resolved") and b.get("conflict_group")==a.get("conflict_group") else "unresolved"
            evidence = {left:self._conflict_source_evidence(a), right:self._conflict_source_evidence(b)}
            comparison = "same_source_reference" if evidence[left]["source_ref"] == evidence[right]["source_ref"] else "distinct_sources_no_rank_policy"
            return {"contract_version":"authority-conflict-v1","decision":"abstain" if status=="unresolved" else "resolved","status":status,"left":{"id":left,"content":a["content"],"conflict_status":a.get("conflict_status")},"right":{"id":right,"content":b["content"],"conflict_status":b.get("conflict_status")},"comparison":{"shared_terms":shared[:50],"left_only":only_left[:50],"right_only":only_right[:50]},"authority_comparison":comparison,"source_evidence":evidence,"automatic_selection":False,"recommended_action":"conflict_review" if status=="unresolved" else "use_resolved_winner"}

    def maintenance_report(self):
        summary=self.lifecycle_summary()
        return {"contract_version":"maintenance-v1","scope":summary["scope"],"healthy":not any(summary["maintenance"].values()),"summary":summary,"actions":[{"kind":"provenance","count":summary["maintenance"]["legacy"],"operation":"provenance_repair"},{"kind":"conflict","count":summary["maintenance"]["unresolved_conflicts"],"operation":"conflict_review"},{"kind":"stale","count":summary["maintenance"]["stale_suppressed"],"operation":"stale_revalidate"}],"automatic_mutation":False}

    def document(self, name):
        validate_string(name, "name")
        if name not in ("MEMORY.md", "USER.md"):
            raise ValueError("Invalid document name")
        with self._connection() as db:
            row = db.execute("SELECT * FROM documents WHERE name=?", (name,)).fetchone()
            return dict(row) if row else None

    def doc_sync(self, name, content_b64, sha256, expected_revision):
        validate_string(name, "name")
        if name not in ("MEMORY.md", "USER.md"):
            raise ValueError("Invalid document name")
        validate_string(content_b64, "content_b64")
        validate_string(sha256, "sha256")
        if not isinstance(expected_revision, int) or isinstance(expected_revision, bool) or expected_revision < 0:
            raise ValueError("expected_revision must be a non-negative integer")
        try:
            decoded_bytes = base64.b64decode(content_b64)
            content = decoded_bytes.decode("utf-8")
        except Exception as e:
            raise ValueError(f"Failed to decode base64: {e}")
        computed_sha = hashlib.sha256(decoded_bytes).hexdigest()
        if computed_sha != sha256:
            raise ValueError(f"SHA256 mismatch: expected {sha256}, got {computed_sha}")
        with self._connection(write=True) as db:
            current_doc = db.execute("SELECT * FROM documents WHERE name=?", (name,)).fetchone()
            if current_doc and current_doc["sha256"] == sha256:
                active_count = db.execute(
                    "SELECT COUNT(*) FROM memories WHERE document_name=? AND status='active' AND namespace=? AND workspace=?",
                    (name, self.namespace, self.workspace)).fetchone()[0]
                return {"name": name, "revision": current_doc["revision"],
                        "sha256": current_doc["sha256"], "entry_count": active_count}
            current_rev = current_doc["revision"] if current_doc else 0
            if current_rev != expected_revision:
                raise ValueError(f"CAS conflict: expected revision {expected_revision}, current revision is {current_rev}")
            new_rev = current_rev + 1
            db.execute("UPDATE memories SET status='superseded' WHERE document_name=? AND namespace=? AND workspace=?",
                       (name, self.namespace, self.workspace))
            entries = split_document_content(content)
            category = "user_pref" if name == "USER.md" else "general"
            for entry in entries:
                self._insert(db, entry, name, category, document_name=name)
            db.execute("""INSERT OR REPLACE INTO documents(name,content,revision,sha256)
                          VALUES(?,?,?,?)""", (name, content, new_rev, sha256))
            return {"name": name, "revision": new_rev, "sha256": sha256, "entry_count": len(entries)}

    def capture_consent_inspect(self, principal=None):
        from .capture_consent import inspect, owner_key
        with self._connection() as db:
            return inspect(self, db, owner_key(self, principal))

    def capture_consent_set(self, state, denied_categories, retention, existing_history, source, expected_version, principal=None):
        from .capture_consent import set_policy
        return set_policy(self, state, denied_categories, retention, existing_history, source, expected_version, principal)

    def capture_consent_history(self, limit=50, principal=None):
        from .capture_consent import owner_key
        owner = owner_key(self, principal)
        limit = max(1, min(int(limit), 500))
        with self._connection() as db:
            rows = db.execute('SELECT policy_json FROM capture_consent_events WHERE namespace=? AND workspace=? AND actor_json=? ORDER BY version DESC LIMIT ?',
                              (self.namespace, self.workspace, json.dumps(owner), limit)).fetchall()
            return {'results': [json.loads(row[0]) for row in rows]}

    def source_turn_inspect(self, id, principal=None):
        from .source_turns import authorize
        with self._connection() as db:
            authorize(self, db, id, principal)
            row=db.execute("SELECT * FROM source_turns WHERE id=? AND namespace=? AND workspace=?",(id,self.namespace,self.workspace)).fetchone()
            if not row: raise KeyError("source turn not found")
            return dict(row)

    def ingest_turn(self, conversation_id, session_id, turn_id, content, actor="anonymous", observed_at=None, retention="durable", extractor_version="explicit-v1", request_id=None, principal=None):
        from .source_turns import ingest
        return ingest(self, conversation_id, session_id, turn_id, content, actor,
                      observed_at, retention, extractor_version, request_id, principal)

    def candidate_duplicate_groups(self, limit=50, scan_limit=200, principal=None):
        from .candidate_duplicates import review
        return review(self, limit=limit, scan_limit=scan_limit, principal=principal)

    def candidate_duplicate_dismiss(self, group_id, rules_version, request_id=None, principal=None):
        """Dismiss one exact owner-bound duplicate group without editing candidates."""
        validate_string(group_id, 'group_id')
        validate_string(rules_version, 'rules_version')
        validate_string(request_id, 'request_id', allow_none=True)
        if not re.fullmatch(r'[0-9a-f]{64}', group_id):
            raise ValueError('group_id must be a sha256 digest')
        from .candidate_duplicates import VERSION, review
        from .source_turns import actor_key, candidate_authorize
        if rules_version != VERSION:
            raise ValueError('duplicate rules changed; review the current group again')
        if principal is None or getattr(principal, 'workspace', None) != self.workspace:
            raise PermissionError('an authenticated owner review is required')
        reviewer_hash = hashlib.sha256(json.dumps(actor_key(principal)).encode()).hexdigest()
        with self.transaction() as db:
            from .candidate_duplicate_schema import ensure as ensure_dismissal_schema
            from .candidate_duplicate_schema import (
                validate_optional as validate_dismissal_schema,
            )
            dismissal_schema = validate_dismissal_schema(db)
            if request_id and not dismissal_schema:
                old_request = db.execute(
                    'SELECT operation FROM requests WHERE request_id=?', (request_id,)).fetchone()
                if old_request and old_request['operation'] == 'candidate_duplicate_dismiss':
                    raise IdempotencyConflict('duplicate dismissal receipt is unavailable')
            # A replay can be authorized by its immutable decision receipt even
            # though that decision has removed the group from the current list.
            if request_id and dismissal_schema:
                replay = db.execute('''SELECT * FROM candidate_duplicate_dismissals
                                       WHERE namespace=? AND workspace=? AND request_id=?''',
                                    (self.namespace, self.workspace, request_id)).fetchone()
                if replay:
                    if (replay['reviewer_hash'] != reviewer_hash
                            or replay['group_id'] != group_id
                            or replay['rules_version'] != rules_version):
                        raise PermissionError('duplicate review receipt not available')
                    payload = {'group_id': group_id, 'rules_version': rules_version,
                               'member_hashes': json.loads(replay['member_hashes_json'])}
                    prior = self._check_idempotency(db, 'candidate_duplicate_dismiss', payload, request_id)
                    if isinstance(prior, dict):
                        return prior
                    raise IdempotencyConflict('duplicate dismissal receipt is incomplete')
            owner_hash = reviewer_hash
            existing_group = (db.execute('''SELECT * FROM candidate_duplicate_dismissals
                                            WHERE namespace=? AND workspace=? AND owner_hash=?
                                              AND rules_version=? AND group_id=?''',
                                         (self.namespace, self.workspace, owner_hash,
                                          rules_version, group_id)).fetchone()
                              if dismissal_schema else None)
            if existing_group:
                if existing_group['reviewer_hash'] != reviewer_hash:
                    raise PermissionError('duplicate review receipt not available')
                result = self._duplicate_dismissal_result(existing_group)
                payload = {'group_id':group_id,'rules_version':rules_version,
                           'member_hashes':result['member_hashes']}
                idem = self._check_idempotency(db, 'candidate_duplicate_dismiss', payload, request_id)
                if isinstance(idem, dict):
                    return idem
                self._save_idempotent_result(db, request_id, 'candidate_duplicate_dismiss', idem, result)
                return result
            report = review(self, limit=100, scan_limit=500, principal=principal, db=db, internal=True)
            group = next((row for row in report['groups'] if row['group_id'] == group_id), None)
            if group is None:
                # Return a stable refusal for a changed, expired, or foreign group.
                raise ValueError('duplicate group changed or is no longer reviewable')
            owner_hash = group['_owner_hash']
            members = [link['candidate_id'] for link in group['members']]
            for candidate_id in members:
                candidate_authorize(self, db, candidate_id, principal)
            payload = {'group_id': group_id, 'rules_version': rules_version,
                       'member_hashes': group['member_hashes']}
            idem = self._check_idempotency(db, 'candidate_duplicate_dismiss', payload, request_id)
            if isinstance(idem, dict):
                return idem
            ensure_dismissal_schema(db)
            ident = str(uuid.uuid4())
            now = self._now(db)
            db.execute('''INSERT INTO candidate_duplicate_dismissals
                (id,namespace,workspace,owner_hash,reviewer_hash,group_id,rules_version,
                 member_ids_json,member_hashes_json,request_id,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)''',
                (ident,self.namespace,self.workspace,owner_hash,reviewer_hash,group_id,rules_version,
                 json.dumps(members,separators=(',',':')),
                 json.dumps(group['member_hashes'],sort_keys=True,separators=(',',':')),
                 request_id,now))
            row = db.execute('SELECT * FROM candidate_duplicate_dismissals WHERE id=?', (ident,)).fetchone()
            result = self._duplicate_dismissal_result(row)
            self._save_idempotent_result(db, request_id, 'candidate_duplicate_dismiss', idem, result)
            self.audit_event(request_id, json.dumps(actor_key(principal)),
                             'candidate_duplicate_dismiss', group_id, 'ok',
                             details={'rules_version':rules_version,
                                      'member_hashes':group['member_hashes']})
            return result

    @staticmethod
    def _duplicate_dismissal_result(row):
        return {'id':row['id'],'group_id':row['group_id'],'rules_version':row['rules_version'],
                'member_ids':json.loads(row['member_ids_json']),
                'member_hashes':json.loads(row['member_hashes_json']),
                'created_at':row['created_at'],'dismissed':True,'candidate_mutation':False}

    def candidate_explain(self, id, principal=None):
        from .candidate_explanations import explain
        return explain(self, id, principal=principal)

    def candidate_enqueue(self, content, source, category="general", agent=None, deployment=None, session=None, provenance=None, expires_at=None, request_id=None, source_turn_id=None):
        validate_string(content, "content"); validate_string(source, "source"); validate_string(category, "category")
        payload={"content":content,"source":source,"category":category,"agent":agent,"deployment":deployment,"session":session,"provenance":provenance,"expires_at":expires_at,"source_turn_id":source_turn_id}
        with self._connection(write=True) as db:
            from .capture_consent import require_candidate
            require_candidate(self, db, payload)
            idem=self._check_idempotency(db,"candidate_enqueue",payload,request_id)
            if isinstance(idem,dict): return idem
            ident=str(uuid.uuid4())
            db.execute("INSERT INTO semantic_candidates(id,namespace,workspace,content,source,category,agent,deployment,session,provenance,expires_at,idempotency_key,source_turn_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",(ident,self.namespace,self.workspace,content,source,category,agent,deployment,session,provenance,expires_at,request_id,source_turn_id))
            row=dict(db.execute("SELECT * FROM semantic_candidates WHERE id=?",(ident,)).fetchone())
            self._save_idempotent_result(db,request_id,"candidate_enqueue",idem,row); return row

    def candidate_list(self, status=None, limit=50, principal=None):
        from .source_turns import actor_key
        if status is not None and status not in {"pending","approved","rejected","failed",'expired'}: raise ValueError("invalid candidate status")
        limit=max(1,min(int(limit),500))
        with self._connection() as db:
            q="SELECT * FROM semantic_candidates WHERE namespace=? AND workspace=?"; params=[self.namespace,self.workspace]
            review_capability = principal is not None and 'proposal_review' in getattr(principal, 'capabilities', ())
            if principal is not None and not review_capability:
                if principal.workspace != self.workspace:
                    raise PermissionError('source evidence not available')
                q += " AND (source_turn_id IS NULL OR EXISTS (SELECT 1 FROM source_turn_receipts r JOIN source_turns s ON s.id=r.source_turn_id WHERE r.source_turn_id=semantic_candidates.source_turn_id AND s.namespace=semantic_candidates.namespace AND s.workspace=semantic_candidates.workspace AND r.actor_json=?))"
                params.append(json.dumps(actor_key(principal)))
                q += " AND (source_turn_id IS NOT NULL OR (agent=? AND deployment=? AND NOT EXISTS (SELECT 1 FROM source_turns s WHERE s.candidate_id=semantic_candidates.id)))"
                params.extend((principal.agent, principal.deployment))
            elif principal is not None and principal.workspace != self.workspace:
                raise PermissionError('source evidence not available')
            if status: q += " AND status=?"; params.append(status)
            q += " ORDER BY created_at DESC LIMIT ?"; params.append(limit)
            return [dict(r) for r in db.execute(q,params).fetchall()]

    def candidate_inspect(self, id):
        with self._connection() as db:
            row=db.execute("SELECT * FROM semantic_candidates WHERE id=? AND namespace=? AND workspace=?",(id,self.namespace,self.workspace)).fetchone()
            if not row: raise KeyError("candidate not found")
            return dict(row)

    def candidate_approve(self, id, source=None, category=None, request_id=None, principal=None):
        validate_string(id, "id")
        validate_string(source, "source", allow_none=True)
        validate_string(category, "category", allow_none=True)
        validate_string(request_id, "request_id", allow_none=True)
        if getattr(self, '_protected_review', False):
            from contracts.operations import RequestDenied
            raise RequestDenied('protected review requires candidate_review_approve')
        with self.transaction() as db:
            from .capture_consent import require_id
            from .source_turns import approval_evidence, candidate_authorize
            if principal is not None and hasattr(principal, 'role'):
                from .security import CredentialRegistry
                CredentialRegistry.require(principal, 'read-write', self.workspace)
            candidate_authorize(self, db, id, principal)
            require_id(self, db, id, category)
            row, evidence = approval_evidence(self, db, id, principal)
            if row['claim_type'] == 'correction':
                raise ValueError('correction candidates require correction_request target review, not promotion')
            # Effective defaults and authenticated context are shared across
            # HTTP, MCP, Service and direct Store replay. Old unbound keys fail
            # closed rather than returning an unrelated historical response.
            payload = dict(id=id, source=source, category=category, approval_context=evidence)
            event = db.execute('SELECT * FROM promotion_events WHERE candidate_id=?', (id,)).fetchone()
            if row['memory_id'] or event is not None or row['status'] == 'approved':
                if (event is None or row['status'] != 'approved'
                        or event['memory_id'] != row['memory_id']
                        or event['namespace'] != self.namespace or event['workspace'] != self.workspace
                        or event['source_turn_id'] != evidence['source_turn_id']
                        or event['scope'] != evidence['scope']):
                    raise PermissionError('promotion evidence not available')
            if row['memory_id']:
                self._get(db, row['memory_id'], owning=True, principal=principal)
            idem=self._check_idempotency(db,"candidate_approve",payload,request_id)
            if isinstance(idem,dict): return idem
            promoted = False
            if row["status"]=="approved": result=dict(row)
            elif row["status"] in {"rejected",'expired'}: raise ValueError("candidate cannot be approved")
            elif row["memory_id"]: result=dict(row)
            else:
                # A receipt-bound capture is its own source evidence: bind the
                # promoted claim to the immutable turn receipt it was verified
                # against (approval_evidence already validated it) instead of
                # leaving explicit legacy provenance that needs a separate repair.
                # Unlinked proposals stay legacy. The binding goes into the INSERT
                # itself: a post-insert UPDATE fires vector_source_update, which
                # enqueues an undischargeable unknown-target vector cleanup job for
                # a row that was never written to any vector backend.
                binding = {}
                if evidence['source_turn_id']:
                    from .source_turns import RECEIPT_VERSION
                    binding = dict(provenance_status='verified', provenance_complete=True,
                                   provenance_ref='turn:'+evidence['source_turn_id'],
                                   provenance_hash=evidence['content_hash'], provenance_version=RECEIPT_VERSION)
                memory=self._insert(db,row["content"],source or "candidate:"+id,category or row["category"],visibility=evidence['scope'],memory_type="preference" if row["claim_type"]=="preference" else "fact",owner_agent=evidence['owner_agent'],owner_deployment=evidence['owner_deployment'],**binding)
                db.execute("INSERT INTO promotion_events(id,namespace,workspace,candidate_id,memory_id,source_turn_id,actor,scope) VALUES(?,?,?,?,?,?,?,?)",(str(uuid.uuid4()),self.namespace,self.workspace,id,memory["id"],evidence['source_turn_id'],json.dumps(evidence['actor']),evidence['scope']))
                db.execute("UPDATE semantic_candidates SET status='approved',memory_id=?,updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now'),error=NULL WHERE id=?",(memory["id"],id))
                result=dict(db.execute("SELECT * FROM semantic_candidates WHERE id=?",(id,)).fetchone())
                result.update({k: memory[k] for k in ("visibility","content","source","category")})
                promoted = True
            self._save_idempotent_result(db,request_id,"candidate_approve",idem,result)
            if promoted:
                self.audit_event(request_id, json.dumps(evidence['actor']), 'candidate_approve', id, 'ok',
                                 details={'content_sha256': evidence['content_hash']})
            return result

    def candidate_review_approve(self, id, confirmed_content_sha256, source=None, category=None,
                                 request_id=None, principal=None, review_envelope_sha256=None,
                                 expected_revision=None):
        from .candidate_review import approve
        return approve(self, id, confirmed_content_sha256, source=source, category=category,
                       request_id=request_id, principal=principal,
                       review_envelope_sha256=review_envelope_sha256,
                       expected_revision=expected_revision)

    def candidate_review_preview(self, id, principal=None):
        from .candidate_review import preview
        return preview(self, id, principal=principal)

    def candidate_reject(self, id, error=None, request_id=None, principal=None,
                         review_envelope_sha256=None, expected_revision=None):
        """Record one review reason for one pending candidate, atomically.

        ``error`` is the legacy public field name. In the review workflow its
        content is the reviewer's reason; the candidate and source evidence are
        otherwise left untouched. A repeated decision with the same reason is
        idempotent. It cannot replace a previous reason or overtake another
        terminal decision. Protected mode additionally requires the exact
        current server-owned review envelope and records immutable attribution.
        """
        if getattr(self, '_protected_review', False):
            from .candidate_review import reject
            return reject(self, id, error=error, request_id=request_id,
                          principal=principal,
                          review_envelope_sha256=review_envelope_sha256,
                          expected_revision=expected_revision)
        validate_string(id, "id")
        validate_string(error, "error", allow_none=True)
        reason = error.strip() if error is not None else None
        if error is not None and not reason:
            raise ValueError("rejection reason cannot be empty")
        if reason is not None and len(reason) > 500:
            raise ValueError("rejection reason must be at most 500 characters")
        payload={"id":id,"error":reason}
        with self._connection(write=True) as db:
            if getattr(self, '_protected_review', False):
                from .security import require_live_protected_capability
                require_live_protected_capability(db, self, principal, "proposal_review")
            elif principal is not None and hasattr(principal, "role"):
                from .security import CredentialRegistry
                CredentialRegistry.require(principal, "read-write", self.workspace)
            from .source_turns import candidate_authorize
            row = candidate_authorize(self, db, id, principal)
            idem=self._check_idempotency(db,"candidate_reject",payload,request_id)
            if isinstance(idem,dict): return idem
            if row["status"] == "rejected":
                if row["error"] != reason:
                    raise IdempotencyConflict("candidate rejection reason already recorded")
                result = dict(row)
                self._save_idempotent_result(db,request_id,"candidate_reject",idem,result)
                return result
            if row["status"] != "pending":
                raise ValueError("only pending candidates can be rejected")
            changed = db.execute(
                "UPDATE semantic_candidates SET status='rejected',error=?,updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE id=? AND namespace=? AND workspace=? AND status='pending'",
                (reason,id,self.namespace,self.workspace),
            ).rowcount
            if changed != 1:
                raise ValueError("candidate status changed during review")
            result=dict(db.execute("SELECT * FROM semantic_candidates WHERE id=? AND namespace=? AND workspace=?",(id,self.namespace,self.workspace)).fetchone())
            self._save_idempotent_result(db,request_id,"candidate_reject",idem,result)
            return result

    def candidate_retry(self, id, request_id=None):
        payload={"id":id}
        with self._connection(write=True) as db:
            from .capture_consent import require_id
            require_id(self, db, id)
            idem=self._check_idempotency(db,"candidate_retry",payload,request_id)
            if isinstance(idem,dict): return idem
            row=db.execute("SELECT * FROM semantic_candidates WHERE id=? AND namespace=? AND workspace=?",(id,self.namespace,self.workspace)).fetchone()
            if not row: raise KeyError("candidate not found")
            if row["status"] not in {"failed",'expired'}: raise ValueError("only failed or expired candidates can retry")
            db.execute("UPDATE semantic_candidates SET status='pending',retry_count=retry_count+1,error=NULL,updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE id=?",(id,))
            result=dict(db.execute("SELECT * FROM semantic_candidates WHERE id=?",(id,)).fetchone()); self._save_idempotent_result(db,request_id,"candidate_retry",idem,result); return result

    def candidate_fail(self, id, error):
        validate_string(error,"error")
        with self._connection(write=True) as db:
            db.execute("UPDATE semantic_candidates SET status='failed',error=?,updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE id=? AND namespace=? AND workspace=? AND status='pending'",(error,id,self.namespace,self.workspace))
            row=db.execute("SELECT * FROM semantic_candidates WHERE id=? AND namespace=? AND workspace=?",(id,self.namespace,self.workspace)).fetchone()
            if not row: raise KeyError("candidate not found")
            return dict(row)

    def candidate_worker_run(self, limit=50, provider=None, principal=None):
        provider=provider or "deterministic-hash-v1"
        rows=self.candidate_list(status="pending",limit=limit,principal=principal)
        eligible=[]
        for row in rows:
            with self._connection(write=True) as db:
                from .capture_consent import require_id
                try:
                    require_id(self, db, row["id"])
                except PermissionError:
                    continue
                db.execute("UPDATE semantic_candidates SET embedding=?,embedding_provider=?,updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE id=? AND status='pending'",(json.dumps(self._deterministic_vector(row["content"])),provider,row["id"]))
                eligible.append(dict(db.execute("SELECT * FROM semantic_candidates WHERE id=?", (row["id"],)).fetchone()))
        return eligible

    @staticmethod
    def _deterministic_vector(text, n=16):
        digest=hashlib.sha256(text.encode()).digest(); return [round((digest[i]-128)/128,6) for i in range(n)]


    def bsc_put_association(self, subject, relation, value, role=None, memory_id=None, dimensions=8192, expires_at=None, request_id=None, principal=None):
        from palimpsest.holographic import atomic, bind
        import uuid
        validate_string(request_id, "request_id", allow_none=True)
        payload = {"subject": subject, "relation": relation, "value": value,
                   "role": role, "memory_id": memory_id, "dimensions": dimensions,
                   "expires_at": expires_at, "namespace": self.namespace,
                   "workspace": self.workspace,
                   "actor": [getattr(principal, key, None) for key in ("agent", "deployment", "workspace")]}
        validate_string(subject, "subject")
        validate_string(relation, "relation")
        validate_string(value, "value")
        s = atomic(f"index-subject:{subject}", dimensions)
        r = atomic(f"index-relation:{relation}", dimensions)
        v = atomic(f"index-value:{value}", dimensions)
        vec = bind(bind(s, r), v)
        if role is not None:
            validate_string(role, "role")
            r_atom = atomic(f"index-role:{role}", dimensions)
            vec = bind(vec, r_atom)
        vector_hex = f"{vec:0{dimensions // 4}x}"
        proj_id = f"bsc_assoc_{uuid.uuid4().hex}"

        with self._connection(write=True) as db:
            idem = self._check_idempotency(db, "bsc_put_association", payload, request_id)
            if isinstance(idem, dict):
                return idem
            db.execute(
                "INSERT INTO bsc_projections (id, namespace, workspace, version, kind, dimensions, vector_hex, subject, relation, value, role, memory_id, status, expires_at) VALUES (?, ?, ?, 1, 'association', ?, ?, ?, ?, ?, ?, ?, 'active', ?)",
                (proj_id, self.namespace, self.workspace, dimensions, vector_hex, subject, relation, value, role, memory_id, expires_at)
            )
            from .bsc_source_binding import capture
            capture(self, db, proj_id, memory_id)
            result = {
                "id": proj_id,
                "namespace": self.namespace,
                "workspace": self.workspace,
                "version": 1,
                "kind": 'association',
                "dimensions": dimensions,
                "vector_hex": vector_hex,
                "subject": subject,
                "relation": relation,
                "value": value,
                "role": role,
                "memory_id": memory_id,
                "status": 'active',
                "expires_at": expires_at,
            }
            self._save_idempotent_result(db, request_id, "bsc_put_association", idem, result)
            return result

    def bsc_put_sequence(self, items, memory_id=None, dimensions=8192, expires_at=None, request_id=None, principal=None):
        from palimpsest.holographic import encode_sequence
        import uuid, json
        validate_string(request_id, "request_id", allow_none=True)
        payload = {"items": items, "memory_id": memory_id, "dimensions": dimensions,
                   "expires_at": expires_at, "namespace": self.namespace,
                   "workspace": self.workspace,
                   "actor": [getattr(principal, key, None) for key in ("agent", "deployment", "workspace")]}
        if not items or not isinstance(items, list):
            raise ValueError("items must be a non-empty list of strings")
        for item in items:
            validate_string(str(item), "sequence item")
        vec = encode_sequence(items, dimensions=dimensions)
        vector_hex = f"{vec:0{dimensions // 4}x}"
        proj_id = f"bsc_seq_{uuid.uuid4().hex}"
        seq_json = json.dumps(items)

        with self._connection(write=True) as db:
            idem = self._check_idempotency(db, "bsc_put_sequence", payload, request_id)
            if isinstance(idem, dict):
                return idem
            db.execute(
                "INSERT INTO bsc_projections (id, namespace, workspace, version, kind, dimensions, vector_hex, sequence_json, memory_id, status, expires_at) VALUES (?, ?, ?, 1, 'sequence', ?, ?, ?, ?, 'active', ?)",
                (proj_id, self.namespace, self.workspace, dimensions, vector_hex, seq_json, memory_id, expires_at)
            )
            from .bsc_source_binding import capture
            capture(self, db, proj_id, memory_id)
            result = {
                "id": proj_id,
                "namespace": self.namespace,
                "workspace": self.workspace,
                "version": 1,
                "kind": 'sequence',
                "dimensions": dimensions,
                "vector_hex": vector_hex,
                "sequence_json": seq_json,
                "items": items,
                "memory_id": memory_id,
                "status": 'active',
                "expires_at": expires_at,
            }

            self._save_idempotent_result(db, request_id, "bsc_put_sequence", idem, result)
            return result

    def _bsc_source_admitted(self, db, memory_id, principal=None, projection_id=None):
        """Admit a linked source in the projection read's SQLite snapshot.

        Standalone synthetic projections have no memory authority. A link may
        only narrow eligibility, never bypass ordinary source read policy.
        """
        if memory_id is None:
            return True
        scope, scope_params = self._candidate_scope_sql(principal)
        temporal = self._temporal_eligibility_sql()
        policy = ' AND '.join(expression for _, expression in
                              self._candidate_policy_stages(self._candidate_state_sql(), temporal))
        now = self._now(db)
        row = db.execute(
            f"SELECT m.* FROM memories m WHERE m.id=? AND {scope} AND {policy}",
            (memory_id, *scope_params, now, now, now, 0),
        ).fetchone()
        from .bsc_source_binding import matches
        return row is not None and support_decision(
            dict(row), threshold=self.support_threshold,
            threshold_version=self.threshold_version, applicable_revision=True,
        ).supported and matches(self, db, projection_id, row)

    def bsc_query_association(self, subject, relation, candidates, role=None, dimensions=8192, principal=None):
        from palimpsest.holographic import atomic, bind, similarity
        validate_string(subject, "subject")
        validate_string(relation, "relation")
        if not candidates or not isinstance(candidates, list):
            raise ValueError("candidates must be a non-empty list of strings")

        s = atomic(f"index-subject:{subject}", dimensions)
        r = atomic(f"index-relation:{relation}", dimensions)
        sr = bind(s, r)
        if role is not None:
            validate_string(role, "role")
            sr = bind(sr, atomic(f"index-role:{role}", dimensions))

        with self._connection() as db:
            rows = db.execute(
                "SELECT id, vector_hex, value, memory_id FROM bsc_projections WHERE namespace = ? AND workspace = ? AND status = 'active' AND kind = 'association' AND subject = ? AND relation = ? AND role IS ? AND dimensions = ? AND (expires_at IS NULL OR expires_at > strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))",
                (self.namespace, self.workspace, subject, relation, role, dimensions)
            ).fetchall()
            rows = [row for row in rows
                    if self._bsc_source_admitted(db, row["memory_id"], principal, row["id"])]

        results = []
        if rows:
            for row in rows:
                bound = int(row["vector_hex"], 16)
                recovered = bind(bound, sr)
                for c in candidates:
                    v_c = atomic(f"index-value:{c}", dimensions)
                    score = similarity(recovered, v_c, dimensions)
                    results.append((c, score, row["memory_id"], row["id"]))

        cand_scores = {}
        # Scoring is an extension boundary: a synchronous callback can mutate
        # source state and end the request snapshot. Re-admit before publishing.
        with self._connection() as db:
            for c, score, memory_id, projection_id in results:
                if self._bsc_source_admitted(db, memory_id, principal, projection_id):
                    cand_scores[c] = max(cand_scores.get(c, -1.0), score)
        return sorted(cand_scores.items(), key=lambda x: -x[1])

    def bsc_query_sequence(self, sequence, dimensions=8192, principal=None):
        from palimpsest.holographic import encode_sequence, similarity
        import json
        if not sequence or not isinstance(sequence, list):
            raise ValueError("sequence must be a non-empty list of strings")
        query_vec = encode_sequence(sequence, dimensions=dimensions)

        with self._connection() as db:
            rows = db.execute(
                "SELECT id, vector_hex, sequence_json, memory_id, created_at FROM bsc_projections WHERE namespace = ? AND workspace = ? AND status = 'active' AND kind = 'sequence' AND dimensions = ? AND (expires_at IS NULL OR expires_at > strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))",
                (self.namespace, self.workspace, dimensions)
            ).fetchall()
            rows = [row for row in rows
                    if self._bsc_source_admitted(db, row["memory_id"], principal, row["id"])]

        results = []
        for row in rows:
            proj_vec = int(row["vector_hex"], 16)
            score = similarity(query_vec, proj_vec, dimensions)
            results.append({
                "id": row["id"],
                "score": score,
                "items": json.loads(row["sequence_json"]),
                "memory_id": row["memory_id"],
                "created_at": row["created_at"],
            })
        with self._connection() as db:
            results = [result for result in results
                       if self._bsc_source_admitted(db, result["memory_id"], principal, result["id"])]
        return sorted(results, key=lambda x: -x["score"])

    def bsc_invalidate_projection(self, projection_id=None, memory_id=None, document_name=None, request_id=None, principal=None):
        validate_string(request_id, "request_id", allow_none=True)
        payload = {"projection_id": projection_id, "memory_id": memory_id,
                   "document_name": document_name, "namespace": self.namespace,
                   "workspace": self.workspace,
                   "actor": [getattr(principal, key, None) for key in ("agent", "deployment", "workspace")]}
        with self._connection(write=True) as db:
            idem = self._check_idempotency(db, "bsc_invalidate_projection", payload, request_id)
            if isinstance(idem, dict):
                return idem
            count = 0
            if projection_id:
                res = db.execute(
                    "UPDATE bsc_projections SET status = 'invalidated', updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now') WHERE namespace = ? AND workspace = ? AND id = ? AND status = 'active'",
                    (self.namespace, self.workspace, projection_id)
                )
                count += res.rowcount
            if memory_id:
                res = db.execute(
                    "UPDATE bsc_projections SET status = 'invalidated', updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now') WHERE namespace = ? AND workspace = ? AND memory_id = ? AND status = 'active'",
                    (self.namespace, self.workspace, memory_id)
                )
                count += res.rowcount
            if document_name:
                res = db.execute(
                    "UPDATE bsc_projections SET status = 'invalidated', updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now') WHERE namespace = ? AND workspace = ? AND document_name = ? AND status = 'active'",
                    (self.namespace, self.workspace, document_name)
                )
                count += res.rowcount
            result = {"invalidated_count": count}
            self._save_idempotent_result(db, request_id, "bsc_invalidate_projection", idem, result)
            return result

    def bsc_recover_projections(self, projection_id=None, memory_id=None, request_id=None, principal=None):
        validate_string(request_id, "request_id", allow_none=True)
        payload = {"projection_id": projection_id, "memory_id": memory_id,
                   "namespace": self.namespace, "workspace": self.workspace,
                   "actor": [getattr(principal, key, None) for key in ("agent", "deployment", "workspace")]}
        with self._connection(write=True) as db:
            idem = self._check_idempotency(db, "bsc_recover_projections", payload, request_id)
            if isinstance(idem, dict):
                return idem
            count = 0
            if projection_id:
                res = db.execute(
                    "UPDATE bsc_projections SET status = 'active', updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now') WHERE namespace = ? AND workspace = ? AND id = ? AND status = 'invalidated'",
                    (self.namespace, self.workspace, projection_id)
                )
                count += res.rowcount
            if memory_id:
                res = db.execute(
                    "UPDATE bsc_projections SET status = 'active', updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now') WHERE namespace = ? AND workspace = ? AND memory_id = ? AND status = 'invalidated'",
                    (self.namespace, self.workspace, memory_id)
                )
                count += res.rowcount
            result = {"recovered_count": count}
            self._save_idempotent_result(db, request_id, "bsc_recover_projections", idem, result)
            return result

    def bsc_purge_expired(self, request_id=None, principal=None):
        from palimpsest.bsc_source_binding import purge_expired
        validate_string(request_id, "request_id", allow_none=True)
        payload = {"namespace": self.namespace, "workspace": self.workspace,
                   "actor": [getattr(principal, key, None) for key in ("agent", "deployment", "workspace")]}
        with self._connection(write=True) as db:
            idem = self._check_idempotency(db, "bsc_purge_expired", payload, request_id)
            if isinstance(idem, dict):
                return idem
            count = purge_expired(self, db)
            result = {"purged_count": count}
            self._save_idempotent_result(db, request_id, "bsc_purge_expired", idem, result)
            return result


    def bsc_rebuild_projections(self, scope=None, request_id=None, principal=None):
        from palimpsest.holographic import encode_text
        validate_string(request_id, "request_id", allow_none=True)
        validate_string(scope, "scope", allow_none=True)
        # The compatibility scope hint never selects authority: maintenance
        # remains bound to this Store's namespace/workspace. Bind its exact
        # value to the receipt so a changed request cannot reuse an old key.
        payload = {"scope": scope, "namespace": self.namespace, "workspace": self.workspace,
                   "actor": [getattr(principal, key, None) for key in ("agent", "deployment", "workspace")]}
        rebuilt = 0
        expected = []
        with self._connection(write=True) as db:
            idem = self._check_idempotency(db, "bsc_rebuild_projections", payload, request_id)
            if isinstance(idem, dict):
                return idem
            # Purge and document materialization must either commit together
            # or leave every prior projection intact on any rebuild failure.
            from palimpsest.bsc_source_binding import purge_expired
            purge_expired(self, db)
            active_mems = db.execute(
                "SELECT id, content FROM memories WHERE namespace = ? AND workspace = ? AND status = 'active'",
                (self.namespace, self.workspace)
            ).fetchall()
            for mem in active_mems:
                vec = encode_text(mem["content"])
                vec_hex = f"{vec:0{8192 // 4}x}"
                existing = db.execute(
                    "SELECT id FROM bsc_projections WHERE namespace = ? AND workspace = ? AND memory_id = ? AND kind = 'document' AND version = 1 AND dimensions = 8192 ORDER BY id LIMIT 1",
                    (self.namespace, self.workspace, mem["id"])
                ).fetchone()
                if existing:
                    proj_id = existing["id"]
                    db.execute(
                        "UPDATE bsc_projections SET vector_hex = ?, status = 'active', updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now') WHERE id = ?",
                        (vec_hex, existing["id"])
                    )
                else:
                    import uuid
                    proj_id = f"bsc_mem_{uuid.uuid4().hex}"
                    db.execute(
                        "INSERT INTO bsc_projections (id, namespace, workspace, version, kind, dimensions, vector_hex, memory_id, status) VALUES (?, ?, ?, 1, 'document', 8192, ?, ?, 'active')",
                        (proj_id, self.namespace, self.workspace, vec_hex, mem["id"])
                    )
                expected.append((proj_id, mem["id"], vec_hex))
                rebuilt += 1
            # Validate the entire final batch, not only each earlier INSERT:
            # later triggers must not invalidate an acknowledged document.
            for projection_id, memory_id, vector_hex in expected:
                retained = db.execute(
                    "SELECT 1 FROM bsc_projections WHERE id=? AND namespace=? AND workspace=? AND memory_id=? AND kind='document' AND version=1 AND dimensions=8192 AND vector_hex=? AND status='active' AND (expires_at IS NULL OR expires_at > strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))",
                    (projection_id, self.namespace, self.workspace, memory_id, vector_hex),
                ).fetchone()
                if retained is None:
                    raise ValueError("BSC document rebuild not retained")
            result = {"rebuilt_count": rebuilt, "active_count": len(active_mems)}
            self._save_idempotent_result(db, request_id, "bsc_rebuild_projections", idem, result)
            return result
