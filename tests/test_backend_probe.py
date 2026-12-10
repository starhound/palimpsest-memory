import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from palimpsest import backend_probe
from palimpsest.updater import UpdateError


class BackendProbeTests(unittest.TestCase):
    @unittest.skipUnless(os.environ.get("PALIMPSEST_RUN_CANONICAL_PROBE"),
                         "set PALIMPSEST_RUN_CANONICAL_PROBE=1 for live public release check")
    def test_canonical_release_has_authenticated_health(self):
        result = backend_probe.check_backend_release("0.17.0")
        self.assertTrue(result["ok"])
        self.assertTrue(result["check_only"])
        self.assertEqual(result["version"], "0.17.0")
        self.assertEqual(result["sha256"],
                         "713b278a0232763550f5266e8b3be4dc1a8f2e19e149bd9ff95f092a602510c9")
        self.assertIn("HTTP 200", result["protocol"])
        self.assertIn("retained record readback", result["protocol"])

    @unittest.skipUnless(os.environ.get("PALIMPSEST_RUN_CANONICAL_PROBE"),
                         "set PALIMPSEST_RUN_CANONICAL_PROBE=1 for live public release check")
    def test_older_published_release_has_authenticated_health_and_record_readback(self):
        result = backend_probe.check_backend_release("0.16.1")
        self.assertTrue(result["ok"])
        self.assertTrue(result["check_only"])
        self.assertEqual(result["version"], "0.16.1")
        self.assertEqual(result["sha256"],
                         "13effc8f0ad61f550ff7602ff367a82742652e01a4257ac90e22c42bd61b33bf")
        self.assertIn("HTTP 200", result["protocol"])
        self.assertIn("retained record readback", result["protocol"])

    def test_verification_refusal_precedes_candidate_process(self):
        with (
            patch.object(backend_probe.updater, "_fetch_repository"),
            patch.object(
                backend_probe.updater,
                "_fetch_release_by_tag",
                return_value=backend_probe.updater.Release("0.17.0", "v0.17.0", 17),
            ),
            patch.object(backend_probe.updater, "_http_json", return_value={}),
            patch.object(backend_probe.updater, "_select_assets", return_value={}),
            patch.object(
                backend_probe.updater,
                "_stage_release",
                side_effect=UpdateError("verification refused"),
            ),
            patch.object(backend_probe.subprocess, "run") as spawn,
        ):
            with self.assertRaisesRegex(UpdateError, "verification refused"):
                backend_probe.check_backend_release("0.17.0")
        spawn.assert_not_called()

    def test_staging_uses_private_workspace_not_caller_cache(self):
        with tempfile.TemporaryDirectory() as root:
            caller_cache = Path(root) / "shared-cache"
            with (
                patch.object(backend_probe, "_require_supported_runtime"),
                patch.object(backend_probe.updater, "_fetch_repository"),
                patch.object(
                    backend_probe.updater,
                    "_fetch_release_by_tag",
                    return_value=backend_probe.updater.Release("0.17.0", "v0.17.0", 17),
                ),
                patch.object(backend_probe.updater, "_http_json", return_value={}),
                patch.object(backend_probe.updater, "_select_assets", return_value={}),
                patch.object(
                    backend_probe.updater,
                    "_stage_release",
                    side_effect=UpdateError("stop after observing stage path"),
                ) as stage,
            ):
                with self.assertRaisesRegex(UpdateError, "stop after observing"):
                    backend_probe.check_backend_release("0.17.0")
            stage_path = stage.call_args.args[2]
            self.assertNotEqual(stage_path, caller_cache)
            self.assertIn("palimpsest-backend-check-", str(stage_path))

    def test_candidate_uses_fixed_bubblewrap_path(self):

        with tempfile.TemporaryDirectory() as root:
            wheel = Path(root) / "candidate.whl"
            with zipfile.ZipFile(wheel, "w"):
                pass
            with (
                patch.object(backend_probe, "_require_supported_runtime"),
                patch.object(backend_probe.updater, "_fetch_repository"),
                patch.object(
                    backend_probe.updater,
                    "_fetch_release_by_tag",
                    return_value=backend_probe.updater.Release("0.17.0", "v0.17.0", 17),
                ),
                patch.object(backend_probe.updater, "_http_json", return_value={}),
                patch.object(backend_probe.updater, "_select_assets", return_value={}),
                patch.object(
                    backend_probe.updater,
                    "_stage_release",
                    return_value=SimpleNamespace(path=wheel, sha256="abc"),
                ),
                patch.object(backend_probe.subprocess, "run", return_value=SimpleNamespace(
                    returncode=0, stdout="probe ok", stderr=""
                )) as run,
            ):
                backend_probe.check_backend_release("0.17.0")
            self.assertEqual(run.call_args.args[0][0], "/usr/bin/bwrap")

    def test_unsupported_platform_fails_closed(self):
        with patch.object(backend_probe.platform, "system", return_value="Windows"):
            with self.assertRaisesRegex(UpdateError, "Linux"):
                backend_probe._require_supported_runtime()


if __name__ == "__main__":
    unittest.main()
