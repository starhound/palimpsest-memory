"""The Hermes host integration lives under ``integrations/hermes`` with stable aliases.

Deployed plugin files keep their historical names (``__init__.py``,
``hermes_authority_store.py``, ``authority_client.py``) and the old source-tree
import paths remain true module aliases, so monkeypatching either path reaches
the single implementation module.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
HERMES = ROOT / "integrations" / "hermes"
PATCH_NAME = "hermes-memory-provider-store-a428f534.patch"

# Minimal host stubs: the provider only needs these names at import time.
_STUB_HOST = r"""
import sys, types

agent = types.ModuleType("agent")
provider = types.ModuleType("agent.memory_provider")
class MemoryProvider: pass
provider.MemoryProvider = MemoryProvider
provider.RecallStatus = lambda name, count: (name, count)
provider.spawn_context_thread = lambda target, *, name, args=(), kwargs=None: None
provider.is_trivial_prompt = lambda text: not (text or "").strip()
agent.memory_provider = provider
sys.modules["agent"] = agent
sys.modules["agent.memory_provider"] = provider

tools = types.ModuleType("tools")
store = types.ModuleType("tools.memory_tool_store")
class MemoryStore: pass
store.MemoryStore = MemoryStore
store.ENTRY_DELIMITER = "\n§\n"
class _FailureClass:
    @classmethod
    def set(cls, value): return cls()
tools.memory_tool_store = store
threats = types.ModuleType("tools.threat_patterns")
threats.scan_for_threats = lambda text: []
approval = types.ModuleType("approval")
policy = types.ModuleType("approval.threat_patterns")
policy.scan_for_threats = lambda text, scope="strict": []
approval.threat_patterns = policy
sys.modules["approval"] = approval
sys.modules["approval.threat_patterns"] = policy
sys.modules["tools"] = tools
sys.modules["tools.memory_tool_store"] = store
"""


def _run(script: str, *arguments: str) -> dict:
    environment = dict(os.environ, PYTHONPATH=os.fspath(ROOT))
    with tempfile.TemporaryDirectory(prefix="palimpsest-hermes-layout-") as temporary:
        result = subprocess.run([sys.executable, "-X", "utf8", "-c", script, *arguments],
                                cwd=temporary, env=environment, text=True,
                                capture_output=True, timeout=120)
    if result.returncode:
        raise AssertionError(f"subprocess failed:\n{result.stdout}\n{result.stderr}")
    import json
    return json.loads(result.stdout.strip().splitlines()[-1])


class CanonicalHermesLayoutTests(unittest.TestCase):
    def test_canonical_modules_and_bundled_patch_live_under_the_integration(self):
        for name in ("__init__.py", "authority.py", "authority_store.py", "setup.py", "patch.py"):
            with self.subTest(name=name):
                self.assertTrue((HERMES / name).is_file(), name)
        self.assertTrue((HERMES / "data" / PATCH_NAME).is_file())
        self.assertFalse((ROOT / "palimpsest" / "data" / PATCH_NAME).exists())

    def test_importing_the_package_does_not_require_the_hermes_host(self):
        check = _run(
            "import json; import integrations.hermes as package; "
            "print(json.dumps({'path': package.__file__, "
            "'authority_loaded': 'integrations.hermes.authority' in __import__('sys').modules}))")
        self.assertTrue(check["path"].endswith(os.path.join("integrations", "hermes", "__init__.py")))
        self.assertFalse(check["authority_loaded"])

    def test_setup_and_patch_legacy_paths_are_true_module_aliases(self):
        from integrations.hermes import patch as canonical_patch
        from integrations.hermes import setup as canonical_setup
        from palimpsest import hermes_patch, hermes_setup

        self.assertIs(hermes_setup, canonical_setup)
        self.assertIs(hermes_patch, canonical_patch)
        self.assertEqual(canonical_patch.PATCH, HERMES / "data" / PATCH_NAME)

    def test_patching_the_legacy_setup_path_reaches_the_implementation(self):
        from integrations.hermes import setup as canonical_setup

        with patch("palimpsest.hermes_setup._host", return_value="ok") as host:
            self.assertEqual(canonical_setup._host("hermes-fixture", ROOT, "config"), "ok")
        host.assert_called_once()

    def test_setup_payload_accepts_the_canonical_package_names(self):
        from integrations.hermes import setup as canonical_setup

        with tempfile.TemporaryDirectory(prefix="palimpsest-hermes-assets-") as temporary:
            assets = Path(temporary)
            for name in ("authority.py", "authority_store.py"):
                shutil.copyfile(HERMES / name, assets / name)
            shutil.copyfile(ROOT / "palimpsest" / "authority_client.py",
                            assets / "authority_client.py")
            payload = canonical_setup._payload(assets, {}, "1.2.3")
        self.assertEqual(payload["__init__.py"], (HERMES / "authority.py").read_bytes())
        self.assertEqual(payload["hermes_authority_store.py"],
                         (HERMES / "authority_store.py").read_bytes())
        self.assertEqual(payload["authority_client.py"],
                         (ROOT / "palimpsest" / "authority_client.py").read_bytes())

    def test_provider_and_store_legacy_paths_are_true_module_aliases(self):
        result = _run(_STUB_HOST + r"""
import json
from adapters import hermes_authority as via_parent
import adapters.hermes_authority as legacy_provider
import adapters.hermes_authority_store as legacy_store
import integrations.hermes.authority as canonical_provider
import integrations.hermes.authority_store as canonical_store
from importlib import import_module
print(json.dumps({
    "provider_module": legacy_provider is canonical_provider,
    "parent_attribute": via_parent is canonical_provider,
    "import_module": import_module("adapters.hermes_authority") is canonical_provider,
    "store_module": legacy_store is canonical_store,
    "provider_class": legacy_provider.PalimpsestProvider is canonical_provider.PalimpsestProvider,
    "store_class": legacy_store.PalimpsestMemoryStore is canonical_store.PalimpsestMemoryStore,
}))
""")
        self.assertEqual(result, {"provider_module": True, "parent_attribute": True,
                                  "import_module": True, "store_module": True,
                                  "provider_class": True, "store_class": True})


class DeployedPluginLayoutTests(unittest.TestCase):
    def test_committed_catalog_plugin_matches_deterministic_builder_output(self):
        import tempfile

        from scripts.build_hermes_plugin import GENERATED, PLUGIN, build

        with tempfile.TemporaryDirectory(prefix="palimpsest-plugin-build-") as temporary:
            generated = Path(temporary) / "plugin"
            build(generated)
            first_build = {name: (generated / name).read_bytes() for name in GENERATED}
            build(generated)
            self.assertEqual(first_build,
                             {name: (generated / name).read_bytes() for name in GENERATED})
            build(PLUGIN)
            expected_top = {name.split("/")[0] for name in GENERATED}
            self.assertEqual({path.name for path in PLUGIN.iterdir()}, expected_top)
            self.assertEqual({path.name for path in generated.iterdir()}, expected_top)
            for name in sorted(GENERATED):
                with self.subTest(name=name):
                    self.assertEqual((PLUGIN / name).read_bytes(), (generated / name).read_bytes())

    def test_plugin_builder_refuses_missing_source_before_creating_output(self):
        import tempfile
        from unittest.mock import patch

        from scripts import build_hermes_plugin

        with tempfile.TemporaryDirectory(prefix="palimpsest-plugin-missing-") as temporary:
            output = Path(temporary) / "plugin"
            source = build_hermes_plugin.SOURCES["retrieval.py"]
            with patch.dict(build_hermes_plugin.SOURCES, {"retrieval.py": output / "missing.py"}):
                with self.assertRaises(FileNotFoundError):
                    build_hermes_plugin.build(output)
            self.assertFalse(output.exists())
            self.assertTrue(source.is_file())

    def test_environment_authority_configuration_validates_without_host_package(self):
        result = _run(_STUB_HOST + r"""
import json, os, tempfile
from pathlib import Path
from integrations.hermes.authority_store import AuthorityConfigError, load_authority_settings
with tempfile.TemporaryDirectory(prefix='env-authority-') as tmp:
    home = Path(tmp)
    env = {
        'PALIMPSEST_AUTHORITY_ENDPOINT': 'http://127.0.0.1:15302/mcp',
        'PALIMPSEST_AUTHORITY_NAMESPACE': 'env-space',
        'PALIMPSEST_AUTHORITY_WORKSPACE': 'env-profile',
        'PALIMPSEST_READ_TOKEN': 'r' * 40,
        'PALIMPSEST_WRITE_TOKEN': 'w' * 40,
    }
    os.environ.update(env)
    settings = load_authority_settings(home)
    assert settings.namespace == 'env-space' and settings.workspace == 'env-profile'
    assert settings.read_token == 'r' * 40 and settings.write_token == 'w' * 40
    config = home / 'plugins/palimpsest/authority.json'
    config.parent.mkdir(parents=True)
    config.write_text(json.dumps({'endpoint': 'http://127.0.0.1:15303/mcp',
        'namespace': 'file-space', 'workspace': 'file-profile',
        'read_token_file': str(home / 'read')}))
    config.chmod(0o600)
    assert load_authority_settings(home).namespace == 'file-space'
    config.unlink()
    os.environ['PALIMPSEST_AUTHORITY_ENDPOINT'] = 'https://example.com/mcp'
    try:
        load_authority_settings(home)
    except AuthorityConfigError as exc:
        assert 'PALIMPSEST_AUTHORITY_ENDPOINT' in str(exc) and ('r' * 40) not in str(exc)
    else:
        raise AssertionError('non-loopback environment endpoint was accepted')
    del os.environ['PALIMPSEST_READ_TOKEN']
    os.environ['PALIMPSEST_AUTHORITY_ENDPOINT'] = 'http://127.0.0.1:15302/mcp'
    try:
        load_authority_settings(home)
    except AuthorityConfigError as exc:
        assert 'PALIMPSEST_READ_TOKEN' in str(exc)
        assert ('r' * 40) not in str(exc)
    else:
        raise AssertionError('partial environment configuration was accepted')
    secret_scope = __import__('types').ModuleType('agent.secret_scope')
    secret_scope.get_secret = lambda name: {
        'PALIMPSEST_AUTHORITY_ENDPOINT': 'http://127.0.0.1:15304/mcp',
        'PALIMPSEST_AUTHORITY_NAMESPACE': 'secret-space',
        'PALIMPSEST_AUTHORITY_WORKSPACE': 'secret-profile',
        'PALIMPSEST_READ_TOKEN': 's' * 40,
        'PALIMPSEST_WRITE_TOKEN': None,
    }.get(name)
    sys.modules['agent.secret_scope'] = secret_scope
    # The scope wins per variable; an unset scope entry falls back to this
    # process's environment, so clear the environment while the stub is active.
    for name in ('PALIMPSEST_AUTHORITY_ENDPOINT', 'PALIMPSEST_AUTHORITY_NAMESPACE',
                 'PALIMPSEST_AUTHORITY_WORKSPACE', 'PALIMPSEST_READ_TOKEN',
                 'PALIMPSEST_WRITE_TOKEN'):
        os.environ.pop(name, None)
    secret_settings = load_authority_settings(home)
    assert secret_settings.namespace == 'secret-space'
    assert secret_settings.read_token == 's' * 40 and secret_settings.write_token is None
    del sys.modules['agent.secret_scope']
    os.environ.update(dict(env, PALIMPSEST_AUTHORITY_ENDPOINT='http://127.0.0.1:15302/mcp'))
    class FakeAuthorityClient:
        def __init__(self, endpoint, namespace, workspace, read_token, write_token=None):
            self.endpoint, self.namespace, self.workspace = endpoint, namespace, workspace
            self.read_token, self.write_token = read_token, write_token
    import palimpsest.authority_client as client_module
    from unittest.mock import patch
    from integrations.hermes.authority import PalimpsestProvider
    with patch.object(client_module, 'AuthorityClient', FakeAuthorityClient):
        provider = PalimpsestProvider()
        provider.initialize('env-session', hermes_home=str(home), platform='test')
        assert provider.is_available() and provider.unavailable_reason() == ''
        assert provider._client.namespace == 'env-space'
print(json.dumps({'env_only': True, 'file_precedence': True,
                  'non_loopback_refused': True, 'partial_refused': True}))
""")
        self.assertEqual(result, {"env_only": True, "file_precedence": True,
                                  "non_loopback_refused": True, "partial_refused": True})

    def test_staged_plugin_builds_its_own_client_without_sqlite_or_engine_imports(self):
        from integrations.hermes.setup import (
            _ownership_receipt,
            _payload,
            _stage_plugin,
        )

        with tempfile.TemporaryDirectory(prefix="palimpsest-hermes-plugin-") as temporary:
            home = Path(temporary)
            (home / "plugins").mkdir()
            assets = home / "assets"
            assets.mkdir()
            for name in ("authority.py", "authority_store.py"):
                shutil.copyfile(HERMES / name, assets / name)
            shutil.copyfile(ROOT / "palimpsest" / "authority_client.py", assets / "authority_client.py")
            token = home / "read"
            token.write_text("synthetic-hermes-layout-reader-token")
            token.chmod(0o600)
            payload = _payload(assets, {
                "endpoint": "http://127.0.0.1:1/mcp", "namespace": "synthetic",
                "workspace": "fixture", "read_token_file": str(token),
            }, "0.0.0")
            plugin = home / "plugins" / "palimpsest"
            _stage_plugin(home, payload, _ownership_receipt(payload, "0.0.0")).rename(plugin)
            script = _STUB_HOST + r"""
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from unittest.mock import patch
sys.path.extend(sys.argv[3:])
spec = spec_from_file_location('hermes_deployed_plugin', sys.argv[1])
plugin = sys.modules[spec.name] = module_from_spec(spec)
spec.loader.exec_module(plugin)

with patch('sqlite3.connect', side_effect=AssertionError('SQLite forbidden')), \
     patch('socket.socket.connect', side_effect=AssertionError('Network forbidden')):
    settings = plugin.load_authority_settings(Path.cwd())
    if sys.argv[2] == 'missing-policy':
        try:
            plugin.build_authority_client(settings)
        except plugin.AuthorityConfigError as exc:
            assert 'authority client module is not installed correctly' in str(exc), str(exc)
            assert 'palimpsest' not in sys.modules, 'Deployed client fell back to the engine package'
        else:
            raise AssertionError('Deployed client accepted a missing policy dependency')
        sys.exit(0)
    client = plugin.build_authority_client(settings)
    assert 'palimpsest' not in sys.modules, 'Deployed client imported the engine package'
    client_type = type(client)
    assert Path(sys.modules[client_type.__module__].__file__).parent == Path(plugin.__file__).parent
    try:
        client.search_relationships('synthetic', policy={'max_hops': True})
    except sys.modules[client_type.__module__].AuthorityClientError as exc:
        assert str(exc) == 'Invalid current relationship recall policy.'
    else:
        raise AssertionError('Invalid typed policy was accepted')
    try:
        client.search_typos('Cedar bakcup and who owns Fir', policy={'terms': ['bakcup']})
    except sys.modules[client_type.__module__].AuthorityClientError as exc:
        assert str(exc) == ('Native typo recall validation is not installed.' if sys.argv[2] == 'missing-retrieval'
                            else 'Invalid current native typo recall arguments.')
    else:
        raise AssertionError('Invalid typed typo query was accepted')
    assert 'palimpsest' not in sys.modules, 'Typo validation fell back to the engine package'
"""
            for mode, ambient in (("complete", False), ("complete", True),
                                  ("missing-retrieval", True), ("missing-policy", True)):
                with self.subTest(mode=mode, engine_available=ambient):
                    if mode == "missing-retrieval":
                        (plugin / "retrieval.py").unlink()
                    if mode == "missing-policy":
                        (plugin / "relationship_policy.py").unlink()
                    result = subprocess.run(
                        [sys.executable, "-I", "-S", "-B", "-c", script,
                         os.fspath(plugin / "__init__.py"), mode, *([os.fspath(ROOT)] if ambient else [])],
                        cwd=home, env={}, text=True, capture_output=True, timeout=20,
                    )
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_plugin_provider_exposes_authority_tools_without_native_store_import(self):
        result = _run(_STUB_HOST + r"""
import json, sys
from integrations.hermes.authority import PalimpsestProvider
provider = PalimpsestProvider()
names = {item['name'] for item in provider.get_tool_schemas()}
assert {'memory_health', 'memory_inspect', 'memory_search_hybrid'} <= names
assert not ({'memory_remember', 'memory_correct', 'memory_forget'} & names)
assert 'tools.palimpsest_native_store' not in sys.modules
print(json.dumps({'tools': sorted(names)}))
""", os.fspath(HERMES))
        self.assertIn('memory_health', result['tools'])

    def test_deployed_file_names_load_without_the_integrations_package(self):
        with tempfile.TemporaryDirectory(prefix="palimpsest-hermes-plugin-") as temporary:
            plugin = Path(temporary) / "hermes_deployed_plugin"
            plugin.mkdir()
            (plugin / "__init__.py").write_bytes((HERMES / "authority.py").read_bytes())
            (plugin / "hermes_authority_store.py").write_bytes(
                (HERMES / "authority_store.py").read_bytes())
            (plugin / "authority_client.py").write_bytes(
                (ROOT / "palimpsest" / "authority_client.py").read_bytes())
            result = _run(_STUB_HOST + r"""
import json, sys
sys.path.insert(0, sys.argv[1])
import hermes_deployed_plugin as plugin
print(json.dumps({
    "provider": plugin.PalimpsestProvider.__module__,
    "store": plugin.PalimpsestMemoryStore.__module__,
    "name": plugin.PalimpsestProvider().name,
    "integrations_loaded": any(name.startswith("integrations.hermes")
                               for name in sys.modules),
    "store_is_plugin_copy": plugin.PalimpsestMemoryStore.__module__.startswith(
        "hermes_deployed_plugin"),
}))
""", os.fspath(plugin.parent))
        self.assertEqual(result["provider"], "hermes_deployed_plugin")
        self.assertTrue(result["store"].startswith("hermes_deployed_plugin."))
        self.assertEqual(result["name"], "palimpsest")
        self.assertFalse(result["integrations_loaded"])
        self.assertTrue(result["store_is_plugin_copy"])


if __name__ == "__main__":
    unittest.main()