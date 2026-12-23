"""Versioned schema for retained, metadata-only code index snapshots."""
import hashlib
import json
import sqlite3

from palimpsest.domains.storage.schema import SchemaCompatibilityError
from palimpsest.domains.storage.schema import validate as validate_core

MIGRATION = "repository-index-history-v1"
READER_VERSION = 1
WRITER_VERSION = 1
SNAPSHOTS = "index_history_snapshots"
FILES = "index_history_files"
SYMBOLS = "index_history_symbols"
EDGES = "index_history_edges"

DDL = {
    SNAPSHOTS: f'''CREATE TABLE {SNAPSHOTS} (
        snapshot_id TEXT PRIMARY KEY, repository_id INTEGER NOT NULL,
        repository_identity TEXT NOT NULL, namespace TEXT NOT NULL, workspace TEXT NOT NULL,
        owner_agent TEXT, owner_deployment TEXT, revision TEXT NOT NULL, branch TEXT NOT NULL,
        manifest_state TEXT NOT NULL CHECK(manifest_state IN ('complete','unavailable_limit')),
        manifest_sha256 TEXT, file_count INTEGER NOT NULL, symbol_count INTEGER NOT NULL,
        edge_count INTEGER NOT NULL, record_count INTEGER NOT NULL, manifest_bytes INTEGER NOT NULL,
        content_state TEXT NOT NULL CHECK(content_state='metadata_only'), coverage_json TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')))''',
    FILES: f'''CREATE TABLE {FILES} (
        snapshot_id TEXT NOT NULL, path TEXT NOT NULL, content_sha256 TEXT NOT NULL,
        language TEXT, size INTEGER NOT NULL, PRIMARY KEY(snapshot_id,path))''',
    SYMBOLS: f'''CREATE TABLE {SYMBOLS} (
        snapshot_id TEXT NOT NULL, symbol_key TEXT NOT NULL, path TEXT NOT NULL,
        name TEXT NOT NULL, qualified_name TEXT NOT NULL, kind TEXT NOT NULL,
        line_start INTEGER NOT NULL, line_end INTEGER NOT NULL, signature_sha256 TEXT,
        PRIMARY KEY(snapshot_id,symbol_key))''',
    EDGES: f'''CREATE TABLE {EDGES} (
        snapshot_id TEXT NOT NULL, edge_key TEXT NOT NULL, source_path TEXT NOT NULL,
        source_name TEXT, source_kind TEXT, relation TEXT NOT NULL, target_name TEXT NOT NULL,
        target_path TEXT, target_qualified_name TEXT, target_kind TEXT,
        resolution TEXT NOT NULL, line INTEGER NOT NULL,
        PRIMARY KEY(snapshot_id,edge_key))''',
    "index_history_snapshots_scope": f'''CREATE INDEX index_history_snapshots_scope
        ON {SNAPSHOTS}(repository_id,namespace,workspace,created_at,snapshot_id)''',
    "index_history_immutable_snapshots": f'''CREATE TRIGGER index_history_immutable_snapshots
        BEFORE UPDATE ON {SNAPSHOTS} BEGIN SELECT RAISE(ABORT,'index history is immutable'); END''',
    "index_history_immutable_files": f'''CREATE TRIGGER index_history_immutable_files
        BEFORE UPDATE ON {FILES} BEGIN SELECT RAISE(ABORT,'index history is immutable'); END''',
    "index_history_immutable_symbols": f'''CREATE TRIGGER index_history_immutable_symbols
        BEFORE UPDATE ON {SYMBOLS} BEGIN SELECT RAISE(ABORT,'index history is immutable'); END''',
    "index_history_immutable_edges": f'''CREATE TRIGGER index_history_immutable_edges
        BEFORE UPDATE ON {EDGES} BEGIN SELECT RAISE(ABORT,'index history is immutable'); END''',
}


class HistorySchemaError(SchemaCompatibilityError):
    pass


def _normal(sql):
    return " ".join(sql.split())


def _digest(value):
    return hashlib.sha256(json.dumps(value, separators=(",", ":"), ensure_ascii=True).encode()).hexdigest()


EXPECTED = sorted([["table", name, name, _normal(sql)] for name, sql in DDL.items()
                   if name in {SNAPSHOTS, FILES, SYMBOLS, EDGES}]
                  + [["index", "index_history_snapshots_scope", SNAPSHOTS,
                      _normal(DDL["index_history_snapshots_scope"])] ]
                  + [["trigger", name, table, _normal(sql)] for name, sql, table in (
                      ("index_history_immutable_snapshots", DDL["index_history_immutable_snapshots"], SNAPSHOTS),
                      ("index_history_immutable_files", DDL["index_history_immutable_files"], FILES),
                      ("index_history_immutable_symbols", DDL["index_history_immutable_symbols"], SYMBOLS),
                      ("index_history_immutable_edges", DDL["index_history_immutable_edges"], EDGES))],
                  key=lambda row: row[1])
FINGERPRINT = _digest(EXPECTED)
EMPTY = _digest([])


def validate_layout(db, *, reader_version=READER_VERSION, writer_version=WRITER_VERSION):
    try:
        if reader_version != READER_VERSION or writer_version != WRITER_VERSION or not db.in_transaction:
            raise HistorySchemaError("repository index history schema is incompatible")
        objects = [[row[0], row[1], row[2], _normal(row[3])] for row in db.execute(
            "SELECT type,name,tbl_name,sql FROM sqlite_master WHERE sql IS NOT NULL "
            "AND (name LIKE 'index_history_%') ORDER BY name")]
        if objects != EXPECTED:
            raise HistorySchemaError("repository index history schema is incompatible")
        return FINGERPRINT
    except sqlite3.Error as exc:
        raise HistorySchemaError("repository index history schema is incompatible") from exc


def validate(db, *, reader_version=READER_VERSION, writer_version=WRITER_VERSION):
    validate_core(db)
    fingerprint = validate_layout(
        db, reader_version=reader_version, writer_version=writer_version
    )
    from palimpsest.extension_migrations import validate
    validate(db)
    return fingerprint


def preflight(db, *, allow_absent):
    validate_core(db)
    try:
        objects = db.execute("SELECT name FROM sqlite_master WHERE sql IS NOT NULL AND name LIKE 'index_history_%'").fetchall()
        has_ledger = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='service_schema_checkpoints'").fetchone()
        history_rows = (db.execute("SELECT count(*) FROM service_schema_checkpoints WHERE extension=? AND migration_id=?", ("repository-index-history", MIGRATION)).fetchone()[0]
                        if has_ledger else 0)
        if not objects:
            if allow_absent and history_rows == 0:
                return False
            raise HistorySchemaError("repository index history schema is incompatible")
        validate(db)
        return True
    except sqlite3.Error as exc:
        raise HistorySchemaError("repository index history schema is incompatible") from exc


def initialize(store):
    with store.transaction() as db:
        initialize_db(db, store)


def initialize_db(db, store):
    """Install the versioned extension only inside an explicit index writer UoW."""
    validate_core(db)
    ledger = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='service_schema_checkpoints'").fetchone()
    # The low-level CodeIndex remains usable by legacy library clients that
    # never constructed Service. Those clients have no versioned ledger and
    # therefore do not gain history capture.
    if not ledger:
        return False
    exists = db.execute("SELECT 1 FROM sqlite_master WHERE name LIKE 'index_history_%' LIMIT 1").fetchone()
    if exists:
        validate(db)
        return
    identity = validate_core(db)["database_id"]
    for _name, sql in DDL.items():
        db.execute(sql)
    for phase in ("pre", "post"):
        db.execute("INSERT INTO service_schema_checkpoints VALUES(?,?,?,?,?,?,?,?,?)",
                   ("repository-index-history", MIGRATION, phase, "complete", READER_VERSION,
                    WRITER_VERSION, identity, EMPTY, FINGERPRINT))
    validate(db)
