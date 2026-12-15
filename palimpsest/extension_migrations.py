"""Atomic Service extension bootstrap/checkpoints, not a legacy data converter.

The static manifest is pinned to reviewed source, never derived from the database
being admitted. Existing exact extension layouts are compatible: checkpoint-only
adoption never calls improvements' historical evidence-normalization migration.
Core Store checkpoints and their version policy are deliberately unchanged.
"""
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import sqlite3

from .schema import SchemaCompatibilityError, validate as validate_core
from .entity_identity import SCHEMA_OBJECTS as ENTITY_IDENTITY_OBJECTS
from .security import PROTECTED_REVIEW_GRANTS_CANONICAL_SQL

MIGRATION = 'service-extensions-v1'
READER_VERSION = 1
WRITER_VERSION = 1
EXTENSIONS = ('security', 'improvements', 'research', 'code')
_MANIFEST = json.loads((Path(__file__).parent / 'data' / 'service-extensions-v1.json').read_text())['extensions']
TABLE = 'service_schema_checkpoints'
TABLE_SQL = '''CREATE TABLE service_schema_checkpoints (
    extension TEXT NOT NULL, migration_id TEXT NOT NULL, phase TEXT NOT NULL,
    state TEXT NOT NULL, reader_version INTEGER NOT NULL, writer_version INTEGER NOT NULL,
    database_id TEXT NOT NULL, precondition TEXT NOT NULL, postcondition TEXT NOT NULL,
    PRIMARY KEY(extension,migration_id,phase)
)'''
TRIGGERS = {
    'service_schema_no_update': '''CREATE TRIGGER service_schema_no_update
        BEFORE UPDATE ON service_schema_checkpoints BEGIN
        SELECT RAISE(ABORT, 'extension checkpoints are immutable'); END''',
    'service_schema_no_delete': '''CREATE TRIGGER service_schema_no_delete
        BEFORE DELETE ON service_schema_checkpoints BEGIN
        SELECT RAISE(ABORT, 'extension checkpoints are immutable'); END''',
    'service_schema_no_replace': '''CREATE TRIGGER service_schema_no_replace
        BEFORE INSERT ON service_schema_checkpoints WHEN EXISTS (
            SELECT 1 FROM service_schema_checkpoints WHERE extension=NEW.extension
            AND migration_id=NEW.migration_id AND phase=NEW.phase)
        BEGIN SELECT RAISE(ABORT, 'extension checkpoints are immutable'); END''',
}


class ExtensionCompatibilityError(SchemaCompatibilityError):
    """Fixed content-free refusal; no user data or observed DDL in errors."""


def _refuse():
    raise ExtensionCompatibilityError(
        'unsafe or incompatible Service extension schema; separately authorized migration or isolated restore required')


def _normal(sql):
    return ' '.join(sql.split())


def _digest(rows):
    return hashlib.sha256(json.dumps(rows, separators=(',', ':'), ensure_ascii=True).encode()).hexdigest()


EMPTY = _digest([])
# Pagination owns optional invalidation triggers on security tables. Only these
# exact definitions may coexist; they are not security schema migrations.
OPTIONAL_OBJECTS = {
    f'search_page_{table}_{event.lower()}':
        f'CREATE TRIGGER search_page_{table}_{event.lower()} AFTER {event} ON {table} BEGIN UPDATE search_page_state SET epoch=epoch+1 WHERE singleton=1; END'
    for table in ('principals', 'credentials', 'principal_workspaces')
    for event in ('INSERT', 'UPDATE', 'DELETE')
}
BSC_PROJECTION_OBJECTS = {
    'bsc_projections': ('table', 'bsc_projections', "CREATE TABLE bsc_projections ( id TEXT PRIMARY KEY, namespace TEXT NOT NULL, workspace TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1, kind TEXT NOT NULL, dimensions INTEGER NOT NULL DEFAULT 8192, vector_hex TEXT NOT NULL, subject TEXT, relation TEXT, value TEXT, role TEXT, sequence_json TEXT, memory_id TEXT, document_name TEXT, status TEXT NOT NULL DEFAULT 'active', expires_at TEXT, created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')), updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')), CHECK(status IN ('active', 'invalidated', 'expired')), CHECK(kind IN ('association', 'sequence', 'document')) )"),
    'bsc_proj_scope_status': ('index', 'bsc_projections', 'CREATE INDEX bsc_proj_scope_status ON bsc_projections(namespace, workspace, status, kind)'),
    'bsc_proj_memory': ('index', 'bsc_projections', 'CREATE INDEX bsc_proj_memory ON bsc_projections(memory_id)'),
    'bsc_proj_subj_rel': ('index', 'bsc_projections', 'CREATE INDEX bsc_proj_subj_rel ON bsc_projections(namespace, workspace, subject, relation)'),
}
OPTIONAL_SCHEMA_OBJECTS = {
    **{name: (kind, table, sql)
       for name, (kind, table, sql) in ENTITY_IDENTITY_OBJECTS.items()},
    **BSC_PROJECTION_OBJECTS,
    # Created only by an opt-in protected-review Service, never by legacy
    # startup; when present its exact definition is validated like the other
    # optional extension objects.
    'protected_review_grants': ('table', 'protected_review_grants',
                                _normal(PROTECTED_REVIEW_GRANTS_CANONICAL_SQL)),
}
EXPECTED = {name: [[kind, obj, table, _normal(sql)] for kind, obj, table, sql in rows]
            for name, rows in _MANIFEST.items()}
FINGERPRINTS = {name: _digest(rows) for name, rows in EXPECTED.items()}


def _inspect(db):
    """Reject every partial/changed layout before invoking ANY initializer."""
    if not db.in_transaction:
        _refuse()
    objects = [tuple(row) for row in db.execute(
        'SELECT type,name,tbl_name,sql FROM sqlite_master WHERE sql IS NOT NULL ORDER BY name')]
    states = {}
    all_names = {obj for rows in EXPECTED.values() for _, obj, _, _ in rows}
    all_tables = {obj for rows in EXPECTED.values() for kind, obj, _, _ in rows if kind == 'table'}
    for kind, obj, table, sql in objects:
        if obj in OPTIONAL_OBJECTS:
            if kind != 'trigger' or _normal(sql) != _normal(OPTIONAL_OBJECTS[obj]):
                _refuse()
            continue
        if obj in OPTIONAL_SCHEMA_OBJECTS:
            expected_kind, expected_table, expected_sql = OPTIONAL_SCHEMA_OBJECTS[obj]
            if (kind != expected_kind or table != expected_table
                    or _normal(sql) != _normal(expected_sql)):
                _refuse()
            continue
        if (table in all_tables and obj not in all_names
                or obj.lower().startswith(('security_schema_', 'improvements_schema_', 'research_schema_', 'code_'))
                and obj not in all_names):
            _refuse()
    for name, expected in EXPECTED.items():
        names = {row[1] for row in expected}
        actual = [[kind, obj, table, _normal(sql)] for kind, obj, table, sql in objects
                  if obj.lower() in names]
        if actual and actual != expected:
            _refuse()
        states[name] = FINGERPRINTS[name] if actual else EMPTY
    ledger = {obj: sql for _, obj, _, sql in objects if obj.lower().startswith('service_schema_')}
    if ledger:
        if set(ledger) != {TABLE} | set(TRIGGERS):
            _refuse()
        for obj, sql in dict(TRIGGERS, **{TABLE: TABLE_SQL}).items():
            if _normal(ledger[obj]) != _normal(sql):
                _refuse()
    return states, bool(ledger)


def _history_fingerprint(db):
    """Validate the optional history extension as a complete paired migration."""
    has_ledger = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='service_schema_checkpoints'"
    ).fetchone()
    has_objects = bool(db.execute(
        "SELECT 1 FROM sqlite_master WHERE name LIKE 'index_history_%' LIMIT 1"
    ).fetchone())
    if not has_ledger:
        if has_objects:
            _refuse()
        return None
    rows = db.execute(
        "SELECT extension,migration_id,phase,state,reader_version,writer_version,database_id,precondition,postcondition "
        "FROM service_schema_checkpoints WHERE extension='repository-index-history' "
        "ORDER BY phase"
    ).fetchall()
    if has_objects != bool(rows) or rows and len(rows) != 2:
        _refuse()
    if not rows:
        return None
    from .repository_history_migration import (
        EMPTY as HISTORY_EMPTY,
        FINGERPRINT as HISTORY_FINGERPRINT,
        READER_VERSION as HISTORY_READER_VERSION,
        WRITER_VERSION as HISTORY_WRITER_VERSION,
        validate_layout as validate_history_layout,
    )
    identity = validate_core(db)["database_id"]
    expected = [
        ("repository-index-history", "repository-index-history-v1", phase, "complete",
         HISTORY_READER_VERSION, HISTORY_WRITER_VERSION, identity, HISTORY_EMPTY,
         HISTORY_FINGERPRINT)
        for phase in ("post", "pre")
    ]
    if [tuple(row) for row in rows] != expected:
        _refuse()
    validate_history_layout(db)
    return HISTORY_FINGERPRINT


def _validate_rows(db, states, identity, history_fingerprint=None):
    rows = [tuple(row) for row in db.execute(
        'SELECT extension,migration_id,phase,state,reader_version,writer_version,database_id,precondition,postcondition '
        'FROM service_schema_checkpoints ORDER BY extension,phase')]
    base_count = len(EXTENSIONS) * 2
    history = [row for row in rows if row[0] == 'repository-index-history']
    if len(rows) != base_count + (2 if history_fingerprint is not None else 0):
        _refuse()
    if history_fingerprint is not None:
        expected_history = [
            ('repository-index-history', 'repository-index-history-v1', phase,
             'complete', 1, 1, identity,
             _digest([]), history_fingerprint)
            for phase in ('post', 'pre')
        ]
        if history != expected_history:
            _refuse()
    elif history:
        _refuse()
    for name in sorted(EXTENSIONS):
        pair = [row for row in rows if row[0] == name]
        if len(pair) != 2 or pair[0][7] not in (EMPTY, FINGERPRINTS[name]):
            _refuse()
        expected = [(name, MIGRATION, phase, 'complete', READER_VERSION, WRITER_VERSION,
                     identity, pair[0][7], FINGERPRINTS[name]) for phase in ('post', 'pre')]
        if pair != expected or states[name] != FINGERPRINTS[name]:
            _refuse()


def validate(db, *, reader_version=READER_VERSION, writer_version=WRITER_VERSION):
    """Read-only admission for retained Services; no repair or data access."""
    try:
        core = validate_core(db)
        history_fingerprint = _history_fingerprint(db)
        states, ledger = _inspect(db)
        if reader_version != READER_VERSION or writer_version != WRITER_VERSION or not ledger:
            _refuse()
        _validate_rows(db, states, core['database_id'], history_fingerprint)
        return states
    except sqlite3.Error:
        _refuse()


def _checkpoint(db, name, phase, identity, precondition):
    db.execute('INSERT INTO service_schema_checkpoints VALUES(?,?,?,?,?,?,?,?,?)',
               (name, MIGRATION, phase, 'complete', READER_VERSION, WRITER_VERSION,
                identity, precondition, FINGERPRINTS[name]))


class _Initialization:
    def __init__(self, db, states, identity, current):
        self.db, self.states, self.identity, self.current = db, states, identity, current

    def run(self, name, factory):
        if name not in EXTENSIONS:
            _refuse()
        if not self.current:
            _checkpoint(self.db, name, 'pre', self.identity, self.states[name])
        result = factory(self.states[name] == FINGERPRINTS[name])
        states, _ = _inspect(self.db)
        if states[name] != FINGERPRINTS[name]:
            _refuse()
        if not self.current:
            _checkpoint(self.db, name, 'post', self.identity, self.states[name])
        return result


@contextmanager
def initialize(store):
    """One writer for ALL four initializers and all pre/post checkpoint rows.

    Absent extensions bootstrap; exact existing schemas get metadata only.
    Partial/historical/unknown schemas refuse rather than run ALTER/backfill.
    Nested Service construction joins the caller transaction/savepoint.
    """
    try:
        with store.transaction() as db:
            core = validate_core(db)
            history_fingerprint = _history_fingerprint(db)
            states, current = _inspect(db)
            if current:
                _validate_rows(db, states, core['database_id'], history_fingerprint)
            else:
                db.execute(TABLE_SQL)
                for sql in TRIGGERS.values():
                    db.execute(sql)
            yield _Initialization(db, states, core['database_id'], current)
            validate(db)
    except sqlite3.Error:
        _refuse()


def existing_improvements(store):
    # __init__ unconditionally calls _migrate and rewrites evidence chains even
    # when no DDL is needed. Exact prior layouts must not normalize old data.
    from .improvements import MemoryImprovements
    result = MemoryImprovements.__new__(MemoryImprovements)
    result.store = store
    return result


def code_index(store):
    # CodeIndex itself uses Store-owned read/write units; no private subclass
    # is needed to make startup and direct calls share transaction semantics.
    from .code_index import CodeIndex
    return CodeIndex(store)
