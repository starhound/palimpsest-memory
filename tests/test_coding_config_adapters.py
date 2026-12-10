"""Host config-adapter isolation and installed-contract parity.

These tests pin the refactor boundary: each coding client owns its config
adapter in ``integrations/<host>/config.py`` and the historical
``palimpsest.client_setup`` module only dispatches. The installed entry shapes,
receipts, and diagnostics must stay byte-for-byte equivalent to the previous
single-module implementation.
"""
import importlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from palimpsest import client_setup

HOSTS = {
    'claude': 'integrations.claude_code',
    'codex': 'integrations.codex',
    'opencode': 'integrations.opencode',
}
ROOT = Path(__file__).resolve().parents[1]


def _env(**values):
    """Patch the whole environment, clearing ambient client path variables."""
    cleared = {
        key: value for key, value in os.environ.items()
        if key not in {'CLAUDE_CONFIG_DIR', 'CODEX_HOME', 'OPENCODE_CONFIG', 'XDG_CONFIG_HOME'}
    }
    cleared.update(values)
    return patch.dict(os.environ, cleared, clear=True)


class CodingConfigAdapterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        # The managed launcher shim is user state; keep it out of the real home.
        environment = patch.dict(os.environ, {
            'XDG_STATE_HOME': str(self.home / 'state'),
            'PALIMPSEST_MCP_LAUNCHER_STATE': '',
        })
        environment.start()
        self.addCleanup(environment.stop)

    def module(self, client):
        return importlib.import_module(HOSTS[client])

    def test_each_host_package_owns_its_config_module(self):
        for client, name in HOSTS.items():
            package = importlib.import_module(name)
            config = importlib.import_module(name + '.config')
            self.assertEqual(package.CLIENT, client)
            self.assertEqual(config.CLIENT, client)
            for operation in ('config_path', 'current', 'install', 'repair', 'uninstall',
                              'diagnose'):
                self.assertTrue(callable(getattr(package, operation)), (name, operation))
                self.assertTrue(callable(getattr(config, operation)), (name, operation))

    def test_adapters_import_without_the_client_setup_facade(self):
        # One-way dependency: adapters may use the shared helper, never the
        # facade that dispatches to them.
        code = (
            "import integrations.opencode.config, integrations.claude_code.config, "
            "integrations.codex.config, sys; "
            "assert 'palimpsest.client_setup' not in sys.modules, sorted(sys.modules)"
        )
        subprocess.run([sys.executable, '-c', code], cwd=ROOT, check=True)

    def test_facade_dispatches_each_operation_to_the_host_adapter(self):
        for client, name in HOSTS.items():
            module = importlib.import_module(name)
            with patch.object(module, 'config_path', return_value=Path('/tmp/config')) as config_path:
                self.assertEqual(client_setup.config_path(client), Path('/tmp/config'))
                config_path.assert_called_once_with()
            with patch.object(module, 'install', return_value=Path('/tmp/installed')) as install:
                self.assertEqual(
                    client_setup.install(client, path=Path('/tmp/config'), db=Path('/tmp/db'),
                                          namespace='team/default', workspace='project'),
                    Path('/tmp/installed'),
                )
                install.assert_called_once_with(
                    path=Path('/tmp/config'), db=Path('/tmp/db'),
                    namespace='team/default', workspace='project',
                    probe=False, timeout=15, state=None)
            with patch.object(module, 'repair', return_value={'repaired': True}) as repair:
                self.assertEqual(client_setup.repair(client, path=Path('/tmp/config'),
                                                     probe=False, timeout=4, state=Path('/tmp/s')),
                                 {'repaired': True})
                repair.assert_called_once_with(path=Path('/tmp/config'), probe=False,
                                               timeout=4, state=Path('/tmp/s'))
            with patch.object(module, 'current', return_value=['/tmp/launcher']) as current:
                self.assertEqual(client_setup.current_command(client, path=Path('/tmp/config')),
                                 ['/tmp/launcher'])
                current.assert_called_once_with(path=Path('/tmp/config'))
            with patch.object(module, 'uninstall', return_value=Path('/tmp/removed')) as uninstall:
                self.assertEqual(client_setup.uninstall(client, path=Path('/tmp/config')), Path('/tmp/removed'))
                uninstall.assert_called_once_with(path=Path('/tmp/config'))
            with patch.object(module, 'diagnose', return_value={'ok': True}) as diagnose:
                self.assertEqual(client_setup.diagnose(client, path=Path('/tmp/config'),
                                                       probe=True, timeout=3), {'ok': True})
                diagnose.assert_called_once_with(path=Path('/tmp/config'), probe=True, timeout=3)

    def test_unknown_client_is_still_rejected(self):
        with self.assertRaises(ValueError):
            client_setup.config_path('not-a-client')

    def test_config_paths_remain_owned_by_each_adapter(self):
        with _env(CLAUDE_CONFIG_DIR=str(self.home)):
            self.assertEqual(self.module('claude').config_path(), self.home / '.claude.json')
        with _env(CODEX_HOME=str(self.home)):
            self.assertEqual(self.module('codex').config_path(), self.home / 'config.toml')
        explicit = self.home / 'custom-opencode.json'
        with _env(OPENCODE_CONFIG=str(explicit)):
            self.assertEqual(self.module('opencode').config_path(), explicit)
        root = self.home / 'xdg'
        (root / 'opencode').mkdir(parents=True)
        (root / 'opencode' / 'opencode.jsonc').write_text('{}\n')
        with _env(XDG_CONFIG_HOME=str(root)):
            self.assertEqual(self.module('opencode').config_path(), root / 'opencode' / 'opencode.jsonc')

    def test_claude_entry_shape_is_unchanged(self):
        path = self.home / 'claude.json'
        path.write_text('{"theme":"dark"}')
        self.module('claude').install(path, namespace='shared', workspace='project')
        command = client_setup.command(namespace='shared', workspace='project')
        data = json.loads(path.read_text())
        self.assertEqual(data['theme'], 'dark')
        self.assertEqual(data['mcpServers']['palimpsest'],
                         {'command': command[0], 'args': command[1:], 'type': 'stdio'})

    def test_opencode_entry_shape_is_unchanged(self):
        path = self.home / 'opencode.json'
        path.write_text('{"theme":"dark"}')
        self.module('opencode').install(path, namespace='shared', workspace='project')
        command = client_setup.command(namespace='shared', workspace='project')
        data = json.loads(path.read_text())
        self.assertEqual(data['theme'], 'dark')
        self.assertEqual(data['mcp']['palimpsest'],
                         {'type': 'local', 'command': command, 'enabled': True, 'timeout': 10000})

    def test_codex_block_shape_is_unchanged(self):
        import tomllib
        path = self.home / 'config.toml'
        path.write_text('theme = "dark"\n')
        self.module('codex').install(path, namespace='shared', workspace='project')
        command = client_setup.command(namespace='shared', workspace='project')
        text = path.read_text()
        self.assertIn(client_setup.BEGIN, text)
        self.assertIn(client_setup.END, text)
        data = tomllib.loads(text)
        self.assertEqual(data['theme'], 'dark')
        self.assertEqual(data['mcp_servers']['palimpsest'],
                         {'command': command[0], 'args': command[1:]})

    def test_receipts_keep_the_owned_configuration_record(self):
        for client, suffix in (('claude', 'json'), ('codex', 'toml'), ('opencode', 'json')):
            with self.subTest(client=client):
                path = self.home / f'{client}.{suffix}'
                self.module(client).install(path)
                receipt = json.loads(
                    path.with_name(path.name + '.palimpsest-install.json').read_text()
                )
                self.assertEqual(receipt['version'], 1)
                self.assertEqual(receipt['client'], client)
                self.assertEqual(set(receipt), {'version', 'client', 'owned', 'created_map'})
                self.assertEqual(receipt['created_map'], client != 'codex')

    def test_adapter_uninstall_is_reversible(self):
        originals = {
            'claude': ('json', '{"theme":"dark"}\n'),
            'codex': ('toml', 'theme = "dark"\n'),
            'opencode': ('json', '{"theme":"dark"}\n'),
        }
        for client, (suffix, original) in originals.items():
            with self.subTest(client=client):
                path = self.home / f'reversible-{client}.{suffix}'
                path.write_text(original)
                module = self.module(client)
                module.install(path, namespace='shared', workspace='project')
                module.uninstall(path)
                if suffix == 'toml':
                    self.assertEqual(path.read_text(), original)
                else:
                    self.assertEqual(json.loads(path.read_text()), json.loads(original))
                self.assertFalse(path.with_name(path.name + '.palimpsest-install.json').exists())

    def test_diagnose_reports_missing_configuration_without_values(self):
        for client in HOSTS:
            with self.subTest(client=client):
                report = self.module(client).diagnose(self.home / f'missing-{client}')
                self.assertFalse(report['ok'])
                self.assertFalse(report['configured'])
                self.assertEqual(report['client'], client)

    def test_installer_public_surface_still_routes_through_adapters(self):
        # The parent-owned installer imports the facade; a complete operation
        # here proves the delegation survives the refactor.
        path = self.home / 'installer-claude.json'
        installer_install = importlib.import_module('palimpsest.installer').install
        self.assertEqual(installer_install('claude', path=path, namespace='shared', workspace='project'), path)
        self.assertIn('palimpsest', json.loads(path.read_text())['mcpServers'])


if __name__ == '__main__':
    unittest.main()