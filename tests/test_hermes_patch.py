"""The Hermes preparer must only modify a clean, explicitly selected checkout."""
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from palimpsest import hermes_patch as compat


class HermesPatchTests(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        parent = Path(temp.name)
        self.root = parent / 'checkout'
        self.root.mkdir()
        self.notes = self.root / 'notes.txt'
        self.notes.write_text('notes\n')
        self.path = self.root / 'storage.txt'
        self.path.write_text('file\n')
        self.git('init', '-q')
        self.git('add', '.')
        self.git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid', 'commit', '-qm', 'fixture')
        self.base = self.git('rev-parse', 'HEAD').strip()
        self.path.write_text('authority\n')
        self.pinned = parent / 'release.patch'
        self.pinned.write_text(self.git('diff', '--binary'))
        self.git('restore', 'storage.txt')
        self.addCleanup(patch.stopall)
        patch.object(compat, 'HERMES_BASE', self.base).start()
        patch.object(compat, 'PATCH', self.pinned).start()

    def git(self, *args):
        return subprocess.check_output(['git', '-C', str(self.root), *args], text=True)

    def test_check_then_apply_then_readback(self):
        self.assertFalse(compat.prepare_hermes(self.root, check=True)['applied'])
        self.assertEqual(self.path.read_text(), 'file\n')
        self.assertTrue(compat.prepare_hermes(self.root)['applied'])
        self.assertEqual(self.path.read_text(), 'authority\n')
        self.assertTrue(compat.prepare_hermes(self.root)['already_prepared'])

    def test_refuses_dirty_checkout(self):
        (self.root / 'user.txt').write_text('existing data\n')
        with self.assertRaisesRegex(compat.HermesPatchError, 'local changes'):
            compat.prepare_hermes(self.root)
        self.assertEqual(self.path.read_text(), 'file\n')

    def test_prepared_checkout_with_unrelated_tracked_edit_is_refused(self):
        compat.prepare_hermes(self.root)
        self.notes.write_text('changed\n')
        with self.assertRaisesRegex(compat.HermesPatchError, 'local changes'):
            compat.prepare_hermes(self.root)
        self.assertEqual(self.path.read_text(), 'authority\n')
        self.assertEqual(self.notes.read_text(), 'changed\n')

    def test_prepared_checkout_with_extra_line_in_a_patched_file_is_refused(self):
        compat.prepare_hermes(self.root)
        self.path.write_text('authority\nextra\n')
        with self.assertRaisesRegex(compat.HermesPatchError, 'local changes'):
            compat.prepare_hermes(self.root)
        self.assertEqual(self.path.read_text(), 'authority\nextra\n')

    def test_prepared_checkout_with_untracked_file_is_refused(self):
        compat.prepare_hermes(self.root)
        (self.root / 'user.txt').write_text('existing data\n')
        with self.assertRaisesRegex(compat.HermesPatchError, 'local changes'):
            compat.prepare_hermes(self.root)

    def test_prepared_checkout_check_mode_is_refused_without_writing(self):
        compat.prepare_hermes(self.root)
        self.notes.write_text('changed\n')
        with self.assertRaisesRegex(compat.HermesPatchError, 'local changes'):
            compat.prepare_hermes(self.root, check=True)
        self.assertEqual(self.notes.read_text(), 'changed\n')

    def test_refuses_a_different_commit_and_subdirectory(self):
        (self.root / 'nested').mkdir()
        with self.assertRaisesRegex(compat.HermesPatchError, 'root'):
            compat.prepare_hermes(self.root / 'nested')
        with patch.object(compat, 'HERMES_BASE', '0' * 40), self.assertRaises(compat.HermesPatchError):
            compat.prepare_hermes(self.root)
        self.assertEqual(self.path.read_text(), 'file\n')