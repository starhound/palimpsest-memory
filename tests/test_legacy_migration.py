"""Synthetic-only proof for the pinned legacy v2 reconstruction. No production data."""
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager
from unittest.mock import patch

from palimpsest import extension_migrations as extensions
from palimpsest import legacy_migration, schema
from palimpsest.service import Service
from palimpsest.store import Store

IDENTITY = 'synthetic-legacy-identity'
MARKER = 'PRIVATE SYNTHETIC MARKER'
PYTHON = sys.executable


def create_legacy(path, identity=IDENTITY):
    """Exact pinned source layout (core + extensions) with synthetic evidence rows."""
    manifest = legacy_migration.MANIFEST['source']
    rows = manifest['core_ddl'] + manifest['extension_ddl']
    db = sqlite3.connect(path)
    try:
        for kind in ('table', 'index', 'trigger'):
            for row_kind, name, _, sql in rows:
                if row_kind == kind and not name.startswith('memory_fts_'):
                    db.execute(sql)
        db.executemany('INSERT INTO schema_meta VALUES(?,?)', [
            ('schema_version', '2'), ('migration_id', 'p2-operations-reliability-1'),
            ('audit_chain_version', 'audit-chain-v1'), ('database_id', identity),
            ('audit_chain_legacy_max_id', '2')])
        for index in range(1, 4):
            db.execute("INSERT INTO memories(rowid,id,namespace,workspace,content,source,category,status,visibility,"
                       "provenance_status,provenance_complete,owner_agent,chain_root) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (index * 10, f'legacy-{index}', 'synthetic', 'global', f'{MARKER} {index}', 'legacy-source',
                        'general', 'active' if index < 3 else 'superseded', 'private' if index == 2 else 'global',
                        'legacy' if index == 1 else 'verified', None if index == 1 else '1', 'agent-a', 'legacy-1'))
        # The legacy memory_insert trigger already mirrored each row into memory_fts.
        db.execute("INSERT INTO semantic_candidates(id,namespace,workspace,content,source,source_turn_id) "
                   "VALUES('candidate','synthetic','global',?,'legacy-source','turn-1')", (MARKER,))
        for index in range(1, 3):
            db.execute("INSERT INTO audit_events(namespace,workspace,principal,operation,resource,outcome) "
                       "VALUES('synthetic','global','actor','test','resource','ok')")
            db.execute("INSERT INTO audit_chain(event_id,namespace,workspace,sequence,previous_hash,event_hash,entry_hash) "
                       "VALUES(?,?,?,?,?,?,?)", (index, 'synthetic', 'global', index, None if index == 1 else f'h{index-1}',
                                                 f'e{index}', f'h{index}'))
        db.execute("INSERT INTO immutable_evidence(id,namespace,workspace,content,source,digest,prev_hash,chain_hash,provenance_json) "
                   "VALUES('evidence','synthetic','global',?,'legacy','digest-1',NULL,'chain-1','{\"kind\":\"legacy\"}')", (MARKER,))
        db.execute("INSERT INTO principals(id,agent,deployment,role,created_at) VALUES('p1','agent-a','deploy','admin','2026-01-01T00:00:00Z')")
        db.execute("INSERT INTO principal_workspaces(principal_id,workspace) VALUES('p1','global')")
        db.execute("INSERT INTO credentials(id,principal_id,token_hash,created_at) VALUES('c1','p1','token-hash-synthetic','2026-01-01T00:00:00Z')")
        db.execute("INSERT INTO backup_metadata(id,source,destination,status,integrity) VALUES(1,'s','d','verified','ok')")
        db.execute("INSERT INTO backup_metadata(id,source,destination,status,integrity) VALUES(2,'s','d','verified','ok')")
        db.execute("DELETE FROM backup_metadata WHERE id=2")  # sequence 2 survives the delete
        db.commit()
    finally:
        db.close()


@contextmanager
def connection(path):
    db = sqlite3.connect(path)
    try:
        with db:
            yield db
    finally:
        db.close()


def dump(path):
    with connection(path) as db:
        return '\n'.join(db.iterdump())


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class LegacyMigrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.source = Path(self.tmp.name) / 'legacy.sqlite3'
        self.output = Path(self.tmp.name) / 'converted.sqlite3'
        create_legacy(self.source)
        self.source_hash = sha256(self.source)

    def convert(self, **kwargs):
        return legacy_migration.migrate_path(self.source, self.output, kwargs.pop('identity', IDENTITY), **kwargs)

    def assert_source_untouched(self):
        self.assertEqual(sha256(self.source), self.source_hash)
        for suffix in ('-wal', '-shm', '-journal'):
            self.assertFalse(Path(str(self.source) + suffix).exists())

    def test_manifest_pins_this_binary_and_the_observed_source_only(self):
        manifest = legacy_migration.MANIFEST
        self.assertEqual(manifest['target']['core_fingerprint'], schema.BASELINE)
        self.assertEqual(manifest['target']['extension_fingerprints'], extensions.FINGERPRINTS)
        self.assertIn(manifest['source']['core_fingerprint'], schema.LEGACY_PRECONDITIONS)
        self.assertEqual(schema.ACCEPTED_PRECONDITIONS, {schema.EMPTY, schema.BASELINE} | schema.LEGACY_PRECONDITIONS)
        self.assertEqual(schema._digest(manifest['source']['core_ddl']), manifest['source']['core_fingerprint'])
        self.assertNotEqual(manifest['source']['core_fingerprint'], schema.BASELINE)
        fresh = Path(self.tmp.name) / 'fresh.sqlite3'
        Service(Store(fresh))
        with connection(fresh) as db:
            actual = [[k, n, t, schema._normal(s)] for k, n, t, s in db.execute(
                'SELECT type,name,tbl_name,sql FROM sqlite_master WHERE sql IS NOT NULL ORDER BY rowid')
                if not n.startswith(('sqlite_', 'store_schema_', 'service_schema_'))]
        self.assertEqual(actual, [[k, n, t, schema._normal(s)] for k, n, t, s in manifest['target']['ddl']])
        with connection(self.source) as db:
            db.execute('BEGIN')
            self.assertEqual(legacy_migration.inspect(db, IDENTITY)['status'], 'eligible')
            self.assertEqual(legacy_migration._objects(db)[0][0], 'table')

    def test_dry_run_converts_verifies_and_leaves_no_output_or_source_change(self):
        before = dump(self.source)
        report = self.convert(dry_run=True)
        self.assertEqual(report['status'], 'dry_run')
        self.assertEqual(report['checkpoint']['precondition'], legacy_migration.SOURCE_FINGERPRINT)
        self.assertEqual(report['table_counts']['memories'], 3)
        self.assertFalse(self.output.exists())
        self.assert_source_untouched()
        self.assertEqual(dump(self.source), before)
        self.assertNotIn(MARKER, json.dumps(report))

    def test_conversion_preserves_evidence_and_current_startup_is_checkpoint_only(self):
        report = self.convert()
        self.assertEqual(report['status'], 'migrated')
        self.assertEqual(report['startup']['service_checkpoints'], 8)
        self.assertEqual(report['startup']['integrity_check'], 'ok')
        self.assert_source_untouched()
        self.assertNotIn(MARKER, json.dumps(report))
        with connection(self.output) as db:
            db.execute('BEGIN')
            self.assertEqual(schema.fingerprint(db), schema.BASELINE)
            self.assertEqual(schema.validate(db)['precondition'], legacy_migration.SOURCE_FINGERPRINT)
            self.assertEqual(extensions.validate(db), extensions.FINGERPRINTS)
            memories = db.execute('SELECT rowid,id,content,status,visibility,provenance_status,provenance_complete,'
                                  'owner_agent,chain_root,vector_revision FROM memories ORDER BY rowid').fetchall()
            self.assertEqual([m[:2] for m in memories], [(10, 'legacy-1'), (20, 'legacy-2'), (30, 'legacy-3')])
            self.assertEqual([m[2] for m in memories], [f'{MARKER} {i}' for i in (1, 2, 3)])
            self.assertEqual([m[3:6] for m in memories], [('active', 'global', 'legacy'), ('active', 'private', 'verified'),
                                                          ('superseded', 'global', 'verified')])
            self.assertEqual([m[6] for m in memories], [None, '1', '1'])
            self.assertEqual({m[9] for m in memories}, {''})
            self.assertEqual(db.execute('SELECT rowid,content FROM memory_fts ORDER BY rowid').fetchall(),
                             [(m[0], m[2]) for m in memories])
            self.assertEqual(db.execute("SELECT id,source_turn_id,content FROM semantic_candidates").fetchall(),
                             [('candidate', 'turn-1', MARKER)])
            self.assertEqual(db.execute('SELECT id,digest,prev_hash,chain_hash,provenance_json,content FROM immutable_evidence').fetchall(),
                             [('evidence', 'digest-1', None, 'chain-1', '{"kind":"legacy"}', MARKER)])
            self.assertEqual(db.execute('SELECT id,principal_id,token_hash FROM credentials').fetchall(),
                             [('c1', 'p1', 'token-hash-synthetic')])
            self.assertEqual(db.execute('SELECT event_id,sequence,previous_hash,event_hash,entry_hash FROM audit_chain ORDER BY event_id').fetchall(),
                             [(1, 1, None, 'e1', 'h1'), (2, 2, 'h1', 'e2', 'h2')])
            self.assertEqual(db.execute("SELECT seq FROM sqlite_sequence WHERE name='backup_metadata'").fetchone(), (2,))
            self.assertEqual(db.execute('SELECT id FROM backup_metadata').fetchall(), [(1,)])
            meta = dict(db.execute('SELECT key,value FROM schema_meta'))
            self.assertEqual(meta['vector_mutation_generation'], '0')
            self.assertEqual(meta['legacy_migration_id'], legacy_migration.MIGRATION)
            self.assertEqual(meta['audit_chain_legacy_max_id'], '2')
            self.assertEqual(db.execute('SELECT COUNT(*) FROM vector_materializations').fetchone(), (0,))
            self.assertEqual(db.execute('SELECT COUNT(*) FROM forget_cleanup_jobs').fetchone(), (0,))
        before = dump(self.output)
        with patch.object(Store, '_migrate', side_effect=AssertionError('must not migrate')):
            store = Store(self.output)
            service = Service(store)
        self.assertEqual(dump(self.output), before)
        self.assertEqual(store.schema_status()['precondition'], legacy_migration.SOURCE_FINGERPRINT)
        self.assertEqual(service.security.store, store)
        # Legacy rows have no tracked vector destination: a later mutation leaves
        # an unknown-target cleanup obligation instead of a silent discharge.
        with connection(self.output) as db:
            db.execute("UPDATE memories SET status='deleted' WHERE id='legacy-2'")
            job = db.execute("SELECT unknown_target,status FROM forget_cleanup_jobs WHERE fact_id='legacy-2'").fetchone()
            self.assertEqual(job, (1, 'pending'))
            self.assertNotEqual(db.execute("SELECT vector_revision FROM memories WHERE id='legacy-2'").fetchone()[0], '')
            self.assertEqual(dict(db.execute('SELECT key,value FROM schema_meta'))['vector_mutation_generation'], '1')
        new = Store(self.output, namespace='synthetic').remember('synthetic new fact after migration', 'test')
        with connection(self.output) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM memory_fts WHERE content MATCH ?', ('migration',)).fetchone(), (1,))
            self.assertNotEqual(db.execute('SELECT vector_revision FROM memories WHERE id=?', (new['id'],)).fetchone()[0], '')

    def test_wrong_partial_unknown_and_current_layouts_refuse_before_any_write(self):
        cases = {
            'identity_mismatch': (None, 'other-identity'),
            'source_labels_mismatch': ("UPDATE schema_meta SET value='3' WHERE key='schema_version'", IDENTITY),
            'metadata_keys_mismatch': ("INSERT INTO schema_meta VALUES('vector_mutation_generation','0')", IDENTITY),
            'unknown_objects': ("CREATE TABLE stray(x)", IDENTITY),
            'source_core_layout_mismatch': ("DROP INDEX chain_idx", IDENTITY),
            'source_extension_layout_mismatch': ("DROP INDEX prospective_scope", IDENTITY),
        }
        for reason, (statement, identity) in cases.items():
            with self.subTest(reason=reason):
                path = Path(self.tmp.name) / f'{reason}.sqlite3'
                create_legacy(path)
                if statement:
                    with connection(path) as db:
                        db.execute(statement)
                before, digest = dump(path), sha256(path)
                with self.assertRaises(legacy_migration.LegacyMigrationError) as raised:
                    legacy_migration.migrate_path(path, Path(self.tmp.name) / f'{reason}-out.sqlite3', identity)
                self.assertEqual(raised.exception.reason, reason)
                self.assertNotIn(MARKER, str(raised.exception))
                self.assertEqual((dump(path), sha256(path)), (before, digest))
                self.assertFalse((Path(self.tmp.name) / f'{reason}-out.sqlite3').exists())
        current = Path(self.tmp.name) / 'current.sqlite3'
        Service(Store(current))
        with self.assertRaises(legacy_migration.LegacyMigrationError) as raised:
            legacy_migration.migrate_path(current, Path(self.tmp.name) / 'current-out.sqlite3', IDENTITY)
        self.assertEqual(raised.exception.reason, 'checkpoint_ledger_present')
        # Existing Store adoption/startup still refuses the legacy layout itself.
        with self.assertRaises(schema.SchemaCompatibilityError):
            Store(self.source, schema_migration=schema.MIGRATION, expected_database_id=IDENTITY)
        with self.assertRaises(schema.SchemaCompatibilityError):
            Store(self.source)
        self.assert_source_untouched()

    def test_partial_destination_and_stale_manifest_refuse(self):
        self.output.write_bytes(b'')
        with self.assertRaises(legacy_migration.LegacyMigrationError) as raised:
            self.convert()
        self.assertEqual(raised.exception.reason, 'destination_exists')
        self.assertEqual(self.output.read_bytes(), b'')
        self.output.unlink()
        with patch.object(schema, 'BASELINE', 'f' * 64):
            with self.assertRaises(legacy_migration.LegacyMigrationError) as raised:
                self.convert()
        self.assertEqual(raised.exception.reason, 'stale_manifest')
        self.assertFalse(self.output.exists())
        self.assert_source_untouched()

    def test_failure_at_every_step_rolls_back_removes_copy_and_retry_succeeds(self):
        before = dump(self.source)
        for step in legacy_migration.STEPS:
            with self.subTest(step=step):
                def observer(name, step=step):
                    if name == step:
                        raise RuntimeError('injected')
                with self.assertRaises(RuntimeError):
                    self.convert(observer=observer)
                self.assertFalse(self.output.exists())
                self.assert_source_untouched()
                self.assertEqual(dump(self.source), before)
        self.assertEqual(self.convert()['status'], 'migrated')

    def test_process_exit_mid_transaction_leaves_copy_rolled_back_and_refuses_resume(self):
        script = (
            'import os, sys\n'
            'from palimpsest import legacy_migration\n'
            'def observer(step):\n'
            '    if step == sys.argv[4]: os._exit(9)\n'
            'legacy_migration.migrate_path(sys.argv[1], sys.argv[2], sys.argv[3], observer=observer)\n')
        env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1]), PALIMPSEST_EMBED_TELEMETRY='off')
        for step in ('reconstructed:memories', 'checkpointed'):
            with self.subTest(step=step):
                out = Path(self.tmp.name) / f'exit-{step.replace(":", "-")}.sqlite3'
                result = subprocess.run([PYTHON, '-c', script, str(self.source), str(out), IDENTITY, step],
                                        env=env, capture_output=True, text=True)
                self.assertEqual(result.returncode, 9, result.stderr)
                self.assertTrue(out.exists())
                # SQLite rolls the hot journal back: the copy is still the untouched legacy layout.
                with connection(out) as db:
                    db.execute('BEGIN')
                    self.assertEqual(legacy_migration.inspect(db, IDENTITY)['status'], 'eligible')
                    self.assertEqual(db.execute('SELECT COUNT(*) FROM memories').fetchone(), (3,))
                with self.assertRaises(legacy_migration.LegacyMigrationError) as raised:
                    legacy_migration.migrate_path(self.source, out, IDENTITY)
                self.assertEqual(raised.exception.reason, 'destination_exists')
        self.assert_source_untouched()

    def test_unpinned_checkpoint_precondition_is_still_refused(self):
        current = Path(self.tmp.name) / 'current.sqlite3'
        Store(current)
        with connection(current) as db:
            for name in schema.TRIGGERS:
                db.execute(f'DROP TRIGGER {name}')
            db.execute('UPDATE store_schema_checkpoints SET precondition=?', ('a' * 64,))
            for sql in schema.TRIGGERS.values():
                db.execute(sql)
        with self.assertRaises(schema.SchemaCompatibilityError):
            Store(current)

    def test_cli_is_content_free(self):
        env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1]), PALIMPSEST_EMBED_TELEMETRY='off')
        refused = subprocess.run([PYTHON, '-m', 'palimpsest.legacy_migration', str(self.source), '--output', str(self.output),
                                  '--expected-database-id', 'wrong'], env=env, capture_output=True, text=True)
        self.assertEqual(refused.returncode, 2, refused.stderr)
        self.assertEqual(json.loads(refused.stdout), {'status': 'refused', 'reason': 'identity_mismatch'})
        self.assertFalse(self.output.exists())
        converted = subprocess.run([PYTHON, '-m', 'palimpsest.legacy_migration', str(self.source), '--output', str(self.output),
                                    '--expected-database-id', IDENTITY], env=env, capture_output=True, text=True)
        self.assertEqual(converted.returncode, 0, converted.stderr)
        report = json.loads(converted.stdout)
        self.assertEqual((report['status'], report['database_id']), ('migrated', IDENTITY))
        self.assertNotIn(MARKER, converted.stdout + converted.stderr)
        self.assertNotIn('token-hash-synthetic', converted.stdout + converted.stderr)
        self.assert_source_untouched()


if __name__ == '__main__':
    unittest.main()
