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
                real_activation=False):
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
                                  executable='hermes-fixture')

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
            panel = self.target / 'dashboard'
            panel.mkdir()
            (panel / 'manifest.json').write_text('{"panel": "memory"}')
            (self.files / 'hermes_authority.py').write_text('# upgraded authority\n')
            self.assertEqual(self.install(url, version='2.0.0'), self.target)
            self.assertEqual((self.target / 'dashboard' / 'manifest.json').read_text(),
                             '{"panel": "memory"}')
            (self.files / 'hermes_authority.py').write_text('# upgraded twice\n')
            self.assertEqual(self.install(url, version='3.0.0'), self.target)
            self.assertEqual((self.target / 'dashboard' / 'manifest.json').read_text(),
                             '{"panel": "memory"}')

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
            previous = {path.name: path.read_bytes() for path in self.target.iterdir()}
            previous_receipt = self.receipt()['version']
            (self.files / 'hermes_authority.py').write_text('# upgraded authority\n')

            with self.assertRaises(HermesSetupError):
                self.install(url, version='2.0.0',
                             activation_error=HermesSetupError('not active'))
        self.assertEqual(cfg.read_text(), before_upgrade)
        for name, contents in previous.items():
            self.assertEqual((self.target / name).read_bytes(), contents)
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