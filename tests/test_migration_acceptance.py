"""Issue #50 final acceptance: resumable, rollback-aware migrations.

Tests three acceptance criteria against the current source (08bf3c9):
  1. Each migration has an idempotent checkpoint with explicit pre/post conditions.
  2. Startup refuses unsafe partial states; compatible reader/writer versions documented.
  3. Interruption, retry, and restore-based rollback exercised on disposable DBs.

This file is the remaining/migration-accept lane deliverable.  It does not
duplicate test_extension_migrations or test_extension_migration_edges; instead
it confirms the combined flow: interruption -> retry -> restore across the
full Service startup path, ending with a validate() call that asserts all
three criteria hold simultaneously on the resulting state.

No full suite, production DB, model API, backfill, restart, deploy, or install.
Synthetic disposable DBs only.  Service and Store reserved to assigned owner.
"""
from contextlib import closing
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from palimpsest import extension_migrations as migrations
from palimpsest.service import Service
from palimpsest.store import Store


class MigrationAcceptanceTests(unittest.TestCase):
    """Final acceptance gate for issue #50 criteria against latest source."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'acceptance.db'
        env = patch.dict(os.environ, {'PALIMPSEST_EMBEDDING_ENABLED': '0'})
        env.start()
        self.addCleanup(env.stop)
        self.store = Store(self.path)

    def dump(self, path=None):
        with closing(__import__('sqlite3').connect(str(path or self.path))) as db:
            return '\n'.join(db.iterdump())

    # ------------------------------------------------------------------
    # Criterion 1: idempotent checkpoints with explicit pre/post conditions
    # ------------------------------------------------------------------

    def test_criterion1_checkpoints_idempotent_with_exact_pre_post(self):
        """All eight pre/post rows commit together; reopen is a pure no-op."""
        dump_before_any = self.dump()
        Service(self.store)
        with self.store._connection() as db:
            db.execute('BEGIN')
            status = migrations.validate(db)
            rows = db.execute(
                'SELECT extension, phase, precondition, postcondition '
                'FROM service_schema_checkpoints ORDER BY extension, phase'
            ).fetchall()
        # All four extensions have both phases.
        self.assertEqual(len(rows), len(migrations.EXTENSIONS) * 2)
        self.assertEqual(set(status), set(migrations.EXTENSIONS))
        # Every post row must reference the exact pinned fingerprint.
        for row in rows:
            if row[1] == 'post':
                self.assertEqual(row[3], migrations.FINGERPRINTS[row[0]])
        # Reopen: schema unchanged, no re-insert, no evidence normalization.
        dump_after_init = self.dump()
        with patch('palimpsest.improvements.MemoryImprovements._migrate',
                   side_effect=AssertionError('must not migrate on reopen')):
            Service(Store(self.path))
        self.assertEqual(dump_after_init, self.dump())

    # ------------------------------------------------------------------
    # Criterion 2: startup refuses unsafe/partial states; versions documented
    # ------------------------------------------------------------------

    def test_criterion2_partial_layout_refused_before_any_write(self):
        """Unknown or partial extension tables refuse before any initializer runs."""
        for sql in (
            'CREATE TABLE principals (id TEXT PRIMARY KEY)',
            'CREATE TABLE improvements_schema_orphan (id TEXT)',
        ):
            path = Path(self.tmp.name) / ('c2_' + str(len(sql)) + '.db')
            Store(path)
            with closing(__import__('sqlite3').connect(str(path))) as db:
                db.execute(sql)
                db.commit()
            before = path.read_bytes()
            with patch('palimpsest.security.CredentialRegistry.__init__',
                       side_effect=AssertionError('initializer must not run')):
                with self.assertRaises(migrations.ExtensionCompatibilityError):
                    Service(Store(path))
            self.assertEqual(path.read_bytes(), before)

    def test_criterion2_version_fences_are_exact(self):
        """Reader/writer fences match documented versions 1/1; any deviation refuses."""
        Service(self.store)
        before = self.dump()
        with self.store._connection() as db:
            db.execute('BEGIN')
            for options in (
                {'reader_version': 0},
                {'writer_version': 0},
                {'reader_version': 2},
                {'writer_version': 2},
            ):
                with self.subTest(**options):
                    with self.assertRaises(migrations.ExtensionCompatibilityError):
                        migrations.validate(db, **options)
        self.assertEqual(before, self.dump())
        # Documented values match the module constants.
        self.assertEqual(migrations.READER_VERSION, 1)
        self.assertEqual(migrations.WRITER_VERSION, 1)

    # ------------------------------------------------------------------
    # Criterion 3: interruption, retry, and restore-based rollback
    # ------------------------------------------------------------------

    def test_criterion3_interruption_then_retry_then_validate(self):
        """Subprocess exits after each extension's pre checkpoint; retry succeeds.

        Exercises the full combined path: interruption at each of the eight
        checkpoints leaves the DB in the pre-init state; a final successful
        Service startup produces the complete validated ledger, satisfying all
        three criteria simultaneously.
        """
        script = '''
import os, sys
from palimpsest import extension_migrations as m
from palimpsest.service import Service
from palimpsest.store import Store
original = m._checkpoint
def patched(db, name, phase, *args):
    original(db, name, phase, *args)
    if name + ':' + phase == sys.argv[2]:
        os._exit(97)
m._checkpoint = patched
Service(Store(sys.argv[1]))
os._exit(0)
'''
        before = self.dump()
        for name in migrations.EXTENSIONS:
            for phase in ('pre', 'post'):
                result = subprocess.run(
                    [sys.executable, '-c', script, str(self.path), name + ':' + phase],
                    capture_output=True, text=True, timeout=30,
                    env={**os.environ, 'PALIMPSEST_EMBEDDING_ENABLED': '0'},
                )
                self.assertEqual(result.returncode, 97, result.stderr)
                # Criterion 2: DB must be untouched after interrupted startup.
                self.assertEqual(self.dump(), before, f'DB mutated after interrupt at {name}:{phase}')
        # Criterion 3: retry after all interruptions produces a complete ledger.
        Service(self.store)
        # Criterion 1: all checkpoints present; validate() accepts the state.
        with self.store._connection() as db:
            db.execute('BEGIN')
            status = migrations.validate(db)
        self.assertEqual(set(status), set(migrations.EXTENSIONS))

    def test_criterion3_restore_pre_extension_snapshot_reruns_cleanly(self):
        """Restore of a pre-extension snapshot to a fresh disposable path retries.

        The working copy is untouched; the restored path gets a fresh complete
        ledger; the old marker survives and later data does not.  This tests the
        restore-based rollback path from criterion 3.
        """
        marker = self.store.remember('acceptance restore marker', 'test')
        snapshot = Path(self.tmp.name) / 'snap_pre.db'
        restored = Path(self.tmp.name) / 'snap_restored.db'
        with (closing(__import__('sqlite3').connect(str(self.path))) as src,
              closing(__import__('sqlite3').connect(str(snapshot))) as dst):
            src.backup(dst)
        # Advance working copy past extension init.
        Service(self.store)
        self.store.remember('acceptance post-checkpoint data', 'test')
        working_dump = self.dump()
        # Restore snapshot to a separate disposable path.
        with (closing(__import__('sqlite3').connect(str(snapshot))) as src,
              closing(__import__('sqlite3').connect(str(restored))) as dst):
            src.backup(dst)
        # Restored path: no extension checkpoints, only the pre-snapshot marker.
        with closing(__import__('sqlite3').connect(str(restored))) as db:
            self.assertIsNone(
                db.execute("SELECT name FROM sqlite_master WHERE name='service_schema_checkpoints'").fetchone()
            )
            self.assertEqual(db.execute('SELECT count(*) FROM memories').fetchone()[0], 1)
            self.assertEqual(db.execute('SELECT content FROM memories').fetchone()[0], marker['content'])
        # Criterion 3: retry on restored path succeeds; criterion 1 holds.
        restored_store = Store(restored)
        Service(restored_store)
        with restored_store._connection() as db:
            db.execute('BEGIN')
            status = migrations.validate(db)
        self.assertEqual(set(status), set(migrations.EXTENSIONS))
        # Working copy is unchanged.
        self.assertEqual(working_dump, self.dump())

    def test_criterion3_restore_post_checkpoint_snapshot_is_idempotent(self):
        """Restore of a snapshot taken after full init to a disposable path is idempotent.

        Reopen validates without re-running initializers; old memory and the
        complete ledger survive; no evidence is normalised.
        """
        self.store.remember('acceptance checkpoint snapshot marker', 'test')
        Service(self.store)
        snapshot = Path(self.tmp.name) / 'snap_post.db'
        restored = Path(self.tmp.name) / 'snap_post_restored.db'
        with (closing(__import__('sqlite3').connect(str(self.path))) as src,
              closing(__import__('sqlite3').connect(str(snapshot))) as dst):
            src.backup(dst)
        self.store.remember('acceptance after-snapshot data', 'test')
        working_dump = self.dump()
        with (closing(__import__('sqlite3').connect(str(snapshot))) as src,
              closing(__import__('sqlite3').connect(str(restored))) as dst):
            src.backup(dst)
        restored_store = Store(restored)
        with patch('palimpsest.improvements.MemoryImprovements._migrate',
                   side_effect=AssertionError('must not run on already-checkpointed restore')):
            svc = Service(restored_store)
        # Criterion 1: ledger intact, validate holds.
        with restored_store._connection() as db:
            db.execute('BEGIN')
            status = migrations.validate(db)
        self.assertEqual(set(status), set(migrations.EXTENSIONS))
        # Old marker present; later data not in restored path.
        with restored_store._connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM memories').fetchone()[0], 1)
        # Working copy untouched.
        self.assertEqual(working_dump, self.dump())


if __name__ == '__main__':
    unittest.main()
