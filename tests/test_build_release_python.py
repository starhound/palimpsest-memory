"""Release packaging contract (the full install smoke runs in the artifact builder)."""

import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path

from scripts import build_release_python as release


class CommittedSourceTests(unittest.TestCase):
    def test_release_stage_copies_only_allowlisted_blobs_from_the_selected_commit(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            repo, stage = root / "checkout", root / "stage"
            repo.mkdir()
            stage.mkdir()

            def git(*args):
                return subprocess.check_output(["git", "-C", str(repo), *args])

            git("init", "--quiet")
            required = release.FIXED_SOURCE | {"palimpsest/__init__.py", "adapters/__init__.py", "contracts/__init__.py"}
            for name in required | {".env", "tests/private.py", "adapters/scratch/private.py"}:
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
                release.smoke_install(wheel, "0" * 64, scratch, "1.0")
