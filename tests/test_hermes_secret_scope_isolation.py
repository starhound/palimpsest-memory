"""Profile isolation for Hermes authority settings resolved through the secret scope.

A Hermes gateway serves several profiles. ``agent.secret_scope.get_secret``
deliberately refuses to hand one profile another profile's environment, so the
provider must resolve every ``PALIMPSEST_*`` setting through that scope only. An
``os.environ`` fallback would bind an unconfigured profile to the launch
profile's endpoint, namespace and tokens — it would then recall and write that
profile's memories.

These tests import the source module directly, so they run without a Hermes
checkout; the host integration surface is stubbed per test.
"""
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

# The store imports its host's memory-tool module and threat-scanning policy at
# import time. This suite is about secret-scope resolution, so it installs
# name-compatible stand-ins when a checkout is not importable -- the same stubs
# the deployed-layout suite uses -- instead of skipping the isolation coverage
# wherever Hermes is absent.
def _host_stub(name, **attributes):
    module = types.ModuleType(name)
    for attribute, value in attributes.items():
        setattr(module, attribute, value)
    sys.modules[name] = module
    if "." in name:
        parent, _, child = name.rpartition(".")
        package = sys.modules.get(parent)
        if package is not None:
            setattr(package, child, module)
    return module


try:  # pragma: no cover - present when a Hermes checkout is on sys.path
    import tools.memory_tool_store  # noqa: F401
except Exception:  # noqa: BLE001 - any import failure means "not installed here"
    class _MemoryStore:
        """Stand-in for the host store; this suite never calls it."""

    if "tools" not in sys.modules:
        _host_stub("tools")
    _host_stub("tools.memory_tool_store", MemoryStore=_MemoryStore, ENTRY_DELIMITER="\n\u00a7\n")

try:  # pragma: no cover
    from tools.threat_patterns import scan_for_threats  # noqa: F401
except Exception:  # noqa: BLE001
    try:  # pragma: no cover
        from approval.threat_patterns import scan_for_threats  # noqa: F401
    except Exception:  # noqa: BLE001
        if "tools" not in sys.modules:
            _host_stub("tools")
        _host_stub("tools.threat_patterns", scan_for_threats=lambda text, scope="strict": [])


from integrations.hermes.authority_store import (  # noqa: E402 - stub must precede
    AuthorityConfigError,
    AuthoritySettings,
    load_authority_settings,
)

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


if __name__ == "__main__":
    unittest.main()
