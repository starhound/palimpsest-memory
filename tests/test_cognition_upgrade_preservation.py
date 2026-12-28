"""Exercise an offline minimal install and a distinct staged wheel upgrade."""
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from palimpsest import install_profile, updater
from tests.test_full_managed_install import ROOT, WHEELHOUSE


class CognitionUpgradePreservationTests(unittest.TestCase):
    def test_minimal_profile_survives_wheel_upgrade(self):
        if not (os.name == 'posix' and shutil.which('git') and shutil.which('bash')
                and shutil.which('tar') and any(WHEELHOUSE.glob('*.whl'))):
            if os.environ.get('PALIMPSEST_REQUIRE_FULL_INSTALL') == '1':
                self.fail('Managed upgrade requires git, bash, tar and the offline wheelhouse')
            self.skipTest('Requires POSIX installer tools and the offline wheelhouse')
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        home, tree, wheels = root / 'home', root / 'source', root / 'wheels'
        for path in (home, tree, wheels):
            path.mkdir(mode=0o700)
        baseline = os.environ.get('PALIMPSEST_UPGRADE_FROM_0201') == '1'
        from_021 = os.environ.get('PALIMPSEST_UPGRADE_FROM_0210') == '1'
        self.assertFalse(baseline and from_021, 'select only one release baseline')
        previous_commit = ('1c9fd6f19da872f9540ec75983379de026758772' if from_021 else
                           '22b96b6975d15e07159399c02ef1faff728a1b60')
        archive = subprocess.check_output(['git', '-C', str(ROOT), 'archive', previous_commit if baseline or from_021 else 'HEAD'])
        subprocess.run(['tar', '-x', '-C', str(tree)], input=archive, check=True)
        env = {'HOME': str(home), 'PATH': os.environ['PATH'], 'PYTHON': sys.executable,
               'PIP_NO_INDEX': '1', 'PIP_FIND_LINKS': str(WHEELHOUSE.resolve()),
               'PIP_NO_INPUT': '1', 'PIP_DISABLE_PIP_VERSION_CHECK': '1'}
        venv = home / '.local/share/palimpsest/cli'
        python = str(venv / 'bin/python')

        def run(*args, **settings):
            result = subprocess.run(args, cwd=root, env={**env, **settings}, text=True,
                                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, timeout=600)
            self.assertEqual(result.returncode, 0, result.stdout[-2000:])
            return result.stdout.strip()

        def build(version):
            run(sys.executable, '-m', 'pip', 'wheel', '--no-deps', '--wheel-dir', str(wheels), str(tree))
            wheel, = wheels.glob(f'palimpsest_memory-{version}-*.whl')
            return wheel

        probe = 'from importlib.metadata import version; print(version("palimpsest-memory"))'
        run('bash', str(tree / 'install.sh'), '--help', PALIMPSEST_INSTALL_PROFILE='minimal')
        self.assertEqual(install_profile.read_profile(venv), 'minimal')
        old = run(python, '-I', '-c', probe)
        previous = build(old)
        run(python, '-I', str(ROOT / 'tests/upgrade_binding_fixture.py'), 'seed')
        if baseline or from_021:
            self.assertEqual(old, '0.21.0' if from_021 else '0.20.1')
            tree = root / 'candidate'
            tree.mkdir(mode=0o700)
            candidate = subprocess.check_output(['git', '-C', str(ROOT), 'archive', 'HEAD'])
            subprocess.run(['tar', '-x', '-C', str(tree)], input=candidate, check=True)
            project = (tree / 'pyproject.toml').read_text(encoding='utf-8')
            target = re.search(r'(?m)^version = "([0-9.]+)"$', project)[1]
            if not from_021:
                self.assertNotEqual(old, target)
        if not (baseline or from_021) or old == target:
            # Only the disposable source copy gets a synthetic next patch version.
            major, minor, patch = old.split('.')
            target = f'{major}.{minor}.{int(patch) + 1}'
            project = tree / 'pyproject.toml'
            changed, count = re.subn(r'(?m)^version = "' + re.escape(old) + r'"$',
                                     f'version = "{target}"', project.read_text(encoding='utf-8'))
            self.assertEqual(count, 1)
            project.write_text(changed, encoding='utf-8')
        new = build(target)
        updater._apply_staged(python, new_wheel=str(new), previous_wheel=str(previous),
                              new_sha256=updater._sha256_file(new),
                              previous_sha256=updater._sha256_file(previous),
                              target_version=target, previous_version=old, scratch_dir=root / 'verify')
        self.assertEqual(run(python, '-I', '-c', probe), target)
        run(python, '-I', str(ROOT / 'tests/upgrade_binding_fixture.py'), 'verify')
        profile = install_profile.read_profile(venv)
        self.assertEqual(profile, 'minimal')
        report = install_profile.upgrade_report(profile, updater._inspect_wheel(new, target).requires, target)
        self.assertEqual(report, {'install_profile': 'minimal', 'missing_dependencies': []})
