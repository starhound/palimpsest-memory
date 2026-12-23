"""Optional immutable schema for owner-bound candidate duplicate decisions."""

import sqlite3

TABLE = 'candidate_duplicate_dismissals'
INDEX = 'candidate_duplicate_dismissal_lookup'
TRIGGERS = {
    'candidate_duplicate_dismissals_no_update': '''CREATE TRIGGER candidate_duplicate_dismissals_no_update
        BEFORE UPDATE ON candidate_duplicate_dismissals BEGIN
        SELECT RAISE(ABORT,'duplicate dismissal decisions are immutable'); END''',
    'candidate_duplicate_dismissals_no_delete': '''CREATE TRIGGER candidate_duplicate_dismissals_no_delete
        BEFORE DELETE ON candidate_duplicate_dismissals BEGIN
        SELECT RAISE(ABORT,'duplicate dismissal decisions are immutable'); END''',
}
TABLE_SQL = '''CREATE TABLE candidate_duplicate_dismissals(
    id TEXT PRIMARY KEY, namespace TEXT NOT NULL, workspace TEXT NOT NULL,
    owner_hash TEXT NOT NULL, reviewer_hash TEXT NOT NULL,
    group_id TEXT NOT NULL, rules_version TEXT NOT NULL,
    member_ids_json TEXT NOT NULL, member_hashes_json TEXT NOT NULL,
    request_id TEXT, created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    UNIQUE(namespace,workspace,owner_hash,rules_version,group_id),
    UNIQUE(namespace,workspace,request_id))'''
INDEX_SQL = '''CREATE INDEX candidate_duplicate_dismissal_lookup
    ON candidate_duplicate_dismissals(namespace,workspace,owner_hash,group_id)'''
EXPECTED = {
    TABLE: ('table', TABLE, TABLE_SQL),
    INDEX: ('index', TABLE, INDEX_SQL),
    **{name: ('trigger', TABLE, sql) for name, sql in TRIGGERS.items()},
}
SCRIPT = ';\n'.join([TABLE_SQL, INDEX_SQL, *TRIGGERS.values()]) + ';'


class DuplicateDecisionSchemaError(ValueError):
    """An optional decision schema is partial or differs from its reviewed form."""


def _normal(sql):
    return ' '.join(sql.split())


def _refuse():
    raise DuplicateDecisionSchemaError(
        'unsafe or incompatible candidate duplicate decision schema; isolated restore required')


def validate_optional(db):
    """Validate the exact optional layout if present; never repair a partial one."""
    try:
        rows = [tuple(row) for row in db.execute(
            "SELECT type,name,tbl_name,sql FROM sqlite_master "
            "WHERE name LIKE 'candidate_duplicate_dismissal%' "
            "OR tbl_name=? ORDER BY name", (TABLE,))]
        if not rows:
            if db.execute(
                "SELECT 1 FROM requests WHERE operation='candidate_duplicate_dismiss' LIMIT 1"
            ).fetchone():
                _refuse()
            return False
        # SQLite's implicit unique indexes have NULL SQL and sqlite_autoindex
        # names. Their constraints are also pinned by the exact table DDL.
        explicit = {row[1]: row for row in rows if row[3] is not None}
        if set(explicit) != set(EXPECTED):
            _refuse()
        for name, (kind, table, sql) in EXPECTED.items():
            row = explicit.get(name)
            if row is None or row[:3] != (kind, name, table) or _normal(row[3]) != _normal(sql):
                _refuse()
        return True
    except sqlite3.Error as exc:
        raise DuplicateDecisionSchemaError(
            'unsafe or incompatible candidate duplicate decision schema; isolated restore required') from exc


def ensure(db):
    """Create the optional schema only when wholly absent, inside caller transaction."""
    if not db.in_transaction:
        _refuse()
    if validate_optional(db):
        return
    try:
        # Store's transactional SQLite connection preserves executescript inside
        # an active transaction. Keep all auxiliary DDL in the caller's unit.
        db.executescript(SCRIPT)
    except sqlite3.Error as exc:
        raise DuplicateDecisionSchemaError(
            'unsafe or incompatible candidate duplicate decision schema; isolated restore required') from exc
    if not validate_optional(db):
        _refuse()
