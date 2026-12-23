"""Versioned, fail-closed schema for metadata-only repository registrations."""

import hashlib
import json
import sqlite3

from palimpsest.domains.storage.schema import SchemaCompatibilityError
from palimpsest.domains.storage.schema import validate as validate_core

MIGRATION = "repository-registration-v1"
READER_VERSION = 1
WRITER_VERSION = 1
CHECKPOINTS = "repository_registration_checkpoints"
REGISTRATIONS = "repository_registrations"
CHECKPOINT_SQL = f"""CREATE TABLE {CHECKPOINTS} (
    migration_id TEXT NOT NULL, phase TEXT NOT NULL,
    state TEXT NOT NULL, reader_version INTEGER NOT NULL, writer_version INTEGER NOT NULL,
    database_id TEXT NOT NULL, precondition TEXT NOT NULL, postcondition TEXT NOT NULL,
    PRIMARY KEY(migration_id,phase)
)"""
REGISTRATION_SQL = f"""CREATE TABLE {REGISTRATIONS} (
    id TEXT PRIMARY KEY, namespace TEXT NOT NULL, workspace TEXT NOT NULL,
    agent TEXT NOT NULL, deployment TEXT NOT NULL, alias TEXT NOT NULL,
    repository_identity TEXT NOT NULL, revision TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    UNIQUE(namespace,workspace,agent,deployment,alias,repository_identity,revision)
)"""
TRIGGERS = {
    "repository_registration_immutable_insert": f"CREATE TRIGGER repository_registration_immutable_insert\n        BEFORE INSERT ON {REGISTRATIONS} WHEN EXISTS (\n            SELECT 1 FROM {REGISTRATIONS} WHERE id=NEW.id OR\n            (namespace=NEW.namespace AND workspace=NEW.workspace AND agent=NEW.agent\n             AND deployment=NEW.deployment AND alias=NEW.alias\n             AND repository_identity=NEW.repository_identity AND revision=NEW.revision))\n        BEGIN SELECT RAISE(ABORT, 'repository registrations are immutable'); END",
    "repository_registration_checkpoint_immutable_insert": f"CREATE TRIGGER repository_registration_checkpoint_immutable_insert\n        BEFORE INSERT ON {CHECKPOINTS} WHEN EXISTS (\n            SELECT 1 FROM {CHECKPOINTS} WHERE migration_id=NEW.migration_id AND phase=NEW.phase)\n        BEGIN SELECT RAISE(ABORT, 'repository registration checkpoints are immutable'); END",
    "repository_registration_immutable_update": f"""CREATE TRIGGER repository_registration_immutable_update
        BEFORE UPDATE ON {REGISTRATIONS} BEGIN
        SELECT RAISE(ABORT, 'repository registrations are immutable'); END""",
    "repository_registration_immutable_delete": f"""CREATE TRIGGER repository_registration_immutable_delete
        BEFORE DELETE ON {REGISTRATIONS} BEGIN
        SELECT RAISE(ABORT, 'repository registrations are immutable'); END""",
    "repository_registration_checkpoint_immutable_update": f"""CREATE TRIGGER repository_registration_checkpoint_immutable_update
        BEFORE UPDATE ON {CHECKPOINTS} BEGIN
        SELECT RAISE(ABORT, 'repository registration checkpoints are immutable'); END""",
    "repository_registration_checkpoint_immutable_delete": f"""CREATE TRIGGER repository_registration_checkpoint_immutable_delete
        BEFORE DELETE ON {CHECKPOINTS} BEGIN
        SELECT RAISE(ABORT, 'repository registration checkpoints are immutable'); END""",
}


class RegistrationSchemaError(SchemaCompatibilityError):
    pass


def _normal(sql):
    return " ".join(sql.split())


def _digest(objects):
    return hashlib.sha256(
        json.dumps(objects, separators=(",", ":")).encode()
    ).hexdigest()


EXPECTED = sorted(
    [
        ["table", CHECKPOINTS, CHECKPOINTS, _normal(CHECKPOINT_SQL)],
        ["table", REGISTRATIONS, REGISTRATIONS, _normal(REGISTRATION_SQL)],
    ]
    + [
        [
            "trigger",
            name,
            REGISTRATIONS if "checkpoint" not in name else CHECKPOINTS,
            _normal(sql),
        ]
        for name, sql in TRIGGERS.items()
    ],
    key=lambda row: row[1],
)
FINGERPRINT = _digest(EXPECTED)
EMPTY = _digest([])


def validate(db, *, reader_version=READER_VERSION, writer_version=WRITER_VERSION):
    try:
        if (
            reader_version != READER_VERSION
            or writer_version != WRITER_VERSION
            or not db.in_transaction
        ):
            raise RegistrationSchemaError(
                "repository registration schema is incompatible"
            )
        objects = [
            [row[0], row[1], row[2], _normal(row[3])]
            for row in db.execute(
                "SELECT type,name,tbl_name,sql FROM sqlite_master WHERE sql IS NOT NULL "
                "AND (name LIKE 'repository_registration_%' OR name=? OR tbl_name IN (?,?)) ORDER BY name",
                (REGISTRATIONS, REGISTRATIONS, CHECKPOINTS),
            )
        ]
        if objects != EXPECTED:
            raise RegistrationSchemaError(
                "repository registration schema is incompatible"
            )
        core = validate_core(db)
        rows = [
            tuple(row)
            for row in db.execute(
                f"SELECT migration_id,phase,state,reader_version,writer_version,database_id,precondition,postcondition FROM {CHECKPOINTS} ORDER BY phase"
            )
        ]
        expected = [
            (
                MIGRATION,
                phase,
                "complete",
                READER_VERSION,
                WRITER_VERSION,
                core["database_id"],
                EMPTY,
                FINGERPRINT,
            )
            for phase in ("post", "pre")
        ]
        if rows != expected:
            raise RegistrationSchemaError(
                "repository registration schema is incompatible"
            )
        return FINGERPRINT
    except sqlite3.Error as exc:
        raise RegistrationSchemaError(
            "repository registration schema is incompatible"
        ) from exc


def preflight(db, *, allow_absent):
    """Refuse partial or unknown registration layouts before observation or writes."""
    validate_core(db)
    try:
        objects = db.execute(
            "SELECT name FROM sqlite_master WHERE sql IS NOT NULL "
            "AND (name LIKE 'repository_registration_%' OR name=? OR tbl_name IN (?,?)) ORDER BY name",
            (REGISTRATIONS, REGISTRATIONS, CHECKPOINTS),
        ).fetchall()
        if not objects:
            if allow_absent:
                return False
            raise RegistrationSchemaError(
                "repository registration schema is incompatible"
            )
        validate(db)
        return True
    except sqlite3.Error as exc:
        raise RegistrationSchemaError(
            "repository registration schema is incompatible"
        ) from exc


def initialize(store):
    """Create within explicit registration; validate any existing sealed layout."""
    with store.transaction() as db:
        validate_core(db)
        existing = db.execute(
            "SELECT name FROM sqlite_master WHERE name LIKE 'repository_registration_%' OR name=? ORDER BY name",
            (REGISTRATIONS,),
        ).fetchall()
        if existing:
            validate(db)
            return
        identity = validate_core(db)["database_id"]
        db.execute(CHECKPOINT_SQL)
        db.execute(REGISTRATION_SQL)
        for statement in TRIGGERS.values():
            db.execute(statement)
        db.execute(
            f"INSERT INTO {CHECKPOINTS} VALUES(?,?,?,?,?,?,?,?)",
            (
                MIGRATION,
                "pre",
                "complete",
                READER_VERSION,
                WRITER_VERSION,
                identity,
                EMPTY,
                FINGERPRINT,
            ),
        )
        db.execute(
            f"INSERT INTO {CHECKPOINTS} VALUES(?,?,?,?,?,?,?,?)",
            (
                MIGRATION,
                "post",
                "complete",
                READER_VERSION,
                WRITER_VERSION,
                identity,
                EMPTY,
                FINGERPRINT,
            ),
        )
        validate(db)
