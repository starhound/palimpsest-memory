"""Offline ordinary Hermes provider rollback, separate from private chat admission."""

import hashlib
import json
import tempfile
import unittest
import zipfile
from pathlib import Path

from tests import test_installed_hermes_admission_v023 as installed


class ProviderInventory(unittest.TestCase):
    def test_a_newer_module_left_after_downgrade_is_not_a_clean_install(self):
        with tempfile.TemporaryDirectory() as temporary:
            site = Path(temporary)
            package = site / "integrations/hermes"
            package.mkdir(parents=True)
            (package / "authority.py").write_bytes(b"original")
            wheel = site / "fixture.whl"
            with zipfile.ZipFile(wheel, "w") as archive:
                archive.write(
                    package / "authority.py", "integrations/hermes/authority.py"
                )
            check_provider_tree(self, site, wheel)
            (package / "admission.py").write_bytes(b"unexpected")
            with self.assertRaises(AssertionError):
                check_provider_tree(self, site, wheel)
            (package / "admission.py").unlink()
            (package / "authority.py").write_bytes(b"modified")
            with self.assertRaises(AssertionError):
                check_provider_tree(self, site, wheel)


def check_provider_tree(test, site, wheel):
    with zipfile.ZipFile(wheel) as archive:
        expected = {
            name: hashlib.sha256(archive.read(name)).hexdigest()
            for name in archive.namelist()
            if name.startswith("integrations/hermes/") and not name.endswith("/")
        }
    test.assertTrue(expected)
    actual = {
        path.relative_to(site).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in (site / "integrations/hermes").rglob("*")
        if path.is_file() and "__pycache__" not in path.parts
    }
    test.assertEqual(actual, expected)


_PROBE = r"""
import importlib.metadata, json, os, sys
from pathlib import Path
host, site, dependencies = map(Path, sys.argv[1:4])
version, ident = sys.argv[4:]
sys.path[:] = [str(host), str(site), str(dependencies)] + [
    p for p in sys.path if p and 'site-packages' not in p and 'dist-packages' not in p
]
import hermes_bootstrap
from agent import memory_provider
from integrations.hermes import authority, authority_store
import palimpsest
for module, root in [(memory_provider,host),(authority,site),(authority_store,site),(palimpsest,site)]:
    if not Path(module.__file__).resolve().is_relative_to(root):
        raise RuntimeError('wrong import origin: '+module.__name__)
if importlib.metadata.version('palimpsest-memory') != version:
    raise RuntimeError('unexpected provider version')
provider = authority.PalimpsestProvider()
provider.initialize('rollback', hermes_home=os.environ['HERMES_HOME'], platform='tui', agent_context='primary')
row = json.loads(provider.handle_tool_call('memory_inspect', {'id':ident}))
text = provider.prefetch('paper label release version one', session_id='rollback')
print(json.dumps({'id':row.get('id'), 'content':row.get('content'), 'recall':text, 'version':version}))
"""


@unittest.skipUnless(
    installed.HERMES_SOURCE
    and installed.HOST_SITE
    and installed.WHEELS
    and installed.SCRATCH,
    "requires isolated pinned Hermes host, dependencies, scratch and released wheels",
)
class ProviderRollback(unittest.TestCase):
    def test_same_profile_and_authority_across_published_wheel_switches(self):
        from tests import hermes_restart_acceptance as restart

        harness = installed.InstalledHermesAdmission()
        probe = restart.FreshHostRestartAcceptance()
        with harness._scratch("released-hermes-rollback-") as directory:
            root = Path(directory).resolve()
            env = harness._environment(root)
            host = harness._archived_host(root, env)
            self.addCleanup(probe.doCleanups)
            ident, endpoint = probe._start_authority()
            witness = probe._exact_witness(endpoint, ident)
            home = Path(env["HERMES_HOME"])
            token = home / "reader.token"
            token.write_text(restart.base.READ)
            token.chmod(0o600)
            config = home / "plugins" / "palimpsest" / "authority.json"
            config.parent.mkdir(parents=True, mode=0o700)
            config.write_text(
                json.dumps(
                    {
                        "endpoint": endpoint,
                        "namespace": "demo",
                        "workspace": "desk",
                        "read_token_file": str(token),
                    }
                )
            )
            config.chmod(0o600)
            original = {p: p.read_bytes() for p in (config, token)}
            for previous in installed.PINS:
                if previous == "0.22.0":
                    continue
                with self.subTest(previous=previous):
                    case = root / previous
                    case.mkdir(mode=0o700)
                    _, python, site = harness._new_runtime(case, env)
                    versions = (previous, "0.22.0", previous, "0.22.0")
                    wheels = {
                        v: harness._stage_wheel(v, case)
                        for v in dict.fromkeys(versions)
                    }
                    for step, version in enumerate(versions):
                        wheel = wheels[version]
                        harness._install(python, wheel, case, env, upgrade=step > 0)
                        check_provider_tree(self, site, wheel)
                        probe.authority_calls.clear()
                        result = harness._run(
                            [
                                python,
                                "-IB",
                                "-c",
                                _PROBE,
                                host,
                                site,
                                Path(installed.HOST_SITE).resolve(),
                                version,
                                ident,
                            ],
                            cwd=case,
                            env=env,
                            timeout=90,
                        )
                        answer = json.loads(result.stdout)
                        self.assertEqual(answer["version"], version)
                        self.assertEqual(
                            (answer["id"], answer["content"]),
                            (ident, witness["content"]),
                        )
                        self.assertIn(witness["content"], answer["recall"])
                        self.assertIn("memory_inspect", probe.authority_calls)
                        self.assertIn("memory_search_hybrid", probe.authority_calls)
                        self.assertFalse(
                            set(probe.authority_calls) - restart.base.READS
                        )
                        self.assertEqual(probe._exact_witness(endpoint, ident), witness)
                        for path, data in original.items():
                            self.assertTrue(
                                path.read_bytes() == data, "profile changed"
                            )
                            self.assertEqual(path.stat().st_mode & 0o077, 0)
