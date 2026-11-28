"""Local incident bundles require consent and never export payload data."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from palimpsest.store import Store


class OperatorBundleTests(unittest.TestCase):
    def cli(self, path, *args):
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "palimpsest.cli",
                "--db",
                str(path),
                "operator-bundle",
                *args,
            ],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
            env={
                **os.environ,
                "PYTHONPATH": ".",
                "PALIMPSEST_TOKEN": "PRIVATE_CREDENTIAL_SENTINEL",
                "PALIMPSEST_EMBEDDING_BASE_URL": "https://private-topology.invalid",
            },
        )

    def test_unavailable_sources_preserve_partial_evidence_without_retry_or_error_text(
        self,
    ):
        import contextlib
        import io
        from unittest.mock import patch

        from palimpsest.cli import main

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "engine.db"
            Store(path)
            before = path.read_bytes()
            output, errors = io.StringIO(), io.StringIO()
            argv = [
                "palimpsest-cli",
                "--db",
                str(path),
                "operator-bundle",
                "--trusted-local-admin-consent",
            ]
            with (
                patch.object(sys, "argv", argv),
                patch.object(
                    Store, "health", side_effect=RuntimeError("PRIVATE_ERROR_SENTINEL")
                ) as health,
                patch(
                    "importlib.metadata.version",
                    side_effect=RuntimeError("PRIVATE_METADATA_SENTINEL"),
                ),
                contextlib.redirect_stdout(output),
                contextlib.redirect_stderr(errors),
            ):
                with self.assertRaises(SystemExit) as stopped:
                    main()
            self.assertEqual(stopped.exception.code, 2)
            report = json.loads(output.getvalue())
            self.assertEqual(
                report["errors"], ["package_version_unavailable", "store_unavailable"]
            )
            self.assertEqual(report["status"], "partial")
            self.assertIsNone(report["store"])
            self.assertEqual(report["runtime"]["distribution_status"], "unavailable")
            self.assertEqual(health.call_count, 1)
            self.assertEqual(errors.getvalue(), "")
            self.assertNotIn("PRIVATE_", output.getvalue())
            self.assertEqual(path.read_bytes(), before)

    def test_corrupt_database_is_unchanged_and_never_reported_as_zero_counts(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "corrupt.db"
            original = b"PRIVATE_CORRUPT_SENTINEL"
            path.write_bytes(original)
            run = self.cli(path, "--trusted-local-admin-consent")
            self.assertEqual(run.returncode, 2)
            report = json.loads(run.stdout)
            self.assertEqual(report["status"], "partial")
            self.assertIsNone(report["store"])
            self.assertIn("store_unavailable", report["errors"])
            self.assertEqual(run.stderr, "")
            self.assertNotIn("PRIVATE_", run.stdout)
            self.assertEqual(path.read_bytes(), original)

    def test_configuration_hash_only_commits_to_allowlisted_public_configuration(self):
        import hashlib
        import importlib.metadata
        from unittest.mock import patch

        from palimpsest.operator_diagnostics import bundle

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "engine.db"
            store = Store(path)
            raw = store.health()
            with (
                patch.object(
                    Store,
                    "health",
                    return_value={**raw, "unknown": "PRIVATE_RAW_ENV_SENTINEL"},
                ),
                patch(
                    "importlib.metadata.version",
                    side_effect=importlib.metadata.PackageNotFoundError,
                ),
            ):
                report = bundle(path, trusted_local_admin_consent=True)
            self.assertEqual(report["status"], "complete")
            self.assertEqual(report["runtime"]["distribution_status"], "not_installed")
            self.assertIsNone(report["runtime"]["installed_distribution"])
            configuration = report["configuration"].copy()
            digest = configuration.pop("fingerprint_sha256")
            self.assertEqual(
                set(configuration), {"read_only", "initialize", "journal_mode"}
            )
            self.assertEqual(
                digest,
                hashlib.sha256(
                    json.dumps(
                        configuration, sort_keys=True, separators=(",", ":")
                    ).encode()
                ).hexdigest(),
            )
            self.assertEqual(
                set(report["store"]), {"status", "counter_scope", "counters"}
            )
            self.assertEqual(report["store"]["counter_scope"], "database_global")
            self.assertNotIn("PRIVATE_", json.dumps(report))
            for consent in (None, False, 1, "yes"):
                with patch("palimpsest.operator_diagnostics.Store") as opened:
                    with self.assertRaises(PermissionError):
                        bundle(path, trusted_local_admin_consent=consent)
                    opened.assert_not_called()

    def test_installed_distribution_version_is_typed_not_a_source_or_deployment_claim(
        self,
    ):
        from unittest.mock import patch

        from palimpsest.operator_diagnostics import bundle

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "engine.db"
            Store(path)
            with patch("importlib.metadata.version", return_value="0.11.0"):
                report = bundle(path, trusted_local_admin_consent=True)
            self.assertEqual(report["runtime"].get("installed_distribution"), "0.11.0")
            for invalid in (
                "PRIVATE_SECRET_SENTINEL",
                "1.2.3\nPRIVATE_",
                None,
                "1" * 100,
            ):
                with patch("importlib.metadata.version", return_value=invalid):
                    report = bundle(path, trusted_local_admin_consent=True)
                self.assertEqual(report["status"], "partial")
                self.assertIsNone(report["runtime"]["installed_distribution"])
                self.assertEqual(report["errors"], ["package_version_unavailable"])
                self.assertEqual(report["store"]["status"], "ok")
                self.assertNotIn("PRIVATE_", json.dumps(report))

    def test_invalid_source_fields_never_certify_success_or_export_arbitrary_text(self):
        from unittest.mock import patch

        from palimpsest.operator_diagnostics import bundle

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "engine.db"
            store = Store(path)
            health = store.health()
            for key, value in (
                ("journal_mode", "PRIVATE_TOPOLOGY_SENTINEL"),
                ("active_facts", "PRIVATE_MEMORY_SENTINEL"),
                ("episodes", True),
                ("entities", -1),
                ("low_trust_facts", 2**63),
                ("canaries_planted", None),
                ("status", "error"),
                ("integrity_check", "PRIVATE_ERROR_SENTINEL"),
            ):
                with self.subTest(key=key, value=value):
                    with patch.object(
                        Store, "health", return_value={**health, key: value}
                    ):
                        report = bundle(path, trusted_local_admin_consent=True)
                    self.assertEqual(report["status"], "partial")
                    self.assertEqual(report["errors"], ["store_invalid"])
                    self.assertIsNone(report["store"])
                    self.assertIsNone(report["configuration"])
                    self.assertNotIn("PRIVATE_", json.dumps(report))

    def test_helper_refuses_without_consent_before_store_access(self):
        from unittest.mock import patch

        from palimpsest.operator_diagnostics import bundle

        with patch(
            "palimpsest.operator_diagnostics.Store",
            side_effect=AssertionError("must not open"),
        ) as opened:
            with self.assertRaisesRegex(
                PermissionError, "^local_admin_consent_required$"
            ):
                bundle("PRIVATE_PATH_SENTINEL")
            opened.assert_not_called()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "absent" / "engine.db"
            refused = self.cli(path)
            self.assertEqual(refused.returncode, 2)
            self.assertEqual(refused.stdout, "")
            self.assertFalse(path.parent.exists())

    def test_missing_database_returns_partial_json_without_paths_or_creation(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "PRIVATE_ABSENT_PARENT" / "memory.db"
            result = self.cli(path, "--trusted-local-admin-consent")
            self.assertEqual(result.returncode, 2)
            report = json.loads(result.stdout)
            self.assertEqual(report["status"], "partial")
            self.assertEqual(report["errors"], ["store_unavailable"])
            self.assertIsNone(report["store"])
            self.assertIsNone(report["configuration"])
            self.assertEqual(report["runtime"]["python"], list(sys.version_info[:3]))
            self.assertEqual(result.stderr, "")
            self.assertNotIn("PRIVATE_", result.stdout)
            self.assertFalse(path.parent.exists())

    def test_real_cli_bundle_exports_safe_counters_not_memory_or_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "PRIVATE_PATH_SENTINEL.db"
            store = Store(
                path,
                namespace="PRIVATE_NAMESPACE_SENTINEL",
                workspace="PRIVATE_WORKSPACE_SENTINEL",
            )
            store.remember("PRIVATE_MEMORY_SENTINEL", "PRIVATE_SOURCE_SENTINEL")
            before = path.read_bytes()
            result = self.cli(path, "--trusted-local-admin-consent")
            self.assertEqual(result.returncode, 0, result.stderr)
            report = json.loads(result.stdout)
            self.assertEqual(report["version"], "operator-diagnostics-v1")
            self.assertEqual(report["status"], "complete")
            self.assertEqual(report["store"]["counters"]["active_facts"], 1)
            self.assertEqual(report["store"]["status"], "ok")
            self.assertEqual(report["authority"], "trusted_local_filesystem")
            self.assertFalse(report["live_adapters_verified"])
            self.assertEqual(report["errors"], [])
            self.assertEqual(len(report["configuration"]["fingerprint_sha256"]), 64)
            self.assertEqual(report["runtime"]["python"], list(sys.version_info[:3]))
            self.assertEqual(path.read_bytes(), before)
            wire = result.stdout + result.stderr
            for private in (
                "PRIVATE_",
                "private-topology",
                str(path),
                store.namespace,
                store.workspace,
            ):
                self.assertNotIn(private, wire)
            self.assertLess(len(wire.encode()), 8192)
