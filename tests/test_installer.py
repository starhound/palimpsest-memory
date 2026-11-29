import contextlib, io, json, os, sys, tempfile, types, unittest
from unittest.mock import Mock, patch
from pathlib import Path
from palimpsest import installer

class InstallerTests(unittest.TestCase):
    def test_doctor(self):
        result = installer.doctor()
        self.assertTrue(result['ok'], result)
        self.assertIn('mcp_stdio', result['checks'])

    def test_claude_install_preserves_existing(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'claude.json'; path.write_text(json.dumps({'theme':'dark'}))
            out = installer._install_claude(path)
            data = json.loads(out.read_text())
            self.assertEqual(data['theme'], 'dark')
            self.assertIn('palimpsest', data['mcpServers'])
            self.assertTrue(path.with_name(path.name + '.palimpsest-backup').exists())

    def test_codex_install_idempotent(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'config.toml'
            installer._install_codex(path); first = path.read_text()
            installer._install_codex(path); self.assertEqual(first, path.read_text())
            self.assertEqual(first.count('[mcp_servers.palimpsest]'), 1)

    def test_legacy_hermes_reinstall_never_replaces_an_existing_authority_overlay(self):
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            target = home / 'plugins' / 'palimpsest'
            target.mkdir(parents=True)
            (target / '__init__.py').write_text('# existing authority provider\n')
            (target / 'plugin.yaml').write_text('name: palimpsest\nversion: 9.0.0\n')
            with patch.dict('os.environ', {'HERMES_HOME': str(home)}):
                with self.assertRaisesRegex(ValueError, 'existing Hermes'):
                    installer.install('hermes', legacy_hermes=True)
            self.assertEqual((target / '__init__.py').read_text(), '# existing authority provider\n')
            self.assertEqual((target / 'plugin.yaml').read_text(), 'name: palimpsest\nversion: 9.0.0\n')

    def test_legacy_hermes_reinstall_is_idempotent_for_the_exact_installed_adapter(self):
        with tempfile.TemporaryDirectory() as d, patch.dict('os.environ', {'HERMES_HOME': d}):
            target = installer.install('hermes', legacy_hermes=True)
            stamp = (target / '__init__.py').stat().st_ino
            self.assertEqual(installer.install('hermes', legacy_hermes=True), target)
            self.assertEqual((target / '__init__.py').stat().st_ino, stamp)

    def test_hermes_activation_stages_real_provider_payload_for_host(self):
        from pathlib import Path

        def check_assets(*, assets, **options):
            base = Path(installer.PROJECT) / 'integrations' / 'hermes'
            for deployed, source in (('hermes_authority.py', 'authority.py'),
                                     ('hermes_authority_store.py', 'authority_store.py')):
                self.assertEqual((assets / deployed).read_bytes(), (base / source).read_bytes())
            self.assertEqual((assets / 'authority_client.py').read_bytes(),
                             (Path(installer.PROJECT) / 'palimpsest' / 'authority_client.py').read_bytes())
            return options['home']

        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            with patch('palimpsest.hermes_setup.install_hermes', side_effect=check_assets):
                self.assertEqual(installer.install('hermes', endpoint='http://127.0.0.1:15302/mcp',
                                 namespace='agent/default', workspace='test', hermes_home=base,
                                 read_token_file=base / 'read.token', write_token_file=base / 'write.token'), base)

    def test_openclaw_activation_requires_both_roles_before_touching_host(self):
        from tests.test_authority_client import authority_fixture

        for credential in ('PALIMPSEST_READ_TOKEN', 'PALIMPSEST_WRITE_TOKEN'):
            with self.subTest(missing=credential), authority_fixture() as (url, calls), \
                 patch.dict('os.environ', {'PALIMPSEST_READ_TOKEN': 'r' * 32,
                                           'PALIMPSEST_WRITE_TOKEN': 'w' * 32}), \
                 patch('palimpsest.openclaw_setup.install_openclaw') as host:
                del os.environ[credential]
                with self.assertRaisesRegex(installer.HostInstallConflict, credential):
                    installer.install('openclaw', endpoint=url, namespace='agent/default', workspace='profile')
                self.assertEqual(calls, [])
                host.assert_not_called()

    def test_openclaw_activation_checks_authority_scope_and_roles_before_touching_host(self):
        from tests.test_authority_client import authority_fixture

        with patch.dict('os.environ', {'PALIMPSEST_READ_TOKEN': 'r' * 32,
                                       'PALIMPSEST_WRITE_TOKEN': 'w' * 32}):
            for override in ({'workspace': 'wrong'}, {'credential_role': 'read'}, {}):
                with self.subTest(override=override), authority_fixture(override) as (url, calls), \
                     patch('palimpsest.openclaw_setup.install_openclaw') as host:
                    if override:
                        with self.assertRaises(installer.HostInstallConflict):
                            installer.install('openclaw', endpoint=url, namespace='agent/default', workspace='profile')
                        host.assert_not_called()
                    else:
                        result = installer.install('openclaw', endpoint=url, namespace='agent/default', workspace='profile')
                        self.assertIs(result, host.return_value)
                        host.assert_called_once()
                        self.assertEqual(host.call_args.kwargs['workspace'], 'profile')
                        self.assertEqual([call[1] for call in calls], ['Bearer ' + 'r' * 32, 'Bearer ' + 'w' * 32])
                    self.assertTrue(calls)
                    self.assertEqual({call[2] for call in calls}, {'memory_health'})

    def test_update_cli_passes_read_only_intent_to_release_updater(self):
        module = types.ModuleType('palimpsest.updater')
        class UpdateError(RuntimeError):
            pass

        run_update = Mock(return_value={'ok': True, 'installed': '0.14.9', 'latest': '0.14.10'})
        module.__dict__.update(UpdateError=UpdateError, run_update=run_update)
        with patch.dict(sys.modules, {module.__name__: module}), contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(installer.main(['update', '--check']), 0)
        run_update.assert_called_once_with(check=True, stage_only=False, cache_dir=None)
        self.assertEqual(json.loads(out.getvalue())['latest'], '0.14.10')

    def test_updater_error_is_actionable(self):
        module = types.ModuleType('palimpsest.updater')
        class UpdateError(RuntimeError):
            pass

        module.__dict__.update(UpdateError=UpdateError, run_update=Mock(side_effect=UpdateError('Wheel verification failed.')))
        with patch.dict(sys.modules, {module.__name__: module}), contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(installer.main(['update']), 1)
        self.assertEqual(json.loads(out.getvalue()), {'ok': False, 'error': 'Wheel verification failed.'})

if __name__ == '__main__': unittest.main()
