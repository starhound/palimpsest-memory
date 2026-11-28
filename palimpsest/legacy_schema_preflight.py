"""Read-only evidence for a REFUSED legacy Store migration, not an upgrader.

Only DDL and five explicitly selected schema_meta keys are read. The predecessor
profiles are synthetic outputs from pinned source commits, never an allowlist
learned from a database supplied at runtime. No result grants Store admission.
"""
import argparse
import hashlib
import json
from pathlib import Path
import sqlite3

from . import schema

PROFILES = Path(__file__).with_name('data') / 'store-legacy-predecessors.json'
META_KEYS = ('schema_version', 'migration_id', 'audit_chain_version',
             'database_id', 'vector_mutation_generation')
LABELS = {'schema_version': '2', 'migration_id': 'p2-operations-reliability-1',
          'audit_chain_version': 'audit-chain-v1'}


def _rows(db):
    return [[kind, name, table, ' '.join(sql.split())]
            for kind, name, table, sql in db.execute(
                'SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY name')
            if name in schema.CORE_OBJECTS and sql]


def _digest(rows):
    return hashlib.sha256(json.dumps(rows, separators=(',', ':'),
                                    ensure_ascii=True).encode()).hexdigest()


def inspect_connection(db, *, expected_database_id):
    """Inspect an existing read transaction; never modify or admit its source.

    Caller owns the transaction. In particular this function never runs Store,
    initializers, PRAGMA integrity_check, data scans, or vector/key discovery.
    """
    if not db.in_transaction:
        raise ValueError('consistent read transaction required')
    if not isinstance(expected_database_id, str) or not expected_database_id:
        raise ValueError('independently trusted database identity required')
    rows = _rows(db)
    names = {r[1] for r in rows}
    profiles = json.loads(PROFILES.read_text())
    actual = {r[1]: r for r in rows}
    # Never execute an unreviewed metadata view that could read private data.
    expected_meta = next(r for r in profiles[0]['core_ddl'] if r[1] == 'schema_meta')
    if actual.get('schema_meta') != expected_meta:
        raise ValueError('unreviewed schema metadata definition')
    metadata = dict(db.execute(
        'SELECT key,value FROM schema_meta WHERE key IN (?,?,?,?,?)', META_KEYS))
    comparisons = []
    for profile in profiles:
        expected = {r[1]: r for r in profile['core_ddl']}
        comparisons.append({
            'source_commit': profile['source_commit'],
            'expected_core_fingerprint': profile['core_fingerprint'],
            'exact_match': rows == profile['core_ddl'],
            'missing_objects': sorted(expected.keys() - actual.keys()),
            'additional_objects': sorted(actual.keys() - expected.keys()),
            'changed_objects': sorted(n for n in expected.keys() & actual.keys()
                                      if expected[n] != actual[n]),
        })
    identity_match = metadata.get('database_id') == expected_database_id
    labels_match = all(metadata.get(k) == v for k, v in LABELS.items())
    reason = ('identity_mismatch' if not identity_match else
              'source_labels_mismatch' if not labels_match else
              'no_reviewed_non_destructive_upgrade' if any(
                  c['exact_match'] for c in comparisons) else
              'predecessor_ddl_not_reviewed')
    return {'status': 'refused', 'migration_authorized': False, 'reason': reason,
            'identity_match': identity_match, 'source_labels_match': labels_match,
            'vector_generation_present': 'vector_mutation_generation' in metadata,
            'observed_core_fingerprint': _digest(rows),
            'required_target_fingerprint': schema.BASELINE,
            'missing_target_objects': sorted(schema.CORE_OBJECTS - names),
            'predecessor_comparisons': comparisons}


def inspect_path(path, *, expected_database_id):
    """Open only an existing source in SQLite read-only mode, one snapshot."""
    uri = Path(path).resolve().as_uri() + '?mode=ro'
    db = sqlite3.connect(uri, uri=True, isolation_level=None, timeout=30)
    try:
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        return inspect_connection(db, expected_database_id=expected_database_id)
    finally:
        db.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('database', help='separately authorized isolated snapshot only')
    parser.add_argument('--expected-database-id', required=True)
    args = parser.parse_args(argv)
    try:
        report = inspect_path(args.database,
                              expected_database_id=args.expected_database_id)
    except (sqlite3.Error, ValueError, OSError, KeyError, TypeError):
        print(json.dumps({'status': 'refused', 'migration_authorized': False,
                          'reason': 'unreadable_or_incompatible_source'}))
        return 2
    print(json.dumps(report, sort_keys=True, indent=2))
    return 2


if __name__ == '__main__':
    raise SystemExit(main())
