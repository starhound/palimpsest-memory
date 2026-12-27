"""Private Webapp turn admission: shipped host patches, their preparer, and the real-host acceptance run.

Always runs: patch/preparer hygiene for every supported Hermes revision, and the contract module taken from
each revision's patch itself.
Runs when ``PALIMPSEST_HERMES_ADMISSION_SOURCE`` names a Hermes Git checkout that has the supported revisions'
commits. It is only read, via ``git archive`` of each pinned commit into a private temporary directory that is
re-committed (so its tree is the pinned tree); the source is never cloned into, checked out or modified. The
preparer applies the patches to that private copy and ``tests/hermes_admission_acceptance.py`` drives a real
synthetic host turn in a subprocess. ``PALIMPSEST_ADMISSION_SITE`` may add an ``os.pathsep`` list of
site-packages that supply the host's own dependencies. ``PALIMPSEST_ADMISSION_REVISIONS`` (comma separated
commit prefixes) limits the real-host run. Not a CI-skipped surprise: without the source the acceptance cases
report a skip.
"""
import contextvars
import os
import re
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest import mock

from integrations.hermes import admission
from integrations.hermes.patch import HermesPatchError

ROOT = Path(__file__).resolve().parents[1]
SOURCE = os.environ.get('PALIMPSEST_HERMES_ADMISSION_SOURCE')
OLD, NEW = '064c0c9df2d1df27a813b5978bcd11fd757dcb2d', '4f19896848cf7d09d934ec99c12f1c2e6c7de6ec'
SELECTED = [prefix for prefix in os.environ.get('PALIMPSEST_ADMISSION_REVISIONS', '').split(',') if prefix]
GIT_IDENTITY = ['-c', 'user.name=T', '-c', 'user.email=t@example.invalid']


def _added_file(revision, path):
    """The full text of a file the revision's base patch creates (``+`` lines of its hunk)."""
    text = revision.base_patch.read_text(encoding='utf-8')
    block = text.split(f'diff --git a/{path} b/{path}\n', 1)[1].split('\ndiff --git ', 1)[0]
    body = block.split('\n@@', 1)[1].split('\n', 1)[1]
    return '\n'.join(line[1:] for line in body.splitlines() if line.startswith('+')) + '\n'


def _git(repo, *args):
    return subprocess.run(['git', '-C', str(repo), *args], check=True, capture_output=True, text=True)


def _minimal_repo(temp, name='host'):
    repo = Path(temp) / name
    repo.mkdir()
    _git(repo, 'init', '-q')
    (repo / 'f').write_text('x\n')
    _git(repo, 'add', '.')
    _git(repo, *GIT_IDENTITY, 'commit', '-qm', 'x')
    return repo


class RevisionTable(unittest.TestCase):
    def test_both_revisions_are_supported_with_their_own_patch_pairs(self):
        self.assertEqual(set(admission.REVISIONS), {OLD, NEW})
        self.assertEqual(admission.ADMISSION_BASE, OLD)  # the original names still mean the original revision
        self.assertEqual(admission.ADMISSION_PATCH.name, 'hermes-private-turn-admission-064c0c9d.patch')
        self.assertEqual(admission.RELAY_PATCH.name, 'hermes-private-relay-064c0c9d.patch')
        new = admission.REVISIONS[NEW]
        self.assertEqual((new.base_patch.name, new.relay_patch.name),
                         ('hermes-private-turn-admission-4f198968.patch', 'hermes-private-relay-4f198968.patch'))
        for revision in admission.REVISIONS.values():
            self.assertRegex(revision.tree, r'^[0-9a-f]{40}$')
            self.assertTrue(revision.base_patch.is_file() and revision.relay_patch.is_file())
            self.assertIn(revision.commit[:8], revision.base_patch.name)
            self.assertIn(revision.commit[:8], revision.relay_patch.name)

    def test_the_patch_files_are_declared_for_packaging(self):
        packaged = (ROOT / 'pyproject.toml').read_text(encoding='utf-8')
        release = (ROOT / 'scripts' / 'build_release_python.py').read_text(encoding='utf-8')
        attributes = (ROOT / '.gitattributes').read_text(encoding='utf-8')
        for revision in admission.REVISIONS.values():
            for patch in (revision.base_patch, revision.relay_patch):
                self.assertIn(f'data/{patch.name}', packaged)
                self.assertIn(f'integrations/hermes/data/{patch.name}', release)
                self.assertIn(f'integrations/hermes/data/{patch.name} whitespace=-blank-at-eol', attributes)


class PatchHygiene(unittest.TestCase):
    def test_every_patch_touches_exactly_the_declared_host_files(self):
        for revision in admission.REVISIONS.values():
            with self.subTest(revision=revision.commit[:8]):
                for patch, declared in ((revision.base_patch, admission._base_paths(revision)),
                                        (revision.relay_patch, admission.RELAY_PATHS)):
                    text = patch.read_text(encoding='utf-8')
                    self.assertEqual(set(re.findall(r'^diff --git a/(\S+) b/', text, re.M)), set(declared))
                    self.assertNotRegex(text, r'(?i)palimpsest|/home/')

    def test_dashboard_extension_is_scoped_to_the_new_pin_and_contains_no_private_paths(self):
        self.assertEqual(admission.relay_sequence(admission.REVISIONS[OLD]), [admission.REVISIONS[OLD].relay_patch])
        relay, dashboard = admission.relay_sequence(admission.REVISIONS[NEW])
        self.assertEqual(relay, admission.REVISIONS[NEW].relay_patch)
        text = dashboard.read_text(encoding='utf-8')
        self.assertEqual(set(re.findall(r'^diff --git a/(\S+) b/', text, re.M)), set(admission.DASHBOARD_PATHS))
        self.assertNotRegex(text, r'(?i)palimpsest|/home/')
        self.assertNotRegex(text, r'(?m)^\+.*(?:logger\.|_log\.|print\(|write_text|write_bytes)')

    def test_4f_queue_correlates_submission_claim_and_actual_model_boundary(self):
        text = admission.REVISIONS[NEW].base_patch.read_text(encoding='utf-8')
        for path, required in (
            ('gateway/session_controls.py', ('_private_transport=self.transport',)),
            ('gateway/session_authority.py', ('if (created and _private_transport is not None', 'row.admission_id, _private_transport)')),
            ('gateway/session_ingress.py', ('with queued_local_turn(authority, ref, row, live, local_policy)',)),
            ('gateway/run_turn_runner.py', ('queued_admission = bind_for_agent(agent)',
                                             'release_for_agent(agent, queued_admission)')),
        ):
            with self.subTest(path=path):
                start = text.index(f'diff --git a/{path} b/{path}')
                end = text.find('\ndiff --git ', start + 1)
                block = text[start:] if end < 0 else text[start:end]
                for token in required:
                    self.assertIn(token, block)

    def test_preparer_refuses_an_unknown_revision_naming_the_supported_ones_and_dirty_checkouts(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = _minimal_repo(temp)
            for relay in (False, True):
                with self.assertRaisesRegex(HermesPatchError,
                                            'requires clean Hermes source at a supported revision') as raised:
                    admission.prepare_admission_host(repo, relay=relay)
                for commit in admission.REVISIONS:
                    self.assertIn(commit, str(raised.exception))
            self.assertEqual((repo / 'f').read_text(), 'x\n')
            self.assertEqual(_git(repo, 'status', '--porcelain').stdout, '')
            with self.assertRaisesRegex(HermesPatchError, 'Git checkout'):
                admission.prepare_admission_host(Path(temp))

    def test_a_revision_is_recognised_by_commit_or_by_identical_tracked_tree_and_nothing_else(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = _minimal_repo(temp)
            tree = _git(repo, 'rev-parse', 'HEAD^{tree}').stdout.strip()
            lookalike = admission.HermesRevision(commit='f' * 40, tree=tree, base_patch=Path('b'), relay_patch=Path('r'))
            with mock.patch.dict(admission.REVISIONS, {lookalike.commit: lookalike}):
                self.assertIs(admission.revision_of(repo), lookalike)  # same tree under a different commit
                (repo / 'f').write_text('y\n')
                _git(repo, 'add', '.')
                _git(repo, *GIT_IDENTITY, 'commit', '-qm', 'y')  # a different tree is not the pin
                with self.assertRaises(HermesPatchError):
                    admission.revision_of(repo)


class Contract(unittest.TestCase):
    """The host contract module exactly as each revision's patch ships it."""

    def make(self, module, **override):
        values = dict(provider='basic', issuer='', user_id='u', session_id='s', turn_id='t')
        values.update(override)
        return module.PrivateTurnAdmission(**values)

    def modules(self):
        loaded = {}
        for revision in admission.REVISIONS.values():
            name = f'private_turn_admission_under_test_{revision.commit[:8]}'
            module = types.ModuleType(name)
            sys.modules[name] = module  # dataclasses resolve string annotations through sys.modules
            self.addCleanup(sys.modules.pop, name, None)
            exec(compile(_added_file(revision, 'agent/private_turn_admission.py'), 'private_turn_admission.py', 'exec'),
                 module.__dict__)
            loaded[revision.commit] = module
        return loaded

    def test_default_vouches_for_nothing_and_errors_are_revocations(self):
        for commit, module in self.modules().items():
            with self.subTest(revision=commit[:8]):
                self.assertFalse(self.make(module).current())
                self.assertTrue(self.make(module, _recheck=lambda: True).current())
                self.assertFalse(self.make(module, _recheck=lambda: 1).current())
                self.assertFalse(self.make(module, _recheck=lambda: 1 / 0).current())

    def test_release_ends_the_value_for_every_holder(self):
        for commit, module in self.modules().items():
            with self.subTest(revision=commit[:8]):
                agent = type('Agent', (), {})()
                admitted = self.make(module, _recheck=lambda: True)
                module.bind(agent, admitted)
                self.assertIs(module.of(agent), admitted)
                module.release(agent, admitted)
                self.assertIsNone(module.of(agent))
                self.assertFalse(admitted.current())

    def test_only_host_minted_values_can_be_bound_or_read(self):
        for commit, module in self.modules().items():
            with self.subTest(revision=commit[:8]):
                agent = type('Agent', (), {})()
                for forged in ('webapp-private', {'user_id': 'u'}, object()):
                    with self.assertRaises(TypeError):
                        module.bind(agent, forged)
                    agent._private_turn_admission = forged
                    self.assertIsNone(module.of(agent))

    def test_repr_carries_no_identity(self):
        for commit, module in self.modules().items():
            with self.subTest(revision=commit[:8]):
                text = repr(self.make(module, user_id='someone-private', provider='idp',
                                      issuer='https://issuer.example.invalid'))
                for value in ('someone-private', 'idp', 'issuer.example'):
                    self.assertNotIn(value, text)

    def test_4f198968_binds_in_the_dispatching_context_and_never_on_the_agent(self):
        module = self.modules()[NEW]
        agent, other = type('Agent', (), {})(), type('Agent', (), {})()
        turn_a = self.make(module, _recheck=lambda: True)
        module.bind(agent, turn_a)
        self.assertEqual(vars(agent), {})  # nothing a later turn could overwrite or a stale reader could pick up
        # A worker dispatched under turn A holds A's context from the moment of dispatch ...
        dispatched = contextvars.copy_context()
        self.assertIs(dispatched.run(module.of, agent), turn_a)
        self.assertIsNone(dispatched.run(module.of, other))  # another agent (a subagent) gets nothing
        results = []
        thread = threading.Thread(target=lambda: results.append(module.of(agent)))
        thread.start()
        thread.join(10)
        self.assertEqual(results, [None])  # a thread without a copy of the context gets nothing
        # ... turn A ends, turn B is bound on the same agent ...
        module.release(agent, turn_a)
        turn_b = self.make(module, _recheck=lambda: True)
        module.bind(agent, turn_b)
        self.assertIs(module.of(agent), turn_b)
        # ... and the late worker never obtains B's admission: it sees its own, ended one.
        late = dispatched.run(module.of, agent)
        self.assertIsNot(late, turn_b)
        self.assertEqual(late, module.UnsupportedTurn('turn_ended'))
        self.assertFalse(turn_a.current())
        self.assertTrue(turn_b.current())
        module.release(agent, turn_b)
        self.assertIsNone(module.of(agent))

    def test_releasing_a_stale_turn_never_unbinds_a_newer_one(self):
        module = self.modules()[NEW]
        agent = type('Agent', (), {})()
        old, new = self.make(module, _recheck=lambda: True), self.make(module, _recheck=lambda: True)
        module.bind(agent, old)
        module.bind(agent, new)
        module.release(agent, old)
        self.assertIs(module.of(agent), new)
        self.assertFalse(old.current())
        module.release(agent, new)


@unittest.skipUnless(SOURCE, 'set PALIMPSEST_HERMES_ADMISSION_SOURCE to a Hermes checkout that has the pinned commits')
class RealHost(unittest.TestCase):
    def archived(self, temp, commit, name):
        """A private repo whose tracked tree is exactly *commit*'s (``git archive``; the source is only read)."""
        repo = Path(temp) / name
        repo.mkdir()
        archive = subprocess.run(['git', '-C', SOURCE, 'archive', commit], capture_output=True)
        self.assertEqual(archive.returncode, 0, archive.stderr)
        self.assertEqual(subprocess.run(['tar', '-x', '-C', str(repo)], input=archive.stdout).returncode, 0)
        _git(repo, 'init', '-q')
        _git(repo, 'add', '-A', '-f')
        _git(repo, *GIT_IDENTITY, 'commit', '-qm', 'pinned tree')
        self.assertEqual(_git(repo, 'rev-parse', 'HEAD^{tree}').stdout.strip(), admission.REVISIONS[commit].tree,
                         'the archived tree must be the pinned tree')
        return repo

    def prepared(self, temp, revision, relay):
        clone = self.archived(temp, revision.commit, 'relay-host' if relay else 'host')
        self.assertTrue(admission.prepare_admission_host(clone, check=True, relay=relay)['ok'])
        self.assertEqual(_git(clone, 'status', '--porcelain').stdout, '')
        self.assertTrue(admission.prepare_admission_host(clone, relay=relay)['applied'])
        self.assertTrue(admission.prepare_admission_host(clone, relay=relay)['already_prepared'])
        return clone

    def acceptance(self, temp, clone):
        home = Path(temp) / 'home'
        home.mkdir(exist_ok=True)
        site = [entry for entry in os.environ.get('PALIMPSEST_ADMISSION_SITE', '').split(os.pathsep) if entry]
        pythonpath = os.pathsep.join([*site, str(clone), str(ROOT)])
        env = {**os.environ, 'HERMES_HOME': str(home), 'PYTHONPATH': pythonpath}
        host_python = os.environ.get('PALIMPSEST_ADMISSION_HOST_PYTHON', sys.executable)
        result = subprocess.run(
            [host_python, '-B', '-m', 'unittest', 'tests.hermes_admission_acceptance'],
            cwd=ROOT, env=env, capture_output=True, text=True, timeout=1800)
        tail = (result.stderr or '')[-3000:]
        self.assertEqual(result.returncode, 0, tail)
        self.assertRegex(result.stderr, r'Ran \d+ tests')
        if (clone / 'gateway' / 'local_turn_admission.py').is_file():
            suites = ['tests.hermes_queued_local_turn_admission_acceptance']
            if (clone / 'hermes_cli' / 'private_dashboard_login.py').is_file():
                suites.append('tests.hermes_dashboard_queue_acceptance')
            queued = subprocess.run(
                [host_python, '-B', '-m', 'unittest', *suites],
                cwd=ROOT, env=env, capture_output=True, text=True, timeout=1800)
            self.assertEqual(queued.returncode, 0, (queued.stdout + queued.stderr)[-3000:])
            self.assertRegex(queued.stderr, r'Ran \d+ tests')
            return result.stderr + queued.stderr
        return result.stderr

    def revisions(self):
        return [r for r in admission.REVISIONS.values()
                if not SELECTED or any(r.commit.startswith(prefix) for prefix in SELECTED)]

    def test_patch_applies_and_a_real_host_turn_is_admitted_and_refused_correctly(self):
        for revision in self.revisions():
            with self.subTest(revision=revision.commit[:8]), \
                    tempfile.TemporaryDirectory(prefix='palimpsest-admission-host-') as temp:
                report = self.acceptance(temp, self.prepared(temp, revision, relay=False))
                # The late-tool-thread cases need the 4f198968 contract; the 064c0c9d one does not claim them.
                if revision.commit == NEW:
                    self.assertNotRegex(report, r'skipped')
                else:
                    self.assertRegex(report, r'skipped=\d+')

    def test_both_patches_in_order_keep_every_admission_and_managed_host_case(self):
        for revision in self.revisions():
            with self.subTest(revision=revision.commit[:8]), \
                    tempfile.TemporaryDirectory(prefix='palimpsest-admission-host-') as temp:
                clone = self.prepared(temp, revision, relay=True)
                self.acceptance(temp, clone)
                # The relay patch alone is refused: it amends the module the base creates.
                lone = self.archived(temp, revision.commit, 'lone')
                self.assertNotEqual(subprocess.run(['git', '-C', str(lone), 'apply', '--check',
                                                    str(revision.relay_patch)], capture_output=True).returncode, 0)

    def test_a_host_with_untracked_local_files_or_tracked_edits_is_not_the_pin_and_is_refused(self):
        for revision in self.revisions():
            with self.subTest(revision=revision.commit[:8]), \
                    tempfile.TemporaryDirectory(prefix='palimpsest-admission-host-') as temp:
                for relay in (False, True):
                    overlay = self.archived(temp, revision.commit, f'overlay-{relay}')
                    extra = overlay / 'gateway' / 'local_room_overlay.py'
                    extra.write_text('x = 1\n')  # an untracked local file, as on a live installation
                    for check in (False, True):
                        with self.assertRaisesRegex(HermesPatchError, 'local changes'):
                            admission.prepare_admission_host(overlay, check=check, relay=relay)
                    self.assertEqual(_git(overlay, 'status', '--porcelain').stdout.strip(),
                                     '?? gateway/local_room_overlay.py')
                    extra.unlink()
                    edited = overlay / 'agent' / 'tool_executor.py'
                    edited.write_text(edited.read_text(encoding='utf-8') + '\n# local edit\n')
                    with self.assertRaisesRegex(HermesPatchError, 'local changes'):
                        admission.prepare_admission_host(overlay, relay=relay)
                    self.assertIn('# local edit', edited.read_text(encoding='utf-8'))  # nothing was applied
                    self.assertFalse((overlay / 'agent' / 'private_turn_admission.py').exists())


if __name__ == '__main__':
    unittest.main()