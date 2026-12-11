"""Profile isolation for Hermes authority settings resolved through the secret scope.

A Hermes gateway serves several profiles. ``agent.secret_scope.get_secret``
deliberately refuses to hand one profile another profile's environment, so the
provider must resolve every ``PALIMPSEST_*`` setting through that scope only. An
``os.environ`` fallback would bind an unconfigured profile to the launch
profile's endpoint, namespace and tokens — it would then recall and write that
profile's memories.

The store module imports Hermes-owned surfaces at import time, and generic discovery
runs against the unpinned checkout where those modules do not exist yet (the native
workflow prepares it, generic discovery does not). These tests therefore load the
production source file under a private module name with the two Hermes-owned imports
stubbed for the import only — nothing is left in ``sys.modules`` and the canonical
module is never shadowed — so the suite runs instead of skipping. The host secret
scope is stubbed per test.
"""
import importlib.util
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
_IMPORT_STUBS = {}


def _load_store_module():
    """Load the store with only its module-import host surfaces stubbed."""
    tools = types.ModuleType("tools")
    store = types.ModuleType("tools.memory_tool_store")

    class MemoryStore:  # the abstract base the store subclasses; unused here
        pass

    class FailureClass:
        @classmethod
        def set(cls, value):
            return cls()

    setattr(store, "MemoryStore", MemoryStore)
    setattr(store, "ENTRY_DELIMITER", "\n§\n")
    setattr(store, "FAILURE_CLASS", FailureClass)
    threats = types.ModuleType("tools.threat_patterns")
    setattr(threats, "scan_for_threats", lambda text, **kwargs: [])
    setattr(tools, "memory_tool_store", store)
    setattr(tools, "threat_patterns", threats)
    stubs = {"tools": tools, "tools.memory_tool_store": store,
             "tools.threat_patterns": threats}
    _IMPORT_STUBS.update(stubs)
    spec = importlib.util.spec_from_file_location(
        "palimpsest_authority_store_under_test",
        REPO / "integrations" / "hermes" / "authority_store.py")
    assert spec is not None and spec.loader is not None, "the store source is missing"
    module = importlib.util.module_from_spec(spec)
    saved = {name: sys.modules.get(name) for name in stubs}
    try:
        sys.modules.update(stubs)
        sys.modules[spec.name] = module  # dataclasses resolve their module by name
        spec.loader.exec_module(module)
    finally:
        for name, value in saved.items():
            if value is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = value
    return module


authority_store = _load_store_module()
AuthorityConfigError = authority_store.AuthorityConfigError
AuthoritySettings = authority_store.AuthoritySettings
load_authority_settings = authority_store.load_authority_settings

ENDPOINT = "http://127.0.0.1:15307/mcp"
NAMES = ("PALIMPSEST_AUTHORITY_ENDPOINT", "PALIMPSEST_AUTHORITY_NAMESPACE",
         "PALIMPSEST_AUTHORITY_WORKSPACE", "PALIMPSEST_READ_TOKEN",
         "PALIMPSEST_WRITE_TOKEN")


class SecretScopeIsolationTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.home = Path(scratch.name) / "profile"
        self.home.mkdir(mode=0o700)
        # No authority.json: the profile has no configuration of its own.
        self.assertFalse((self.home / "plugins" / "palimpsest" / "authority.json").exists())

    def scoped(self, get_secret):
        module = types.ModuleType("agent.secret_scope")
        setattr(module, "get_secret", get_secret)
        patcher = mock.patch.dict(sys.modules, {"agent.secret_scope": module})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_unconfigured_profile_never_borrows_launch_profile_environment(self):
        """get_secret returns nothing while the process env holds another profile."""
        self.scoped(lambda name: None)
        launch_profile = {
            "PALIMPSEST_AUTHORITY_ENDPOINT": ENDPOINT,
            "PALIMPSEST_AUTHORITY_NAMESPACE": "launch-profile",
            "PALIMPSEST_AUTHORITY_WORKSPACE": "launch-workspace",
            "PALIMPSEST_READ_TOKEN": "r" * 40,
            "PALIMPSEST_WRITE_TOKEN": "w" * 40,
        }
        with mock.patch.dict(os.environ, launch_profile, clear=True):
            self.assertIsNone(load_authority_settings(self.home))

    def test_unscoped_secret_lookup_propagates_instead_of_borrowing(self):
        """An unscoped request must raise rather than fall back to os.environ."""

        class UnscopedSecretError(RuntimeError):
            pass

        def refuse(name):
            raise UnscopedSecretError(f"no scope for {name}")

        self.scoped(refuse)
        with mock.patch.dict(os.environ, {
            "PALIMPSEST_AUTHORITY_ENDPOINT": ENDPOINT,
            "PALIMPSEST_AUTHORITY_NAMESPACE": "launch-profile",
            "PALIMPSEST_AUTHORITY_WORKSPACE": "launch-workspace",
            "PALIMPSEST_READ_TOKEN": "r" * 40,
        }, clear=True):
            with self.assertRaises(UnscopedSecretError):
                load_authority_settings(self.home)

    def test_scoped_lookup_still_resolves_this_profiles_settings(self):
        self.scoped(lambda name: {
            "PALIMPSEST_AUTHORITY_ENDPOINT": ENDPOINT,
            "PALIMPSEST_AUTHORITY_NAMESPACE": "own-namespace",
            "PALIMPSEST_AUTHORITY_WORKSPACE": "own-workspace",
            "PALIMPSEST_READ_TOKEN": "o" * 40,
        }.get(name))
        with mock.patch.dict(os.environ, {}, clear=True):
            settings = load_authority_settings(self.home)
        assert settings is not None, "a fully scoped profile must load its settings"
        self.assertIsInstance(settings, AuthoritySettings)
        self.assertEqual((settings.endpoint, settings.namespace, settings.workspace),
                         (ENDPOINT, "own-namespace", "own-workspace"))
        self.assertEqual(settings.read_token, "o" * 40)
        self.assertIsNone(settings.write_token)
        self.assertFalse(settings.writable)  # no write token was scoped

    def test_missing_scope_module_leaves_environment_configuration_unconfigured(self):
        """No scoped API means no way to attribute the environment to a profile."""
        patcher = mock.patch.dict(sys.modules, {"agent.secret_scope": None})
        patcher.start()
        self.addCleanup(patcher.stop)
        with mock.patch.dict(os.environ, {
            "PALIMPSEST_AUTHORITY_ENDPOINT": ENDPOINT,
            "PALIMPSEST_AUTHORITY_NAMESPACE": "launch-profile",
            "PALIMPSEST_AUTHORITY_WORKSPACE": "launch-workspace",
            "PALIMPSEST_READ_TOKEN": "r" * 40,
            "PALIMPSEST_WRITE_TOKEN": "w" * 40,
        }, clear=True):
            self.assertIsNone(load_authority_settings(self.home))

    def test_scope_module_without_get_secret_leaves_it_unconfigured(self):
        """A broken scoped API is treated as unavailable, not as single-profile."""
        patcher = mock.patch.dict(sys.modules, {"agent.secret_scope": types.ModuleType("agent.secret_scope")})
        patcher.start()
        self.addCleanup(patcher.stop)
        with mock.patch.dict(os.environ, {
            "PALIMPSEST_AUTHORITY_ENDPOINT": ENDPOINT,
            "PALIMPSEST_AUTHORITY_NAMESPACE": "launch-profile",
            "PALIMPSEST_AUTHORITY_WORKSPACE": "launch-workspace",
            "PALIMPSEST_READ_TOKEN": "r" * 40,
        }, clear=True):
            self.assertIsNone(load_authority_settings(self.home))

    def test_profile_local_configuration_still_works_without_the_scope(self):
        """An explicit authority.json is profile-local, so it needs no scope."""
        config_dir = self.home / "plugins" / "palimpsest"
        config_dir.mkdir(parents=True, mode=0o700)
        token = config_dir / "read.token"
        token.write_text("t" * 40 + "\n")
        token.chmod(0o600)
        config = config_dir / "authority.json"
        payload = {
            "endpoint": ENDPOINT,
            "namespace": "own-namespace",
            "workspace": "own-workspace",
            "read_token_file": str(token),
        }
        config.write_text(json.dumps(payload))
        config.chmod(0o600)
        patcher = mock.patch.dict(sys.modules, {"agent.secret_scope": None})
        patcher.start()
        self.addCleanup(patcher.stop)
        with mock.patch.dict(os.environ, {
            "PALIMPSEST_AUTHORITY_ENDPOINT": ENDPOINT,
            "PALIMPSEST_AUTHORITY_NAMESPACE": "launch-profile",
        }, clear=True):
            settings = load_authority_settings(self.home)
        assert settings is not None, "a profile-local configuration must still load"
        self.assertEqual((settings.namespace, settings.workspace), ("own-namespace", "own-workspace"))

    def test_partial_scoped_configuration_names_the_missing_variable(self):
        """A scope that carries only some settings is still an error, not a borrow."""
        self.scoped(lambda name: {"PALIMPSEST_AUTHORITY_ENDPOINT": ENDPOINT}.get(name))
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(AuthorityConfigError) as caught:
                load_authority_settings(self.home)
        self.assertIn("PALIMPSEST_AUTHORITY_NAMESPACE", str(caught.exception))


class ScopeBackedValidationTests(unittest.TestCase):
    """The scoped path keeps every validation the ambient fallback used to carry."""

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.home = Path(scratch.name) / "profile"
        self.home.mkdir(mode=0o700)

    def scoped(self, get_secret):
        module = types.ModuleType("agent.secret_scope")
        setattr(module, "get_secret", get_secret)
        patcher = mock.patch.dict(sys.modules, {"agent.secret_scope": module})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_scoped_non_loopback_endpoint_is_refused_without_echoing_tokens(self):
        """A scoped but invalid endpoint fails closed; ambient values are never mixed in."""
        self.scoped(lambda name: {
            "PALIMPSEST_AUTHORITY_ENDPOINT": "https://example.com/mcp",
            "PALIMPSEST_AUTHORITY_NAMESPACE": "scoped-namespace",
            "PALIMPSEST_AUTHORITY_WORKSPACE": "scoped-workspace",
            "PALIMPSEST_READ_TOKEN": "s" * 40,
        }.get(name))
        with mock.patch.dict(os.environ, {"PALIMPSEST_READ_TOKEN": "r" * 40}, clear=True):
            with self.assertRaises(AuthorityConfigError) as caught:
                load_authority_settings(self.home)
        message = str(caught.exception)
        self.assertIn("PALIMPSEST_AUTHORITY_ENDPOINT", message)
        self.assertNotIn("s" * 40, message)
        self.assertNotIn("r" * 40, message)

    def test_scoped_tokens_must_differ_and_never_appear_in_the_error(self):
        self.scoped(lambda name: {
            "PALIMPSEST_AUTHORITY_ENDPOINT": ENDPOINT,
            "PALIMPSEST_AUTHORITY_NAMESPACE": "scoped-namespace",
            "PALIMPSEST_AUTHORITY_WORKSPACE": "scoped-workspace",
            "PALIMPSEST_READ_TOKEN": "x" * 40,
            "PALIMPSEST_WRITE_TOKEN": "x" * 40,
        }.get(name))
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(AuthorityConfigError) as caught:
                load_authority_settings(self.home)
        self.assertNotIn("x" * 40, str(caught.exception))

    def test_environment_settings_source_has_no_ambient_read(self):
        """The resolution path never touches os.environ, and the plugin copy matches."""
        import ast
        import inspect
        import textwrap

        body = textwrap.dedent(inspect.getsource(authority_store._environment_settings))
        ambient = [node.lineno for node in ast.walk(ast.parse(body))
                   if isinstance(node, ast.Attribute) and node.attr == "environ"
                   and isinstance(node.value, ast.Name) and node.value.id == "os"]
        self.assertEqual(ambient, [], "environment settings must not read os.environ")
        source = (REPO / "integrations" / "hermes" / "authority_store.py").read_bytes()
        generated = (REPO / "integrations" / "hermes" / "plugin" / "authority_store.py").read_bytes()
        self.assertEqual(generated, source, "the generated plugin copy is stale")

    def test_loading_the_store_leaves_no_host_stubs_in_sys_modules(self):
        """The import-time stubs are scoped to the load and never shadow the host."""
        leaked = [name for name, stub in _IMPORT_STUBS.items()
                  if sys.modules.get(name) is stub]
        self.assertEqual(leaked, [], "host stubs leaked into sys.modules")


if __name__ == "__main__":
    unittest.main()
