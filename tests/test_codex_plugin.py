"""Codex plugin package: closed payload, determinism, reproducible ZIP.

Hermetic: no codex binary, no network, never touches ~/.codex.
"""
from __future__ import annotations

import hashlib
import io
import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import build_codex_plugin as plugin  # noqa: E402
import scripts.build_release_python as release  # noqa: E402


class CodexPluginTests(unittest.TestCase):
    def test_committed_plugin_matches_generator(self):
        self.assertEqual(plugin.check(), [])
        present = {p.relative_to(plugin.PLUGIN).as_posix()
                   for p in plugin.PLUGIN.rglob("*") if p.is_file()}
        self.assertEqual(present, set(plugin.GENERATED))

    def test_manifest_fields_and_limits(self):
        manifest = json.loads((plugin.PLUGIN / plugin.MANIFEST_PATH).read_text())
        self.assertEqual(manifest["name"], "palimpsest")
        self.assertEqual(manifest["version"], plugin.project_version())
        self.assertEqual(manifest["skills"], "./skills/")
        self.assertLessEqual(len(manifest["keywords"]), 25)
        ui = manifest["interface"]
        self.assertLessEqual(len(ui["displayName"]), 30)
        self.assertLessEqual(len(ui["shortDescription"]), 30)
        self.assertLessEqual(len(ui["longDescription"]), 4000)
        self.assertIn("palimpsest install codex", ui["longDescription"])
        self.assertIn("No automatic injection", ui["longDescription"])
        self.assertEqual(plugin.validate(plugin.expected_files()), [])

    def test_declares_no_server_hooks_or_credentials(self):
        manifest = json.loads((plugin.PLUGIN / plugin.MANIFEST_PATH).read_text())
        for key in plugin.FORBIDDEN_MANIFEST_KEYS + ("extensions",):
            self.assertNotIn(key, manifest)
        names = {p.name for p in plugin.PLUGIN.rglob("*") if p.is_file()}
        self.assertFalse(names & {".mcp.json", "mcp.json", ".app.json", "hooks.json"})

    def test_only_plugin_json_in_codex_dir(self):
        files = plugin.expected_files()
        self.assertEqual([n for n in files if n.startswith(".codex-plugin/")],
                         [plugin.MANIFEST_PATH])
        files[".codex-plugin/extra.json"] = b"{}"
        self.assertTrue(any("unexpected file" in p for p in plugin.validate(files)))

    def test_rejects_extra_file_on_build_and_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "plugin"
            plugin.build(out)
            self.assertEqual(plugin.check(out), [])
            (out / "extra.txt").write_text("x")
            self.assertIn("unexpected file extra.txt", plugin.check(out))
            with self.assertRaises(ValueError):
                plugin.build(out)
            self.assertTrue((out / "extra.txt").exists())
            (out / "extra.txt").unlink()
            (out / "README.md").write_text("drifted")
            self.assertIn("drift README.md", plugin.check(out))

    def test_rejects_credential_patterns(self):
        samples = [
            "sk-" + "a1b2c3d4e5f6g7h8i9j0",
            "ghp_" + "A" * 24,
            "AKIA" + "ABCDEFGHIJKLMNOP",
            "-----BEGIN RSA PRIVATE KEY-----",
            "Authorization: Bearer " + "abcdef0123456789abcdef",
            'api_key = "' + "abcd1234efgh" + '"',
            "password: hunter2hunter2",
            "https://user:pw@example.com/x",
            "eyJhbGciOiJIUzI1NiJ9." + "eyJzdWIiOiIxMjM0NTY3ODkwIn0.sig",
        ]
        for sample in samples:
            files = plugin.expected_files()
            files[plugin.SKILL_PATH] += ("\n" + sample + "\n").encode()
            problems = plugin.validate(files)
            self.assertTrue(any("credential-like" in p for p in problems), sample)
            with self.assertRaises(ValueError):
                plugin.zip_bytes(files)

    def test_rejects_forbidden_manifest_keys(self):
        for key in ("mcpServers", "hooks", "apps", "extensions"):
            files = plugin.expected_files()
            manifest = json.loads(files[plugin.MANIFEST_PATH])
            manifest[key] = {}
            files[plugin.MANIFEST_PATH] = json.dumps(manifest).encode()
            self.assertTrue(plugin.validate(files), key)

    def test_rejects_unpackaged_icon_reference_and_long_text(self):
        files = plugin.expected_files()
        manifest = json.loads(files[plugin.MANIFEST_PATH])
        manifest["interface"]["logo"] = "./assets/missing.png"
        manifest["interface"]["shortDescription"] = "x" * 31
        files[plugin.MANIFEST_PATH] = json.dumps(manifest).encode()
        problems = " ".join(plugin.validate(files))
        self.assertIn("interface.logo", problems)
        self.assertIn("interface.shortDescription", problems)

    def test_icon_is_copied_byte_for_byte(self):
        self.assertEqual((plugin.PLUGIN / plugin.ICON_PATH).read_bytes(),
                         (ROOT / plugin.ICON_SOURCE).read_bytes())

    def test_zip_is_reproducible_sorted_and_fixed_time(self):
        first = plugin.zip_bytes(plugin.expected_files())
        second = plugin.zip_bytes(plugin.expected_files())
        self.assertEqual(hashlib.sha256(first).hexdigest(), hashlib.sha256(second).hexdigest())
        with zipfile.ZipFile(io.BytesIO(first)) as archive:
            names = archive.namelist()
            self.assertEqual(names, sorted(names))
            self.assertEqual(set(names), set(plugin.GENERATED))
            self.assertIn(".codex-plugin/plugin.json", names)  # at the ZIP root
            self.assertEqual({i.date_time for i in archive.infolist()}, {plugin.ZIP_TIME})
            self.assertEqual({i.external_attr >> 16 for i in archive.infolist()}, {0o100644})
            self.assertIsNone(archive.testzip())

    def test_zip_file_matches_across_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            a, b = Path(tmp) / "a" / "x.zip", Path(tmp) / "b" / "y.zip"
            self.assertEqual(plugin.write_zip(a), plugin.write_zip(b))
            self.assertEqual(a.read_bytes(), b.read_bytes())

    def test_not_in_production_wheel_allowlist(self):
        source = (ROOT / "scripts/build_release_python.py").read_text()
        self.assertNotIn("codex/plugin", source)
        self.assertNotIn("build_codex_plugin", source)
        self.assertTrue(hasattr(release, "FIXED_SOURCE"))
        self.assertFalse([p for p in release.FIXED_SOURCE if "codex/plugin" in str(p)])


if __name__ == "__main__":
    unittest.main()
