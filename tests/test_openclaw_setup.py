import json
import os
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest.mock import patch

from palimpsest.openclaw_setup import (
    OpenClawSetupError,
    _normalize_scope,
    install_openclaw,
    restore_openclaw_config,
)


class AuthorityScopeTests(unittest.TestCase):
    def test_namespaces_support_slash_separated_scopes_without_normalization(self):
        self.assertEqual(_normalize_scope('agent/default', 'namespace'), 'agent/default')
        for invalid in ('/agent', 'agent/', 'agent//default', 'agent/default\n', 'x' * 65):
            with self.subTest(invalid=invalid), self.assertRaises(OpenClawSetupError):
                _normalize_scope(invalid, 'namespace')
        with self.assertRaises(OpenClawSetupError):
            _normalize_scope('other/profile', 'workspace')


ENDPOINT = "http://127.0.0.1:15391/mcp"
DEFAULTS = {
    "endpoint": "http://127.0.0.1:15301/mcp",
    "namespace": "openclaw",
    "workspace": "global",
    "autoRecall": True,
    "recallLimit": 6,
    "recallBudgetBytes": 4096,
    "timeoutMs": 3000,
    "allowConversationAudience": False,
    "allowConversationWrites": False,
}
MANIFEST = {
    "id": "palimpsest-memory",
    "name": "Palimpsest Memory",
    "kind": "memory",
    "configSchema": {
        "type": "object",
        "additionalProperties": False,
        "properties": {name: {"type": "boolean", "default": value} for name, value in DEFAULTS.items()},
    },
}
FAKE_CLI = textwrap.dedent(
    '''\
    #!/usr/bin/env python3
    """Small OpenClaw CLI stand-in: config/plugin registry semantics only."""
    import json, os, shutil, sys
    from pathlib import Path


    class Missing:
        pass


    MISSING = Missing()


    def cfg_path():
        if os.environ.get("OPENCLAW_CONFIG_PATH"):
            return Path(os.environ["OPENCLAW_CONFIG_PATH"])
        return Path(os.environ.get("HOME", ".")) / ".openclaw" / "openclaw.json"


    def state_dir():
        return Path(os.environ.get("OPENCLAW_STATE_DIR") or cfg_path().parent)


    def load(path, default=None):
        try:
            return json.loads(Path(path).read_text())
        except Exception:
            return default if default is not None else {}


    def save(path, data):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, indent=2) + "\\n")


    def registry_path():
        return state_dir() / "fake-registry.json"


    def registry():
        return load(registry_path(), {})


    def save_registry(data):
        save(registry_path(), data)


    def extensions():
        return state_dir() / "extensions"


    def manifest_for(root):
        try:
            manifest = json.loads((Path(root) / "openclaw.plugin.json").read_text())
            package = json.loads((Path(root) / "package.json").read_text())
            return manifest, package
        except Exception:
            return None, None


    def discover():
        found = {}
        if extensions().is_dir():
            for root in sorted(extensions().iterdir()):
                manifest, package = manifest_for(root)
                if not manifest or not manifest.get("id"):
                    continue
                found[manifest["id"]] = {
                    "id": manifest["id"], "name": manifest.get("name", manifest["id"]),
                    "version": package.get("version", "0.0.0"), "kind": manifest.get("kind"),
                    "packageName": package.get("name"), "rootDir": str(root),
                    "source": str(root / "index.js"), "origin": "global",
                }
        for pid, record in registry().items():
            found.setdefault(pid, {})
            found[pid].update(record)
            found[pid]["origin"] = "global"
        return found


    def resolve(path):
        current = load(cfg_path())
        for part in path.split("."):
            if not isinstance(current, dict) or part not in current:
                return MISSING
            current = current[part]
        return current


    def entries():
        return load(cfg_path()).get("plugins", {}).get("entries", {})


    def resolved_entry(pid):
        raw = entries().get(pid)
        if raw is None:
            return None
        out = dict(raw)
        installed = discover().get(pid)
        if installed:
            manifest, _ = manifest_for(installed["rootDir"])
            props = ((manifest or {}).get("configSchema") or {}).get("properties", {})
            config = {k: v["default"] for k, v in props.items() if isinstance(v, dict) and "default" in v}
            config.update(out.get("config") or {})
            out["config"] = config
        return out


    def set_path(path, value):
        data = load(cfg_path())
        current = data
        parts = path.split(".")
        for part in parts[:-1]:
            nxt = current.get(part)
            if not isinstance(nxt, dict):
                nxt = {}
                current[part] = nxt
            current = nxt
        current[parts[-1]] = value
        save(cfg_path(), data)


    def fail(message):
        print(json.dumps({"ok": False, "error": {"type": "cli_error", "message": message}}))
        sys.exit(1)


    def main():
        args = sys.argv[1:]
        log = os.environ.get("FAKE_OPENCLAW_LOG")
        if log:
            with open(log, "a") as handle:
                handle.write(json.dumps(args) + "\\n")
        if not args:
            fail("no command")
        if args[0] in ("--version", "-V"):
            print("OpenClaw " + os.environ.get("FAKE_VERSION", "2026.11.11") + " (fake)")
            return
        command = args[0]
        if command == "config":
            sub = args[1]
            if sub == "file":
                print(cfg_path())
            elif sub == "get":
                value = resolve(args[2])
                if isinstance(value, Missing):
                    fail("Config path is valid but unset: " + args[2] + ".")
                print(json.dumps(value, indent=2))
            elif sub == "set":
                path, raw = args[2], args[3]
                value = json.loads(raw) if "--strict-json" in args else raw
                if path == "plugins.slots.memory" and value not in discover():
                    fail("Config validation failed: plugins.slots.memory: plugin not found: " + str(value))
                if path.startswith("plugins.entries."):
                    pid = path.split(".", 2)[2].split(".")[0]
                    if pid not in discover():
                        fail("Config validation failed: plugin not found: " + pid)
                set_path(path, value)
                print("Updated " + path + ".")
            else:
                fail("unknown config command")
            return
        if command == "plugins":
            sub = args[1]
            if sub == "list":
                plugins = [
                    {"id": "memory-core", "name": "Memory Core", "version": "2026.11.11",
                     "kind": "memory", "origin": "bundled", "enabled": False, "status": "disabled"},
                    {"id": "knowledge", "name": "Knowledge", "version": "2026.11.11",
                     "kind": "memory", "origin": "bundled", "enabled": False, "status": "disabled"},
                    {"id": "active-memory", "name": "Active Memory", "version": "2026.11.11",
                     "origin": "bundled", "enabled": False, "status": "disabled"},
                ]
                for pid, record in discover().items():
                    raw = entries().get(pid) or {}
                    enabled = raw.get("enabled") is True
                    plugins.append({**record, "enabled": enabled,
                                    "status": "loaded" if enabled else "disabled", "configSchema": True})
                print(json.dumps({"workspaceDir": str(state_dir() / "workspace"),
                                  "workspaceScope": "selected", "plugins": plugins}))
            elif sub == "inspect":
                pid = args[2]
                record = discover().get(pid)
                if record is None:
                    fail("Plugin not found: " + pid)
                raw = entries().get(pid) or {}
                enabled = raw.get("enabled") is True
                print(json.dumps({
                    "workspaceDir": str(state_dir() / "workspace"),
                    "plugin": {**record, "enabled": enabled, "explicitlyEnabled": enabled,
                               "activated": enabled, "status": "loaded" if enabled else "disabled",
                               "memorySlotSelected": resolve("plugins.slots.memory") == pid},
                    "install": {"source": "path", "sourcePath": record.get("sourcePath"),
                                "installPath": record["rootDir"], "version": record["version"]},
                }, indent=2))
            elif sub == "install":
                source = Path(args[-1] if args[-1] not in ("--force", "--accept-capabilities") else args[2])
                if os.environ.get("FAKE_INSTALL_FAIL"):
                    fail("simulated install failure")
                if os.environ.get("FAKE_INSTALL_CANCEL"):
                    print("Install cancelled; rerun with --force after reviewing the source.")
                    return
                manifest, package = manifest_for(source)
                if not manifest:
                    fail("not a plugin package: " + str(source))
                pid = manifest["id"]
                dest = extensions() / pid
                if dest.exists():
                    shutil.rmtree(dest)
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copytree(source, dest)
                record = registry()
                record[pid] = {"id": pid, "name": manifest.get("name", pid),
                               "version": package.get("version", "0.0.0"), "kind": manifest.get("kind"),
                               "packageName": package.get("name"), "rootDir": str(dest),
                               "source": str(dest / "index.js"), "sourcePath": str(source.resolve())}
                save_registry(record)
                data = load(cfg_path())
                entry = data.setdefault("plugins", {}).setdefault("entries", {}).setdefault(pid, {})
                entry["enabled"] = True
                if manifest.get("kind") == "memory":
                    data["plugins"].setdefault("slots", {})["memory"] = pid
                save(cfg_path(), data)
                print("Installed plugin: " + pid)
            elif sub == "uninstall":
                pid = args[2]
                record = registry()
                record.pop(pid, None)
                save_registry(record)
                dest = extensions() / pid
                if dest.exists():
                    shutil.rmtree(dest)
                data = load(cfg_path())
                entry = data.get("plugins", {}).get("entries", {}).get(pid)
                if entry is not None:
                    entry["enabled"] = False
                slots = data.get("plugins", {}).get("slots", {})
                if slots.get("memory") == pid:
                    del slots["memory"]
                save(cfg_path(), data)
                print("Uninstalled plugin " + pid)
            else:
                fail("unknown plugins command")
            return
        if command == "memory" and args[1] == "status":
            provider = resolve("plugins.slots.memory")
            if isinstance(provider, Missing) or not provider:
                provider = "memory-core"
            status = os.environ.get("FAKE_MEMORY_STATUS")
            if status == "stderr-token":
                print(os.environ.get("PALIMPSEST_READ_TOKEN", ""), file=sys.stderr)
                sys.exit(1)
            if not status:
                status = "ready" if os.environ.get("PALIMPSEST_READ_TOKEN") else "unavailable"
            health = {"status": status}
            if status in ("ready", "degraded"):
                health["details"] = {"namespace": "openclaw", "workspace": "global"}
            else:
                health["message"] = os.environ.get("FAKE_MEMORY_MESSAGE", "authority unavailable")
            print(json.dumps([{"agentId": "main", "provider": provider, "health": health}], indent=2))
            return
        fail("unknown command: " + command)


    main()
    '''
)


def make_plugin(root, *, package_name="palimpsest-openclaw-memory", plugin_id="palimpsest-memory", version="0.1.0"):
    root.mkdir(parents=True, exist_ok=True)
    (root / "lib").mkdir(exist_ok=True)
    manifest = json.loads(json.dumps(MANIFEST))
    manifest["id"], manifest["name"] = plugin_id, plugin_id
    (root / "openclaw.plugin.json").write_text(json.dumps(manifest, indent=2))
    (root / "package.json").write_text(json.dumps({
        "name": package_name, "version": version, "private": True, "type": "module",
        "openclaw": {"extensions": ["./index.js"], "compat": {"pluginApi": ">=2026.11.11"}},
    }, indent=2))
    (root / "index.js").write_text("export default {};\n")
    (root / "lib" / "plugin.js").write_text("export const id = 'stub';\n")
    return root


class OpenClawSetupTests(unittest.TestCase):
    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.root = Path(self._temp.name)
        self.root.chmod(0o700)
        self.home = self.root / "home"
        self.home.mkdir(mode=0o700)
        self.inst = self.root / "inst"
        self.inst.mkdir(mode=0o700)
        self.config = self.inst / "openclaw.json"
        self.plugin = make_plugin(self.root / "plugin")
        self.cli = self.root / "openclaw"
        self.cli.write_text(FAKE_CLI)
        self.cli.chmod(0o755)
        self.log = self.root / "calls.log"
        self.env = patch.dict(os.environ, {
            "HOME": str(self.home),
            "FAKE_OPENCLAW_LOG": str(self.log),
        })
        self.env.start()
        for name in ("OPENCLAW_CONFIG_PATH", "OPENCLAW_STATE_DIR", "OPENCLAW_NODE",
                     "PALIMPSEST_READ_TOKEN", "PALIMPSEST_WRITE_TOKEN",
                     "FAKE_VERSION", "FAKE_INSTALL_FAIL", "FAKE_INSTALL_CANCEL",
                     "FAKE_MEMORY_STATUS", "FAKE_MEMORY_MESSAGE"):
            os.environ.pop(name, None)

    def tearDown(self):
        self.env.stop()
        self._temp.cleanup()

    def install(self, **overrides):
        kwargs = {
            "plugin_dir": self.plugin,
            "endpoint": ENDPOINT,
            "namespace": "openclaw",
            "workspace": "global",
            "config_path": self.config,
            "executable": str(self.cli),
        }
        kwargs.update(overrides)
        return install_openclaw(**kwargs)

    def calls(self):
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text().splitlines() if line.strip()]

    def read_config(self):
        return json.loads(self.config.read_text())

    def write_config(self, data):
        self.config.write_text(json.dumps(data, indent=2) + "\n")

    def test_fresh_install_selects_slot_and_reports_honest_health(self):
        result = self.install()
        self.assertTrue(result["verified"])
        self.assertTrue(result["changed"])
        self.assertIsNone(result["config_backup"])
        self.assertEqual(result["memory_slot"], "palimpsest-memory")
        self.assertEqual(result["memory_health"]["status"], "unavailable")
        self.assertEqual(result["credentials"], {"read": "absent", "write": "absent"})
        config = self.read_config()
        self.assertEqual(config["plugins"]["slots"]["memory"], "palimpsest-memory")
        entry = config["plugins"]["entries"]["palimpsest-memory"]
        self.assertEqual(entry["enabled"], True)
        self.assertEqual(entry["hooks"], {"allowConversationAccess": True})
        self.assertEqual(entry["config"]["endpoint"], ENDPOINT)
        self.assertEqual(entry["config"]["namespace"], "openclaw")
        self.assertEqual(entry["config"]["workspace"], "global")
        self.assertEqual(entry["config"]["recallLimit"], 6)
        self.assertTrue((self.inst / "extensions" / "palimpsest-memory" / "index.js").is_file())
        installs = [call for call in self.calls() if call[:2] == ["plugins", "install"]]
        self.assertEqual(len(installs), 1)
        self.assertIn("--force", installs[0])
        self.assertIn("--accept-capabilities", installs[0])

    def test_configured_tokens_are_never_persisted_or_returned(self):
        read_token, write_token = "r" * 40, "w" * 40
        with patch.dict(os.environ, {"PALIMPSEST_READ_TOKEN": read_token,
                                     "PALIMPSEST_WRITE_TOKEN": write_token}):
            result = self.install()
        self.assertEqual(result["memory_health"]["status"], "ready")
        self.assertEqual(result["credentials"], {"read": "configured", "write": "configured"})
        blob = json.dumps(result) + self.config.read_text()
        for token in (read_token, write_token):
            self.assertNotIn(token, blob)

    def test_second_install_is_idempotent(self):
        original = json.dumps({"gateway": {"port": 19001}}, indent=2) + "\n"
        self.config.write_text(original)
        self.install()
        first = self.config.read_text()
        def mutating():
            return [
                call for call in self.calls()
                if call[:2] in (["plugins", "install"], ["plugins", "uninstall"])
                or call[:2] == ["config", "set"]
            ]

        before = len(mutating())
        result = self.install()
        self.assertFalse(result["changed"])
        self.assertEqual(self.config.read_text(), first)
        self.assertEqual(len(mutating()), before)
        self.assertEqual(len([call for call in self.calls() if call[:2] == ["plugins", "install"]]), 1)
        self.assertEqual(Path(result["config_backup"]).read_text(), original)

    def test_existing_config_is_backed_up_and_unrelated_settings_survive(self):
        original = json.dumps({"gateway": {"port": 19001}}, indent=2) + "\n"
        self.config.write_text(original)
        result = self.install()
        self.assertEqual(Path(result["config_backup"]).read_text(), original)
        self.assertEqual(self.read_config()["gateway"], {"port": 19001})

    def test_restore_openclaw_config_restores_backup(self):
        original = json.dumps({"gateway": {"port": 19001}}) + "\n"
        self.config.write_text(original)
        backup = self.inst / "openclaw.json.palimpsest-backup"
        backup.write_text('{"other": true}\n')
        restore_openclaw_config(config_path=self.config, backup_path=backup)
        self.assertEqual(self.config.read_text(), '{"other": true}\n')

    def test_invalid_endpoint_is_refused_before_any_cli_call(self):
        for endpoint in ("https://127.0.0.1:15391/mcp", "http://localhost:15391/mcp",
                         "http://127.0.0.1:15391/other", "http://user:pw@127.0.0.1:15391/mcp",
                         ENDPOINT + "?x=1", "http://127.0.0.1/mcp"):
            with self.subTest(endpoint=endpoint):
                with self.assertRaises(OpenClawSetupError):
                    self.install(endpoint=endpoint, executable=str(self.root / "missing"))
        self.assertEqual(self.calls(), [])

    def test_invalid_scope_is_refused(self):
        for name in ("", "a b", "x" * 65):
            with self.assertRaises(OpenClawSetupError):
                self.install(namespace=name)

    def test_conflicting_non_builtin_slot_is_refused(self):
        other = make_plugin(self.inst / "extensions" / "other-memory",
                            package_name="other-memory-package", plugin_id="other-memory")
        self.write_config({"plugins": {"slots": {"memory": "other-memory"}}})
        before = (other / "index.js").read_text()
        with self.assertRaisesRegex(OpenClawSetupError, "already held by another plugin"):
            self.install()
        self.assertEqual((other / "index.js").read_text(), before)
        self.assertEqual(self.read_config()["plugins"]["slots"]["memory"], "other-memory")
        self.assertFalse(any(call[:2] == ["plugins", "install"] for call in self.calls()))

    def test_builtin_memory_slot_may_be_replaced(self):
        self.write_config({"plugins": {"slots": {"memory": "memory-core"}}})
        result = self.install()
        self.assertTrue(result["changed"])
        self.assertEqual(self.read_config()["plugins"]["slots"]["memory"], "palimpsest-memory")

    def test_unowned_palimpsest_install_is_refused(self):
        foreign = make_plugin(self.inst / "extensions" / "palimpsest-memory",
                               package_name="someone-elses-memory")
        before = (foreign / "index.js").read_text()
        with self.assertRaisesRegex(OpenClawSetupError, "unrelated plugin"):
            self.install()
        self.assertEqual((foreign / "index.js").read_text(), before)
        self.assertFalse(any(call[:2] == ["plugins", "install"] for call in self.calls()))

    def test_stray_extension_directory_is_refused(self):
        stray = self.inst / "extensions" / "palimpsest-memory"
        stray.mkdir(parents=True)
        (stray / "broken.txt").write_text("not a plugin")
        with self.assertRaisesRegex(OpenClawSetupError, "unowned"):
            self.install()
        self.assertTrue((stray / "broken.txt").is_file())

    def test_failed_verification_rolls_back_a_fresh_install(self):
        with patch.dict(os.environ, {"FAKE_MEMORY_STATUS": "error"}):
            with self.assertRaisesRegex(OpenClawSetupError, "unhealthy"):
                self.install()
        self.assertFalse(self.config.exists())
        self.assertFalse((self.inst / "extensions" / "palimpsest-memory").exists())
        self.assertTrue(any(call[:2] == ["plugins", "uninstall"] for call in self.calls()))

    def test_failed_verification_restores_prior_config(self):
        original = json.dumps({"gateway": {"port": 19001}}, indent=2) + "\n"
        self.config.write_text(original)
        with patch.dict(os.environ, {"FAKE_MEMORY_STATUS": "error"}):
            with self.assertRaises(OpenClawSetupError):
                self.install()
        self.assertEqual(self.config.read_text(), original)
        self.assertFalse((self.inst / "extensions" / "palimpsest-memory").exists())

    def test_install_cancelled_by_cli_is_detected(self):
        with patch.dict(os.environ, {"FAKE_INSTALL_CANCEL": "1"}):
            with self.assertRaisesRegex(OpenClawSetupError, "did not install"):
                self.install()
        self.assertFalse(self.config.exists())

    def test_old_cli_version_is_refused(self):
        with patch.dict(os.environ, {"FAKE_VERSION": "2026.10.0"}):
            with self.assertRaisesRegex(OpenClawSetupError, "older than"):
                self.install()

    def test_missing_packaged_manifest_is_refused(self):
        (self.plugin / "openclaw.plugin.json").unlink()
        with self.assertRaisesRegex(OpenClawSetupError, "missing a regular"):
            self.install()

    def test_foreign_package_manifest_is_refused(self):
        make_plugin(self.root / "other", package_name="other-package")
        with self.assertRaisesRegex(OpenClawSetupError, "package name"):
            self.install(plugin_dir=self.root / "other")

    def test_credential_values_in_cli_output_are_redacted(self):
        token = "s" * 40
        with patch.dict(os.environ, {"PALIMPSEST_READ_TOKEN": token,
                                     "FAKE_MEMORY_STATUS": "stderr-token"}):
            with self.assertRaises(OpenClawSetupError) as caught:
                self.install()
        self.assertNotIn(token, str(caught.exception))

    def test_drifted_plugin_files_are_reinstalled(self):
        self.install()
        installed = self.inst / "extensions" / "palimpsest-memory" / "lib" / "plugin.js"
        installed.write_text("export const id = 'drifted';\n")
        result = self.install()
        self.assertTrue(result["changed"])
        self.assertEqual(installed.read_text(), (self.plugin / "lib" / "plugin.js").read_text())
        installs = [call for call in self.calls() if call[:2] == ["plugins", "install"]]
        self.assertEqual(len(installs), 2)

    def test_failed_upgrade_restores_the_previous_plugin_and_config(self):
        original = json.dumps({"gateway": {"port": 19001}}, indent=2) + "\n"
        self.config.write_text(original)
        self.install()
        installed = self.inst / "extensions" / "palimpsest-memory" / "lib" / "plugin.js"
        installed.write_text("export const id = 'previous-release';\n")
        config_before = self.config.read_text()
        with patch.dict(os.environ, {"FAKE_MEMORY_STATUS": "error"}):
            with self.assertRaises(OpenClawSetupError):
                self.install()
        self.assertEqual(installed.read_text(), "export const id = 'previous-release';\n")
        self.assertEqual(self.config.read_text(), config_before)

    def test_config_path_controls_state_dir_over_ambient_environment(self):
        other_state = self.root / "other-state"
        other_state.mkdir()
        with patch.dict(os.environ, {"OPENCLAW_STATE_DIR": str(other_state)}):
            result = self.install()
        self.assertEqual(Path(result["install_path"]).parent.parent, self.inst)
        self.assertFalse((other_state / "extensions" / "palimpsest-memory").exists())

    def test_default_config_home_is_used_when_no_config_path_is_given(self):
        result = self.install(config_path=None)
        default = self.home / ".openclaw" / "openclaw.json"
        self.assertEqual(Path(result["config_path"]), default)
        self.assertTrue(default.is_file())
        self.assertEqual(json.loads(default.read_text())["plugins"]["slots"]["memory"],
                         "palimpsest-memory")

    def test_missing_executable_is_refused(self):
        with self.assertRaisesRegex(OpenClawSetupError, "not found"):
            self.install(executable=str(self.root / "does-not-exist"))

    def test_ipv6_endpoint_is_normalized(self):
        result = self.install(endpoint="http://[::1]:15391/mcp")
        entry = self.read_config()["plugins"]["entries"]["palimpsest-memory"]
        self.assertEqual(result["endpoint"], "http://[::1]:15391/mcp")
        self.assertEqual(entry["config"]["endpoint"], "http://[::1]:15391/mcp")

    def test_symlinked_config_is_refused(self):
        target = self.root / "real-config.json"
        target.write_text("{}\n")
        self.config.symlink_to(target)
        with self.assertRaisesRegex(OpenClawSetupError, "symlinked"):
            self.install()

    def test_credentials_must_be_distinct_when_both_set(self):
        token = "x" * 40
        with patch.dict(os.environ, {"PALIMPSEST_READ_TOKEN": token,
                                     "PALIMPSEST_WRITE_TOKEN": token}):
            with self.assertRaisesRegex(OpenClawSetupError, "distinct"):
                self.install()


if __name__ == "__main__":
    unittest.main()