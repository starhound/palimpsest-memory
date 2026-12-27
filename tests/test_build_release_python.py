"""Release packaging contract (the full install smoke runs in the artifact builder)."""

import json
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path

from scripts import build_release_python as release

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "integrations" / "openclaw"


class CommittedSourceTests(unittest.TestCase):
    def test_reviewed_root_modules_match_the_packaged_source(self):
        tracked = subprocess.check_output(
            ["git", "ls-files", "--", "palimpsest", "adapters", "contracts"], cwd=ROOT, text=True,
        ).splitlines()
        self.assertEqual({p for p in tracked if p.count("/") == 1 and p.endswith(".py")}, release.ROOT_MODULES)

    def test_release_stage_copies_only_allowlisted_blobs_from_the_selected_commit(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            repo, stage = root / "checkout", root / "stage"
            repo.mkdir()
            stage.mkdir()

            def git(*args):
                return subprocess.check_output(["git", "-C", str(repo), *args])

            git("init", "--quiet")
            required = release.FIXED_SOURCE | release.DOMAIN_MODULES | release.ROOT_MODULES
            for name in required | {".env", "tests/private.py", "adapters/scratch/private.py", "palimpsest/local_experiment.py",
                                    "adapters/private_operator.py", "contracts/scratch.py", "palimpsest/domains/opensearch/unreviewed.py"}:
                path = repo / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("committed", encoding="utf-8")
            git("add", ".")
            git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", "fixture")
            commit = git("rev-parse", "HEAD").decode().strip()
            (repo / "palimpsest/__init__.py").write_text("dirty", encoding="utf-8")
            (repo / "palimpsest/scratch.py").write_text("untracked", encoding="utf-8")

            release.stage_source(repo, commit, stage)

            self.assertEqual({p.relative_to(stage).as_posix() for p in stage.rglob("*") if p.is_file()}, required)
            self.assertEqual((stage / "palimpsest/__init__.py").read_text(encoding="utf-8"), "committed")


class ArchiveValidationTests(unittest.TestCase):
    def test_domain_packages_are_explicitly_staged_and_declared(self):
        actual = {
            path.relative_to(ROOT).as_posix()
            for path in (ROOT / "palimpsest/domains").rglob("*.py")
            if "__pycache__" not in path.parts
        }
        self.assertEqual(actual, release.DOMAIN_MODULES)
        for domain, modules in release.DOMAIN_PACKAGES.items():
            with self.subTest(domain=domain):
                package = f"palimpsest.domains.{domain}"
                self.assertIn(f"palimpsest/domains/{domain}/__init__.py", release.DOMAIN_MODULES)
                self.assertTrue(all(f"palimpsest/domains/{domain}/{module}.py" in release.DOMAIN_MODULES
                                    for module in modules))
                self.assertIn(package, ROOT.joinpath("pyproject.toml").read_text(encoding="utf-8"))
        self.assertEqual(len(release.DOMAIN_PACKAGES), 12)

    def test_wheel_record_with_wrong_checksum_is_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            wheel = Path(temporary) / "package.whl"
            with zipfile.ZipFile(wheel, "w") as archive:
                archive.writestr("package.py", "changed")
                archive.writestr("package.dist-info/RECORD", "package.py,sha256=wrong,7\npackage.dist-info/RECORD,,\n")
            with zipfile.ZipFile(wheel) as archive, self.assertRaisesRegex(ValueError, "RECORD mismatch for package.py"):
                release.verify_record(archive, "package.dist-info/RECORD")

    def test_wheel_with_an_extra_member_is_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            wheel = Path(temporary) / "palimpsest_memory-1.0-py3-none-any.whl"
            with zipfile.ZipFile(wheel, "w") as archive:
                archive.writestr("adapters/scratch.txt", "must not be packaged")
            with self.assertRaisesRegex(ValueError, "unexpected.*adapters/scratch.txt"):
                release.verify_wheel(wheel, {"LICENSE": b"license"}, {"name": "palimpsest-memory", "version": "1.0"})

    def test_checked_install_rejects_an_incorrect_sha256_before_installing(self):
        with tempfile.TemporaryDirectory() as temporary:
            scratch = Path(temporary)
            wheel = scratch / "palimpsest_memory-1.0-py3-none-any.whl"
            wheel.write_bytes(b"intentionally invalid wheel")
            with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
                release.smoke_install(wheel, "0" * 64, scratch, "1.0", {})

    def test_smoke_verifies_every_declared_entry_point_and_bundled_plugin_metadata(self):
        # The install smoke must fail on missing launchers or drifted plugin
        # metadata, not only on the palimpsest-cli happy path.
        self.assertIn("sys.argv[3]", release.SMOKE)
        self.assertIn("entry_points", release.SMOKE)
        self.assertIn("installed_scripts == expected_scripts", release.SMOKE)
        self.assertIn("plugin_package['license'] == 'MIT'", release.SMOKE)


class BundledHostLayoutsTests(unittest.TestCase):
    def test_openclaw_setup_and_legacy_import_refer_to_same_module(self):
        from importlib import import_module

        self.assertTrue((ROOT / 'integrations/openclaw/setup.py').is_file())
        self.assertIs(import_module('palimpsest.openclaw_setup'), import_module('integrations.openclaw.setup'))

    def test_release_requires_each_host_payload(self):
        for name in ('openclaw', 'hermes', 'opencode', 'claude_code', 'codex'):
            with self.subTest(host=name):
                self.assertIn(f'integrations/{name}/README.md', release.FIXED_SOURCE)
        self.assertIn('integrations/openclaw/setup.py', release.FIXED_SOURCE)
        self.assertIn('integrations/hermes/data/hermes-memory-provider-store-a428f534.patch', release.FIXED_SOURCE)
        self.assertNotIn('palimpsest/data/hermes-memory-provider-store-a428f534.patch', release.FIXED_SOURCE)


class BundledOpenClawPackageTests(unittest.TestCase):
    def test_plugin_package_declares_engine_license_and_supported_node_range(self):
        package = json.loads((PLUGIN / "package.json").read_text(encoding="utf-8"))
        self.assertIs(package["private"], True)
        self.assertEqual(package["license"], "MIT")
        # OpenClaw's own engines expression; Node 22, 23 and 25 are unsupported.
        self.assertEqual(package["engines"]["node"], ">=24.16.0 <25 || >=26.1.0")
        self.assertEqual(sorted(package["files"]), ["README.md", "index.js", "lib/", "openclaw.plugin.json"])
        self.assertNotIn("tests", {entry.rstrip("/") for entry in package["files"]})

    def test_plugin_readme_documents_node_floor_and_activation_token_modes(self):
        text = (PLUGIN / "README.md").read_text(encoding="utf-8")
        self.assertIn("24.16.0+", text)
        self.assertIn("26.1.0+", text)
        self.assertNotIn("Node.js 22+", text)
        # CLI activation requires both exact roles; a manually installed plugin
        # keeps an explicit degraded/unavailable mode instead of falling back.
        self.assertIn("requires both `PALIMPSEST_READ_TOKEN` and `PALIMPSEST_WRITE_TOKEN`", text)
        self.assertIn("`read` and `write` role", text)
        self.assertIn("`degraded`", text)
        self.assertIn("`unavailable`", text)
        self.assertIn("MIT", text)

    def test_release_stage_bundles_plugin_assets_but_never_tests(self):
        bundled = {name for name in release.FIXED_SOURCE if name.startswith("integrations/openclaw/")}
        self.assertEqual(bundled, {
            "integrations/openclaw/README.md",
            "integrations/openclaw/__init__.py",
            "integrations/openclaw/setup.py",
            "integrations/openclaw/index.js",
            "integrations/openclaw/lib/authority.js",
            "integrations/openclaw/lib/config.js",
            "integrations/openclaw/lib/framing.js",
            "integrations/openclaw/lib/mcp-client.js",
            "integrations/openclaw/lib/plugin.js",
            "integrations/openclaw/lib/recall.js",
            "integrations/openclaw/openclaw.plugin.json",
            "integrations/openclaw/package.json",
        })
        self.assertFalse([name for name in release.FIXED_SOURCE if "/tests/" in name])
