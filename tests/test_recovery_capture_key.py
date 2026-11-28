"""Recovery of disposable sensitive-turn receipts through the real ingest path."""
from contextlib import closing, redirect_stdout
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from contracts.operations import IdempotencyConflict
from palimpsest import recovery_drill as recovery
from palimpsest.service import Service
from palimpsest.store import Store


class CaptureKeyRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.source = self.root / 'source.db'
        self.backup = self.root / 'backup.db'
        self.restored = self.root / 'restored.db'
        self.evidence = self.root / 'evidence.json'
        self.store = Store(self.source, namespace='synthetic', workspace='w')
        self.args = dict(conversation_id='c', session_id='s', turn_id='t',
                         content='remember that password=synthetic-recovery-secret')
        self.receipt = Service(self.store).dispatch('ingest_turn', dict(self.args, request_id='original'))
        with closing(sqlite3.connect(self.source)) as db:
            self.identity = db.execute("SELECT value FROM schema_meta WHERE key='database_id'").fetchone()[0]

    def key(self, path):
        return Path(str(path) + '.capture-key')

    def save(self):
        return recovery.backup(self.source, self.backup, self.evidence,
                               expected_database_id=self.identity)

    def restore(self):
        return recovery.restore_drill(self.backup, self.restored, self.evidence,
                                      expected_database_id=self.identity)

    def assert_no_outputs(self):
        for path in (self.backup, self.restored, self.evidence,
                     self.key(self.backup), self.key(self.restored)):
            self.assertFalse(os.path.lexists(path))
        self.assertEqual(list(self.root.glob('.recovery-*')), [])

    def test_actual_replay_after_original_database_and_key_are_unavailable(self):
        report = self.save()
        self.assertTrue(self.key(self.backup).exists())
        self.source.rename(self.root / 'unavailable.db')
        self.key(self.source).rename(self.root / 'unavailable.key')
        restored_report = self.restore()
        service = Service(Store(self.restored, namespace='synthetic', workspace='w', initialize=False))
        with service.store._connection() as db:
            before = '\n'.join(db.iterdump())
        for request in ({}, {'request_id': 'original'}, {'request_id': 'different'}):
            self.assertEqual(service.dispatch('ingest_turn', dict(self.args, **request)), self.receipt)
        with self.assertRaises(IdempotencyConflict):
            service.dispatch('ingest_turn', dict(self.args, content='remember that password=synthetic-changed'))
        with service.store._connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM source_turns').fetchone()[0], 1)
            self.assertNotIn('synthetic-recovery-secret', '\n'.join(db.iterdump()))
        for path in (self.key(self.backup), self.key(self.restored)):
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(path.stat().st_nlink, 1)
        serialized = json.dumps([report, restored_report]) + self.evidence.read_text() + before
        self.assertNotIn('synthetic-recovery-secret', serialized)
        # Never place raw key bytes in diagnostics, even on assertion failure.
        self.assertTrue(self.key(self.backup).read_bytes() == self.key(self.restored).read_bytes())
        self.assertTrue(self.key(self.backup).read_bytes().hex() not in serialized)

    def test_required_missing_source_key_refuses_without_creating_one(self):
        self.key(self.source).unlink()
        with self.assertRaises((ValueError, FileNotFoundError)):
            self.save()
        self.assertFalse(self.key(self.source).exists())
        self.assert_no_outputs()

    def test_invalid_key_file_types_permissions_lengths_and_links_refuse(self):
        key = self.key(self.source)
        saved = key.read_bytes()
        for invalid in (b'', b'x' * 31, b'x' * 33):
            key.write_bytes(invalid)
            with self.assertRaises(ValueError):
                self.save()
            self.assert_no_outputs()
        key.write_bytes(saved)
        key.chmod(0o644)
        with self.assertRaises((ValueError, PermissionError)):
            self.save()
        key.chmod(0o600)
        alias = self.root / 'alias'
        os.link(key, alias)
        with self.assertRaises((ValueError, PermissionError)):
            self.save()
        alias.unlink()
        key.rename(alias)
        key.symlink_to(alias)
        with self.assertRaises((ValueError, OSError)):
            self.save()
        self.assert_no_outputs()

    def test_missing_wrong_or_unsafe_backup_key_refuses_without_restore(self):
        self.save()
        key = self.key(self.backup)
        saved = key.read_bytes()
        key.unlink()
        with self.assertRaises((ValueError, FileNotFoundError)):
            self.restore()
        self.assertFalse(self.restored.exists())
        key.write_bytes(b'x' * 32)
        key.chmod(0o600)
        with self.assertRaises(ValueError):
            self.restore()
        self.assertFalse(self.restored.exists())
        key.write_bytes(saved)
        key.chmod(0o644)
        with self.assertRaises((ValueError, PermissionError)):
            self.restore()
        self.assertFalse(self.restored.exists())

    def test_existing_restore_key_never_overwritten(self):
        self.save()
        self.key(self.restored).write_bytes(b'preserve-existing')
        with self.assertRaises(FileExistsError):
            self.restore()
        self.assertFalse(self.restored.exists())
        self.assertEqual(self.key(self.restored).read_bytes(), b'preserve-existing')

    def test_key_output_alias_and_orphan_key_are_refused(self):
        with self.assertRaises(ValueError):
            recovery.backup(self.source, self.backup, self.key(self.source),
                            expected_database_id=self.identity)
        self.key(self.backup).write_bytes(b'preserve')
        with self.assertRaises(FileExistsError):
            self.save()
        self.assertFalse(self.backup.exists())
        self.assertEqual(self.key(self.backup).read_bytes(), b'preserve')

    def test_manifest_publication_failure_removes_owned_database_and_key(self):
        original = os.link
        def fail(source, target):
            if target == self.evidence:
                raise OSError('synthetic publication failure')
            return original(source, target)
        with patch.object(recovery.os, 'link', side_effect=fail), self.assertRaises(OSError):
            self.save()
        self.assert_no_outputs()

    def test_cli_errors_never_print_key_or_raw_content(self):
        self.key(self.source).chmod(0o644)
        with redirect_stdout(io.StringIO()) as output:
            status = recovery.main(['backup', str(self.source), str(self.backup), '--evidence',
                                    str(self.evidence), '--expected-database-id', self.identity])
        self.assertEqual(status, 1)
        report = json.loads(output.getvalue())
        self.assertEqual(report['status'], 'error')
        self.assertNotIn('synthetic-recovery-secret', output.getvalue())
        self.assert_no_outputs()


    def test_cli_subprocess_backup_restore_and_actual_replay(self):
        for operation, source, target in [('backup', self.source, self.backup),
                                          ('restore-drill', self.backup, self.restored)]:
            result = subprocess.run([sys.executable, '-m', 'palimpsest.recovery_drill', operation,
                                     str(source), str(target), '--evidence', str(self.evidence),
                                     '--expected-database-id', self.identity],
                                    capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)['capture_key']['state'], 'included')
            self.assertNotIn('synthetic-recovery-secret', result.stdout + result.stderr)
        reopened = Store(self.restored, namespace='synthetic', workspace='w', initialize=False)
        self.assertEqual(Service(reopened).dispatch('ingest_turn', self.args), self.receipt)

    def test_keyless_snapshot_is_explicit_and_does_not_generate_keys(self):
        plain = self.root / 'plain.db'
        store = Store(plain, namespace='synthetic', workspace='w')
        with store._connection() as db:
            identity = db.execute("SELECT value FROM schema_meta WHERE key='database_id'").fetchone()[0]
        report = recovery.backup(plain, self.backup, self.evidence, expected_database_id=identity)
        self.assertEqual(report['capture_key'], {'state': 'absent'})
        recovery.restore_drill(self.backup, self.restored, self.evidence, expected_database_id=identity)
        for path in (plain, self.backup, self.restored):
            self.assertFalse(self.key(path).exists())

    def test_legacy_or_downgraded_key_evidence_never_certifies_replay(self):
        report = self.save()
        for change in ({'version': 'palimpsest-recovery-v1'},
                       {'capture_key': {'state': 'absent'}}, {'capture_key': None}):
            self.evidence.write_text(json.dumps(dict(report, **change)))
            with self.assertRaises(ValueError):
                self.restore()
            self.assertFalse(self.restored.exists())
            self.assertFalse(self.key(self.restored).exists())

    def test_restore_key_publication_failure_removes_only_owned_database(self):
        self.save()
        original = os.link
        def fail(source, target):
            if target == self.key(self.restored):
                target.write_bytes(b'concurrent-existing')
                raise FileExistsError('synthetic key race')
            return original(source, target)
        with patch.object(recovery.os, 'link', side_effect=fail), self.assertRaises(FileExistsError):
            self.restore()
        self.assertFalse(self.restored.exists())
        self.assertEqual(self.key(self.restored).read_bytes(), b'concurrent-existing')
        self.assertTrue(self.backup.exists())
        self.assertTrue(self.key(self.backup).exists())


if __name__ == '__main__':
    unittest.main()
