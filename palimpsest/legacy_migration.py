"""Versioned, fingerprint-pinned reconstruction of the observed legacy v2 Store layout.

Exactly ONE source layout is convertible: the pinned ``store-legacy-v2-reconstruction-v1``
manifest (core DDL, Service extension DDL, metadata keys, and the three version
labels) bound to an independently supplied database identity. Everything else is
refused before any DDL with a fixed, content-free reason. The conversion runs in
the caller's single IMMEDIATE transaction on an ISOLATED COPY: tables whose
historical definitions differ from the current baseline are rebuilt with the
pinned target DDL and refilled column-by-name with rowids preserved; the objects
the current engine adds are created empty; the vector mutation generation starts
at zero; the Store checkpoint records the pinned legacy fingerprint as its
precondition. No row is invented, classified, normalized, backfilled, or dropped.
Legacy memories keep ``vector_revision=''`` and have no tracked vector
materialization, so any later mutation enqueues an unknown-destination cleanup
obligation that retention never discharges silently.
"""
import argparse
import hashlib
import json
from pathlib import Path
import sqlite3

from . import extension_migrations as extensions
from . import schema

MANIFEST_PATH = Path(__file__).with_name('data') / 'store-legacy-v2-reconstruction-v1.json'
MANIFEST = json.loads(MANIFEST_PATH.read_text())
MIGRATION = MANIFEST['migration_id']
SOURCE_FINGERPRINT = MANIFEST['source']['core_fingerprint']
LABELS = {'schema_version': '2', 'migration_id': 'p2-operations-reliability-1',
          'audit_chain_version': 'audit-chain-v1'}
ADDED_METADATA = {'vector_mutation_generation': '0', 'legacy_migration_id': MIGRATION}
LEDGER_PREFIXES = ('store_schema_', 'service_schema_')
STEPS = ('inspected', 'snapshot', *(f'reconstructed:{name}' for name in sorted(MANIFEST['reconstruct'])),
         'created', 'metadata', 'checkpointed', 'verified')


class LegacyMigrationError(schema.SchemaCompatibilityError):
    """Content-free refusal; ``reason`` is a fixed code, never DDL or row content."""

    def __init__(self, reason):
        super().__init__(f'legacy Store migration refused: {reason}')
        self.reason = reason


def _refuse(reason):
    raise LegacyMigrationError(reason)


def _quote(name):
    return '"' + name.replace('"', '""') + '"'


def _objects(db):
    return [[kind, name, table, schema._normal(sql)] for kind, name, table, sql in db.execute(
        'SELECT type,name,tbl_name,sql FROM sqlite_master WHERE sql IS NOT NULL ORDER BY name')
        if not name.startswith('sqlite_')]


def _extension_names():
    return {obj for rows in extensions.EXPECTED.values() for _, obj, _, _ in rows} | set(extensions.BSC_PROJECTION_OBJECTS)


def _check_manifest():
    """The pinned target must be THIS binary's baseline; a stale manifest converts nothing."""
    target = MANIFEST['target']
    core = sorted(([k, n, t, schema._normal(s)] for k, n, t, s in target['ddl'] if n in schema.CORE_OBJECTS),
                  key=lambda row: row[1])
    if (target['core_fingerprint'] != schema.BASELINE or schema._digest(core) != schema.BASELINE
            or target['extension_fingerprints'] != extensions.FINGERPRINTS
            or SOURCE_FINGERPRINT not in schema.LEGACY_PRECONDITIONS
            or schema._digest(MANIFEST['source']['core_ddl']) != SOURCE_FINGERPRINT
            or {row[1] for row in target['ddl']} != schema.CORE_OBJECTS | _extension_names()):
        _refuse('stale_manifest')


def inspect(db, expected_database_id):
    """Read-only eligibility inside the caller's transaction; refuses every other layout."""
    if not db.in_transaction:
        _refuse('transaction_required')
    if not isinstance(expected_database_id, str) or not expected_database_id:
        _refuse('identity_required')
    _check_manifest()
    try:
        objects = _objects(db)
        names = {row[1] for row in objects}
        if any(name.lower().startswith(LEDGER_PREFIXES) for name in names):
            _refuse('checkpoint_ledger_present')
        ext_names = _extension_names()
        core = [row for row in objects if row[1] in schema.CORE_OBJECTS]
        if core != MANIFEST['source']['core_ddl']:
            _refuse('source_core_layout_mismatch')
        if [row for row in objects if row[1] in ext_names] != MANIFEST['source']['extension_ddl']:
            _refuse('source_extension_layout_mismatch')
        if names - schema.CORE_OBJECTS - ext_names:
            _refuse('unknown_objects')
        # schema_meta's definition is pinned above, so this view is reviewed.
        meta = dict(db.execute('SELECT key,value FROM schema_meta'))
    except sqlite3.Error:
        _refuse('unreadable_source')
    if sorted(meta) != MANIFEST['source']['metadata_keys']:
        _refuse('metadata_keys_mismatch')
    if any(meta.get(key) != value for key, value in LABELS.items()):
        _refuse('source_labels_mismatch')
    if meta['database_id'] != expected_database_id:
        _refuse('identity_mismatch')
    if not isinstance(meta['audit_chain_legacy_max_id'], str) or not meta['audit_chain_legacy_max_id'].isdecimal():
        _refuse('audit_chain_metadata_invalid')
    return {'status': 'eligible', 'migration_id': MIGRATION, 'database_id': expected_database_id,
            'source_core_fingerprint': SOURCE_FINGERPRINT, 'target_core_fingerprint': schema.BASELINE,
            'reconstruct': sorted(MANIFEST['reconstruct']), 'create': list(MANIFEST['create'])}


def _tables(db):
    return [r[0] for r in db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]


def _columns(db, table):
    return [r[1] for r in db.execute(f'PRAGMA table_info({_quote(table)})')]


def _digest_rows(db, table, columns, rowid=True):
    """Order-independent of insertion history: every row keyed by rowid, values typed."""
    digest = hashlib.sha256()
    count = 0
    selected = ','.join(_quote(c) for c in columns)
    key = 'rowid,' if rowid else ''
    order = 'rowid' if rowid else selected
    for row in db.execute(f'SELECT {key}{selected} FROM {_quote(table)} ORDER BY {order}'):
        digest.update(repr(tuple(row)).encode())
        count += 1
    return count, digest.hexdigest()


def _snapshot(db):
    state = {}
    for table in _tables(db):
        if table == 'memory_fts':
            state[table] = _digest_rows(db, table, ['content'])
            continue
        columns = _columns(db, table)
        if table in MANIFEST['reconstruct']:
            columns = MANIFEST['reconstruct'][table]['shared_columns']
        sql = db.execute('SELECT sql FROM sqlite_master WHERE name=?', (table,)).fetchone()[0] or ''
        state[table] = _digest_rows(db, table, columns, rowid='WITHOUT ROWID' not in sql.upper())
    state['sqlite_sequence'] = dict(db.execute('SELECT name,seq FROM sqlite_sequence')) \
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='sqlite_sequence'").fetchone() else {}
    return state


def _reconstruct(db, table, spec, target):
    source_columns = _columns(db, table)
    if set(source_columns) != set(spec['shared_columns']):
        _refuse('reconstruction_columns_mismatch')
    sequence = db.execute('SELECT seq FROM sqlite_sequence WHERE name=?', (table,)).fetchone() \
        if spec['autoincrement'] else None
    holding = f'legacy_reconstruction_{table}'
    before = db.execute(f'SELECT COUNT(*) FROM {_quote(table)}').fetchone()[0]
    db.execute(f'CREATE TEMP TABLE {_quote(holding)} AS SELECT rowid AS legacy_rowid,* FROM {_quote(table)}')
    # DROP removes the table's own indexes/triggers; no rename ever rewrites other
    # objects' references. Dependents are recreated from pinned target DDL after
    # the refill so no insert trigger (FTS, vector revision) fires on copied rows.
    db.execute(f'DROP TABLE {_quote(table)}')
    db.execute(target[table][3])
    if set(_columns(db, table)) != set(spec['shared_columns']) | set(spec['new_columns']):
        _refuse('reconstruction_target_mismatch')
    selected = ','.join(_quote(c) for c in spec['shared_columns'])
    db.execute(f'INSERT INTO {_quote(table)}(rowid,{selected}) SELECT legacy_rowid,{selected} '
               f'FROM temp.{_quote(holding)} ORDER BY legacy_rowid')
    db.execute(f'DROP TABLE temp.{_quote(holding)}')
    if db.execute(f'SELECT COUNT(*) FROM {_quote(table)}').fetchone()[0] != before:
        _refuse('reconstruction_count_mismatch')
    for column, default in spec['new_columns'].items():
        literal = 'NULL' if default is None else default
        if db.execute(f'SELECT COUNT(*) FROM {_quote(table)} WHERE {_quote(column)} IS NOT ({literal})').fetchone()[0]:
            _refuse('reconstruction_default_mismatch')
    if sequence is not None:
        db.execute('DELETE FROM sqlite_sequence WHERE name=?', (table,))
        db.execute('INSERT INTO sqlite_sequence(name,seq) VALUES(?,?)', (table, sequence[0]))
    for name in spec['dependents_target']:
        if name in spec['dependents_source']:
            db.execute(target[name][3])


def _compare(before, after, reconstruct):
    for table, state in before.items():
        if table == 'sqlite_sequence':
            if any(after[table].get(name) != seq for name, seq in state.items()):
                _refuse('sequence_not_preserved')
        elif table == 'schema_meta':
            continue
        elif after.get(table) != state:
            _refuse('evidence_not_preserved')
    for table, state in after.items():
        if table in before or table == 'sqlite_sequence':
            continue
        expected = 2 if table == schema.CHECKPOINTS else 0
        if state[0] != expected:
            _refuse('unexpected_rows_in_new_table')
    if set(reconstruct) - set(before):
        _refuse('reconstruction_set_mismatch')


def migrate_connection(db, expected_database_id, observer=None):
    """Convert within the caller's IMMEDIATE transaction; caller commits or rolls back.

    ``observer(step)`` runs after each step so tests can inject failure/exit at
    every boundary. Returns the content-free report of the committed-to-be state.
    """
    def step(name):
        if observer is not None:
            observer(name)

    report = inspect(db, expected_database_id)
    step('inspected')
    meta_before = dict(db.execute('SELECT key,value FROM schema_meta'))
    before = _snapshot(db)
    step('snapshot')
    target = {row[1]: row for row in MANIFEST['target']['ddl']}
    for table in sorted(MANIFEST['reconstruct']):
        _reconstruct(db, table, MANIFEST['reconstruct'][table], target)
        step(f'reconstructed:{table}')
    present = {row[1] for row in _objects(db)}
    for row in MANIFEST['target']['ddl']:
        if row[1] in MANIFEST['create'] and row[1] not in present:
            db.execute(row[3])
    step('created')
    for key, value in ADDED_METADATA.items():
        db.execute('INSERT INTO schema_meta(key,value) VALUES(?,?)', (key, value))
    step('metadata')
    schema.fingerprint(db)
    states, ledger = extensions._inspect(db)
    if ledger or any(states[name] != extensions.FINGERPRINTS[name] for name in extensions.EXTENSIONS):
        _refuse('extension_layout_not_reached')
    schema.begin(db, expected_database_id, SOURCE_FINGERPRINT)
    status = schema.finish(db)
    step('checkpointed')
    if {row[1] for row in _objects(db)} != schema.CORE_OBJECTS | _extension_names() | {schema.CHECKPOINTS} | set(schema.TRIGGERS):
        _refuse('object_set_mismatch')
    after = _snapshot(db)
    _compare(before, after, MANIFEST['reconstruct'])
    meta_after = dict(db.execute('SELECT key,value FROM schema_meta'))
    if meta_after != dict(meta_before, **ADDED_METADATA):
        _refuse('metadata_not_preserved')
    step('verified')
    report.update({'status': 'converted', 'checkpoint': status,
                   'table_counts': {name: state[0] for name, state in after.items() if name != 'sqlite_sequence'}})
    return report


def _copy(source, destination):
    source, destination = Path(source), Path(destination)
    if not source.is_file():
        _refuse('source_missing')
    if any(Path(str(destination) + suffix).exists() for suffix in ('', '-wal', '-shm', '-journal')):
        _refuse('destination_exists')
    origin = sqlite3.connect(source.resolve().as_uri() + '?mode=ro', uri=True)
    try:
        origin.execute('PRAGMA query_only=ON')
        copy = sqlite3.connect(str(destination))
        try:
            origin.backup(copy)
        finally:
            copy.close()
    finally:
        origin.close()
    destination.chmod(0o600)


def _remove(destination):
    for suffix in ('', '-wal', '-shm', '-journal'):
        path = Path(str(destination) + suffix)
        if path.exists():
            path.unlink()


def _startup(destination, expected_database_id):
    """Current Store admission plus Service extension checkpoints on the converted copy."""
    from .service import Service
    from .store import Store
    db = sqlite3.connect(str(destination), isolation_level=None)
    try:
        db.execute('BEGIN')
        before = _snapshot(db)
        db.execute('COMMIT')
    finally:
        db.close()
    store = Store(str(destination))
    service = Service(store)
    with store._connection() as db:
        if not db.in_transaction:
            db.execute('BEGIN')
        core = schema.validate(db)
        states = extensions.validate(db)
        after = _snapshot(db)
        checkpoints = db.execute(f'SELECT COUNT(*) FROM {extensions.TABLE}').fetchone()[0]
        integrity = [r[0] for r in db.execute('PRAGMA integrity_check')]
        db.execute("INSERT INTO memory_fts(memory_fts) VALUES('integrity-check')")
    del service
    after.pop(extensions.TABLE, None)
    if core['database_id'] != expected_database_id or core['precondition'] != SOURCE_FINGERPRINT:
        _refuse('startup_checkpoint_mismatch')
    if after != before or checkpoints != 2 * len(extensions.EXTENSIONS) or integrity != ['ok']:
        _refuse('startup_changed_evidence')
    return {'core': core, 'extensions': states, 'service_checkpoints': checkpoints, 'integrity_check': 'ok',
            'memory_fts_integrity': 'ok'}


def migrate_path(source, destination, expected_database_id, dry_run=False, observer=None):
    """Copy ``source`` (read-only) to a new ``destination`` and convert the copy atomically.

    Dry runs convert inside the transaction, verify, roll back, and remove the
    copy. Any failure rolls back and removes the copy so a retry starts clean.
    The source file is never opened writable.
    """
    _copy(source, destination)
    try:
        db = sqlite3.connect(str(destination), isolation_level=None, timeout=30)
        try:
            db.execute('PRAGMA foreign_keys=OFF')
            db.execute('BEGIN IMMEDIATE')
            try:
                report = migrate_connection(db, expected_database_id, observer)
                if dry_run:
                    db.execute('ROLLBACK')
                else:
                    db.execute('COMMIT')
            except BaseException:
                db.execute('ROLLBACK')
                raise
        finally:
            db.close()
        if dry_run:
            _remove(destination)
            report['status'] = 'dry_run'
            return report
        report['startup'] = _startup(destination, expected_database_id)
        report['status'] = 'migrated'
        return report
    except BaseException:
        _remove(destination)
        raise


def main(argv=None):
    parser = argparse.ArgumentParser(description='Convert an ISOLATED COPY of the pinned legacy layout; never a live database.')
    parser.add_argument('source', help='retained backup copy (opened read-only)')
    parser.add_argument('--output', required=True, help='new converted copy; must not exist')
    parser.add_argument('--expected-database-id', required=True)
    parser.add_argument('--dry-run', action='store_true')
    args = parser.parse_args(argv)
    try:
        report = migrate_path(args.source, args.output, args.expected_database_id, dry_run=args.dry_run)
    except LegacyMigrationError as error:
        print(json.dumps({'status': 'refused', 'reason': error.reason}, sort_keys=True))
        return 2
    except (sqlite3.Error, OSError, ValueError, TypeError, KeyError):
        print(json.dumps({'status': 'refused', 'reason': 'unreadable_or_incompatible_source'}))
        return 2
    print(json.dumps(report, sort_keys=True, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
