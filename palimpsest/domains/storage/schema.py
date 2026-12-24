"""Fail-closed core Store schema admission; no implicit legacy data migration.

The fingerprint covers Store-owned DDL, including #32 fences and the four
Store initializers. Service extension schemas have separate owners/contracts.
All functions require the caller's SQLite transaction (IMMEDIATE for changes).
"""
import hashlib
import json
import sqlite3

MIGRATION = 'store-startup-v2-vector-binding'
READER_VERSION = 2
WRITER_VERSION = 2
CHECKPOINTS = 'store_schema_checkpoints'
KNOWLEDGE_MIGRATION = 'knowledge-access-v1'
BASELINE = 'fde0b04ea61a51002a56de692ac7518dbcbb25d39e119d9c9a30d17f9ecc744e'
# Pinned historical core layouts that legacy_migration may reconstruct into
# BASELINE within one transaction. Each hash is the exact observed Store-owned DDL
# digest of ONE reviewed predecessor layout; it is only ever a checkpoint
# precondition, never an admissible current schema.
LEGACY_PRECONDITIONS = frozenset({
    # store-legacy-v2-reconstruction-v1: schema_version 2 layout last written by 5c1cd794
    'e7d56b372d005a6b1b30df2acad79d35091d9f84765a8bb72b201587fdbf39a7',
})
CORE_OBJECTS = frozenset('''
audit_chain audit_chain_no_delete audit_chain_no_update audit_events
audit_events_no_delete audit_events_no_update audit_scope backup_metadata canaries
capture_consent_events capture_consent_no_delete capture_consent_no_replace
capture_consent_no_update chain_idx citations conflict_events conflict_events_no_delete
conflict_events_no_update conflict_events_pair correction_events correction_events_new
correction_events_no_delete correction_events_no_update correction_events_old documents
embeddings entities episodes fact_rehearsal fact_rehearsal_events fact_trust
fact_trust_events forget_cleanup_jobs forget_cleanup_pending forget_events
forget_events_no_delete forget_events_no_update fre_fact fte_fact me_entity memories
memory_entities memory_fts memory_fts_config memory_fts_content memory_fts_data
memory_fts_docsize memory_fts_idx memory_insert memory_type_idx promotion_events
promotion_events_no_delete promotion_events_no_replace promotion_events_no_update
requests retention retention_receipts retention_receipts_no_delete
retention_receipts_no_update retrieval_log rl_fact schema_meta scope_status
semantic_candidates semantic_candidates_memory semantic_candidates_scope_status
source_turn_receipts source_turn_receipts_no_delete source_turn_receipts_no_replace
source_turn_receipts_no_update source_turn_scope source_turns source_turns_no_delete
source_turns_no_replace source_turns_no_update stale_revalidation_events
stale_revalidation_fact stale_revalidation_no_delete stale_revalidation_no_update
stale_revalidation_request vector_materializations vector_retention_delete vector_retention_insert
vector_retention_update vector_source_delete vector_source_id_change
vector_source_insert vector_source_update working_memory working_memory_session
'''.split())

TABLE_SQL = '''CREATE TABLE store_schema_checkpoints (
    migration_id TEXT NOT NULL, phase TEXT NOT NULL,
    state TEXT NOT NULL, reader_version INTEGER NOT NULL,
    writer_version INTEGER NOT NULL, database_id TEXT NOT NULL,
    precondition TEXT NOT NULL, postcondition TEXT NOT NULL,
    PRIMARY KEY(migration_id,phase)
)'''
TRIGGERS = {
    'store_schema_no_update': '''CREATE TRIGGER store_schema_no_update
        BEFORE UPDATE ON store_schema_checkpoints BEGIN
        SELECT RAISE(ABORT, 'schema checkpoints are immutable'); END''',
    'store_schema_no_delete': '''CREATE TRIGGER store_schema_no_delete
        BEFORE DELETE ON store_schema_checkpoints BEGIN
        SELECT RAISE(ABORT, 'schema checkpoints are immutable'); END''',
    'store_schema_no_replace': '''CREATE TRIGGER store_schema_no_replace
        BEFORE INSERT ON store_schema_checkpoints WHEN EXISTS (
            SELECT 1 FROM store_schema_checkpoints
            WHERE migration_id=NEW.migration_id AND phase=NEW.phase)
        BEGIN SELECT RAISE(ABORT, 'schema checkpoints are immutable'); END''',
}


class SchemaCompatibilityError(ValueError):
    """Fixed, content-free refusal before schema repair or service access."""


def _refuse():
    raise SchemaCompatibilityError(
        'unsafe or incompatible Store schema; separately authorized migration or isolated restore required')


def _normal(sql):
    return ' '.join(sql.split())


def _digest(value):
    return hashlib.sha256(json.dumps(value, separators=(',', ':'), ensure_ascii=True).encode()).hexdigest()


EMPTY = _digest([])
ACCEPTED_PRECONDITIONS = frozenset({EMPTY, BASELINE}) | LEGACY_PRECONDITIONS


def fingerprint(db):
    rows = [[t, n, table, _normal(sql)] for t, n, table, sql in db.execute(
        'SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY name')
        if n in CORE_OBJECTS and sql]
    if {row[1] for row in rows} != CORE_OBJECTS:
        _refuse()
    actual = _digest(rows)
    if actual != BASELINE:
        _refuse()
    return actual


def _identity(db):
    meta = dict(db.execute('SELECT key,value FROM schema_meta'))
    if (meta.get('schema_version') != '2'
            or meta.get('migration_id') != 'p2-operations-reliability-1'
            or meta.get('audit_chain_version') != 'audit-chain-v1'
            or not isinstance(meta.get('database_id'), str) or not meta['database_id']
            or not str(meta.get('vector_mutation_generation', '')).isascii()
            or not str(meta.get('vector_mutation_generation', '')).isdecimal()):
        _refuse()
    return meta['database_id']


def validate(db, *, reader_version=READER_VERSION, writer_version=WRITER_VERSION):
    """Read-only precondition in one snapshot; reject unknown/partial checkpoints."""
    try:
        if not db.in_transaction:
            _refuse()
        ident = _identity(db)
        fingerprint(db)
        # Resolve FTS before callers install SQL progress budgets. An interrupt
        # during xConnect otherwise surfaces as a vtable constructor failure.
        db.execute('SELECT rowid FROM memory_fts LIMIT 0')
        ledger_names = {r[0] for r in db.execute(
            "SELECT name FROM sqlite_master WHERE lower(name) GLOB 'store_schema_*'")}
        if ledger_names != set(TRIGGERS) | {CHECKPOINTS}:
            _refuse()
        for name, expected in dict(TRIGGERS, **{CHECKPOINTS: TABLE_SQL}).items():
            row = db.execute('SELECT sql FROM sqlite_master WHERE name=?', (name,)).fetchone()
            if row is None or not isinstance(row[0], str) or _normal(row[0]) != _normal(expected):
                _refuse()
        rows = [tuple(r) for r in db.execute(
            'SELECT migration_id,phase,state,reader_version,writer_version,database_id,precondition,postcondition '
            'FROM store_schema_checkpoints ORDER BY phase')]
        base_rows = [row for row in rows if row[0] == MIGRATION]
        feature_rows = [row for row in rows if row[0] != MIGRATION]
        if len(base_rows) != 2:
            _refuse()
        precondition = base_rows[0][6]
        if precondition not in ACCEPTED_PRECONDITIONS:
            _refuse()
        expected = [(MIGRATION, phase, 'complete', reader_version, writer_version,
                     ident, precondition, BASELINE) for phase in ('post', 'pre')]
        # This binary supports exactly this version, not a caller-selected future.
        if reader_version != READER_VERSION or writer_version != WRITER_VERSION or base_rows != expected:
            _refuse()
        _validate_knowledge(db, ident, feature_rows)
        return {'migration_id': MIGRATION, 'state': 'complete', 'database_id': ident,
                'reader_version': READER_VERSION, 'writer_version': WRITER_VERSION,
                'precondition': precondition, 'postcondition': BASELINE}
    except (sqlite3.Error, TypeError, KeyError):
        _refuse()


def _validate_knowledge(db, ident, rows):
    """Source ACLs require a barrier that older readers cannot silently ignore."""
    names = [row[0] for row in db.execute(
        "SELECT name FROM sqlite_master WHERE lower(name) GLOB 'knowledge_*'")]
    if not names and not rows:
        return
    if not names or len(rows) != 2:
        _refuse()
    from palimpsest.domains.knowledge.knowledge_sources import schema_fingerprint
    actual = schema_fingerprint(db)
    expected = [(KNOWLEDGE_MIGRATION, phase, 'complete', READER_VERSION,
                 WRITER_VERSION, ident, BASELINE, actual) for phase in ('post', 'pre')]
    if rows != expected:
        _refuse()


def seal_knowledge(db):
    """Seal explicit source initialization in its DDL transaction.

    Both checkpoints commit with the new tables. Pre-feature binaries reject
    the extra rows before any read; rollback therefore requires a pre-feature
    restore, rather than serving memories without their source access gates.
    """
    if not db.in_transaction:
        _refuse()
    ident = _identity(db)
    fingerprint(db)
    existing = [tuple(row) for row in db.execute(
        'SELECT migration_id,phase,state,reader_version,writer_version,database_id,precondition,postcondition '
        'FROM store_schema_checkpoints WHERE migration_id!=? ORDER BY phase', (MIGRATION,))]
    if existing:
        validate(db)
        return
    from palimpsest.domains.knowledge.knowledge_sources import schema_fingerprint
    actual = schema_fingerprint(db)
    for phase in ('pre', 'post'):
        db.execute('INSERT INTO store_schema_checkpoints VALUES(?,?,?,?,?,?,?,?)',
                   (KNOWLEDGE_MIGRATION, phase, 'complete', READER_VERSION,
                    WRITER_VERSION, ident, BASELINE, actual))
    validate(db)


def admit(db, migration=None, expected_database_id=None):
    """Return fresh/adopt/current before any DDL. Adoption is identity-bound opt-in."""
    if not db.in_transaction:
        _refuse()
    if migration not in (None, MIGRATION) or (migration is None and expected_database_id is not None):
        _refuse()
    names = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'")}
    if not names:
        if migration is not None:
            _refuse()
        return 'fresh'
    if any(name.lower().startswith('store_schema_') for name in names):
        status = validate(db)
        if migration is not None and status['database_id'] != expected_database_id:
            _refuse()
        return 'current'
    try:
        ident = _identity(db)
        fingerprint(db)
        if migration != MIGRATION or not expected_database_id or ident != expected_database_id:
            _refuse()
        return 'adopt'
    except (sqlite3.Error, TypeError, KeyError):
        _refuse()


def begin(db, identity, precondition):
    """Pre checkpoint is atomic with all DDL/postconditions, never a resume permit."""
    if not db.in_transaction or not identity or precondition not in ACCEPTED_PRECONDITIONS:
        _refuse()
    db.execute(TABLE_SQL)
    for statement in TRIGGERS.values():
        db.execute(statement)
    db.execute('INSERT INTO store_schema_checkpoints VALUES(?,?,?,?,?,?,?,?)',
               (MIGRATION, 'pre', 'complete', READER_VERSION, WRITER_VERSION,
                identity, precondition, BASELINE))


def finish(db):
    """Seal only after the actual complete core schema and identity are verified."""
    if not db.in_transaction:
        _refuse()
    ident = _identity(db)
    fingerprint(db)
    pre = db.execute('SELECT precondition FROM store_schema_checkpoints WHERE migration_id=? AND phase=?',
                     (MIGRATION, 'pre')).fetchone()
    if pre is None:
        _refuse()
    db.execute('INSERT INTO store_schema_checkpoints VALUES(?,?,?,?,?,?,?,?)',
               (MIGRATION, 'post', 'complete', READER_VERSION, WRITER_VERSION,
                ident, pre[0], BASELINE))
    return validate(db)
