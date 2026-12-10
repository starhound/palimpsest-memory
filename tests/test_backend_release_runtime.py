import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from palimpsest import backend_release_runtime as runtime
from palimpsest import updater


class VerifiedBackendRuntimesTests(unittest.TestCase):
    def test_stages_verified_digest_into_private_temporary_root(self):
        with tempfile.TemporaryDirectory() as parent:
            parent = Path(parent)
            digest = "a" * 64
            release = updater.Release("1.2.3", "v1.2.3", 12)
            staged = updater.StagedWheel(parent / "wheel.whl", parent / "SHA256SUMS",
                digest, updater.WheelInfo("1.2.3", (), ">=3.10"))
            with patch.object(runtime, "_fetch_repository"), \
                 patch.object(runtime, "_fetch_release_by_tag", return_value=release), \
                 patch.object(runtime, "_fetch_release_assets", return_value={}), \
                 patch.object(runtime, "_stage_release", return_value=staged) as stage, \
                 patch.object(runtime, "_distro_python_version", return_value=(3, 14, 4)), \
                 patch.object(runtime, "_extract_wheel", side_effect=lambda wheel, dest: dest.mkdir(mode=0o700)):
                with runtime.verified_backend_runtimes(("1.2.3",)) as result:
                    path = result[digest]
                    self.assertTrue(path.is_dir())
                    self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
                    self.assertNotEqual(path.parent, parent)
                    stage.assert_called_once()
                self.assertFalse(path.exists())

    def test_verification_failure_does_not_yield_and_cleans_private_root(self):
        roots = []
        def fail(*args, **kwargs):
            roots.append(Path(args[2]))
            raise updater.UpdateError("bad verification")
        with patch.object(runtime, "_fetch_repository"), \
             patch.object(runtime, "_fetch_release_by_tag", return_value=updater.Release("1.2.3", "v1.2.3", 12)), \
             patch.object(runtime, "_fetch_release_assets", return_value={}), \
             patch.object(runtime, "_stage_release", side_effect=fail), \
             patch.object(runtime, "_distro_python_version") as python:
            with self.assertRaises(updater.UpdateError):
                with runtime.verified_backend_runtimes(("1.2.3",)):
                    self.fail("context yielded before verification completed")
            python.assert_not_called()
        self.assertEqual(len(roots), 1)
        self.assertFalse(roots[0].exists())

    def test_refuses_duplicate_and_malformed_versions_before_network(self):
        for versions in (("1.2.3", "1.2.3"), ("v1.2.3",), (),):
            with self.subTest(versions=versions), patch.object(runtime, "_fetch_repository") as fetch:
                with self.assertRaises(updater.UpdateError):
                    with runtime.verified_backend_runtimes(versions):
                        pass
                fetch.assert_not_called()

    def test_rejects_duplicate_digest(self):
        versions = ("1.2.3", "1.2.4")
        releases = [updater.Release(v, f"v{v}", 12) for v in versions]
        staged = [updater.StagedWheel(Path("/x"), Path("/m"), "a" * 64,
                                    updater.WheelInfo(v, (), ">=3.10")) for v in versions]
        with patch.object(runtime, "_fetch_repository"), \
             patch.object(runtime, "_fetch_release_by_tag", side_effect=releases), \
             patch.object(runtime, "_fetch_release_assets", return_value={}), \
             patch.object(runtime, "_stage_release", side_effect=staged):
            with self.assertRaisesRegex(updater.UpdateError, "same wheel digest"):
                with runtime.verified_backend_runtimes(versions):
                    pass

    def test_checks_compatibility_with_distro_not_host_python(self):
        release = updater.Release("1.2.3", "v1.2.3", 12)
        staged = updater.StagedWheel(Path("/x"), Path("/m"), "a" * 64, updater.WheelInfo("1.2.3", (), ">=3.10"))
        with patch.object(runtime, "_fetch_repository"), \
             patch.object(runtime, "_fetch_release_by_tag", return_value=release), \
             patch.object(runtime, "_fetch_release_assets", return_value={}), \
             patch.object(runtime, "_stage_release", return_value=staged), \
             patch.object(runtime, "_distro_python_version", return_value=(3, 9, 20)), \
             patch.object(runtime, "_extract_wheel") as extract:
            with self.assertRaisesRegex(updater.UpdateError, "incompatible with distro Python"):
                with runtime.verified_backend_runtimes(("1.2.3",)):
                    self.fail("incompatible candidate became available")
            extract.assert_not_called()


if __name__ == "__main__":
    unittest.main()
