"""Full-install packaging contract: ``all`` covers every extra; ``minimal`` stays explicit.

Synthetic data only; nothing here touches the network, services or user config.
"""
import os
import re
import stat
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import unittest
import zipfile
from email.parser import BytesParser
from pathlib import Path
from unittest.mock import patch

from palimpsest import install_profile, updater
from scripts import build_release_python as release

ROOT = Path(__file__).resolve().parents[1]
PROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
EXPECTED_EXTRAS = {"documents", "ui-sso", "mongodb", "audit", "mcp", "opensearch-json", "code", "semantic"}


def metadata_text(extras: dict[str, list[str]], base=()) -> bytes:
    lines = ["Metadata-Version: 2.4", "Name: palimpsest-memory", "Version: 1.0", "Requires-Python: >=3.10"]
    lines += [f"Provides-Extra: {name}" for name in extras]
    lines += [f"Requires-Dist: {dep}" for dep in base]
    for name, deps in extras.items():
        for dep in deps:
            base, sep, marker = dep.partition(";")
            condition = f"({marker.strip()}) and " if sep else ""
            lines.append(f'Requires-Dist: {base.strip()}; {condition}extra == "{name}"')
    return ("\n".join(lines) + "\n\n").encode()


def requirement_set(metadata, extra: str) -> set[str]:
    from packaging.requirements import Requirement
    found = set()
    for raw in metadata.get_all("Requires-Dist", []):
        req = Requirement(raw)
        if req.marker and req.marker.evaluate({"extra": extra}) and not req.marker.evaluate({"extra": ""}):
            req.marker = None
            found.add(re.sub(r"\s+", "", str(req)))
    return found


class PyprojectUnionTests(unittest.TestCase):
    def test_all_covers_the_seven_v019_extras_and_the_semantic_runtime(self):
        extras = PROJECT["optional-dependencies"]
        specific = set(extras) - {"all", "minimal"}
        self.assertEqual(specific, EXPECTED_EXTRAS)
        union = {dep for name in specific for dep in extras[name]}
        self.assertEqual(set(extras["all"]), union)
        self.assertIn("pymongo>=4.6,<5", extras["all"])
        for dep in ("starlette>=0.49.1,<2", "anyio>=4,<5", "httpx>=0.28,<1"):
            self.assertIn(dep, extras["all"])

    def test_minimal_is_an_explicit_empty_extra_and_base_is_unchanged(self):
        self.assertEqual(PROJECT["optional-dependencies"]["minimal"], [])
        self.assertEqual(PROJECT["dependencies"], ["tomli>=2; python_version < '3.11'"])


class UnionCheckTests(unittest.TestCase):
    def test_complete_metadata_passes(self):
        release.verify_extras_union(metadata_text(
            {"a": ["x>=1"], "b": ["y>=2"], "minimal": [], "all": ["x>=1", "y>=2"]}))

    def test_extra_missing_from_all_is_rejected(self):
        with self.assertRaisesRegex(ValueError, r"extra 'b' is not covered by 'all'.*y>=2"):
            release.verify_extras_union(metadata_text(
                {"a": ["x>=1"], "b": ["y>=2"], "minimal": [], "all": ["x>=1"]}))

    def test_all_without_the_minimal_extra_or_with_deps_in_minimal_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "minimal"):
            release.verify_extras_union(metadata_text({"a": ["x"], "all": ["x"]}))
        with self.assertRaisesRegex(ValueError, "minimal"):
            release.verify_extras_union(metadata_text({"a": ["x"], "minimal": ["x"], "all": ["x"]}))

    def test_extra_requirement_with_marker_must_keep_its_marker_in_all(self):
        with self.assertRaisesRegex(ValueError, "not covered"):
            release.verify_extras_union(metadata_text(
                {"a": ["x>=1; sys_platform == 'linux'"], "minimal": [], "all": ["x>=1"]}))

    def test_verify_metadata_runs_the_union_check_on_package_metadata(self):
        extras = {"a": ["x>=1"], "b": ["y>=2"], "minimal": [], "all": ["x>=1"]}
        project = {"name": "palimpsest-memory", "version": "1.0", "requires-python": ">=3.10",
                   "optional-dependencies": extras}
        with self.assertRaisesRegex(ValueError, "not covered by 'all'"):
            release.verify_metadata(metadata_text(extras), project)


class BuiltArtifactTests(unittest.TestCase):
    """Build the real wheel and sdist from the committed HEAD and read their metadata."""

    @classmethod
    def setUpClass(cls):
        try:
            import setuptools  # noqa: F401
            import packaging  # noqa: F401
        except ImportError:
            raise unittest.SkipTest("setuptools and packaging are required to build the artifacts")
        cls.tmp = tempfile.TemporaryDirectory(prefix="pal-full-install-")
        root = Path(cls.tmp.name)
        stage, cls.dist = root / "stage", root / "dist"
        stage.mkdir()
        cls.dist.mkdir()
        commit = release.git(ROOT, "rev-parse", "--verify", "HEAD^{commit}").decode().strip()
        cls.source = {n: (stage / n).read_bytes() for n in release.stage_source(ROOT, commit, stage)}
        for hook in ("build_sdist", "build_wheel"):
            subprocess.run([sys.executable, "-I", "-c",
                            f"from setuptools.build_meta import {hook}; {hook}({str(cls.dist)!r})"],
                           cwd=stage, env=release.isolated_environment(root), check=True, timeout=120,
                           capture_output=True)
        cls.wheel = next(cls.dist.glob("*.whl"))
        cls.sdist = next(cls.dist.glob("*.tar.gz"))

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def wheel_metadata(self):
        with zipfile.ZipFile(self.wheel) as archive:
            name = next(n for n in archive.namelist() if n.endswith(".dist-info/METADATA"))
            return archive.read(name)

    def sdist_metadata(self):
        with tarfile.open(self.sdist) as archive:
            name = next(n for n in archive.getnames() if n.count("/") == 1 and n.endswith("/PKG-INFO"))
            return archive.extractfile(name).read()

    def test_wheel_and_sdist_metadata_all_equals_union_of_every_extra(self):
        for label, raw in (("wheel", self.wheel_metadata()), ("sdist", self.sdist_metadata())):
            with self.subTest(artifact=label):
                metadata = BytesParser().parsebytes(raw)
                self.assertEqual(set(metadata.get_all("Provides-Extra")), EXPECTED_EXTRAS | {"all", "minimal"})
                union = set().union(*(requirement_set(metadata, e) for e in EXPECTED_EXTRAS))
                self.assertEqual(requirement_set(metadata, "all"), union)
                self.assertEqual(requirement_set(metadata, "minimal"), set())
                names = {re.match(r"[A-Za-z0-9_.-]+", dep).group(0).lower() for dep in requirement_set(metadata, "all")}
                self.assertTrue({"pymongo", "starlette", "anyio", "httpx", "pypdf", "cryptography", "mcp",
                                 "tree-sitter", "pyjwt", "numpy", "onnxruntime", "tokenizers"} <= names, names)
                release.verify_extras_union(raw)

    def test_strict_archive_checks_still_accept_the_built_artifacts(self):
        project = tomllib.loads(self.source["pyproject.toml"].decode())["project"]
        release.verify_wheel(self.wheel, self.source, project)
        release.verify_sdist(self.sdist, self.source, project)

    def test_release_includes_only_reviewed_dashboard_assets(self):
        prefix = "adapters/protected_review_ui/"
        expected = {prefix + name for name in ("index.html", "app.js", "style.css")}
        with zipfile.ZipFile(self.wheel) as wheel, tarfile.open(self.sdist) as source:
            self.assertEqual({n for n in wheel.namelist() if n.startswith(prefix)}, expected)
            members = {m.name.partition("/")[2]: m for m in source if m.isfile()}
            self.assertEqual({n for n in members if n.startswith(prefix)}, expected)
            for name in expected:
                self.assertEqual(wheel.read(name), self.source[name])
                data = source.extractfile(members[name])
                assert data is not None
                self.assertEqual(data.read(), self.source[name])

    def test_production_wheel_contains_no_experimental_hook(self):
        with zipfile.ZipFile(self.wheel) as archive:
            names = archive.namelist()
        self.assertFalse([n for n in names if re.search(r"experimental|claude_recall|opencode_hook", n, re.I)])


class InstallProfileTests(unittest.TestCase):
    def test_default_is_full_and_only_explicit_minimal_is_minimal(self):
        with tempfile.TemporaryDirectory() as tmp:
            prefix = Path(tmp)
            self.assertEqual(install_profile.read_profile(prefix), "full")
            install_profile.write_profile(prefix, "minimal")
            self.assertEqual(install_profile.read_profile(prefix), "minimal")
            install_profile.write_profile(prefix, "full")
            self.assertEqual(install_profile.read_profile(prefix), "full")
            (prefix / install_profile.PROFILE_FILE).write_text("surprise\n")
            self.assertEqual(install_profile.read_profile(prefix), "full")
            with self.assertRaises(ValueError):
                install_profile.write_profile(prefix, "surprise")

    def test_missing_dependencies_lists_only_all_extra_requirements_not_installed(self):
        requires = ("tomli>=2; python_version < '3.11'", "pymongo>=4.6,<5; extra == \"all\"",
                    "cryptography>=41; extra == \"all\"", "PyJWT[crypto]>=2.10,<3; extra == \"all\"",
                    "pymongo>=4.6,<5; extra == \"mongodb\"", "x>=1; extra == \"minimal\"")
        present = {"cryptography": "50.0", "pyjwt": "2.15"}
        missing = install_profile.missing_dependencies(requires, lambda n: present.get(n.lower()))
        self.assertEqual(missing, ["pymongo>=4.6,<5"])

    def test_incompatible_mcp_sdk_is_not_ready_after_upgrade(self):
        requires = ['mcp>=1.12,<2; extra == "all"']
        report = install_profile.upgrade_report("full", requires, "0.20.0", lambda name: "2.0.0")
        self.assertEqual(report["missing_dependencies"], ["mcp>=1.12,<2"])
        self.assertIn("palimpsest-memory[all]==0.20.0", report["dependency_command"])
        self.assertEqual(install_profile.missing_dependencies(requires, lambda name: "1.30.0"), [])

    def test_semantic_runtime_is_reported_only_on_platforms_with_wheels(self):
        extra = PROJECT["optional-dependencies"]["semantic"]
        requires = tuple(f"{dep.partition(';')[0]}; ({dep.partition(';')[2].strip()}) and extra == \"all\"" for dep in extra)
        self.assertEqual(len(requires), 3)
        with patch.object(install_profile, "_applies", return_value=True):
            missing = install_profile.missing_dependencies(requires, lambda n: None)
        self.assertEqual([m.partition(">")[0] for m in missing], ["numpy", "onnxruntime", "tokenizers"])
        with patch.object(install_profile, "_applies", return_value=False):
            self.assertEqual(install_profile.missing_dependencies(requires, lambda n: None), [])
        for binary in ("numpy", "onnxruntime", "tokenizers"):
            self.assertIn(binary, install_profile.BINARY_ONLY.split(","))

    def test_semantic_markers_follow_the_published_wheel_matrix(self):
        from packaging.markers import Marker
        marker = Marker(PROJECT["optional-dependencies"]["semantic"][0].partition(";")[2].strip())
        cases = {("linux", "x86_64"): True, ("linux", "aarch64"): True, ("win32", "AMD64"): True,
                 ("darwin", "arm64"): True, ("darwin", "x86_64"): False, ("linux", "i686"): False,
                 ("linux", "ppc64le"): False}
        for (platform_, machine), expected in cases.items():
            with self.subTest(platform=platform_, machine=machine):
                self.assertEqual(marker.evaluate({"sys_platform": platform_, "platform_machine": machine}), expected)

    def test_minimal_profile_never_reports_missing_dependencies_or_a_command(self):
        requires = ("pymongo>=4.6,<5; extra == \"all\"",)
        report = install_profile.upgrade_report("minimal", requires, "0.20.0", lambda n: None)
        self.assertEqual(report, {"install_profile": "minimal", "missing_dependencies": []})

    def test_full_profile_reports_exact_pip_command_and_does_not_run_it(self):
        requires = ("pymongo>=4.6,<5; extra == \"all\"",)
        with patch("subprocess.run") as run:
            report = install_profile.upgrade_report("full", requires, "0.20.0", lambda n: None)
        run.assert_not_called()
        self.assertEqual(report["missing_dependencies"], ["pymongo>=4.6,<5"])
        self.assertIn("'palimpsest-memory[all]==0.20.0'", report["dependency_command"])
        self.assertIn("--only-binary=" + install_profile.BINARY_ONLY, report["dependency_command"])
        self.assertTrue(report["dependency_command"].endswith("'palimpsest-memory[all]==0.20.0'"))

    def test_staged_upgrade_uses_verified_wheel_not_a_package_index_name(self):
        import shlex
        path = Path("/synthetic cache/verified.whl")
        report = install_profile.upgrade_report("full", ['mcp<2; extra == "all"'], "0.20.0",
                                                lambda name: None, wheel=path)
        self.assertEqual(shlex.split(report["dependency_command"])[-1], f"{path}[all]")

    def test_binary_only_list_matches_install_sh(self):
        script = (ROOT / "install.sh").read_text()
        self.assertIn(f"only_binary={install_profile.BINARY_ONLY}\n", script)


class UpdaterExtrasTests(unittest.TestCase):
    base = "tomli>=2; python_version < '3.11'"

    def test_extras_only_requirement_changes_do_not_count_as_dependency_changes(self):
        old = [self.base, 'pypdf>=6; extra == "documents"']
        new = old + ['pymongo>=4.6,<5; extra == "all"', "x; extra == 'minimal'"]
        self.assertFalse(updater._base_requirements_changed(old, new))

    def test_marker_with_an_alternative_base_condition_still_refuses(self):
        mixed = 'x; python_version >= "3.10" or extra == "all"'
        self.assertTrue(updater._base_requirements_changed([], [mixed]))

    def test_base_requirement_changes_still_refuse(self):
        self.assertTrue(updater._base_requirements_changed([self.base], [self.base, "mcp>=1.12,<2"]))
        self.assertTrue(updater._base_requirements_changed([self.base], []))


class ManagedInstallerScriptTests(unittest.TestCase):
    """Run install.sh with a recording fake interpreter: no venv, pip, network or setup runs."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="pal-install-sh-")
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.log = self.home / "calls.log"
        fake = self.home / "fakepython"
        fake.write_text(f"""#!/usr/bin/env bash
echo "PY $*" >> {self.log}
if [[ "$1" == "-m" && "$2" == "venv" ]]; then
    mkdir -p "$3/bin"
    cp "$0" "$3/bin/python"
    printf '#!/usr/bin/env bash\\necho "CLI $*" >> {self.log}\\n' > "$3/bin/palimpsest"
    chmod +x "$3/bin/palimpsest"
fi
if [[ "$1" == "-m" && "$2" == "pip" && -n "$FAKE_PIP_FAIL" ]]; then exit 1; fi
exit 0
""")
        fake.chmod(0o755)
        self.fake = fake
        self.dest = self.home / "venv"

    def run_install(self, *args, **env):
        environ = {k: v for k, v in os.environ.items() if not k.startswith("PALIMPSEST_")}
        environ.update(PYTHON=str(self.fake), PALIMPSEST_INSTALL_DIR=str(self.dest), HOME=str(self.home), **env)
        return subprocess.run(["bash", str(ROOT / "install.sh"), *args], env=environ, text=True,
                              capture_output=True, timeout=60, stdin=subprocess.DEVNULL)

    def calls(self):
        return self.log.read_text().splitlines()

    def pip_line(self):
        return next(c for c in self.calls() if " -m pip install" in c)

    def test_default_installs_the_all_extra_with_binary_wheel_preflight_and_records_full(self):
        result = self.run_install()
        self.assertEqual(result.returncode, 0, result.stderr)
        pip = self.pip_line()
        self.assertRegex(pip, rf"{re.escape(str(ROOT))}\[all\]")
        for package in ("cryptography", "pymongo", "tree-sitter"):
            self.assertRegex(pip, rf"--only-binary=[^ ]*\b{package}\b")
        self.assertEqual((self.dest / install_profile.PROFILE_FILE).read_text().strip(), "full")
        self.assertIn("CLI setup", self.calls()[-1])
        self.assertNotIn("--minimal", self.calls()[-1])

    def test_minimal_flag_and_environment_opt_out_install_no_extras_and_persist(self):
        for index, (args, env) in enumerate((((("--minimal",)), {}), ((), {"PALIMPSEST_INSTALL_PROFILE": "minimal"}))):
            with self.subTest(args=args, env=env):
                self.dest = self.home / f"venv{index}"
                self.log.unlink(missing_ok=True)
                result = self.run_install(*args, **env)
                self.assertEqual(result.returncode, 0, result.stderr)
                pip = self.pip_line()
                self.assertNotIn("[all]", pip)
                self.assertIn("[minimal]", pip)
                self.assertEqual((self.dest / install_profile.PROFILE_FILE).read_text().strip(), "minimal")
                self.assertNotIn("--minimal", self.calls()[-1])

    def test_failed_dependency_resolution_is_actionable_and_leaves_no_half_install(self):
        result = self.run_install(FAKE_PIP_FAIL="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("--minimal", result.stderr)
        self.assertIn("pip install", result.stderr)
        self.assertFalse(self.dest.exists())
        self.assertFalse(any("CLI setup" in c for c in self.calls()))

    def test_existing_destination_is_still_refused_untouched(self):
        self.dest.mkdir()
        (self.dest / "marker").write_text("keep")
        result = self.run_install()
        self.assertEqual(result.returncode, 2)
        self.assertEqual((self.dest / "marker").read_text(), "keep")
        self.assertFalse(self.log.exists())

    def test_unknown_profile_value_is_refused_before_anything_is_created(self):
        result = self.run_install(PALIMPSEST_INSTALL_PROFILE="everything")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.dest.exists())

    def test_windows_installer_defaults_to_all_and_offers_minimal(self):
        text = (ROOT / "docs/site/install.ps1").read_text()
        self.assertIn("[switch]$Minimal", text)
        self.assertIn("--only-binary=" + install_profile.BINARY_ONLY, text)
        self.assertIn("[all]", text)
        self.assertIn("[minimal]", text)
        # The legacy subset exists only inside the guarded, explicitly accepted legacy branch.
        self.assertNotRegex(text, r"\$extras = if \(\$Minimal\) \{ '\[minimal\]' \} else \{ '\[mcp")
        self.assertLess(text.index("-not $AcceptLegacySubset"), text.index("$extras = '[mcp,code,audit]'"))

    def test_documented_install_commands_use_all(self):
        for name in ("docs/site/getting-started.md", "docs/site/setup-cli.md"):
            self.assertNotIn("[mcp,code,audit]", (ROOT / name).read_text(), name)
            self.assertIn("[all]", (ROOT / name).read_text(), name)


if __name__ == "__main__":
    unittest.main()
