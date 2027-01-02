"""Launcher state, static preflight, and repair ordering tests (no network, no live profile)."""
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from palimpsest import launcher


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def candidate(root: Path, *, mcp: str = '1.30.0', requires: str = 'mcp>=1.12,<2',
              top_level: str = 'top_level.txt', pyvenv: bool = True,
              system_site: bool = False, decoy: bool = False,
              second_dist_info: bool = False, entry: bool = True) -> Path:
    """A fabricated venv layout good enough for the static checks."""
    prefix = root / 'venv'
    if pyvenv:
        _write(prefix / 'pyvenv.cfg',
               f'include-system-site-packages = {"true" if system_site else "false"}\n'
               f'executable = {sys.executable}\nversion = 3.12.0\n')
    sp = prefix / 'lib' / 'python3.12' / 'site-packages'
    sp.mkdir(parents=True, exist_ok=True)
    (sp / 'adapters').mkdir(exist_ok=True)
    (sp / 'palimpsest').mkdir(exist_ok=True)
    info = sp / 'palimpsest_memory-0.17.1.dist-info'
    _write(info / 'METADATA', f'Metadata-Version: 2.1\nName: palimpsest-memory\nVersion: 0.17.1\n'
                              f'Requires-Dist: {requires}; extra == "mcp"\n\nbody\n')
    if top_level == 'top_level.txt':
        _write(info / 'top_level.txt', 'adapters\npalimpsest\n')
    else:
        _write(info / 'RECORD', 'adapters/__init__.py,,\npalimpsest/__init__.py,,\n'
                                '../../../bin/palimpsest,,\n'
                                'palimpsest_memory-0.17.1.dist-info/METADATA,,\n')
    if second_dist_info:
        _write(sp / 'palimpsest_memory-0.16.0.dist-info' / 'METADATA',
               'Metadata-Version: 2.1\nName: palimpsest-memory\nVersion: 0.16.0\n')
    _write(sp / f'mcp-{mcp}.dist-info' / 'METADATA',
           f'Metadata-Version: 2.1\nName: mcp\nVersion: {mcp}\n')
    _write(sp / f'mcp-{mcp}.dist-info' / 'top_level.txt', 'mcp\n')
    if decoy:
        _write(sp / 'decoy_adapters-0.0.1.dist-info' / 'METADATA',
               'Metadata-Version: 2.1\nName: decoy-adapters\nVersion: 0.0.1\n')
        _write(sp / 'decoy_adapters-0.0.1.dist-info' / 'RECORD', 'adapters/__init__.py,,\n')
    if entry:
        _write(prefix / 'bin' / 'python', '#!/bin/sh\nexit 0\n')
        (prefix / 'bin' / 'python').chmod(0o755)
    return prefix


class PreflightTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)

    def test_accepts_well_formed_candidate(self):
        target = launcher.preflight(candidate(self.root))
        self.assertEqual(target['installed_version'], '0.17.1')
        self.assertEqual(target['mcp_version'], '1.30.0')
        self.assertEqual(target['module'], 'adapters.palimpsest_mcp')

    def test_collision_names_both_distributions(self):
        with self.assertRaises(launcher.LauncherError) as caught:
            launcher.preflight(candidate(self.root, decoy=True))
        message = str(caught.exception)
        self.assertIn('collision', message)
        self.assertIn('adapters', message)
        self.assertIn('decoy_adapters', message)
        self.assertIn('palimpsest_memory', message)

    def test_record_fallback_detects_collision_without_top_level_txt(self):
        prefix = candidate(self.root, top_level='RECORD', decoy=True)
        with self.assertRaises(launcher.LauncherError) as caught:
            launcher.preflight(prefix)
        self.assertIn('collision', str(caught.exception))

    def test_declared_range_rejects_wrong_major(self):
        with self.assertRaises(launcher.LauncherError) as caught:
            launcher.preflight(candidate(self.root, mcp='2.3.0'))
        self.assertIn('palimpsest requires >=1.12,<2', str(caught.exception))

    def test_missing_sdk_is_named(self):
        prefix = candidate(self.root)
        for info in (prefix / 'lib/python3.12/site-packages').glob('mcp-*.dist-info'):
            for path in sorted(info.rglob('*'), reverse=True):
                path.unlink() if path.is_file() else path.rmdir()
            info.rmdir()
        with self.assertRaises(launcher.LauncherError) as caught:
            launcher.preflight(prefix)
        self.assertIn('mcp not installed (required by palimpsest-mcp)', str(caught.exception))

    def test_include_system_site_packages_is_ambiguous(self):
        with self.assertRaises(launcher.LauncherError) as caught:
            launcher.preflight(candidate(self.root, system_site=True))
        self.assertIn('include-system-site-packages', str(caught.exception))

    def test_missing_pyvenv_is_ambiguous(self):
        with self.assertRaises(launcher.LauncherError) as caught:
            launcher.preflight(candidate(self.root, pyvenv=False))
        self.assertIn('no pyvenv.cfg', str(caught.exception))

    def test_two_dist_infos_are_ambiguous(self):
        with self.assertRaises(launcher.LauncherError) as caught:
            launcher.preflight(candidate(self.root, second_dist_info=True))
        self.assertIn('dist-info', str(caught.exception))

    def test_missing_entry_is_named(self):
        with self.assertRaises(launcher.LauncherError) as caught:
            launcher.preflight(candidate(self.root, entry=False))
        self.assertIn('no python entry', str(caught.exception))


class StateTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.path = Path(scratch.name) / 'mcp-stdio'

    def test_shim_execs_the_agreed_argv(self):
        launcher.write_state(self.path, {'entry': '/opt/venv/bin/python'}, expected_generation=None)
        text = self.path.read_text()
        self.assertTrue(text.startswith('#!/bin/sh\n'))
        self.assertIn('exec "$target" -I -X utf8 -m adapters.palimpsest_mcp "$@"', text)
        self.assertIn('# generation: 1', text)
        self.assertTrue(os.access(self.path, os.X_OK))
        self.assertEqual(launcher.read_state(self.path)['target'], '/opt/venv/bin/python')

    def test_second_write_bumps_generation_and_records_previous(self):
        launcher.write_state(self.path, {'entry': '/a/bin/python'}, expected_generation=None)
        launcher.write_state(self.path, {'entry': '/b/bin/python'}, expected_generation=1)
        self.assertEqual(launcher.read_state(self.path)['generation'], 2)
        self.assertIn("/a/bin/python", self.path.with_name(self.path.name + '.previous').read_text())

    def test_stale_generation_is_refused(self):
        launcher.write_state(self.path, {'entry': '/a/bin/python'}, expected_generation=None)
        before = self.path.read_bytes()
        with self.assertRaises(launcher.LauncherError):
            launcher.write_state(self.path, {'entry': '/b/bin/python'}, expected_generation=0)
        self.assertEqual(self.path.read_bytes(), before)

    def test_foreign_json_state_is_refused_untouched(self):
        foreign = json.dumps({'version': 1, 'generation': 4, 'target': {'entry': '/x/bin/python'}}) + '\n'
        _write(self.path, foreign)
        with self.assertRaises(launcher.LauncherError) as caught:
            launcher.read_state(self.path)
        self.assertIn('did not generate', str(caught.exception))
        with self.assertRaises(launcher.LauncherError):
            launcher.write_state(self.path, {'entry': '/b/bin/python'}, expected_generation=4)
        self.assertEqual(self.path.read_text(), foreign)

    def test_unsupported_schema_is_refused(self):
        _write(self.path, '#!/bin/sh\n# schema: 99\nexec /bin/true\n')
        with self.assertRaises(launcher.LauncherError) as caught:
            launcher.read_state(self.path)
        self.assertIn('unsupported schema 99', str(caught.exception))

    def test_symlinked_state_is_refused(self):
        real = self.path.with_name('real-shim')
        _write(real, '#!/bin/sh\n')
        self.path.symlink_to(real)
        with self.assertRaises(launcher.LauncherError):
            launcher.read_state(self.path)

    def test_same_target_is_a_verification_not_a_generation_change(self):
        launcher.write_state(self.path, {'entry': '/a/bin/python'}, expected_generation=None)
        first = self.path.read_bytes()
        again = launcher.write_state(self.path, {'entry': '/a/bin/python'},
                                     expected_generation=1)
        self.assertFalse(again['rewritten'])
        self.assertEqual(launcher.read_state(self.path)['generation'], 1)
        self.assertEqual(self.path.read_bytes(), first)
        self.assertFalse(self.path.with_name(self.path.name + '.previous').exists())

    def test_hostile_utf8_entry_roundtrips_through_the_shell(self):
        entry = str(self.path.parent / 'vé nv' / 'bin' / 'python')
        (self.path.parent / 'vé nv' / 'bin').mkdir(parents=True)
        stub = self.path.parent / 'vé nv' / 'bin' / 'python'
        stub.write_text(f'#!{sys.executable}\nimport sys\nprint("started")\n')
        stub.chmod(0o755)
        launcher.write_state(self.path, {'entry': entry}, expected_generation=None)
        text = self.path.read_text()
        self.assertIn(entry, text)
        result = subprocess.run([str(self.path)], capture_output=True, text=True, timeout=20,
                                env={'PATH': '/nonexistent', 'HOME': str(self.path.parent)})
        self.assertEqual(result.stdout.strip(), 'started')

    def test_state_directory_must_be_owner_private_and_is_never_chmodded(self):
        shared = self.path.parent / 'shared'
        shared.mkdir()
        os.chmod(shared, 0o777)
        with self.assertRaises(ValueError) as caught:
            launcher.common.write_launcher(shared / 'mcp-stdio',
                                           argv=['/a/bin/python'], probe=False)
        self.assertIn('group- or world-writable', str(caught.exception))
        self.assertEqual(shared.stat().st_mode & 0o777, 0o777)
        self.assertFalse((shared / 'mcp-stdio').exists())

    def test_lock_file_must_be_a_regular_file_owned_by_the_user(self):
        target = self.path.parent / 'real.lock'
        target.write_text('')
        os.symlink('real.lock', str(self.path) + '.lock')
        with self.assertRaises(ValueError) as caught:
            launcher.common.write_launcher(self.path, argv=['/a/bin/python'], probe=False)
        self.assertIn('not a regular file', str(caught.exception))
        self.assertFalse(self.path.exists())

    def test_apostrophe_in_the_state_path_keeps_the_hint_copy_pasteable(self):
        awkward = self.path.parent / "od'd" / 'mcp-stdio'
        launcher.write_state(awkward, {'entry': '/nonexistent/bin/python'},
                             expected_generation=None)
        text = awkward.read_text()
        self.assertEqual(launcher.common.validate_shim(awkward.read_bytes(), state=awkward),
                         '/nonexistent/bin/python')
        self.assertIn('palimpsest repair --state', text)
        result = subprocess.run([str(awkward)], capture_output=True, text=True, timeout=20,
                                env={'PATH': '/nonexistent', 'HOME': str(self.path.parent)})
        self.assertEqual(result.returncode, 78)
        self.assertEqual(len(result.stderr.splitlines()), 1)
        command = result.stderr.split('re-run: ', 1)[1].strip().strip('"')
        self.assertEqual(subprocess.run(['/bin/sh', '-c', f'printf %s {command}'],
                                        capture_output=True).returncode, 0)

    def test_lock_is_released_after_write(self):
        launcher.write_state(self.path, {'entry': '/a/bin/python'}, expected_generation=None)
        self.assertFalse(launcher.lock_is_held(self.path))
        self.assertEqual(sorted(p.name for p in self.path.parent.iterdir()),
                         ['mcp-stdio', 'mcp-stdio.lock'])


class StateDirectoryTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)

    def test_existing_directory_permissions_are_not_changed(self):
        shared = self.root / 'shared'
        shared.mkdir()
        os.chmod(shared, 0o755)
        launcher.write_state(shared / 'mcp-stdio', {'entry': '/opt/v/bin/python'}, expected_generation=None)
        self.assertEqual(stat.S_IMODE(shared.stat().st_mode), 0o755)

    def test_created_directories_are_private(self):
        launcher.write_state(self.root / 'a' / 'b' / 'mcp-stdio',
                             {'entry': '/opt/v/bin/python'}, expected_generation=None)
        self.assertEqual(stat.S_IMODE((self.root / 'a').stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((self.root / 'a' / 'b').stat().st_mode), 0o700)

    def test_world_writable_directory_is_refused(self):
        world = self.root / 'world'
        world.mkdir()
        os.chmod(world, 0o777)
        with self.assertRaises(launcher.LauncherError) as caught:
            launcher.write_state(world / 'mcp-stdio', {'entry': '/opt/v/bin/python'}, expected_generation=None)
        self.assertIn('world-writable', str(caught.exception))

    def test_apostrophe_state_path_gets_an_unquoted_diagnostic(self):
        state = self.root / "it's a state"
        launcher.write_state(state, {'entry': '/missing/bin/python'}, expected_generation=None)
        result = subprocess.run([str(state), '--db', str(self.root / 'x.sqlite3')],
                                capture_output=True, text=True,
                                env={'HOME': str(self.root), 'PATH': '/usr/bin:/bin'})
        lines = [line for line in result.stderr.splitlines() if line.strip()]
        self.assertEqual(result.returncode, 78)
        self.assertEqual(result.stdout, '')
        self.assertEqual(len(lines), 1)
        self.assertIn('palimpsest repair --state', lines[0])
        # Whatever the quoting style, the printed command must be pasteable and
        # must resolve to exactly this state path.
        command = lines[0].split('re-run: ', 1)[1].strip().strip('"')
        parsed = subprocess.run(['/bin/sh', '-c', f'printf %s {command}'],
                                capture_output=True, text=True)
        self.assertEqual(parsed.returncode, 0, command)
        self.assertTrue(parsed.stdout.endswith(str(state)), parsed.stdout)


class RollbackValidationTests(unittest.TestCase):
    """Rollback must revalidate the previous shim, never reactivate it verbatim."""

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.path = Path(scratch.name) / 'mcp-stdio'
        launcher.write_state(self.path, {'entry': '/a/bin/python'}, expected_generation=None)
        launcher.write_state(self.path, {'entry': '/b/bin/python'}, expected_generation=1)
        self.previous = self.path.with_name(self.path.name + '.previous')

    def test_appended_command_in_previous_is_refused_untouched(self):
        tampered = self.previous.read_bytes() + b'rm -rf /tmp/anything\n'
        self.previous.write_bytes(tampered)
        active = self.path.read_bytes()
        with self.assertRaises(launcher.LauncherError) as caught:
            launcher.rollback(self.path, timeout=1)
        self.assertIn('not exactly one generated shim', str(caught.exception))
        self.assertEqual(self.path.read_bytes(), active)

    def test_appended_command_in_active_state_is_refused_on_read(self):
        tampered = self.path.read_bytes() + b'echo injected\n'
        self.path.write_bytes(tampered)
        with self.assertRaises(launcher.LauncherError):
            launcher.read_state(self.path)

    def test_altered_exec_line_is_refused(self):
        self.previous.write_bytes(
            self.previous.read_bytes().replace(b'exec "$target"', b'exec "/bin/sh"'))
        with self.assertRaises(launcher.LauncherError):
            launcher.read_state(self.previous)

    def test_rollback_cannot_overwrite_a_retarget_during_verification(self):
        def retarget(argv, timeout):
            self.assertEqual(argv, ['/a/bin/python'])
            launcher.write_state(self.path, {'entry': '/c/bin/python'}, expected_generation=2)

        with patch.object(launcher, 'verify_target', side_effect=retarget):
            with self.assertRaisesRegex(launcher.LauncherError, 'changed during verification'):
                launcher.rollback(self.path)
        self.assertEqual(launcher.read_state(self.path)['generation'], 3)
        self.assertIn('/c/bin/python', self.path.read_text())
        self.assertIn('/b/bin/python', self.previous.read_text())

    def test_rollback_refuses_a_replaced_previous_copy(self):
        active = self.path.read_bytes()

        def replace_previous(argv):
            self.previous.write_bytes(active)

        with self.assertRaisesRegex(ValueError, 'changed during verification'):
            launcher.common.rollback_launcher(self.path, verify=replace_previous)
        self.assertEqual(self.path.read_bytes(), active)
        self.assertEqual(self.previous.read_bytes(), active)

    def test_rollback_writes_a_fresh_generation(self):
        before = self.path.read_bytes()
        result = launcher.common.rollback_launcher(self.path)
        self.assertTrue(result['rolled_back'])
        self.assertEqual(result['target'], '/a/bin/python')
        self.assertEqual(launcher.read_state(self.path)['generation'], 3)
        self.assertIn("/b/bin/python", self.previous.read_text())
        self.assertNotEqual(self.path.read_bytes(), before)


class RepairOrderingTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.state = self.root / 'launcher.json'

    def test_refuses_outside_a_venv(self):
        with patch.object(sys, 'prefix', '/usr'), patch.object(sys, 'base_prefix', '/usr'):
            with self.assertRaises(launcher.LauncherError) as caught:
                launcher.repair(self.state)
        self.assertIn('must run from inside the replacement venv', str(caught.exception))
        self.assertFalse(self.state.exists())

    def test_rejection_leaves_state_byte_identical_and_lock_released(self):
        launcher.write_state(self.state, {'entry': '/old/bin/python', 'prefix': '/old'},
                             expected_generation=None)
        before = self.state.read_bytes()
        # A refused candidate must not touch the shim, whatever the verdict was.
        with patch.object(launcher, 'venv_prefix', return_value=Path('/replacement')), \
                patch.object(launcher, 'preflight',
                             side_effect=launcher.LauncherError('rejected candidate')):
            with self.assertRaises(launcher.LauncherError):
                launcher.repair(self.state, timeout=2)
        self.assertEqual(self.state.read_bytes(), before)
        self.assertFalse(launcher.lock_is_held(self.state))

    def test_viability_rejects_an_interpreter_that_cannot_start(self):
        entry = self.root / 'bin' / 'python'
        _write(entry, '#!/bin/sh\necho "Fatal Python error: init_fs_encoding" >&2\nexit 1\n')
        entry.chmod(0o755)
        with self.assertRaises(launcher.LauncherError) as caught:
            launcher.viability(entry, self.root)
        self.assertIn('not viable', str(caught.exception))

    def test_handshake_classifies_early_exit(self):
        entry = self.root / 'bin' / 'python'
        _write(entry, '#!/bin/sh\nexit 1\n')
        entry.chmod(0o755)
        outcome = launcher.handshake(entry, self.root / 'probe.sqlite3', timeout=3)
        self.assertEqual(outcome['class'], 'early_exit')
        self.assertEqual(outcome['exit'], 1)

    def test_handshake_classifies_timeout_without_hanging(self):
        entry = self.root / 'bin' / 'python'
        _write(entry, '#!/bin/sh\nexec sleep 30\n')
        entry.chmod(0o755)
        started = __import__('time').monotonic()
        outcome = launcher.handshake(entry, self.root / 'probe.sqlite3', timeout=1)
        elapsed = __import__('time').monotonic() - started
        self.assertEqual(outcome['class'], 'timeout')
        self.assertLess(elapsed, 6)


if __name__ == '__main__':
    unittest.main()
