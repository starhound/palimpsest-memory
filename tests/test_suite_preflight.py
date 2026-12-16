"""Run the operator CLI without starting a suite or touching engine storage."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class SuitePreflightTests(unittest.TestCase):
    def test_reports_shared_temp_capacity_and_configured_fixture_workers(self):
        import contextlib
        import hashlib
        import io
        from unittest.mock import patch

        from scripts import suite_preflight as gate

        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source"
            source.mkdir()
            (source / "pinned.py").write_bytes(b"fixture")
            tool = Path(directory) / "ruff"
            tool.write_text("#!/bin/sh\nprintf 'ruff 0.14.3\\n'\n")
            tool.chmod(0o700)
            output = io.StringIO()
            usage = type("Usage", (), {"free": 512, "total": 4096})()
            with (
                patch.object(gate, "HERMES_HASHES", {"pinned.py": hashlib.sha256(b"fixture").hexdigest()}),
                patch.object(gate.shutil, "disk_usage", return_value=usage),
                patch.dict(os.environ, {"RUFF_BIN": str(tool)}),
                contextlib.redirect_stdout(output),
            ):
                status = gate.main([
                    "--hermes-source", str(source), "--temp-dir", directory,
                    "--min-temp-free-bytes", "256", "--fixture-workers", "3",
                ])
            self.assertEqual(status, 0)
            report = json.loads(output.getvalue())
            self.assertEqual(report["temp_free_bytes"], 512)
            self.assertEqual(report["temp_total_bytes"], 4096)
            self.assertEqual(report["min_temp_free_bytes"], 256)
            self.assertEqual(report["fixture_workers"], 3)

    def test_concurrent_preflights_keep_each_others_and_shared_files(self):
        with tempfile.TemporaryDirectory() as directory:
            shared = Path(directory) / "unrelated.bin"
            shared.write_bytes(b"shared user data")
            command = [
                sys.executable, str(ROOT / "scripts/suite_preflight.py"),
                "--hermes-source", str(Path(directory) / "absent"),
                "--temp-dir", directory, "--min-temp-free-bytes", "1",
            ]
            results = []
            import concurrent.futures

            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
                futures = [pool.submit(subprocess.run, command, capture_output=True,
                                       text=True, timeout=30) for _ in range(4)]
                results = [future.result() for future in futures]
            self.assertTrue(all(result.returncode == 2 for result in results))
            self.assertTrue(all(json.loads(result.stdout)["checks"] for result in results))
            self.assertEqual(shared.read_bytes(), b"shared user data")
            self.assertEqual([entry.name for entry in Path(directory).iterdir()],
                             ["unrelated.bin"])

    def test_missing_source_is_actionable_json_not_a_silent_skip(self):
        with tempfile.TemporaryDirectory() as directory:
            result = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "scripts/suite_preflight.py"),
                    "--hermes-source",
                    str(Path(directory) / "absent"),
                    "--temp-dir",
                    directory,
                    "--min-temp-free-bytes",
                    "1",
                ],
                capture_output=True,
                text=True,
                timeout=30,
                env={
                    k: v
                    for k, v in os.environ.items()
                    if k != "PALIMPSEST_HERMES_SOURCE"
                },
            )
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertTrue(
                result.stdout.startswith("{"),
                "The preflight CLI must produce an actionable JSON report",
            )
            report = json.loads(result.stdout)
            self.assertFalse(report["ready"])
            failures = {item["id"]: item for item in report["checks"] if not item["ok"]}
            self.assertIn("hermes.source", failures)
            self.assertIn(
                "PALIMPSEST_HERMES_SOURCE", failures["hermes.source"]["action"]
            )
            self.assertFalse((Path(directory) / "absent").exists())

    def test_readiness_requires_every_prerequisite_before_suite_start(self):
        import contextlib
        import hashlib
        import io
        from unittest.mock import patch

        from scripts import suite_preflight as gate

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source"
            source.mkdir()
            (source / "pinned.py").write_bytes(b"trusted source")
            expected_hash = hashlib.sha256(b"trusted source").hexdigest()
            tool = root / "ruff"
            tool.write_text("#!/bin/sh\nprintf 'ruff 0.14.3\\n'\n")
            tool.chmod(0o700)
            arguments = [
                "--hermes-source",
                str(source),
                "--temp-dir",
                directory,
                "--min-temp-free-bytes",
                "1",
            ]

            def run(extra=()):
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    status = gate.main(arguments + list(extra))
                return status, json.loads(output.getvalue())

            with (
                patch.object(
                    gate, "HERMES_HASHES", {"pinned.py": expected_hash}, create=True
                ),
                patch.dict(os.environ, {"RUFF_BIN": str(tool)}),
            ):
                status, report = run()
                self.assertEqual(status, 0, report)
                self.assertEqual(report["version"], "suite-preflight-v1")
                checks = {c["id"]: c for c in report["checks"]}
                for ident in (
                    "python",
                    "git",
                    "ruff",
                    "hermes.source",
                    "hermes.pinned.py",
                    "temp.capacity",
                    "temp.writable",
                    "module.mcp",
                    "module.httpx",
                    "module.cryptography",
                    "module.tree_sitter",
                    "module.tree_sitter_javascript",
                    "module.tree_sitter_typescript",
                    "module.tree_sitter_go",
                    "module.tree_sitter_rust",
                    "module.tree_sitter_java",
                ):
                    self.assertIn(
                        ident, checks, "No prerequisite may be silently skipped"
                    )
                    self.assertTrue(checks[ident]["ok"], checks[ident])

                # Corrupt/missing trusted source bytes must not pass on pathname alone.
                for content in (b"changed", None):
                    if content is None:
                        (source / "pinned.py").unlink()
                    else:
                        (source / "pinned.py").write_bytes(content)
                    status, report = run()
                    self.assertEqual(status, 2)
                    self.assertFalse(
                        next(
                            c for c in report["checks"] if c["id"] == "hermes.pinned.py"
                        )["ok"]
                    )
                (source / "pinned.py").write_bytes(b"trusted source")

                tool.write_text("#!/bin/sh\nprintf 'ruff 0.0.0\\n'\n")
                status, report = run()
                self.assertEqual(status, 2)
                self.assertFalse(
                    next(c for c in report["checks"] if c["id"] == "ruff")["ok"]
                )
                tool.write_text("#!/bin/sh\nprintf 'ruff 0.14.3\\n'\n")

                with (
                    patch.object(gate.shutil, "which", return_value=None),
                    patch.dict(os.environ, {"RUFF_BIN": ""}),
                ):
                    status, report = run()
                    self.assertEqual(status, 2)
                    for ident in ("ruff", "git"):
                        self.assertFalse(
                            next(c for c in report["checks"] if c["id"] == ident)["ok"]
                        )

                for module in gate.MODULES:
                    real_import = gate.importlib.import_module

                    def missing(name, _module=module, _real_import=real_import):
                        if name == _module:
                            raise ImportError(
                                "PRIVATE_CONFIGURATION_MUST_NOT_BE_ECHOED"
                            )
                        return _real_import(name)

                    with patch.object(
                        gate.importlib, "import_module", side_effect=missing
                    ):
                        status, report = run()
                        self.assertEqual(status, 2)
                        self.assertFalse(
                            next(
                                c
                                for c in report["checks"]
                                if c["id"] == "module." + module
                            )["ok"]
                        )
                        self.assertNotIn("PRIVATE_CONFIGURATION", json.dumps(report))

                with patch.object(gate.sys, "version_info", (3, 9, 0)):
                    status, report = run()
                    self.assertEqual(status, 2)
                    self.assertFalse(
                        next(c for c in report["checks"] if c["id"] == "python")["ok"]
                    )

                for extra, ident in (
                    (["--min-temp-free-bytes", str(2**63)], "temp.capacity"),
                    (["--temp-dir", str(root / "absent")], "temp.writable"),
                ):
                    status, report = run(extra)
                    self.assertEqual(status, 2)
                    self.assertFalse(
                        next(c for c in report["checks"] if c["id"] == ident)["ok"]
                    )
                with patch.object(
                    gate.tempfile, "TemporaryFile", side_effect=PermissionError
                ):
                    status, report = run()
                    self.assertEqual(status, 2)
                    self.assertFalse(
                        next(c for c in report["checks"] if c["id"] == "temp.writable")[
                            "ok"
                        ]
                    )
                self.assertEqual(
                    sorted(x.name for x in root.iterdir()), ["ruff", "source"]
                )

    def test_nonpositive_temp_budget_is_rejected_before_probing(self):
        for value in ("0", "-1"):
            with self.subTest(value=value):
                result = subprocess.run(
                    [
                        sys.executable,
                        str(ROOT / "scripts/suite_preflight.py"),
                        "--min-temp-free-bytes",
                        value,
                    ],
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(result.returncode, 2)
                self.assertIn("--min-temp-free-bytes must be positive", result.stderr)
                self.assertEqual(result.stdout, "")

    def test_pr_preflight_precedes_discovery_with_same_temp_directory(self):
        workflow = (ROOT / ".github/workflows/pull-request.yml").read_text()
        self.assertIn("      - name: Preflight full-suite prerequisites", workflow)
        start = workflow.index("      - name: Preflight full-suite prerequisites")
        end = workflow.index("      - name: Run complete test discovery")
        self.assertLess(start, end)
        self.assertIn("TMPDIR: /dev/shm", workflow[start:end])
        self.assertIn("python scripts/suite_preflight.py", workflow[start:end])

    def test_real_loader_yaml_dependency_is_installed_and_fail_fast(self):
        import contextlib
        import io
        from unittest.mock import patch

        from scripts import suite_preflight as gate

        output = io.StringIO()
        real_import = gate.importlib.import_module

        def missing_yaml(name):
            if name == "yaml":
                raise ImportError("SYNTHETIC_PRIVATE_DEPENDENCY_DETAIL")
            return real_import(name)

        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(gate.importlib, "import_module", side_effect=missing_yaml),
            contextlib.redirect_stdout(output),
        ):
            status = gate.main(["--temp-dir", directory, "--min-temp-free-bytes", "1"])
        self.assertEqual(status, 2)
        report = json.loads(output.getvalue())
        checks = {row["id"]: row for row in report["checks"]}
        self.assertIn("module.yaml", checks, "real Hermes loader requires PyYAML")
        self.assertFalse(checks["module.yaml"]["ok"])
        self.assertIn("PyYAML", checks["module.yaml"]["action"])
        self.assertNotIn("SYNTHETIC_PRIVATE", output.getvalue())
        workflow = (ROOT / ".github/workflows/pull-request.yml").read_text()
        install = workflow.split(
            "      - name: Install full-suite test prerequisites\n", 1
        )[1].split("      - name:", 1)[0]
        self.assertIn(
            "scripts/install_ci_dependencies.py --extras mcp,audit,code,documents,ui-sso,semantic",
            install,
        )
        self.assertIn("requirements-ci.lock", workflow)
        self.assertRegex(
            (ROOT / "requirements-ci.lock").read_text(),
            r"(?m)^pyyaml==6\.0\.3 \\",
        )
        self.assertIn(
            "PyYAML==6.0.3", (ROOT / "requirements-ci.in").read_text()
        )
        release = (ROOT / ".github/workflows/release-gates.yml").read_text()
        install = release.split(
            "      - name: Install the project in the release venv\n", 1
        )[1].split("      - name:", 1)[0]
        self.assertIn(
            "scripts/install_ci_dependencies.py --extras mcp,audit,code,documents,ui-sso,semantic",
            install,
        )
