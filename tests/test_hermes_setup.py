"""Hermes setup ownership and rollback tests, with no live profile access."""
import json
import os
import sys
import tempfile
import unittest
from contextlib import ExitStack
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

from palimpsest.hermes_setup import HermesSetupError, _probe, install_hermes
from tests.test_authority_client import authority_fixture

RECEIPT = '.palimpsest-ownership.json'
UI_FILES = ('dashboard/manifest.json', 'dashboard/plugin_api.py', 'dashboard/dist/library-v4.js',
            'dashboard/dist/library-v3.css', 'desktop/plugin.js')
SOURCE_UI = Path(__file__).resolve().parents[1] / 'integrations' / 'hermes' / 'ui'


class HermesSetupTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.home = self.root / 'profile'
        self.home.mkdir(mode=0o700)
        self.target = self.home / 'plugins' / 'palimpsest'
        self.files = self.root / 'payload'
        self.files.mkdir()
        for name in ('hermes_authority.py', 'hermes_authority_store.py', 'authority_client.py'):
            (self.files / name).write_text('# public package fixture\n')
        for role in ('read', 'write'):
            token = self.home / (role + '.token')
            token.write_text(role[0] * 32 + '\n')
            token.chmod(0o600)

    def install(self, endpoint, *, version='0.0.0', select=None, activation_error=None,
                real_activation=False, **options):
        """Install with stubbed host commands; pass *activation_error* to fail verification."""
        with ExitStack() as stack:
            stack.enter_context(patch('palimpsest.hermes_setup._verify_host'))
            if not real_activation:
                stack.enter_context(patch('palimpsest.hermes_setup._probe', return_value={
                    'native_store_api': False, 'plugin_provider_api': True,
                    'provider': None, 'manual_approval': None, 'memory': {},
                }))
            stack.enter_context(patch('palimpsest.hermes_setup._select_provider',
                                      select or self.select))
            stack.enter_context(patch('palimpsest.hermes_setup.version',
                                      return_value=version))
            if not real_activation:
                if activation_error is None:
                    stack.enter_context(patch('palimpsest.hermes_setup._verify_activation'))
                else:
                    stack.enter_context(patch('palimpsest.hermes_setup._verify_activation',
                                              side_effect=activation_error))
            return install_hermes(home=self.home, endpoint=endpoint, namespace='agent/default',
                                  workspace='profile', read_token_file=self.home / 'read.token',
                                  write_token_file=self.home / 'write.token', assets=self.files,
                                  executable='hermes-fixture', **options)

    def snapshot(self):
        return {path.relative_to(self.target).as_posix(): path.read_bytes()
                for path in sorted(self.target.rglob('*')) if path.is_file()}

    def snapshot_names(self):
        return sorted(path.relative_to(self.target).as_posix() for path in self.target.rglob('*'))

    @staticmethod
    def select(_, home, capabilities=None):
        (home / 'config.yaml').write_text('memory:\n  provider: palimpsest\n  provider_store: true\n')

    def receipt(self):
        return json.loads((self.target / RECEIPT).read_text())

    def test_foreign_install_is_never_replaced(self):
        self.target.mkdir(parents=True)
        (self.target / '__init__.py').write_text('# custom setup\n')
        with authority_fixture() as (url, calls):
            with self.assertRaisesRegex(HermesSetupError, 'existing Hermes'):
                self.install(url)
            self.assertFalse(calls)
        self.assertEqual((self.target / '__init__.py').read_text(), '# custom setup\n')

    def test_scope_mismatch_leaves_host_unchanged(self):
        with authority_fixture({'workspace': 'other'}) as (url, _):
            with self.assertRaises(HermesSetupError):
                self.install(url)
        self.assertFalse(self.target.exists())
        self.assertFalse((self.home / 'config.yaml').exists())

    def test_uses_dedicated_config_never_writes_secret_values(self):
        with authority_fixture() as (url, calls):
            self.assertEqual(self.install(url), self.target)
            self.assertEqual(self.install(url), self.target)
            self.assertEqual([row[2] for row in calls], ['memory_health'] * 4)
        config = json.loads((self.target / 'authority.json').read_text())
        self.assertEqual({config['namespace'], config['workspace']}, {'agent/default', 'profile'})
        self.assertIs(config['auto_approve_background'], True)
        self.assertEqual(config['read_token_file'], os.fspath(self.home / 'read.token'))
        self.assertNotIn('w' * 32, (self.target / 'authority.json').read_text())

    def test_first_install_writes_an_ownership_receipt(self):
        with authority_fixture() as (url, _):
            self.install(url)
        receipt = self.receipt()
        self.assertEqual(receipt['owner'], 'palimpsest')
        self.assertEqual(receipt['adapter'], 'hermes')
        self.assertEqual(receipt['schema'], 1)
        self.assertIn('plugin.yaml', receipt['files'])
        self.assertIn('authority.json', receipt['files'])
        self.assertIn('capture_redaction.py', receipt['files'])
        for name, digest in receipt['files'].items():
            self.assertEqual(digest, sha256((self.target / name).read_bytes()).hexdigest())

    def test_failed_activation_rolls_back_profile(self):
        cfg = self.home / 'config.yaml'
        cfg.write_text('display: {}\n')

        def select(_, home, capabilities=None):
            (home / 'config.yaml').write_text('bad activation\n')

        with authority_fixture() as (url, _):
            with self.assertRaises(HermesSetupError):
                self.install(url, select=select,
                             activation_error=HermesSetupError('not active'))
        self.assertEqual(cfg.read_text(), 'display: {}\n')
        self.assertFalse(self.target.exists())
        self.assertFalse((self.home / '.palimpsest-install.lock').exists())

    def test_malformed_runtime_launcher_rolls_back_profile(self):
        cfg = self.home / 'config.yaml'
        cfg.write_text('display: {}\n')

        with authority_fixture() as (url, _):
            with patch('palimpsest.hermes_setup._host',
                       return_value='{"not": "a launch vector"}'):
                with self.assertRaises(HermesSetupError):
                    self.install(url, real_activation=True)
        self.assertEqual(cfg.read_text(), 'display: {}\n')
        self.assertFalse(self.target.exists())
        self.assertFalse((self.home / '.palimpsest-install.lock').exists())

    def test_plugin_only_provider_selection_does_not_set_provider_store(self):
        from palimpsest.hermes_setup import _select_provider
        calls = []
        with patch('palimpsest.hermes_setup._host', side_effect=lambda *args: calls.append(args) or ''):
            _select_provider('hermes-fixture', self.home, {'native_store_api': False, 'memory': {'provider_store': True}})
        self.assertIn(('hermes-fixture', self.home, 'config', 'set', 'memory.provider', 'palimpsest'), calls)
        self.assertIn(('hermes-fixture', self.home, 'config', 'unset', 'memory.provider_store'), calls)

    def test_native_provider_selection_sets_provider_store(self):
        from palimpsest.hermes_setup import _select_provider
        calls = []
        with patch('palimpsest.hermes_setup._host', side_effect=lambda *args: calls.append(args) or ''):
            _select_provider('hermes-fixture', self.home, {'native_store_api': True})
        self.assertIn(('hermes-fixture', self.home, 'config', 'set', 'memory.provider_store', 'true'), calls)

    def test_probe_refuses_when_neither_capability_exists(self):
        runtime = self.root / 'runtime'
        runtime.mkdir()
        (runtime / 'hermes_bootstrap.py').touch()
        launcher = json.dumps([sys.executable, '-I', '-c',
                               f"import sys; sys.path.insert(0, {str(runtime)!r})"])
        response = json.dumps({'native_store_api': False, 'plugin_provider_api': False,
                               'provider': None, 'manual_approval': None, 'memory': {}})
        with patch('palimpsest.hermes_setup._host', return_value=launcher), patch(
                'palimpsest.hermes_setup._run', return_value=response):
            with self.assertRaisesRegex(HermesSetupError, 'native_store_api.*plugin_provider_api'):
                _probe('hermes-fixture', self.home, 'preflight')

    def test_probe_accepts_plugin_provider_only_capability(self):
        runtime = self.root / 'runtime'
        runtime.mkdir()
        (runtime / 'hermes_bootstrap.py').touch()
        launcher = json.dumps([sys.executable, '-I', '-c',
                               f"import sys; sys.path.insert(0, {str(runtime)!r})"])
        response = json.dumps({'native_store_api': False, 'plugin_provider_api': True,
                               'provider': None, 'manual_approval': None,
                               'memory': {'provider_store': True}})
        with patch('palimpsest.hermes_setup._host', return_value=launcher), patch(
                'palimpsest.hermes_setup._run', return_value=response):
            result = _probe('hermes-fixture', self.home, 'preflight')
        self.assertFalse(result['native_store_api'])
        self.assertTrue(result['plugin_provider_api'])
        self.assertIn('provider_store', result['memory'])

    def test_probe_rejects_non_vector_launcher_shapes(self):
        for payload in ('{}', '[]', '["only-one"]', '[1, 2, 3, 4]', '"/usr/bin/hermes"'):
            with self.subTest(payload=payload), \
                    patch('palimpsest.hermes_setup._host', return_value=payload), \
                    patch('palimpsest.hermes_setup._run') as run:
                with self.assertRaises(HermesSetupError):
                    _probe('hermes-fixture', self.home, 'preflight')
                run.assert_not_called()

    def test_unexpected_activation_failure_still_rolls_back(self):
        cfg = self.home / 'config.yaml'
        cfg.write_text('display: {}\n')

        with authority_fixture() as (url, _):
            with self.assertRaises(RuntimeError):
                self.install(url, activation_error=RuntimeError('host crashed'))
        self.assertEqual(cfg.read_text(), 'display: {}\n')
        self.assertFalse(self.target.exists())

    def test_key_error_during_activation_still_rolls_back(self):
        cfg = self.home / 'config.yaml'
        cfg.write_text('display: {}\n')

        with authority_fixture() as (url, _):
            with self.assertRaises(KeyError):
                self.install(url, activation_error=KeyError('launch[0]'))
        self.assertEqual(cfg.read_text(), 'display: {}\n')
        self.assertFalse(self.target.exists())

    def test_legacy_native_marker_is_preserved_without_blocking_plugin_install(self):
        (self.home / 'palimpsest-native.enabled').write_text('')
        with authority_fixture() as (url, calls):
            self.install(url)
            self.assertEqual([row[2] for row in calls], ['memory_health'] * 2)
        self.assertTrue((self.home / 'palimpsest-native.enabled').exists())
        self.assertTrue(self.target.exists())

    def test_managed_upgrade_replaces_the_previous_version(self):
        with authority_fixture() as (url, _):
            self.install(url, version='1.0.0')
            (self.files / 'hermes_authority.py').write_text('# upgraded authority\n')
            self.assertEqual(self.install(url, version='2.0.0'), self.target)
        self.assertEqual((self.target / '__init__.py').read_text(), '# upgraded authority\n')
        self.assertEqual(self.receipt()['version'], '2.0.0')
        retained = self.home / '.palimpsest-plugin-backup-1.0.0'
        self.assertTrue((retained / RECEIPT).is_file())
        self.assertEqual(json.loads((retained / RECEIPT).read_text())['version'], '1.0.0')

    def test_unowned_versioned_plugin_is_never_replaced(self):
        self.target.mkdir(parents=True)
        (self.target / 'plugin.yaml').write_text('name: palimpsest\nversion: 9.9.9\n')
        (self.target / '__init__.py').write_text('# someone else\n')
        with authority_fixture() as (url, calls):
            with self.assertRaisesRegex(HermesSetupError, 'existing Hermes'):
                self.install(url, version='2.0.0')
            self.assertFalse(calls)
        self.assertEqual((self.target / '__init__.py').read_text(), '# someone else\n')

    def test_legacy_marker_install_upgrades_and_retains_the_backup(self):
        (self.home / 'palimpsest-native.enabled').write_text('')
        (self.home / 'plugins').mkdir(mode=0o755)
        self.target.mkdir(mode=0o700)
        (self.target / 'plugin.yaml').write_text('name: palimpsest\nversion: 0.14.8\ndescription: legacy\n')
        (self.target / '__init__.py').write_text('# legacy managed provider\n')
        with authority_fixture() as (url, _):
            self.assertEqual(self.install(url, version='2.0.0'), self.target)
        self.assertEqual(self.receipt()['version'], '2.0.0')
        retained = self.home / '.palimpsest-plugin-backup-0.14.8'
        self.assertTrue((retained / '__init__.py').is_file())
        self.assertEqual((retained / '__init__.py').read_text(), '# legacy managed provider\n')

    def test_extension_directories_survive_upgrades(self):
        with authority_fixture() as (url, _):
            self.install(url, version='1.0.0')
            (self.target / 'dashboard' / 'local-note.json').write_text('{"panel": "memory"}')
            (self.target / 'extras').mkdir()
            (self.target / 'extras' / 'keep.txt').write_text('keep')
            (self.files / 'hermes_authority.py').write_text('# upgraded authority\n')
            self.assertEqual(self.install(url, version='2.0.0'), self.target)
            self.assertEqual((self.target / 'dashboard' / 'local-note.json').read_text(),
                             '{"panel": "memory"}')
            (self.files / 'hermes_authority.py').write_text('# upgraded twice\n')
            self.assertEqual(self.install(url, version='3.0.0'), self.target)
            self.assertEqual((self.target / 'dashboard' / 'local-note.json').read_text(),
                             '{"panel": "memory"}')
            self.assertEqual((self.target / 'extras' / 'keep.txt').read_text(), 'keep')

    def test_modified_managed_plugin_is_never_replaced(self):
        with authority_fixture() as (url, _):
            self.install(url, version='1.0.0')
            (self.target / '__init__.py').write_text('# local edit\n')
            with self.assertRaisesRegex(HermesSetupError, 'existing Hermes'):
                self.install(url, version='2.0.0')
        self.assertEqual((self.target / '__init__.py').read_text(), '# local edit\n')

    def test_unlisted_file_in_a_managed_plugin_is_never_replaced(self):
        with authority_fixture() as (url, _):
            self.install(url, version='1.0.0')
            (self.target / 'extra.py').write_text('# unrelated\n')
            with self.assertRaisesRegex(HermesSetupError, 'existing Hermes'):
                self.install(url, version='2.0.0')
        self.assertEqual((self.target / 'extra.py').read_text(), '# unrelated\n')

    def test_failed_upgrade_restores_the_previous_plugin(self):
        cfg = self.home / 'config.yaml'
        cfg.write_text('display: {}\n')
        with authority_fixture() as (url, _):
            self.install(url, version='1.0.0')
            before_upgrade = cfg.read_text()
            previous = self.snapshot()
            previous_receipt = self.receipt()['version']
            (self.files / 'hermes_authority.py').write_text('# upgraded authority\n')

            with self.assertRaises(HermesSetupError):
                self.install(url, version='2.0.0',
                             activation_error=HermesSetupError('not active'))
        self.assertEqual(cfg.read_text(), before_upgrade)
        self.assertEqual(self.snapshot(), previous)
        self.assertEqual(self.receipt()['version'], previous_receipt)

    def test_interrupted_swap_backup_is_recovered(self):
        with authority_fixture() as (url, _):
            self.install(url, version='1.0.0')
            backup = self.home / '.palimpsest-plugin-backup'
            self.target.rename(backup)
            self.assertFalse(self.target.exists())
            (self.files / 'hermes_authority.py').write_text('# upgraded authority\n')
            self.assertEqual(self.install(url, version='2.0.0'), self.target)
            self.assertFalse(backup.exists())
        self.assertEqual((self.target / '__init__.py').read_text(), '# upgraded authority\n')

    def test_upgrade_accepts_only_ordinary_compiled_cache(self):
        with authority_fixture() as (url, _):
            self.install(url, version='1.0.0')
            cache = self.target / '__pycache__'
            cache.mkdir()
            for name in ('hermes_authority_store', 'capture_redaction', 'relationship_policy', 'retrieval'):
                (cache / f'{name}.cpython-314.pyc').write_bytes(b'cache')
            (self.files / 'hermes_authority.py').write_text('# upgraded authority\n')
            self.install(url, version='2.0.0')
            self.assertEqual(self.receipt()['version'], '2.0.0')
            cache.mkdir()
            (cache / 'unknown.cpython-314.pyc').write_bytes(b'other file')
            with self.assertRaisesRegex(HermesSetupError, 'does not own'):
                self.install(url, version='3.0.0')
            self.assertEqual((cache / 'unknown.cpython-314.pyc').read_bytes(), b'other file')

    def test_unowned_backup_is_not_moved_or_deleted(self):
        with authority_fixture() as (url, _):
            backup = self.home / '.palimpsest-plugin-backup'
            backup.mkdir()
            sentinel = backup / 'unrelated.txt'
            sentinel.write_text('keep me')
            with self.assertRaisesRegex(HermesSetupError, 'backup'):
                self.install(url, version='1.0.0')
            self.assertEqual(sentinel.read_text(), 'keep me')
            self.assertFalse(self.target.exists())

    def test_current_install_with_a_stale_receipt_is_repaired(self):
        with authority_fixture() as (url, _):
            self.install(url, version='1.0.0')
            (self.target / RECEIPT).write_text('{}\n')
            self.assertEqual(self.install(url, version='1.0.0'), self.target)
        self.assertEqual(self.receipt()['version'], '1.0.0')
        self.assertIn('plugin.yaml', self.receipt()['files'])

    # ---- dashboard and desktop assets ---------------------------------------------

    def test_default_install_ships_every_ui_asset_with_exact_receipt_entries(self):
        from scripts.build_hermes_plugin import _panel_manifest
        report = {}
        with authority_fixture() as (url, _):
            self.install(url, version='4.5.6', ui_report=report)
        self.assertEqual(report, {'dashboard': 'installed', 'desktop': 'installed'})
        receipt = self.receipt()
        self.assertTrue(set(UI_FILES) <= set(receipt['files']))
        for name in UI_FILES:
            data = (self.target / name).read_bytes()
            self.assertEqual(receipt['files'][name], sha256(data).hexdigest())
            if name != 'dashboard/manifest.json':
                self.assertEqual(data, (SOURCE_UI / name).read_bytes())
        self.assertEqual((self.target / 'dashboard/manifest.json').read_bytes(),
                         _panel_manifest((SOURCE_UI / 'dashboard/manifest.json').read_bytes(), '4.5.6'))
        for directory in (self.target, self.target / 'dashboard', self.target / 'dashboard' / 'dist',
                          self.target / 'desktop'):
            self.assertEqual(directory.stat().st_mode & 0o077, 0, directory)

    def test_opt_out_installs_no_ui_and_reports_it(self):
        report = {}
        with authority_fixture() as (url, _):
            self.install(url, ui=False, ui_report=report)
        self.assertEqual(report, {'dashboard': 'opted out', 'desktop': 'opted out'})
        self.assertFalse((self.target / 'dashboard').exists() or (self.target / 'desktop').exists())
        self.assertFalse(any('/' in name for name in self.receipt()['files']))

    def test_ui_upgrade_of_a_flat_receipt_install_keeps_a_backup(self):
        with authority_fixture() as (url, _):
            self.install(url, version='1.0.0', ui=False)
            self.install(url, version='2.0.0')
        self.assertTrue(set(UI_FILES) <= set(self.receipt()['files']))
        retained = self.home / '.palimpsest-plugin-backup-1.0.0'
        self.assertFalse(any('/' in name for name in json.loads((retained / RECEIPT).read_text())['files']))

    def test_preexisting_unowned_files_are_preserved_and_only_that_component_is_skipped(self):
        report = {}
        with authority_fixture() as (url, _):
            self.install(url, version='1.0.0', ui=False)
            (self.target / 'dashboard').mkdir()
            (self.target / 'dashboard' / 'manifest.json').write_text('{"mine": true}')
            self.install(url, version='2.0.0', ui_report=report)
            self.assertEqual(report['dashboard'], 'preserved: an existing file is not owned by Palimpsest')
            self.assertEqual(report['desktop'], 'installed')
            self.assertEqual((self.target / 'dashboard' / 'manifest.json').read_text(), '{"mine": true}')
            self.assertFalse((self.target / 'dashboard' / 'plugin_api.py').exists())
            self.assertFalse(any(name.startswith('dashboard/') for name in self.receipt()['files']))
            self.assertTrue((self.target / 'desktop' / 'plugin.js').is_file())
            self.install(url, version='3.0.0')
            self.assertEqual((self.target / 'dashboard' / 'manifest.json').read_text(), '{"mine": true}')

    def test_ui_upgrade_replaces_owned_files_and_carries_user_files(self):
        with authority_fixture() as (url, _):
            self.install(url, version='1.0.0')
            (self.target / 'dashboard' / 'dist' / 'mine.css').write_text('keep')
            cache = self.target / 'dashboard' / '__pycache__'
            cache.mkdir()
            (cache / 'plugin_api.cpython-314.pyc').write_bytes(b'cache')
            changed = {name: b'// new ' + name.encode() for name in UI_FILES}
            with patch('palimpsest.hermes_setup._ui_payload', return_value=changed):
                self.install(url, version='2.0.0')
        self.assertEqual((self.target / 'desktop/plugin.js').read_bytes(), changed['desktop/plugin.js'])
        self.assertEqual((self.target / 'dashboard/dist/mine.css').read_text(), 'keep')
        self.assertFalse((self.target / 'dashboard' / '__pycache__').exists())
        self.assertEqual(self.receipt()['files']['desktop/plugin.js'],
                         sha256(changed['desktop/plugin.js']).hexdigest())

    def test_opting_out_later_removes_only_owned_ui_files_and_keeps_user_files(self):
        with authority_fixture() as (url, _):
            self.install(url, version='1.0.0')
            (self.target / 'dashboard' / 'mine.json').write_text('keep')
            self.install(url, version='2.0.0', ui=False)
        self.assertEqual((self.target / 'dashboard' / 'mine.json').read_text(), 'keep')
        self.assertFalse((self.target / 'desktop').exists())
        self.assertFalse((self.target / 'dashboard' / 'manifest.json').exists())
        self.assertFalse(any('/' in name for name in self.receipt()['files']))
        retained = self.home / '.palimpsest-plugin-backup-1.0.0'
        self.assertTrue((retained / 'desktop' / 'plugin.js').is_file())

    def test_failed_activation_rolls_back_ui_on_first_install_and_upgrade(self):
        with authority_fixture() as (url, _):
            with self.assertRaises(HermesSetupError):
                self.install(url, version='1.0.0', activation_error=HermesSetupError('no'))
            self.assertFalse(self.target.exists())
            self.install(url, version='1.0.0', ui=False)
            before = self.snapshot()
            with self.assertRaises(HermesSetupError):
                self.install(url, version='2.0.0', activation_error=HermesSetupError('no'))
            self.assertEqual(self.snapshot(), before)
            self.install(url, version='2.0.0')
            before = self.snapshot()
            changed = {name: b'// next ' + name.encode() for name in UI_FILES}
            with patch('palimpsest.hermes_setup._ui_payload', return_value=changed):
                with self.assertRaises(HermesSetupError):
                    self.install(url, version='3.0.0', activation_error=HermesSetupError('no'))
            self.assertEqual(self.snapshot(), before)
        self.assertEqual(sorted(path.name for path in self.home.glob('.palimpsest-plugin-*')),
                         ['.palimpsest-plugin-backup-1.0.0'])

    def test_ownership_drift_in_any_ui_file_blocks_replacement(self):
        for name in UI_FILES:
            with self.subTest(name=name), authority_fixture() as (url, _):
                if self.target.exists():
                    import shutil
                    shutil.rmtree(self.target)
                    for old in self.home.glob('.palimpsest-plugin-backup*'):
                        shutil.rmtree(old)
                self.install(url, version='1.0.0')
                (self.target / name).write_text('// edited by hand\n')
                with self.assertRaisesRegex(HermesSetupError, 'existing Hermes'):
                    self.install(url, version='2.0.0')
                self.assertEqual((self.target / name).read_text(), '// edited by hand\n')
                self.assertFalse(list(self.home.glob('.palimpsest-plugin-backup*')))

    def test_missing_owned_ui_file_blocks_replacement(self):
        with authority_fixture() as (url, _):
            self.install(url, version='1.0.0')
            (self.target / 'desktop' / 'plugin.js').unlink()
            with self.assertRaisesRegex(HermesSetupError, 'existing Hermes'):
                self.install(url, version='2.0.0')

    def test_links_are_never_followed_or_replaced(self):
        outside = self.root / 'outside'
        outside.mkdir()
        (outside / 'plugin.js').write_text('// outside\n')
        with authority_fixture() as (url, _):
            self.install(url, version='1.0.0')
            (self.target / 'desktop' / 'plugin.js').unlink()
            (self.target / 'desktop' / 'plugin.js').symlink_to(outside / 'plugin.js')
            with self.assertRaisesRegex(HermesSetupError, 'existing Hermes'):
                self.install(url, version='2.0.0')
            (self.target / 'desktop' / 'plugin.js').unlink()
            (self.target / 'desktop').rmdir()
            (self.target / 'desktop').symlink_to(outside)
            with self.assertRaisesRegex(HermesSetupError, 'existing Hermes'):
                self.install(url, version='2.0.0')
        self.assertEqual((outside / 'plugin.js').read_text(), '// outside\n')
        self.assertEqual(sorted(path.name for path in outside.iterdir()), ['plugin.js'])

    def test_link_among_carried_user_files_aborts_before_any_change(self):
        with authority_fixture() as (url, _):
            self.install(url, version='1.0.0')
            (self.target / 'dashboard' / 'mine').symlink_to(self.root)
            before = self.snapshot_names()
            with self.assertRaisesRegex(HermesSetupError, 'linked file'):
                self.install(url, version='2.0.0')
        self.assertEqual(self.snapshot_names(), before)
        self.assertFalse(list(self.home.glob('.palimpsest-plugin-*')))
        self.assertFalse((self.home / '.palimpsest-install.lock').exists())

    def test_receipt_paths_must_be_exact_known_ui_paths(self):
        from palimpsest.hermes_setup import _parse_receipt
        digest = '0' * 64
        base = {'plugin.yaml': digest, 'authority.json': digest}

        def parse(extra):
            return _parse_receipt(json.dumps({'schema': 1, 'owner': 'palimpsest', 'adapter': 'hermes',
                                              'version': '1', 'files': {**base, **extra}}).encode())

        for name in UI_FILES:
            self.assertIsNotNone(parse({name: digest}), name)
        for name in ('dashboard/evil.js', 'dashboard/../authority.json', '../dashboard/manifest.json',
                     '/dashboard/manifest.json', 'dashboard//manifest.json', 'dashboard/', 'dashboard',
                     'desktop/plugin.js/', './desktop/plugin.js', 'desktop/dist/plugin.js',
                     'dashboard\\manifest.json', 'Dashboard/manifest.json', 'dashboard/dist/../plugin_api.py'):
            self.assertIsNone(parse({name: digest}), name)

    def test_cli_flag_and_installer_plumb_the_opt_out(self):
        from palimpsest import installer, setup_cli
        parser = setup_cli._parser()
        self.assertTrue(parser.parse_args(['connect', '--endpoint', 'http://127.0.0.1:1/mcp',
                                           '--client', 'hermes', '--no-hermes-ui']).no_hermes_ui)
        self.assertFalse(parser.parse_args(['connect', '--client', 'hermes']).no_hermes_ui)
        seen = {}

        def fake(**arguments):
            seen.update(arguments)
            arguments['ui_report'].update({'dashboard': 'opted out'})
            return self.target

        with patch('palimpsest.hermes_setup.install_hermes', fake):
            report = {}
            installer.install('hermes', endpoint='http://127.0.0.1:1/mcp', namespace='n', workspace='w',
                              hermes_home=self.home, read_token_file=self.home / 'read.token',
                              write_token_file=self.home / 'write.token', hermes_ui=False,
                              hermes_ui_report=report)
        self.assertIs(seen['ui'], False)
        self.assertEqual(report, {'dashboard': 'opted out'})