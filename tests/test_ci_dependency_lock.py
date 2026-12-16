"""CI lock manifests and cache corruption fallback."""

import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from scripts import check_ci_dependency_lock as dependency_lock
from scripts.install_ci_dependencies import install, lint_requirements


class DependencyLockTests(unittest.TestCase):
    def test_committed_lock_matches_declared_python_314_inputs(self):
        dependency_lock.check_lock()
        self.assertTrue(dependency_lock.declared_requirements() <= dependency_lock.input_requirements())

    def test_stale_project_or_requirements_manifest_rejects_lock(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for relative in dependency_lock.LOCK_INPUTS:
                target = root / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(dependency_lock.ROOT / relative, target)
            shutil.copy2(dependency_lock.ROOT / dependency_lock.LOCK, root / dependency_lock.LOCK)
            dependency_lock.refresh_header(root)
            dependency_lock.check_lock(root)
            with (root / "pyproject.toml").open("a", encoding="utf-8") as stream:
                stream.write("\n# stale-lock regression\n")
            with self.assertRaisesRegex(ValueError, "stale"):
                dependency_lock.check_lock(root)

    def test_lock_must_retain_each_direct_dependency(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for relative in dependency_lock.LOCK_INPUTS:
                target = root / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(dependency_lock.ROOT / relative, target)
            lock_path = root / dependency_lock.LOCK
            lock_text = (dependency_lock.ROOT / dependency_lock.LOCK).read_text(encoding="utf-8")
            lock_path.write_text("\n".join(line for line in lock_text.splitlines()
                                            if not line.startswith("mcp==")) + "\n", encoding="utf-8")
            dependency_lock.refresh_header(root)
            with self.assertRaisesRegex(ValueError, "omits direct requirements"):
                dependency_lock.check_lock(root)

    def test_engine_smoke_workflow_installs_only_the_hash_lock(self):
        workflow = (dependency_lock.ROOT / ".github/workflows/engine-smoke.yml").read_text(encoding="utf-8")
        # Every action must be a verified 40-character commit pin, not a tag.
        used = [line.split("uses:", 1)[1].split("#", 1)[0].strip()
                for line in workflow.splitlines() if "uses:" in line]
        self.assertTrue(used)
        for action in used:
            self.assertRegex(action, r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+@[0-9a-f]{40}$")
        self.assertIn("actions/setup-python@a26af69be951a213d495a4c3e4e4022e16d87065", workflow)
        # The job must stay on the repository's restricted test runner pool.
        self.assertIn("runs-on: ${{ vars.PALIMPSEST_CI_RUNNER || 'ubuntu-24.04' }}", workflow)
        # The only dependency install is the lock installer; no unpinned pip
        # resolution, explicit floating pins or ad-hoc requirement files.
        self.assertIn("scripts/install_ci_dependencies.py", workflow)
        self.assertIn("--extras mcp,audit,code,documents,ui-sso,semantic", workflow)
        self.assertIn("--cache-result", workflow)
        self.assertNotIn("pip install", workflow)
        self.assertNotIn("mcp==1.30.0", workflow)
        self.assertNotIn("requirements-docs.txt", workflow)

    def test_engine_smoke_workflow_cache_is_exact(self):
        workflow = (dependency_lock.ROOT / ".github/workflows/engine-smoke.yml").read_text(encoding="utf-8")
        self.assertIn("actions/cache@0400d5f644dc74513175e3cd8d07132dd4860809", workflow)
        self.assertIn("hashFiles('requirements-ci.lock')", workflow)
        self.assertNotIn("restore-keys:", workflow)

    def test_lock_covers_build_system_requirements(self):
        build_requirements = dependency_lock.build_requirements()
        self.assertTrue(build_requirements)
        declared = dependency_lock._requirement_names(dependency_lock.declared_requirements())
        locked, _ = dependency_lock._locked_packages(
            (dependency_lock.ROOT / dependency_lock.LOCK).read_text(encoding="utf-8")
        )
        for requirement in build_requirements:
            names = dependency_lock._requirement_names({requirement})
            self.assertTrue(names <= declared, requirement)
            self.assertTrue(names <= locked, requirement)

    def test_cached_hash_failure_retries_without_cache_before_project_install(self):
        with tempfile.TemporaryDirectory() as directory:
            cache = Path(directory) / "pip-cache"
            cache.mkdir()
            (cache / "bad-entry").write_text("corrupt")
            calls = []

            def runner(command, **kwargs):
                calls.append(command)
                return SimpleNamespace(returncode=1 if len(calls) == 1 else 0, args=command)

            elapsed, retried = install(dependency_lock.LOCK, "mcp,code", cache, runner)
            self.assertGreaterEqual(elapsed, 0)
            self.assertTrue(retried)
            self.assertFalse(cache.exists())
            self.assertIn("--require-hashes", calls[0])
            self.assertIn("--no-cache-dir", calls[1])
            self.assertIn("--require-hashes", calls[1])
            self.assertEqual(calls[2][-1], ".[mcp,code]")
            for flag in ("--no-deps", "--no-build-isolation", "--no-index"):
                self.assertIn(flag, calls[2])

    def test_lint_install_uses_only_reviewed_hash_pins_without_project_or_extras(self):
        calls = []

        def runner(command, **kwargs):
            requirement = Path(command[command.index("-r") + 1]).read_text()
            self.assertIn("ruff==0.14.3", requirement)
            self.assertIn("--hash=sha256:", requirement)
            self.assertNotIn("mcp==", requirement)
            self.assertNotIn("pydantic==", requirement)
            self.assertIn("--no-deps", command)
            calls.append(command)
            return SimpleNamespace(returncode=0, args=command)

        install(dependency_lock.LOCK, "", None, runner, lint_only=True)
        self.assertEqual(len(calls), 1)

    def test_lint_cache_corruption_retries_the_same_verified_subset(self):
        calls = []

        def runner(command, **kwargs):
            content = Path(command[command.index("-r") + 1]).read_text()
            calls.append((command, content))
            return SimpleNamespace(returncode=1 if len(calls) == 1 else 0, args=command)

        _, retried = install(dependency_lock.LOCK, "", None, runner, lint_only=True)
        self.assertTrue(retried)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][1], calls[1][1])
        self.assertIn("--no-cache-dir", calls[1][0])
        self.assertIn("--require-hashes", calls[1][0])

    def test_lint_subset_refuses_a_pin_that_differs_from_reviewed_requirements(self):
        with tempfile.TemporaryDirectory() as directory:
            lock = Path(directory) / "wrong.lock"
            lock.write_text("ruff==0.15.0 \\\n    --hash=sha256:" + "a" * 64 + "\n")
            with self.assertRaisesRegex(ValueError, "does not match"):
                lint_requirements(lock)


if __name__ == "__main__":
    unittest.main()
