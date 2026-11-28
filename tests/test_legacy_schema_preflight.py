"""Disposable synthetic-only evidence for the refused historical upgrade."""
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager
from unittest.mock import patch

from palimpsest import schema
from palimpsest.legacy_schema_preflight import (
    PROFILES, _digest, _rows, inspect_connection, inspect_path,
)
from palimpsest.store import Store

IDENTITY = 'synthetic-legacy-identity'
FIXTURE = Path(__file__).with_name('fixtures') / 'legacy_store_snapshot_ddl.json'


@contextmanager
def connection(path):
    db = sqlite3.connect(path)
    try:
        with db:
            yield db
    finally:
        db.close()


def create_fixture(path, rows):
    db = sqlite3.connect(path)
    try:
        for kind in ('table', 'index', 'trigger'):
            for row_kind, name, table, sql in rows:
                if row_kind == kind and not name.startswith('memory_fts_'):
                    db.execute(sql)
        db.executemany('INSERT INTO schema_meta VALUES(?,?)', [
            ('schema_version', '2'), ('migration_id', 'p2-operations-reliability-1'),
            ('audit_chain_version', 'audit-chain-v1'), ('database_id', IDENTITY)])
        db.execute("INSERT INTO memories(id,namespace,workspace,content,source,category,provenance_status,provenance_complete) VALUES('legacy','synthetic','synthetic','PRIVATE SYNTHETIC MARKER','test','general','legacy','1')")
        db.execute("INSERT INTO source_turns(id,namespace,workspace,conversation_id,session_id,turn_id,actor,observed_at,content_hash,redacted_content,retention,extractor_version,status,redaction) VALUES('source','synthetic','synthetic','conversation','session','turn','actor','2026-01-01T00:00:00Z','hash','PRIVATE SYNTHETIC SOURCE','durable','explicit-v1','ignored','none')")
        db.execute("INSERT INTO audit_events(namespace,workspace,principal,operation,resource,outcome) VALUES('synthetic','synthetic','actor','test','resource','ok')")
        db.commit()
    finally:
        db.close()


class LegacySchemaPreflightTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'legacy.sqlite3'
        self.rows = json.loads(FIXTURE.read_text())['core_ddl']
        create_fixture(self.path, self.rows)

    def inspect(self, **kwargs):
        return inspect_path(self.path, expected_database_id=kwargs.get('identity', IDENTITY))

    def dump(self):
        with connection(self.path) as db:
            return '\n'.join(db.iterdump())

    def test_observed_ddl_is_not_a_reviewed_predecessor(self):
        before = self.path.read_bytes()
        report = self.inspect()
        self.assertEqual(report['reason'], 'predecessor_ddl_not_reviewed')
        self.assertEqual(report['observed_core_fingerprint'],
                         'e7d56b372d005a6b1b30df2acad79d35091d9f84765a8bb72b201587fdbf39a7')
        self.assertEqual(report['required_target_fingerprint'], schema.BASELINE)
        for comparison in report['predecessor_comparisons']:
            self.assertEqual(comparison['changed_objects'],
                             ['backup_metadata', 'memories', 'semantic_candidates'])
            self.assertFalse(comparison['exact_match'])
        self.assertFalse(report['migration_authorized'])
        self.assertEqual(self.path.read_bytes(), before)

    def test_pinned_source_fixtures_reproduce_their_fingerprints_but_grant_nothing(self):
        for index, profile in enumerate(json.loads(PROFILES.read_text())):
            path = Path(self.tmp.name) / f'predecessor-{index}.sqlite3'
            create_fixture(path, profile['core_ddl'])
            before = path.read_bytes()
            report = inspect_path(path, expected_database_id=IDENTITY)
            self.assertEqual(report['observed_core_fingerprint'], profile['core_fingerprint'])
            comparison = report['predecessor_comparisons'][index]
            self.assertTrue(comparison['exact_match'])
            self.assertEqual(report['reason'], 'no_reviewed_non_destructive_upgrade')
            self.assertFalse(report['migration_authorized'])
            self.assertEqual(path.read_bytes(), before)

    def test_wrong_identity_and_wrong_labels_refuse_without_mutation(self):
        before = self.path.read_bytes()
        self.assertEqual(self.inspect(identity='wrong')['reason'], 'identity_mismatch')
        self.assertEqual(self.path.read_bytes(), before)
        with connection(self.path) as db:
            db.execute("UPDATE schema_meta SET value='unknown' WHERE key='schema_version'")
        before = self.path.read_bytes()
        self.assertEqual(self.inspect()['reason'], 'source_labels_mismatch')
        self.assertEqual(self.path.read_bytes(), before)

    def test_unknown_ddl_never_becomes_an_allowlist(self):
        with connection(self.path) as db:
            db.execute('ALTER TABLE memories ADD COLUMN unreviewed TEXT')
            db.execute('CREATE TABLE unrelated_extension(secret TEXT)')
        before = self.path.read_bytes()
        report = self.inspect()
        self.assertEqual(report['reason'], 'predecessor_ddl_not_reviewed')
        self.assertFalse(report['migration_authorized'])
        self.assertNotEqual(report['observed_core_fingerprint'],
                            'e7d56b372d005a6b1b30df2acad79d35091d9f84765a8bb72b201587fdbf39a7')
        self.assertEqual(self.path.read_bytes(), before)

    def test_inspection_reads_only_authorized_ddl_and_metadata(self):
        before = self.path.read_bytes()
        db = sqlite3.connect(self.path.resolve().as_uri() + '?mode=ro', uri=True)
        self.addCleanup(db.close)
        reads = []
        def authorize(action, arg1, arg2, database, trigger):
            if action == sqlite3.SQLITE_READ:
                reads.append((arg1, arg2))
                if arg1 not in ('sqlite_master', 'schema_meta'):
                    return sqlite3.SQLITE_DENY
            if action in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE):
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK
        db.set_authorizer(authorize)
        statements = []
        db.set_trace_callback(statements.append)
        db.execute('BEGIN')
        report = inspect_connection(db, expected_database_id=IDENTITY)
        self.assertEqual(report['status'], 'refused')
        self.assertTrue(reads)
        self.assertEqual(len([s for s in statements if s.startswith('SELECT')]), 2)
        self.assertNotIn('PRIVATE SYNTHETIC', json.dumps(report))
        self.assertEqual(self.path.read_bytes(), before)

    def test_unknown_metadata_view_is_not_executed(self):
        with connection(self.path) as db:
            db.execute('DROP TABLE schema_meta')
            db.execute('CREATE VIEW schema_meta AS SELECT content AS key, source AS value FROM memories')
        before = self.path.read_bytes()
        db = sqlite3.connect(self.path)
        self.addCleanup(db.close)
        reads = []
        def authorize(action, arg1, arg2, database, trigger):
            if action == sqlite3.SQLITE_READ:
                reads.append(arg1)
                if arg1 != 'sqlite_master':
                    return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK
        db.set_authorizer(authorize)
        db.execute('BEGIN')
        with self.assertRaisesRegex(ValueError, 'metadata definition'):
            inspect_connection(db, expected_database_id=IDENTITY)
        self.assertTrue(reads)
        self.assertEqual(set(reads), {'sqlite_master'})
        self.assertEqual(self.path.read_bytes(), before)

    def test_interruption_retry_and_repeated_inspection_are_no_writes(self):
        before = self.path.read_bytes()
        with patch('palimpsest.legacy_schema_preflight._rows', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.inspect()
        first = self.inspect()
        self.assertEqual(self.inspect(), first)
        self.assertEqual(self.path.read_bytes(), before)
        code = ('import os; from unittest.mock import patch; '
                'from palimpsest.legacy_schema_preflight import inspect_path; '
                'p=patch("palimpsest.legacy_schema_preflight._rows",side_effect=lambda db: os._exit(71)); '
                'p.start(); inspect_path(__import__("sys").argv[1],expected_database_id="synthetic-legacy-identity")')
        result = subprocess.run([sys.executable, '-c', code, str(self.path)], capture_output=True)
        self.assertEqual(result.returncode, 71, result.stderr)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.inspect(), first)

    def test_existing_startup_adoption_still_refuses_without_writes(self):
        before = self.path.read_bytes()
        for options in ({}, {'read_only': True},
                        {'schema_migration': schema.MIGRATION, 'expected_database_id': IDENTITY}):
            with self.subTest(options=options), self.assertRaises(schema.SchemaCompatibilityError):
                Store(self.path, **options)
            self.assertEqual(self.path.read_bytes(), before)

    def test_additive_fences_cannot_reach_current_target_and_rollback_is_exact(self):
        current = Path(self.tmp.name) / 'current.sqlite3'
        Store(current)
        with connection(current) as source:
            target_rows = source.execute('SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY name').fetchall()
        before = self.dump()
        with connection(self.path) as db:
            db.execute('BEGIN IMMEDIATE')
            try:
                db.execute("ALTER TABLE memories ADD COLUMN vector_revision TEXT NOT NULL DEFAULT ''")
                db.execute("INSERT INTO schema_meta VALUES('vector_mutation_generation','0')")
                existing = {r[1] for r in self.rows}
                for kind in ('table', 'index', 'trigger'):
                    for row_kind, name, table, sql in target_rows:
                        if row_kind == kind and name in schema.CORE_OBJECTS - existing and sql:
                            db.execute(sql)
                # All 89 definitions now exist, but three historical layouts
                # still differ. No writable_schema/table rebuild is attempted.
                actual = _rows(db)
                self.assertEqual({r[1] for r in actual}, schema.CORE_OBJECTS)
                expected = {r[1]: [r[0], r[1], r[2], ' '.join(r[3].split())]
                            for r in target_rows if r[1] in schema.CORE_OBJECTS and r[3]}
                self.assertEqual([r[1] for r in actual if r != expected[r[1]]],
                                 ['backup_metadata', 'memories', 'semantic_candidates'])
                self.assertNotEqual(_digest(actual), schema.BASELINE)
                with self.assertRaises(schema.SchemaCompatibilityError):
                    schema.fingerprint(db)
            finally:
                db.rollback()
        self.assertEqual(self.dump(), before)
        self.assertEqual(self.inspect()['reason'], 'predecessor_ddl_not_reviewed')

    def test_cli_is_content_free_nonzero_and_never_creates_missing_source(self):
        before = self.path.read_bytes()
        result = subprocess.run([sys.executable, '-m', 'palimpsest.legacy_schema_preflight',
                                 str(self.path), '--expected-database-id', IDENTITY],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(json.loads(result.stdout)['status'], 'refused')
        self.assertNotIn('PRIVATE SYNTHETIC', result.stdout)
        self.assertEqual(self.path.read_bytes(), before)
        missing = Path(self.tmp.name) / 'does-not-exist.sqlite3'
        with self.assertRaises(sqlite3.OperationalError):
            inspect_path(missing, expected_database_id=IDENTITY)
        self.assertFalse(missing.exists())


if __name__ == '__main__':
    unittest.main()
