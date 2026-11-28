"""Synthetic attribution history survives isolated recovery with both core keys."""
from contextlib import redirect_stdout
import fcntl
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

from palimpsest import recovery_drill as recovery
from palimpsest.service import Service
from palimpsest.store import Store
from tests import test_attribution_privacy


class AttributionKeyRecoveryTests(unittest.TestCase):
    setUp = test_attribution_privacy.AttributionPrivacyTests.setUp
    remember = test_attribution_privacy.AttributionPrivacyTests.remember
    retrieve = test_attribution_privacy.AttributionPrivacyTests.retrieve
    rows = test_attribution_privacy.AttributionPrivacyTests.rows

    def prepare(self):
        self.root = Path(self.tmp.name)
        self.source = Path(self.store._path)
        self.backup = self.root / 'backup.db'
        self.restored = self.root / 'restored.db'
        self.evidence = self.root / 'evidence.json'
        self.remember()
        self.aid = self.retrieve()['attributions'][0]['attribution']['id']
        self.history = self.rows()
        self.service.improvements.attribution_feedback(self.aid, usefulness=1, request_id='feedback')
        # Preserve capture custody simultaneously, not as an alternative unit.
        self.service.dispatch('ingest_turn', dict(conversation_id='c', session_id='s', turn_id='t',
                             content='remember that password=synthetic-recovery-secret'),
                             principal=self.principal)
        with self.store._connection() as db:
            self.identity = db.execute("SELECT value FROM schema_meta WHERE key='database_id'").fetchone()[0]

    def key(self, path, suffix='.attribution-key'):
        return Path(str(path) + suffix)

    def save(self):
        return recovery.backup(self.source, self.backup, self.evidence,
                               expected_database_id=self.identity)

    def restore(self):
        return recovery.restore_drill(self.backup, self.restored, self.evidence,
                                      expected_database_id=self.identity)

    def no_restore(self):
        self.assertFalse(self.restored.exists())
        for suffix in ('.capture-key', '.attribution-key'):
            self.assertFalse(os.path.lexists(self.key(self.restored, suffix)))
        self.assertEqual(list(self.root.glob('.recovery-*')), [])

    def test_actual_replay_without_original_database_or_keys(self):
        self.prepare()
        report = self.save()
        self.source.rename(self.root / 'unavailable.db')
        for suffix in ('.capture-key', '.attribution-key'):
            self.key(self.source, suffix).rename(self.root / ('unavailable' + suffix))
        restored = self.restore()
        self.store = Store(self.restored, namespace='n', workspace='w', initialize=False,
                           freshness_policy={'version': 'disabled-test', 'rules': []})
        self.service = Service(self.store, require_principal=True)
        self.assertEqual(self.aid, self.retrieve()['attributions'][0]['attribution']['id'])
        self.assertEqual(self.history, self.rows())
        self.service.improvements.attribution_feedback(self.aid, usefulness=1, request_id='feedback')
        with self.store._connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM attribution_feedback').fetchone()[0], 1)
        serialized = json.dumps([report, restored]) + self.evidence.read_text()
        for suffix, field in (('.capture-key', 'capture_key'), ('.attribution-key', 'attribution_key')):
            self.assertEqual(report[field]['state'], 'included')
            self.assertEqual(report[field], restored[field])
            a, b = self.key(self.backup, suffix), self.key(self.restored, suffix)
            self.assertTrue(a.read_bytes() == b.read_bytes())
            self.assertTrue(a.read_bytes().hex() not in serialized)
            self.assertEqual(b.stat().st_mode & 0o777, 0o600)
            self.assertEqual(b.stat().st_nlink, 1)
            self.assertNotEqual(a.stat().st_ino, b.stat().st_ino)
        self.assertTrue(self.key(self.backup).read_bytes() != self.key(self.backup, '.capture-key').read_bytes())
        self.assertNotIn('Cedar budget', serialized)

    def test_missing_required_source_key_never_generated(self):
        self.prepare()
        self.key(self.source).unlink()
        with self.assertRaises(ValueError):
            self.save()
        self.assertFalse(self.key(self.source).exists())
        self.assertFalse(self.backup.exists())
        self.assertFalse(self.evidence.exists())

    def test_missing_wrong_or_swapped_backup_key_fails_closed(self):
        self.prepare()
        self.save()
        key = self.key(self.backup)
        key.unlink()
        with self.assertRaises(ValueError):
            self.restore()
        self.assertFalse(key.exists())
        self.no_restore()
        for value in (b'x' * 32, self.key(self.backup, '.capture-key').read_bytes()):
            key.write_bytes(value)
            key.chmod(0o600)
            with self.assertRaises(ValueError):
                self.restore()
            self.no_restore()

    def test_unsafe_source_keys_and_locked_key_refuse(self):
        self.prepare()
        key = self.key(self.source)
        saved = key.read_bytes()
        for value in (b'', b'x' * 31, b'x' * 33):
            key.write_bytes(value)
            with self.assertRaises(ValueError):
                self.save()
        key.write_bytes(saved)
        key.chmod(0o644)
        with self.assertRaises(ValueError):
            self.save()
        key.chmod(0o600)
        with key.open('rb') as stream:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(BlockingIOError):
                self.save()
        alias = self.root / 'alias'
        os.link(key, alias)
        with self.assertRaises(ValueError):
            self.save()
        alias.unlink()
        key.rename(alias)
        key.symlink_to(alias)
        with self.assertRaises(OSError):
            self.save()
        self.assertFalse(self.backup.exists())

    def test_collision_and_key_family_alias_refuse_before_database_open(self):
        self.prepare()
        for suffix in ('.attribution-key', '.attribution-key-wal'):
            collision = self.key(self.backup, suffix)
            collision.write_bytes(b'preserve')
            with patch.object(recovery, '_connect', side_effect=AssertionError('must not open')):
                with self.assertRaises(FileExistsError):
                    self.save()
            self.assertEqual(collision.read_bytes(), b'preserve')
            collision.unlink()
        with patch.object(recovery, '_connect', side_effect=AssertionError('must not open')):
            with self.assertRaises(ValueError):
                recovery.backup(self.source, self.backup, self.key(self.source),
                                expected_database_id=self.identity)
        self.save()
        self.key(self.restored).write_bytes(b'preserve')
        with patch.object(recovery, '_connect', side_effect=AssertionError('must not open')):
            with self.assertRaises(FileExistsError):
                self.restore()
        self.assertFalse(self.restored.exists())

    def test_manifest_omission_downgrade_and_tampering_refuse(self):
        self.prepare()
        report = self.save()
        for value in (None, {'state': 'absent'}, {'state': 'included', 'binding': 'bad'}):
            changed = dict(report, attribution_key=value)
            if value is None:
                changed.pop('attribution_key')
            self.evidence.write_text(json.dumps(changed))
            with self.assertRaises(ValueError):
                self.restore()
            self.no_restore()
        self.evidence.write_text(json.dumps(dict(report, version='palimpsest-recovery-v2')))
        with self.assertRaises(ValueError):
            self.restore()
        self.no_restore()

    def test_publication_failure_rolls_back_both_keys_and_database(self):
        self.prepare()
        original = os.link
        def fail(source, target):
            if target == self.evidence:
                raise OSError('synthetic failure')
            return original(source, target)
        with patch.object(recovery.os, 'link', side_effect=fail), self.assertRaises(OSError):
            self.save()
        for path in (self.backup, self.key(self.backup), self.key(self.backup, '.capture-key'), self.evidence):
            self.assertFalse(path.exists())
        self.assertEqual(list(self.root.glob('.recovery-*')), [])

    def test_restore_publication_race_preserves_foreign_key_and_removes_owned_outputs(self):
        self.prepare()
        self.save()
        original = os.link
        def fail(source, target):
            if target == self.key(self.restored):
                target.write_bytes(b'concurrent-existing')
                raise FileExistsError('synthetic race')
            return original(source, target)
        with patch.object(recovery.os, 'link', side_effect=fail), self.assertRaises(FileExistsError):
            self.restore()
        self.assertFalse(self.restored.exists())
        self.assertFalse(self.key(self.restored, '.capture-key').exists())
        self.assertEqual(self.key(self.restored).read_bytes(), b'concurrent-existing')
        self.assertTrue(self.backup.exists())
        self.assertTrue(self.key(self.backup).exists())
        self.assertEqual(list(self.root.glob('.recovery-*')), [])

    def test_backup_is_read_only_and_restore_rejects_unsafe_key(self):
        self.prepare()
        before = self.source.read_bytes()
        key = self.key(self.source).read_bytes()
        self.save()
        self.assertTrue(before == self.source.read_bytes())
        self.assertTrue(key == self.key(self.source).read_bytes())
        backup_key = self.key(self.backup)
        backup_key.chmod(0o644)
        with self.assertRaises(ValueError):
            self.restore()
        self.no_restore()
        backup_key.chmod(0o600)
        backup_key.unlink()
        backup_key.mkdir()
        with self.assertRaises((ValueError, OSError)):
            self.restore()
        backup_key.rmdir()
        os.mkfifo(backup_key, 0o600)
        with self.assertRaises(ValueError):
            self.restore()
        self.no_restore()

    def test_key_bindings_are_role_separated(self):
        self.prepare()
        # Even identical operator-supplied bytes cannot substitute evidence
        # between roles. No real key values are printed on failure.
        self.key(self.source).write_bytes(self.key(self.source, '.capture-key').read_bytes())
        report = self.save()
        self.assertTrue(report['capture_key']['binding'] != report['attribution_key']['binding'])
        report['attribution_key'] = report['capture_key']
        self.evidence.write_text(json.dumps(report))
        with self.assertRaises(ValueError):
            self.restore()
        self.no_restore()

    def test_cli_subprocess_and_sanitized_failure(self):
        self.prepare()
        for operation, source, target in [('backup', self.source, self.backup),
                                          ('restore-drill', self.backup, self.restored)]:
            result = subprocess.run([sys.executable, '-m', 'palimpsest.recovery_drill', operation,
                                     str(source), str(target), '--evidence', str(self.evidence),
                                     '--expected-database-id', self.identity],
                                    capture_output=True, text=True, timeout=20)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)['attribution_key']['state'], 'included')
            self.assertTrue(self.key(source).read_bytes().hex() not in result.stdout + result.stderr)
        self.key(self.backup).unlink()
        with redirect_stdout(io.StringIO()) as output:
            code = recovery.main(['restore-drill', str(self.backup), str(self.root / 'failed.db'),
                                  '--evidence', str(self.evidence), '--expected-database-id', self.identity])
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(output.getvalue())['status'], 'error')

    def test_optional_key_preserved_without_events_and_keyless_is_explicit(self):
        self.root = Path(self.tmp.name)
        source, target, restored = self.root / 'empty.db', self.root / 'copy.db', self.root / 'drill.db'
        store = Store(source)
        with store._connection() as db:
            identity = db.execute("SELECT value FROM schema_meta WHERE key='database_id'").fetchone()[0]
        for included in (False, True):
            with self.subTest(included=included):
                if included:
                    fd = os.open(self.key(source), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                    with os.fdopen(fd, 'wb') as stream:
                        stream.write(os.urandom(32))
                evidence = self.root / ('manifest-' + str(included))
                report = recovery.backup(source, target, evidence, expected_database_id=identity)
                self.assertEqual(report['attribution_key']['state'], 'included' if included else 'absent')
                recovery.restore_drill(target, restored, evidence, expected_database_id=identity)
                self.assertEqual(self.key(restored).exists(), included)
                target.unlink()
                restored.unlink()
                if included:
                    self.key(target).unlink()
                    self.key(restored).unlink()


if __name__ == '__main__':
    unittest.main()
