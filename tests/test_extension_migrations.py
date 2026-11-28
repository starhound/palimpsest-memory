"""Issue 50: source-only disposable Service extension checkpoint evidence."""
from contextlib import closing
import concurrent.futures
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from palimpsest import extension_migrations as migrations
from palimpsest.service import Service
from palimpsest.store import Store


class ExtensionMigrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'memory.db'
        self.env = patch.dict(os.environ, {'PALIMPSEST_EMBEDDING_ENABLED': '0'})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.store = Store(self.path)

    def dump(self, path=None):
        with closing(sqlite3.connect(path or self.path)) as db:
            return '\n'.join(db.iterdump())

    def test_each_extension_has_identity_bound_pre_post_and_reopen_is_noop(self):
        Service(self.store)
        with self.store._connection() as db:
            db.execute('BEGIN')
            status = migrations.validate(db)
            rows = db.execute('SELECT extension,phase FROM service_schema_checkpoints ORDER BY extension,phase').fetchall()
            core = db.execute('SELECT * FROM store_schema_checkpoints ORDER BY phase').fetchall()
        self.assertEqual(len(rows), 8)
        self.assertEqual(set(status), set(migrations.EXTENSIONS))
        before = self.dump()
        with patch('palimpsest.improvements.MemoryImprovements._migrate', side_effect=AssertionError('no backfill')):
            Service(Store(self.path))
        self.assertEqual(before, self.dump())
        with self.store._connection() as db:
            self.assertEqual([tuple(r) for r in core], [tuple(r) for r in db.execute('SELECT * FROM store_schema_checkpoints ORDER BY phase')])

    def test_failure_at_each_real_initializer_rolls_back_all_extensions_then_retries(self):
        targets = {'security': 'palimpsest.security.CredentialRegistry.ensure_schema',
                   'improvements': 'palimpsest.improvements.MemoryImprovements._migrate',
                   'research': 'palimpsest.research.ResearchLayer.__init__',
                   'code': 'palimpsest.code_index.CodeIndex._init_schema'}
        before = self.dump()
        for name, target in targets.items():
            with self.subTest(extension=name):
                with patch(target, side_effect=RuntimeError('interrupted')), self.assertRaisesRegex(RuntimeError, 'interrupted'):
                    Service(self.store)
                self.assertEqual(before, self.dump())
        Service(self.store)
        with self.store._connection() as db:
            db.execute('BEGIN')
            self.assertEqual(set(migrations.validate(db)), set(targets))

    def test_partial_or_unknown_extension_refused_before_any_initializer_or_data_write(self):
        for sql in ('CREATE TABLE principals (id TEXT PRIMARY KEY)',
                    'CREATE TABLE research_schema_unknown (id TEXT)',
                    'CREATE TABLE SERVICE_SCHEMA_FUTURE (id TEXT)'):
            with self.subTest(sql=sql):
                path = Path(self.tmp.name) / ('bad' + str(len(sql)) + '.db')
                store = Store(path)
                with closing(sqlite3.connect(path)) as db:
                    db.execute(sql)
                    db.commit()
                before = path.read_bytes()
                with patch('palimpsest.security.CredentialRegistry.__init__', side_effect=AssertionError('initializer ran')):
                    with self.assertRaises(migrations.ExtensionCompatibilityError):
                        Service(store)
                self.assertEqual(path.read_bytes(), before)

    def test_checkpoint_version_identity_phase_ddl_and_reserved_name_tampering_refuse(self):
        Service(self.store)
        baseline = Path(self.tmp.name) / 'baseline.db'
        with closing(sqlite3.connect(self.path)) as source, closing(sqlite3.connect(baseline)) as target:
            source.backup(target)
        cases = ["UPDATE service_schema_checkpoints SET reader_version=99",
                 "UPDATE service_schema_checkpoints SET writer_version=99",
                 "UPDATE service_schema_checkpoints SET database_id='wrong'",
                 "DELETE FROM service_schema_checkpoints WHERE phase='post' AND extension='code'",
                 "UPDATE service_schema_checkpoints SET precondition='unknown'",
                 'DROP INDEX code_edges_target',
                 'CREATE TABLE SERVICE_SCHEMA_FUTURE (id TEXT)']
        for index, sql in enumerate(cases):
            path = Path(self.tmp.name) / f'tamper{index}.db'
            with closing(sqlite3.connect(baseline)) as source, closing(sqlite3.connect(path)) as db:
                source.backup(db)
                # Deliberate disposable corruption, never an admission bypass.
                for trigger in migrations.TRIGGERS:
                    db.execute('DROP TRIGGER ' + trigger)
                db.execute(sql)
                for statement in migrations.TRIGGERS.values():
                    db.execute(statement)
                db.commit()
            before = path.read_bytes()
            with self.subTest(sql=sql), self.assertRaises(migrations.ExtensionCompatibilityError):
                Service(Store(path))
            self.assertEqual(before, path.read_bytes())

    def test_retained_service_refuses_before_dispatch_tracing_and_audit(self):
        service = Service(self.store)
        with closing(sqlite3.connect(self.path)) as db:
            db.execute('DROP INDEX credentials_active')
            db.commit()
        before = self.dump()
        with patch.object(service, '_dispatch_observed', side_effect=AssertionError('dispatch ran')):
            with self.assertRaises(migrations.ExtensionCompatibilityError):
                service.dispatch('health', {})
        self.assertEqual(before, self.dump())

    def test_exact_prior_extensions_checkpoint_without_rewriting_evidence(self):
        from palimpsest.security import CredentialRegistry
        from palimpsest.improvements import MemoryImprovements
        from palimpsest.research import ResearchLayer
        from palimpsest.code_index import CodeIndex
        for factory in (CredentialRegistry, MemoryImprovements, ResearchLayer, CodeIndex):
            factory(self.store)
        with self.store._connection(write=True) as db:
            db.execute("INSERT INTO immutable_evidence(id,namespace,workspace,digest,prev_hash,chain_hash,provenance_json) VALUES('old',?,?,'digest',NULL,NULL,NULL)", (self.store.namespace, self.store.workspace))
            evidence = tuple(db.execute('SELECT * FROM immutable_evidence').fetchone())
        Service(self.store)
        with self.store._connection() as db:
            self.assertEqual(tuple(db.execute('SELECT * FROM immutable_evidence').fetchone()), evidence)
            rows = db.execute("SELECT precondition,postcondition FROM service_schema_checkpoints WHERE phase='pre'").fetchall()
        self.assertTrue(all(r[0] == r[1] for r in rows))

    def test_checkpoint_fences_reject_update_delete_replace(self):
        Service(self.store)
        for sql in ("UPDATE service_schema_checkpoints SET state='bad'", 'DELETE FROM service_schema_checkpoints',
                    'INSERT OR REPLACE INTO service_schema_checkpoints SELECT * FROM service_schema_checkpoints'):
            with self.subTest(sql=sql), closing(sqlite3.connect(self.path)) as db:
                with self.assertRaises(sqlite3.IntegrityError):
                    db.execute(sql)

    def test_actual_process_exit_each_phase_retry_and_lost_commit_response(self):
        script = '''
import os, sys
from palimpsest import extension_migrations as m
from palimpsest.service import Service
from palimpsest.store import Store
original = m._checkpoint
def checkpoint(db, name, phase, *args):
    original(db, name, phase, *args)
    if name + ':' + phase == sys.argv[2]: os._exit(73)
m._checkpoint = checkpoint
Service(Store(sys.argv[1]))
os._exit(74)
'''
        before = self.dump()
        for name in migrations.EXTENSIONS:
            for phase in ('pre', 'post'):
                result = subprocess.run([sys.executable, '-c', script, str(self.path), name + ':' + phase], capture_output=True, text=True, timeout=30)
                self.assertEqual(result.returncode, 73, result.stderr)
                self.assertEqual(self.dump(), before)
        result = subprocess.run([sys.executable, '-c', script, str(self.path), 'after-commit'], capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 74, result.stderr)
        committed = self.dump()
        Service(self.store)
        self.assertEqual(committed, self.dump())

    def test_online_backup_restore_rolls_back_only_disposable_copy(self):
        self.store.remember('synthetic pre-extension marker', 'test')
        snapshot = Path(self.tmp.name) / 'snapshot.db'
        restored = Path(self.tmp.name) / 'restored.db'
        with closing(sqlite3.connect(self.path)) as source, closing(sqlite3.connect(snapshot)) as target:
            source.backup(target)
        Service(self.store)
        self.store.remember('synthetic after-checkpoint marker', 'test')
        live_dump = self.dump()
        with closing(sqlite3.connect(snapshot)) as source, closing(sqlite3.connect(restored)) as target:
            source.backup(target)
        rolled_back = Store(restored)
        with rolled_back._connection() as db:
            self.assertEqual(db.execute('SELECT content FROM memories').fetchall()[0][0], 'synthetic pre-extension marker')
            self.assertEqual(db.execute('SELECT count(*) FROM memories').fetchone()[0], 1)
            self.assertIsNone(db.execute("SELECT name FROM sqlite_master WHERE name='service_schema_checkpoints'").fetchone())
        Service(rolled_back)
        self.assertEqual(live_dump, self.dump())
        with rolled_back._connection() as db:
            db.execute('BEGIN')
            self.assertEqual(set(migrations.validate(db)), set(migrations.EXTENSIONS))

    def test_concurrent_service_startups_have_one_complete_checkpoint_set(self):
        def start(_):
            Service(Store(self.path))
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(start, range(4)))
        with self.store._connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM service_schema_checkpoints').fetchone()[0], 8)

    def test_read_only_startup_validates_without_ddl(self):
        Service(self.store)
        before = self.path.read_bytes()
        Service(Store(self.path, read_only=True)).dispatch('health', {})
        self.assertEqual(before, self.path.read_bytes())


if __name__ == '__main__':
    unittest.main()
