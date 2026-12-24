"""Install, upgrade, roll back and drift-check the Hermes plugin from real built wheels.

Two wheels are built from the staged tree with the release build rules (the second
carries a bumped version and a changed dashboard asset), installed with pip into
separate ``--target`` directories, and each is driven in an isolated interpreter
against a throwaway Hermes profile. Only the host (the ``hermes`` executable and the
authority service) is stubbed; no live profile, network, or download is involved.
"""
import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

from scripts import build_release_python as release

ROOT = Path(__file__).resolve().parents[1]
RECEIPT = '.palimpsest-ownership.json'
UI_FILES = ('dashboard/manifest.json', 'dashboard/plugin_api.py', 'dashboard/dist/library-v4.js',
            'dashboard/dist/library-v3.css', 'desktop/plugin.js')
RUNNER = r"""
import json, sys
from pathlib import Path
cfg = json.loads(sys.argv[1])
sys.path.insert(0, cfg['target'])
import integrations.hermes.setup as hs
import palimpsest.installer as installer
assert Path(hs.__file__).resolve().is_relative_to(Path(cfg['target']).resolve()), hs.__file__

class Client:
    def __init__(self, *args): pass
    def health(self, write=False): return {}

hs.AuthorityClient = Client
hs._probe = lambda *a: {'native_store_api': False, 'plugin_provider_api': True,
                        'provider': None, 'manual_approval': None, 'memory': {}}
hs._verify_host = lambda *a: None

def select(executable, home, capabilities=None):
    (Path(home) / 'config.yaml').write_text('memory:\n  provider: palimpsest\n')

def verify(*a):
    if cfg.get('fail'):
        raise hs.HermesSetupError('activation rejected')

hs._select_provider = select
hs._verify_activation = verify
home, report = Path(cfg['home']), {}
try:
    path = installer.install('hermes', endpoint='http://127.0.0.1:1/mcp', namespace='n', workspace='w',
                             hermes_home=home, read_token_file=home / 'read.token',
                             write_token_file=home / 'write.token', host_command='hermes-fixture',
                             hermes_ui=cfg.get('ui', True), hermes_ui_report=report)
    print(json.dumps({'ok': True, 'path': str(path), 'ui': report}))
except installer.HostInstallConflict as error:
    print(json.dumps({'ok': False, 'error': str(error), 'ui': report}))
"""


def build_wheel(stage: Path, dist: Path, environment: dict) -> Path:
    dist.mkdir()
    subprocess.run([sys.executable, '-I', '-c',
                    f'from setuptools.build_meta import build_wheel; build_wheel({str(dist)!r})'],
                   cwd=stage, env=environment, check=True, timeout=180, capture_output=True)
    return next(dist.glob('*.whl'))


class HermesWheelInstallTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            import setuptools  # noqa: F401
        except ImportError:
            raise unittest.SkipTest('setuptools is required to build the wheels')
        cls.tmp = tempfile.TemporaryDirectory(prefix='pal-hermes-wheel-')
        cls.base = Path(cls.tmp.name)
        cls.env = release.isolated_environment(cls.base)
        tree = release.git(ROOT, 'write-tree').decode().strip()
        stage = cls.base / 'stage-1'
        stage.mkdir()
        cls.source = {n: (stage / n).read_bytes() for n in release.stage_source(ROOT, tree, stage)}
        cls.project = __import__('tomllib').loads(cls.source['pyproject.toml'].decode())['project']
        cls.version_1 = cls.project['version']
        cls.version_2 = cls.version_1 + '.post1'
        shutil.copytree(stage, cls.base / 'stage-2')
        pyproject = cls.base / 'stage-2' / 'pyproject.toml'
        pyproject.write_text(pyproject.read_text().replace(
            f'version = "{cls.version_1}"', f'version = "{cls.version_2}"', 1))
        asset = cls.base / 'stage-2' / 'integrations/hermes/ui/dashboard/dist/library-v4.js'
        asset.write_bytes(asset.read_bytes() + b'\n// second wheel\n')
        cls.wheel_1 = build_wheel(stage, cls.base / 'dist-1', cls.env)
        cls.wheel_2 = build_wheel(cls.base / 'stage-2', cls.base / 'dist-2', cls.env)
        cls.targets = {}
        for label, wheel in ((1, cls.wheel_1), (2, cls.wheel_2)):
            target = cls.base / f'installed-{label}'
            subprocess.run([sys.executable, '-I', '-m', 'pip', '--isolated', 'install', '--no-index',
                            '--no-cache-dir', '--no-deps', '--no-build-isolation', '--target', str(target),
                            str(wheel)], cwd=cls.base, env=cls.env, check=True, timeout=120,
                           capture_output=True)
            cls.targets[label] = target

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix='pal-hermes-profile-')
        self.addCleanup(scratch.cleanup)
        self.home = Path(scratch.name) / 'profile'
        self.home.mkdir(mode=0o700)
        for role in ('read', 'write'):
            token = self.home / f'{role}.token'
            token.write_text(role[0] * 32 + '\n')
            token.chmod(0o600)
        self.plugin = self.home / 'plugins' / 'palimpsest'

    def run_install(self, label, **config):
        result = subprocess.run(
            [sys.executable, '-I', '-c', RUNNER, json.dumps({'target': str(self.targets[label]),
                                                              'home': str(self.home), **config})],
            cwd=self.home, env=self.env, capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return json.loads(result.stdout.strip().splitlines()[-1])

    def snapshot(self):
        return {p.relative_to(self.plugin).as_posix(): p.read_bytes()
                for p in sorted(self.plugin.rglob('*')) if p.is_file()}

    def receipt(self):
        return json.loads((self.plugin / RECEIPT).read_text())

    def wheel_bytes(self, wheel, name):
        with zipfile.ZipFile(wheel) as archive:
            return archive.read(name)

    def test_wheel_follows_the_release_rules_and_ships_every_ui_asset(self):
        release.verify_wheel(self.wheel_1, self.source, self.project)
        with zipfile.ZipFile(self.wheel_1) as archive:
            names = set(archive.namelist())
        for name in UI_FILES:
            self.assertIn(f'integrations/hermes/ui/{name}', names)
            self.assertEqual(self.wheel_bytes(self.wheel_1, f'integrations/hermes/ui/{name}'),
                             (ROOT / 'integrations/hermes/ui' / name).read_bytes())
        self.assertEqual({n for n in names if n.startswith('integrations/hermes/ui/')},
                         {f'integrations/hermes/ui/{n}' for n in UI_FILES})

    def test_default_wheel_install_places_dashboard_and_desktop_beside_the_cli(self):
        result = self.run_install(1)
        self.assertEqual(result, {'ok': True, 'path': str(self.plugin),
                                  'ui': {'dashboard': 'installed', 'desktop': 'installed'}})
        files = self.snapshot()
        self.assertTrue({'cli.py', *UI_FILES} <= set(files))
        for name in UI_FILES:
            if name != 'dashboard/manifest.json':
                self.assertEqual(files[name], self.wheel_bytes(self.wheel_1, f'integrations/hermes/ui/{name}'))
        self.assertEqual(json.loads(files['dashboard/manifest.json'])['version'], self.version_1)
        self.assertTrue(set(UI_FILES) <= set(self.receipt()['files']))
        self.assertEqual(self.run_install(1)['ok'], True)  # idempotent re-run
        self.assertEqual(self.snapshot(), files)

    def test_opt_out_installs_the_cli_only(self):
        result = self.run_install(1, ui=False)
        self.assertEqual(result['ui'], {'dashboard': 'opted out', 'desktop': 'opted out'})
        self.assertFalse((self.plugin / 'dashboard').exists() or (self.plugin / 'desktop').exists())
        self.assertIn('cli.py', self.snapshot())

    def test_wheel_upgrade_replaces_owned_files_keeps_user_files_and_a_backup(self):
        self.run_install(1)
        (self.plugin / 'dashboard' / 'mine.json').write_text('keep')
        (self.plugin / 'notes').mkdir()
        (self.plugin / 'notes' / 'todo.txt').write_text('keep')
        cache = self.plugin / 'dashboard' / '__pycache__'
        cache.mkdir()
        (cache / 'plugin_api.cpython-314.pyc').write_bytes(b'cache')
        result = self.run_install(2)
        self.assertTrue(result['ok'], result)
        self.assertEqual(self.receipt()['version'], self.version_2)
        self.assertEqual((self.plugin / 'dashboard/dist/library-v4.js').read_bytes(),
                         self.wheel_bytes(self.wheel_2, 'integrations/hermes/ui/dashboard/dist/library-v4.js'))
        self.assertEqual(json.loads((self.plugin / 'dashboard/manifest.json').read_text())['version'],
                         self.version_2)
        self.assertEqual((self.plugin / 'dashboard/mine.json').read_text(), 'keep')
        self.assertEqual((self.plugin / 'notes/todo.txt').read_text(), 'keep')
        self.assertFalse((self.plugin / 'dashboard/__pycache__').exists())
        retained = self.home / f'.palimpsest-plugin-backup-{self.version_1}'
        self.assertEqual(json.loads((retained / RECEIPT).read_text())['version'], self.version_1)
        self.assertTrue((retained / 'desktop/plugin.js').is_file())
        self.assertFalse((self.home / '.palimpsest-install.lock').exists())

    def test_failed_wheel_upgrade_restores_the_previous_install_and_config(self):
        self.run_install(1)
        before, config = self.snapshot(), (self.home / 'config.yaml').read_bytes()
        result = self.run_install(2, fail=True)
        self.assertFalse(result['ok'], result)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual((self.home / 'config.yaml').read_bytes(), config)
        self.assertEqual(self.receipt()['version'], self.version_1)
        self.assertEqual(sorted(p.name for p in self.home.glob('.palimpsest-*')), [])
        self.assertTrue(self.run_install(2)['ok'])  # and the retry then succeeds

    def test_failed_first_wheel_install_leaves_no_plugin(self):
        result = self.run_install(1, fail=True)
        self.assertFalse(result['ok'], result)
        self.assertFalse(self.plugin.exists())
        self.assertFalse((self.home / 'config.yaml').exists())

    def test_ownership_drift_blocks_a_wheel_upgrade_for_every_ui_file(self):
        for name in UI_FILES:
            with self.subTest(name=name):
                shutil.rmtree(self.home / 'plugins', ignore_errors=True)
                for leftover in self.home.glob('.palimpsest-plugin-backup*'):
                    shutil.rmtree(leftover)
                self.run_install(1)
                (self.plugin / name).write_text('// edited by hand\n')
                result = self.run_install(2)
                self.assertFalse(result['ok'], result)
                self.assertIn('existing Hermes plugin', result['error'])
                self.assertEqual((self.plugin / name).read_text(), '// edited by hand\n')
                self.assertEqual(self.receipt()['version'], self.version_1)
                self.assertFalse(list(self.home.glob('.palimpsest-plugin-backup*')))

    def test_preexisting_user_assets_survive_a_ui_upgrade_of_an_older_install(self):
        self.run_install(1, ui=False)
        (self.plugin / 'dashboard').mkdir()
        (self.plugin / 'dashboard' / 'manifest.json').write_text('{"mine": true}')
        result = self.run_install(2)
        self.assertEqual(result['ui']['desktop'], 'installed')
        self.assertTrue(result['ui']['dashboard'].startswith('preserved:'), result)
        self.assertEqual((self.plugin / 'dashboard' / 'manifest.json').read_text(), '{"mine": true}')
        self.assertFalse((self.plugin / 'dashboard' / 'plugin_api.py').exists())
        self.assertTrue((self.plugin / 'desktop' / 'plugin.js').is_file())
        self.assertFalse(any(n.startswith('dashboard/') for n in self.receipt()['files']))

    def test_links_in_the_owned_tree_are_refused_and_never_followed(self):
        outside = self.home / 'outside'
        outside.mkdir()
        (outside / 'plugin.js').write_text('// outside\n')
        self.run_install(1)
        (self.plugin / 'desktop' / 'plugin.js').unlink()
        (self.plugin / 'desktop' / 'plugin.js').symlink_to(outside / 'plugin.js')
        result = self.run_install(2)
        self.assertFalse(result['ok'], result)
        self.assertEqual((outside / 'plugin.js').read_text(), '// outside\n')
        self.assertTrue((self.plugin / 'desktop' / 'plugin.js').is_symlink())

    def test_receipt_rejects_paths_outside_the_exact_packaged_set(self):
        self.run_install(1)
        document = self.receipt()
        for bad in ('dashboard/evil.js', '../escape.py', '/etc/passwd', 'dashboard/../authority.json'):
            with self.subTest(bad=bad):
                forged = {**document, 'files': {**document['files'], bad: '0' * 64}}
                (self.plugin / RECEIPT).write_text(json.dumps(forged))
                self.assertFalse(self.run_install(2)['ok'])
        self.assertRegex(json.dumps(document), re.escape('dashboard/plugin_api.py'))
