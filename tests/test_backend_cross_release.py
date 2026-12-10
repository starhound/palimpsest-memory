"""Opt-in compatibility rehearsal using two immutable published wheels."""
import json
import os
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path

from palimpsest import backend_probe, updater

_RELEASES = (
    ("0.16.1", "13effc8f0ad61f550ff7602ff367a82742652e01a4257ac90e22c42bd61b33bf", "/old"),
    ("0.17.0", "713b278a0232763550f5266e8b3be4dc1a8f2e19e149bd9ff95f092a602510c9", "/new"),
)


@unittest.skipUnless(os.environ.get("PALIMPSEST_RUN_CANONICAL_PROBE") == "1",
                     "set PALIMPSEST_RUN_CANONICAL_PROBE=1 for the published-wheel compatibility rehearsal")
class BackendCrossReleaseTests(unittest.TestCase):
    def _verify_releases_and_run(self, fixture, *, managed=False):
        backend_probe._require_supported_runtime()
        updater._fetch_repository()
        with tempfile.TemporaryDirectory(prefix="palimpsest-cross-release-") as root:
            mounts = []
            for version, digest, mount in _RELEASES:
                release = updater._fetch_release_by_tag(version)
                assets = updater._select_assets(updater._http_json(
                    f"{updater.API_ROOT}/repos/{updater.REPOSITORY}/releases/{release.id}/assets"
                    f"?per_page={updater.MAX_ASSETS}"
                ), release)
                cache = Path(root) / f"cache-{version}"
                cache.mkdir(mode=0o700)
                staged = updater._stage_release(release, assets, cache, rollback=False)
                self.assertEqual(staged.sha256, digest)
                tree = Path(root) / version
                tree.mkdir(mode=0o700)
                with zipfile.ZipFile(staged.path) as archive:
                    archive.extractall(tree)
                mounts.extend(["--ro-bind", str(tree), mount])

            fixtures = Path(__file__).with_name("fixtures")
            driver = fixtures / fixture
            if managed:
                project = fixtures.parents[1]
                for package in ("palimpsest", "adapters", "contracts"):
                    mounts.extend(["--ro-bind", str(project / package), "/harness/" + package])
                mounts.extend(["--ro-bind", str(fixtures), "/fixtures"])
            result = subprocess.run([
                "/usr/bin/bwrap", "--unshare-all", "--die-with-parent", "--new-session", "--clearenv",
                "--ro-bind", "/usr", "/usr", "--ro-bind-try", "/lib", "/lib",
                "--ro-bind-try", "/lib64", "/lib64", "--dev", "/dev", "--proc", "/proc",
                "--tmpfs", "/tmp", *mounts, "--ro-bind", str(driver), "/driver.py",
                "--setenv", "HOME", "/tmp", "--chdir", "/tmp", "/usr/bin/python3", "-I", "-S", "/driver.py",
            ], capture_output=True, text=True, timeout=90 if managed else 45, check=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout)

    def test_verified_candidate_preserves_restored_authority(self):
        self.assertEqual(self._verify_releases_and_run("backend_cross_release.py"), {
            "identity_refusal_before_launch": True,
            "startup_logical_state_unchanged": True,
            "authenticated_health": 200,
            "exact_retained_record": True,
            "source_and_backup_unchanged": True,
            "required_key_sidecars_preserved": True,
        })

    def test_verified_runtime_selection_rolls_back_and_recovers_on_cold_start(self):
        self.assertEqual(self._verify_releases_and_run("backend_cutover_rehearsal.py", managed=True), {
            "scheduled_cold_start": True,
            "update_no_op": True,
            "failed_post_switch_rolled_back": True,
            "sigkill_recovered_previous_runtime": True,
            "source_and_backup_unchanged": True,
            "exact_retained_record": True,
        })
