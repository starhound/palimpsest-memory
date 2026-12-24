"""Private Webapp turn admission: shipped host patch, its preparer, and the real-host acceptance run.

Always runs: patch/preparer hygiene and the contract module taken from the patch itself.
Runs when ``PALIMPSEST_HERMES_ADMISSION_SOURCE`` names a Hermes Git checkout at
``integrations.hermes.admission.ADMISSION_BASE`` (it is cloned, never modified): the preparer applies the
patch to the clone and ``tests/hermes_admission_acceptance.py`` drives a real synthetic host turn in a
subprocess. ``PALIMPSEST_ADMISSION_SITE`` may add an ``os.pathsep`` list of site-packages that supply the
host's own dependencies. Not a CI-skipped surprise: without the source the acceptance case reports a skip.
"""
import types
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from integrations.hermes import admission
from integrations.hermes.patch import HermesPatchError

ROOT = Path(__file__).resolve().parents[1]
SOURCE = os.environ.get('PALIMPSEST_HERMES_ADMISSION_SOURCE')


def _added_file(path):
    """The full text of a file the patch creates (``+`` lines of its hunk)."""
    text = admission.ADMISSION_PATCH.read_text(encoding='utf-8')
    block = text.split(f'diff --git a/{path} b/{path}\n', 1)[1].split('\ndiff --git ', 1)[0]
    body = block.split('\n@@', 1)[1].split('\n', 1)[1]
    return '\n'.join(line[1:] for line in body.splitlines() if line.startswith('+')) + '\n'


class PatchHygiene(unittest.TestCase):
    def test_patch_touches_exactly_the_declared_host_files(self):
        text = admission.ADMISSION_PATCH.read_text(encoding='utf-8')
        names = set(re.findall(r'^diff --git a/(\S+) b/', text, re.M))
        self.assertEqual(names, set(admission.ADMISSION_PATHS))
        self.assertNotRegex(text, r'(?i)palimpsest|/home/')

    def test_preparer_refuses_the_wrong_revision_and_dirty_checkouts(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp) / 'host'
            repo.mkdir()
            run = lambda *a: subprocess.run(['git', '-C', str(repo), *a], check=True, capture_output=True)  # noqa: E731
            run('init', '-q')
            (repo / 'f').write_text('x\n')
            run('add', '.')
            run('-c', 'user.name=T', '-c', 'user.email=t@example.invalid', 'commit', '-qm', 'x')
            with self.assertRaisesRegex(HermesPatchError, 'requires clean Hermes source'):
                admission.prepare_admission_host(repo)
            self.assertEqual((repo / 'f').read_text(), 'x\n')
            with self.assertRaisesRegex(HermesPatchError, 'Git checkout'):
                admission.prepare_admission_host(Path(temp))


class Contract(unittest.TestCase):
    """The host contract module exactly as the patch ships it."""

    @classmethod
    def setUpClass(cls):
        name = 'private_turn_admission_under_test'
        cls.module = types.ModuleType(name)
        sys.modules[name] = cls.module  # dataclasses resolve string annotations through sys.modules
        cls.addClassCleanup(sys.modules.pop, name, None)
        exec(compile(_added_file('agent/private_turn_admission.py'), 'private_turn_admission.py', 'exec'),
             cls.module.__dict__)

    def make(self, **override):
        values = dict(provider='basic', issuer='', user_id='u', session_id='s', turn_id='t')
        values.update(override)
        return self.module.PrivateTurnAdmission(**values)

    def test_default_vouches_for_nothing_and_errors_are_revocations(self):
        self.assertFalse(self.make().current())
        self.assertTrue(self.make(_recheck=lambda: True).current())
        self.assertFalse(self.make(_recheck=lambda: 1).current())
        self.assertFalse(self.make(_recheck=lambda: 1 / 0).current())

    def test_release_ends_the_value_for_every_holder(self):
        agent = type('Agent', (), {})()
        admission_ = self.make(_recheck=lambda: True)
        self.module.bind(agent, admission_)
        self.assertIs(self.module.of(agent), admission_)
        self.module.release(agent, admission_)
        self.assertIsNone(self.module.of(agent))
        self.assertFalse(admission_.current())

    def test_only_host_minted_values_can_be_bound_or_read(self):
        agent = type('Agent', (), {})()
        for forged in ('webapp-private', {'user_id': 'u'}, object()):
            with self.assertRaises(TypeError):
                self.module.bind(agent, forged)
            agent._private_turn_admission = forged
            self.assertIsNone(self.module.of(agent))

    def test_repr_carries_no_identity(self):
        text = repr(self.make(user_id='someone-private', provider='idp', issuer='https://issuer.example.invalid'))
        for value in ('someone-private', 'idp', 'issuer.example'):
            self.assertNotIn(value, text)


@unittest.skipUnless(SOURCE, 'set PALIMPSEST_HERMES_ADMISSION_SOURCE to a Hermes checkout at the pinned revision')
class RealHost(unittest.TestCase):
    def prepared(self, temp, relay):
        clone = Path(temp) / ('relay-host' if relay else 'host')
        subprocess.run(['git', 'clone', '-q', '--local', SOURCE, str(clone)], check=True, capture_output=True)
        subprocess.run(['git', '-C', str(clone), 'checkout', '-q', admission.ADMISSION_BASE],
                       check=True, capture_output=True)
        self.assertTrue(admission.prepare_admission_host(clone, check=True, relay=relay)['ok'])
        self.assertEqual(subprocess.run(['git', '-C', str(clone), 'status', '--porcelain'],
                                        capture_output=True, text=True).stdout, '')
        self.assertTrue(admission.prepare_admission_host(clone, relay=relay)['applied'])
        self.assertTrue(admission.prepare_admission_host(clone, relay=relay)['already_prepared'])
        return clone

    def acceptance(self, temp, clone):
        home = Path(temp) / 'home'
        home.mkdir(exist_ok=True)
        env = {**os.environ, 'HERMES_HOME': str(home), 'PYTHONPATH': os.pathsep.join([str(clone), str(ROOT)])}
        result = subprocess.run(
            [sys.executable, '-B', '-m', 'unittest', 'tests.hermes_admission_acceptance'],
            cwd=ROOT, env=env, capture_output=True, text=True, timeout=900)
        tail = (result.stderr or '')[-3000:]
        self.assertEqual(result.returncode, 0, tail)
        self.assertRegex(result.stderr, r'Ran \d+ tests')

    def test_patch_applies_and_a_real_host_turn_is_admitted_and_refused_correctly(self):
        with tempfile.TemporaryDirectory(prefix='palimpsest-admission-host-') as temp:
            self.acceptance(temp, self.prepared(temp, relay=False))

    def test_both_patches_in_order_keep_every_admission_and_managed_host_case(self):
        with tempfile.TemporaryDirectory(prefix='palimpsest-admission-host-') as temp:
            clone = self.prepared(temp, relay=True)
            self.acceptance(temp, clone)
            # The relay patch alone is refused: it amends the module the base creates.
            lone = Path(temp) / 'lone'
            subprocess.run(['git', 'clone', '-q', '--local', SOURCE, str(lone)], check=True, capture_output=True)
            subprocess.run(['git', '-C', str(lone), 'checkout', '-q', admission.ADMISSION_BASE],
                           check=True, capture_output=True)
            self.assertNotEqual(subprocess.run(['git', '-C', str(lone), 'apply', '--check', str(admission.RELAY_PATCH)],
                                               capture_output=True).returncode, 0)


if __name__ == '__main__':
    unittest.main()
