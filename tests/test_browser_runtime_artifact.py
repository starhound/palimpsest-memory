from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.browser_runtime_artifact import (
    _MAX_EXTENDED_HEADER,
    ArtifactError,
    _input_digest,
    _sha256,
    install,
    validate_archive,
)


class BrowserRuntimeArtifactTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.expected = {
            "os_id": "ubuntu",
            "version_codename": "noble",
            "architecture": "amd64",
            "playwright_version": "1.63.0",
            "input_sha256": "a" * 64,
        }

    def _archive(self, *, payload=b"runtime", path="runtime/libroot/lib/a.so", target=None,
                 declared_hash=None, producer_commit="a" * 40):
        archive_path = self.root / "runtime.tar.gz"
        item = {"path": path, "kind": "file",
                "sha256": declared_hash or hashlib.sha256(payload).hexdigest(), "mode": 0o644}
        if target is not None:
            item = {"path": path, "kind": "symlink", "target": target, "mode": 0o777}
        packages = [
            {"name": name.strip(), "version": "1.0", "architecture": "amd64"}
            for name in (Path(__file__).resolve().parents[1] / "scripts/browser-runtime-packages.txt")
            .read_text(encoding="utf-8").splitlines() if name.strip() and not name.lstrip().startswith("#")
        ]
        manifest = {
            "format": "palimpsest-browser-runtime-v1",
            "compatibility": self.expected,
            "producer_commit": producer_commit,
            "packages": packages,
            "files": [item],
        }
        raw_manifest = json.dumps(manifest, sort_keys=True).encode()
        with archive_path.open("wb") as raw:
            with gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as compressed:
                with tarfile.open(fileobj=compressed, mode="w") as bundle:
                    info = tarfile.TarInfo(path)
                    if target is not None:
                        info.type = tarfile.SYMTYPE
                        info.linkname = target
                        bundle.addfile(info)
                    else:
                        info.size = len(payload)
                        bundle.addfile(info, io.BytesIO(payload))
                    info = tarfile.TarInfo("manifest.json")
                    info.size = len(raw_manifest)
                    bundle.addfile(info, io.BytesIO(raw_manifest))
        return archive_path

    def _archive_with_entries(self, name, entries, raw_aliases=()):
        archive_path = self.root / name
        package_list = Path(__file__).resolve().parents[1] / "scripts/browser-runtime-packages.txt"
        packages = [
            {"name": package.strip(), "version": "1.0", "architecture": "amd64"}
            for package in package_list.read_text(encoding="utf-8").splitlines()
            if package.strip() and not package.lstrip().startswith("#")
        ]
        files = []
        for path, (kind, value) in entries.items():
            if kind == "file":
                files.append({
                    "path": path, "kind": "file",
                    "sha256": hashlib.sha256(value).hexdigest(), "mode": 0o644,
                })
            elif kind == "symlink":
                files.append({"path": path, "kind": "symlink", "target": value, "mode": 0o777})
        manifest = {
            "format": "palimpsest-browser-runtime-v1",
            "compatibility": self.expected,
            "producer_commit": "a" * 40,
            "packages": packages,
            "files": files,
        }
        raw_manifest = json.dumps(manifest, sort_keys=True).encode()
        with archive_path.open("wb") as raw:
            with gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as compressed:
                with tarfile.open(fileobj=compressed, mode="w", format=tarfile.PAX_FORMAT) as bundle:
                    for path, (kind, value) in entries.items():
                        info = tarfile.TarInfo(path)
                        info.mode = 0o755 if kind == "dir" else 0o777 if kind == "symlink" else 0o644
                        if kind == "dir":
                            info.type = tarfile.DIRTYPE
                            bundle.addfile(info)
                        elif kind == "symlink":
                            info.type = tarfile.SYMTYPE
                            info.linkname = value
                            bundle.addfile(info)
                        else:
                            info.size = len(value)
                            bundle.addfile(info, io.BytesIO(value))
                    for alias in raw_aliases:
                        info = tarfile.TarInfo(alias)
                        info.size = 0
                        bundle.addfile(info, io.BytesIO(b""))
                    info = tarfile.TarInfo("manifest.json")
                    info.size = len(raw_manifest)
                    bundle.addfile(info, io.BytesIO(raw_manifest))
        return archive_path

    def test_valid_artifact_installs_only_after_compatibility_and_content_checks(self):
        archive = self._archive()
        manifest = validate_archive(archive, self.expected)
        self.assertEqual(manifest["compatibility"], self.expected)
        destination = self.root / "installed"
        installed = install(archive, destination, expected=self.expected)
        self.assertTrue(installed["installed"])
        self.assertEqual((destination / "libroot/lib/a.so").read_bytes(), b"runtime")

    def test_mismatched_compatibility_refuses_without_creating_destination(self):
        archive = self._archive()
        destination = self.root / "installed"
        incompatible = {**self.expected, "playwright_version": "1.62.0"}
        with self.assertRaises(ArtifactError):
            install(archive, destination, expected=incompatible)
        self.assertFalse(destination.exists())

    def test_producer_commit_is_required_and_well_formed(self):
        for value in (None, "", "main", "a" * 39, "G" * 40):
            with self.subTest(value=value):
                archive = self._archive(producer_commit=value)
                with self.assertRaisesRegex(ArtifactError, "producer commit"):
                    validate_archive(archive, self.expected)

    def test_compatibility_fingerprint_binds_all_artifact_production_inputs(self):
        paths = [self.root / name for name in (
            "packages", "prepare", "tool", "workflow", "browser-lock", "trust-config", "unrelated"
        )]
        for path in paths:
            path.write_text(f"initial {path.name}\n", encoding="utf-8")

        def fingerprint():
            return _input_digest(paths[0], [paths[1]], artifact_tool=paths[2],
                                 producer_workflow=paths[3], browser_lock=paths[4],
                                 trust_config=paths[5])

        baseline = fingerprint()
        paths[6].write_text("changed unrelated source\n", encoding="utf-8")
        self.assertEqual(fingerprint(), baseline)
        for path in paths[:6]:
            original = path.read_bytes()
            path.write_bytes(original + b"change\n")
            with self.subTest(input=path.name):
                self.assertNotEqual(fingerprint(), baseline)
            path.write_bytes(original)

    def test_corrupt_content_hash_refuses(self):
        archive = self._archive(payload=b"different", declared_hash=hashlib.sha256(b"runtime").hexdigest())
        with self.assertRaisesRegex(ArtifactError, "hash mismatch"):
            validate_archive(archive, self.expected)

    def test_symlink_escape_refuses(self):
        archive = self._archive(path="runtime/libroot/lib/a.so", target="../../../../etc/passwd")
        with self.assertRaisesRegex(ArtifactError, "symlink escapes"):
            validate_archive(archive, self.expected)

    def test_absolute_archive_symlink_refuses(self):
        archive = self._archive(path="runtime/libroot/lib/a.so", target="/etc/passwd")
        with self.assertRaisesRegex(ArtifactError, "unsafe symlink"):
            validate_archive(archive, self.expected)

    def test_valid_internal_symlink_is_preserved(self):
        archive = self._archive(path="runtime/libroot/lib/a.so", target="../b.so")
        self.assertEqual(validate_archive(archive, self.expected)["files"][0]["target"], "../b.so")

    def test_valid_internal_symlink_chains_and_dangling_links_remain_supported(self):
        archive = self._archive_with_entries("safe-links.tar.gz", {
            "runtime/libroot/real": ("dir", None),
            "runtime/libroot/real/libsample.so.1.0": ("file", b"runtime-library"),
            "runtime/libroot/real/libsample.so.1": ("symlink", "libsample.so.1.0"),
            "runtime/libroot/real/libsample.so": ("symlink", "libsample.so.1"),
            "runtime/libroot/alias": ("symlink", "real"),
            "runtime/libroot/dangling.so": ("symlink", "future.so.1"),
        })
        manifest = validate_archive(archive, self.expected)
        destination = self.root / "safe-installed"
        install(archive, destination, expected=self.expected)
        self.assertEqual(len(manifest["files"]), 5)
        self.assertEqual((destination / "libroot/real/libsample.so").readlink(), Path("libsample.so.1"))
        self.assertEqual((destination / "libroot/alias").readlink(), Path("real"))
        self.assertEqual((destination / "libroot/dangling.so").readlink(), Path("future.so.1"))

    def test_chained_symlink_escape_refuses_before_install_writes_outside_stage(self):
        outside = self.root / "outside"
        outside.mkdir()
        archive = self._archive_with_entries("escaping-chain.tar.gz", {
            "runtime/libroot/a": ("dir", None),
            "runtime/libroot/a/b": ("symlink", ".."),
            "runtime/libroot/z": ("symlink", "a/b/../../outside"),
        })
        destination = self.root / "installed-escape"
        with self.assertRaisesRegex(ArtifactError, "symlink chain escapes"):
            install(archive, destination, expected=self.expected)
        self.assertFalse(destination.exists())
        self.assertEqual(list(outside.iterdir()), [])

    def test_archive_member_below_symlink_ancestor_refuses(self):
        archive = self._archive_with_entries("nested-symlink.tar.gz", {
            "runtime/libroot/real": ("dir", None),
            "runtime/libroot/alias": ("symlink", "real"),
            "runtime/libroot/alias/child": ("symlink", "inside"),
        })
        with self.assertRaisesRegex(ArtifactError, "symlink ancestor"):
            validate_archive(archive, self.expected)

    def test_aliased_archive_member_path_refuses(self):
        archive = self._archive_with_entries(
            "aliased-path.tar.gz",
            {"runtime/libroot/file": ("file", b"content")},
            raw_aliases=("runtime//libroot/file",),
        )
        with self.assertRaisesRegex(ArtifactError, "ambiguous archive member path"):
            validate_archive(archive, self.expected)

    def test_symlink_cycles_refuse_with_bounded_resolution(self):
        archive = self._archive_with_entries("symlink-cycle.tar.gz", {
            "runtime/libroot/a": ("symlink", "b"),
            "runtime/libroot/b": ("symlink", "a"),
        })
        with self.assertRaisesRegex(ArtifactError, "symlink chain exceeds its expansion bound"):
            validate_archive(archive, self.expected)

    @unittest.skipUnless(shutil.which("dpkg-deb"), "dpkg-deb is required for the real package metadata regression")
    def test_real_rootless_deb_query_returns_bare_package_fields(self):
        from scripts.browser_runtime_artifact import _package_versions

        package_root = self.root / "synthetic-deb"
        control_dir = package_root / "DEBIAN"
        control_dir.mkdir(parents=True, mode=0o755)
        # dpkg-deb requires DEBIAN to be searchable even when the test runner
        # uses a restrictive umask. Keep the containing temporary directory
        # private; only the synthetic package control metadata needs these
        # package-format permissions.
        control_dir.chmod(0o755)
        control_file = control_dir / "control"
        control_file.write_text(
            "Package: palimpsest-fixture-runtime\n"
            "Version: 1.2.3-4\n"
            "Architecture: amd64\n"
            "Maintainer: Fixture <fixture@example.invalid>\n"
            "Description: synthetic rootless metadata fixture\n",
            encoding="utf-8",
        )
        control_file.chmod(0o644)
        deb_dir = self.root / "debs"
        deb_dir.mkdir()
        deb = deb_dir / "palimpsest-fixture-runtime_1.2.3-4_amd64.deb"
        try:
            subprocess.run(
                ["dpkg-deb", "--build", "--root-owner-group", str(package_root), str(deb)],
                check=True, capture_output=True, text=True, timeout=30,
            )
        except subprocess.CalledProcessError as exc:
            detail = (exc.stderr or exc.stdout or "no diagnostic").strip()[-2000:]
            self.fail(f"dpkg-deb failed to build the synthetic package: {detail}")

        queried = subprocess.run(
            ["dpkg-deb", "--show", r"--showformat=${Package}\n${Version}\n${Architecture}\n", str(deb)],
            check=True, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(queried.stdout.splitlines(), ["palimpsest-fixture-runtime", "1.2.3-4", "amd64"])
        self.assertEqual(
            _package_versions(deb_dir),
            [{"name": "palimpsest-fixture-runtime", "version": "1.2.3-4", "architecture": "amd64"}],
        )

    def test_pack_is_deterministic_and_round_trips(self):
        runtime = self.root / "runtime"
        (runtime / "libroot/usr/lib").mkdir(parents=True)
        (runtime / "libroot/usr/lib/libexample.so").write_bytes(b"library")
        (runtime / "libroot/usr/lib/libexample-current.so").symlink_to(
            "/usr/lib/libexample.so"
        )
        (runtime / "libroot/usr/lib/libexample-dot.so").symlink_to(
            "./libexample.so"
        )
        (runtime / "libroot/usr/share/fonts").mkdir(parents=True)
        (runtime / "libroot/usr/share/fonts/fixture.ttf").write_bytes(b"font")
        (runtime / "libroot/usr/lib/fonts-link").symlink_to(
            "/usr/share/fonts", target_is_directory=True
        )
        fonts_dir = runtime / "libroot/usr/share/fonts/truetype/fixture"
        fonts_dir.mkdir(parents=True)
        fc_match = shutil.which("fc-match")
        host_font = None
        if fc_match:
            host_env = os.environ.copy()
            host_env.pop("FONTCONFIG_FILE", None)
            candidate = subprocess.run(
                [fc_match, "-f", "%{file}", "Liberation Sans"],
                env=host_env, check=True, capture_output=True, text=True,
            ).stdout
            if Path(candidate).is_file():
                host_font = Path(candidate)
        bundled_font = fonts_dir / "LiberationSans-Regular.ttf"
        if host_font:
            shutil.copyfile(host_font, bundled_font)
        else:
            bundled_font.write_bytes(b"synthetic fixture font placeholder")
        (runtime / "fonts.conf").write_text(
            "<?xml version=\"1.0\"?>\n"
            "<!DOCTYPE fontconfig SYSTEM \"urn:fontconfig:fonts.dtd\">\n"
            "<fontconfig>"
            "<include ignore_missing=\"yes\">/etc/fonts/fonts.conf</include>"
            "<reset-dirs/>"
            f"<dir>{runtime}/libroot/usr/share/fonts</dir>"
            f"<cachedir>{self.root}/font-cache</cachedir>"
            "</fontconfig>\n", encoding="utf-8")
        debs = runtime / "archives"
        debs.mkdir()
        package_list = Path(__file__).resolve().parents[1] / "scripts/browser-runtime-packages.txt"
        for name in package_list.read_text(encoding="utf-8").splitlines():
            if name.strip() and not name.lstrip().startswith("#"):
                (debs / f"{name.strip()}_1.0_amd64.deb").touch()
        fake_bin = self.root / "bin"
        fake_bin.mkdir()
        fake_dpkg = fake_bin / "dpkg-deb"
        fake_dpkg.write_text(
            "#!/bin/sh\n"
            "deb=''\n"
            "for arg in \"$@\"; do case \"$arg\" in *.deb) deb=\"$arg\";; esac; done\n"
            "name=$(basename \"$deb\" | cut -d_ -f1)\n"
            "printf '%s\\n1.0\\namd64\\n' \"$name\"\n",
            encoding="utf-8")
        fake_dpkg.chmod(0o755)
        lock = self.root / "package-lock.json"
        lock.write_text('{"packages":{"node_modules/playwright":{"version":"1.63.0"}}}', encoding="utf-8")
        os_release = self.root / "os-release"
        os_release.write_text('ID=ubuntu\nVERSION_CODENAME=noble\n', encoding="utf-8")
        source = Path(__file__).resolve().parents[1] / "scripts/prepare-browser-libs.sh"
        output1 = self.root / "one.tar.gz"
        output2 = self.root / "two.tar.gz"
        env = {**os.environ, "PATH": f"{fake_bin}:{os.environ['PATH']}", "GITHUB_SHA": "b" * 40}
        for output in (output1, output2):
            subprocess.run([
                sys.executable,
                str(Path(__file__).resolve().parents[1] / "scripts/browser_runtime_artifact.py"),
                "pack", "--runtime-root", str(runtime), "--debs", str(debs), "--output", str(output),
                "--package-list", str(package_list), "--source-script", str(source),
                "--browser-lock", str(lock), "--os-release", str(os_release), "--architecture", "amd64",
            ], cwd=Path(__file__).resolve().parents[1], env=env, check=True, capture_output=True, text=True)
        self.assertEqual(output1.read_bytes(), output2.read_bytes())
        expected = {
            "os_id": "ubuntu", "version_codename": "noble", "architecture": "amd64",
            "playwright_version": "1.63.0",
            "input_sha256": __import__("scripts.browser_runtime_artifact", fromlist=["_input_digest"])
            ._input_digest(package_list, [source], browser_lock=lock),
        }
        destination = self.root / "installed"
        install(output1, destination, expected=expected)
        self.assertEqual((destination / "libroot/usr/lib/libexample.so").read_bytes(), b"library")
        file_link = destination / "libroot/usr/lib/libexample-current.so"
        dot_file_link = destination / "libroot/usr/lib/libexample-dot.so"
        directory_link = destination / "libroot/usr/lib/fonts-link"
        self.assertEqual(os.readlink(file_link), "libexample.so")
        self.assertEqual(os.readlink(dot_file_link), "./libexample.so")
        self.assertEqual(os.readlink(directory_link), "../share/fonts")
        self.assertEqual(file_link.resolve(strict=True), destination / "libroot/usr/lib/libexample.so")
        self.assertEqual(dot_file_link.resolve(strict=True), destination / "libroot/usr/lib/libexample.so")
        self.assertEqual(directory_link.resolve(strict=True), destination / "libroot/usr/share/fonts")
        installed_fonts = (destination / "fonts.conf").read_text(encoding="utf-8")
        self.assertIn(str(destination), installed_fonts)
        self.assertIn("<reset-dirs/>", installed_fonts)
        self.assertIn(f"<dir>{destination}/libroot/usr/share/fonts</dir>", installed_fonts)
        if host_font:
            selected = subprocess.run(
                [fc_match, "-f", "%{file}", "Liberation Sans"],
                env={**os.environ, "FONTCONFIG_FILE": str(destination / "fonts.conf")},
                check=True, capture_output=True, text=True,
            ).stdout
            expected_font = (
                destination
                / "libroot/usr/share/fonts/truetype/fixture/LiberationSans-Regular.ttf"
            )
            self.assertEqual(selected, str(expected_font))
            self.assertNotEqual(selected, str(host_font))


    def _operator_signing_fixture(self):
        from scripts.browser_runtime_artifact import _sha256

        private_key = self.root / "test-ed25519-private.pem"
        public_key = self.root / "test-ed25519-public.pem"
        subprocess.run(
            ["openssl", "genpkey", "-algorithm", "ED25519", "-out", str(private_key)],
            check=True,
            capture_output=True,
        )
        private_key.chmod(0o600)
        subprocess.run(
            [
                "openssl",
                "pkey",
                "-in",
                str(private_key),
                "-pubout",
                "-out",
                str(public_key),
            ],
            check=True,
            capture_output=True,
        )
        public_pem = public_key.read_text(encoding="ascii").strip()
        trust = self.root / "trust.json"
        trust.write_text(
            json.dumps(
                {
                    "format": "palimpsest-browser-runtime-trust-v1",
                    "mode": "operator-key",
                    "active_key": {
                        "key_id": _sha256(public_pem.encode()),
                        "public_key_pem": public_pem,
                    },
                    "revoked_key_ids": [],
                }
            ),
            encoding="utf-8",
        )
        archive = self._archive(producer_commit="a" * 40)
        envelope = self.root / "browser-runtime.envelope.json"
        signature = self.root / "browser-runtime.sig"
        metadata = {
            "id": 321,
            "run_attempt": 2,
            "head_sha": "a" * 40,
            "head_branch": "main",
            "path": ".github/workflows/browser-runtime.yml",
            "event": "push",
            "status": "completed",
            "conclusion": "success",
            "repository": {"full_name": "example-org/example-repo"},
        }
        metadata_path = self.root / "run.json"
        metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
        context = {
            "GITHUB_SHA": "a" * 40,
            "GITHUB_REPOSITORY": "example-org/example-repo",
            "GITHUB_WORKFLOW_REF": "example-org/example-repo/.github/workflows/browser-runtime.yml@refs/heads/main",
            "GITHUB_RUN_ID": "321",
            "GITHUB_RUN_ATTEMPT": "2",
            "GITHUB_REF": "refs/heads/main",
            "GITHUB_EVENT_NAME": "push",
        }
        return (
            private_key,
            public_key,
            trust,
            archive,
            envelope,
            signature,
            metadata,
            metadata_path,
            context,
        )

    def test_operator_signature_binds_archive_manifest_and_successful_main_run(self):
        from scripts.browser_runtime_artifact import sign_archive, verify_signed_archive

        (
            private,
            _public,
            trust,
            archive,
            envelope,
            signature,
            metadata,
            metadata_path,
            context,
        ) = self._operator_signing_fixture()
        with patch.dict(os.environ, context):
            signed = sign_archive(
                archive,
                envelope,
                signature,
                expected=self.expected,
                trust_config=trust,
                private_key=private,
            )
        self.assertEqual(signed["run_id"], metadata["id"])
        self.assertEqual(signed["producer_commit"], metadata["head_sha"])
        verified = verify_signed_archive(
            archive,
            envelope,
            signature,
            expected=self.expected,
            trust_config=trust,
            run_metadata_path=metadata_path,
            repository="example-org/example-repo",
        )
        self.assertEqual(verified["producer_commit"], "a" * 40)

    def test_bad_operator_signature_is_rejected_before_archive_access(self):
        from scripts.browser_runtime_artifact import sign_archive, verify_signed_archive

        (
            private,
            _public,
            trust,
            archive,
            envelope,
            signature,
            _metadata,
            metadata_path,
            context,
        ) = self._operator_signing_fixture()
        with patch.dict(os.environ, context):
            sign_archive(
                archive,
                envelope,
                signature,
                expected=self.expected,
                trust_config=trust,
                private_key=private,
            )
        signature.write_bytes(b"x" * 64)
        with (
            patch("scripts.browser_runtime_artifact._check_archive_file") as archive_check,
            self.assertRaisesRegex(ArtifactError, "signature operation failed"),
        ):
            verify_signed_archive(
                archive,
                envelope,
                signature,
                expected=self.expected,
                trust_config=trust,
                run_metadata_path=metadata_path,
                repository="example-org/example-repo",
            )
        archive_check.assert_not_called()

    def test_oversized_trusted_metadata_and_tar_extended_header_refuse_early(self):
        from scripts.browser_runtime_artifact import _load_run_metadata

        oversized_metadata = self.root / "oversized-run.json"
        oversized_metadata.write_bytes(b" " * (64 * 1024 + 1))
        with self.assertRaisesRegex(ArtifactError, "evidence file is unsafe or oversized"):
            _load_run_metadata(oversized_metadata, "example-org/example-repo", 1)

        archive = self.root / "oversized-pax.tar.gz"
        pax_header = tarfile.TarInfo("PaxHeaders/oversized")
        pax_header.type = tarfile.XHDTYPE
        pax_header.size = _MAX_EXTENDED_HEADER + 1
        with gzip.open(archive, "wb") as compressed:
            compressed.write(pax_header.tobuf(tarfile.PAX_FORMAT))
        with self.assertRaisesRegex(ArtifactError, "extended header exceeds size bound"):
            validate_archive(archive, self.expected)

    def test_oversized_operator_envelope_refuses_before_archive_access(self):
        from scripts.browser_runtime_artifact import verify_signed_archive

        (
            _private,
            _public,
            trust,
            archive,
            envelope,
            signature,
            _metadata,
            metadata_path,
            _context,
        ) = self._operator_signing_fixture()
        envelope.write_bytes(b" " * (16 * 1024 + 1))
        signature.write_bytes(b"x" * 64)
        with (
            patch("scripts.browser_runtime_artifact._check_archive_file") as archive_check,
            self.assertRaisesRegex(ArtifactError, "evidence file is unsafe or oversized"),
        ):
            verify_signed_archive(
                archive,
                envelope,
                signature,
                expected=self.expected,
                trust_config=trust,
                run_metadata_path=metadata_path,
                repository="example-org/example-repo",
            )
        archive_check.assert_not_called()

    def test_total_decompressed_tar_stream_is_capped(self):
        archive = self._archive()
        with patch("scripts.browser_runtime_artifact._MAX_TAR_STREAM", 100):
            with self.assertRaisesRegex(ArtifactError, "decompressed stream exceeds"):
                validate_archive(archive, self.expected)

    def test_operator_signature_rejects_tampered_archive_envelope_and_signature(self):
        from scripts.browser_runtime_artifact import (
            ArtifactError,
            sign_archive,
            verify_signed_archive,
        )

        (
            private,
            _public,
            trust,
            archive,
            envelope,
            signature,
            _metadata,
            metadata_path,
            context,
        ) = self._operator_signing_fixture()
        with patch.dict(os.environ, context):
            sign_archive(
                archive,
                envelope,
                signature,
                expected=self.expected,
                trust_config=trust,
                private_key=private,
            )
        original = archive.read_bytes()
        archive.write_bytes(original + b"tamper")
        with self.assertRaisesRegex(ArtifactError, "archive hash"):
            verify_signed_archive(
                archive,
                envelope,
                signature,
                expected=self.expected,
                trust_config=trust,
                run_metadata_path=metadata_path,
                repository="example-org/example-repo",
            )
        archive.write_bytes(original)
        envelope_data = json.loads(envelope.read_text(encoding="ascii"))
        envelope_data["run_attempt"] += 1
        envelope.write_text(
            json.dumps(envelope_data, sort_keys=True, separators=(",", ":")) + "\n",
            encoding="ascii",
        )
        changed_metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        changed_metadata["run_attempt"] += 1
        metadata_path.write_text(json.dumps(changed_metadata), encoding="utf-8")
        with self.assertRaisesRegex(ArtifactError, "signature operation failed"):
            verify_signed_archive(
                archive,
                envelope,
                signature,
                expected=self.expected,
                trust_config=trust,
                run_metadata_path=metadata_path,
                repository="example-org/example-repo",
            )
        envelope.write_bytes(
            json.dumps(
                json.loads(envelope.read_text(encoding="ascii")),
                sort_keys=True,
                separators=(",", ":"),
            ).encode("ascii")
            + b"\n"
        )
        signature.write_bytes(b"x" * 64)
        with self.assertRaisesRegex(ArtifactError, "signature operation failed"):
            verify_signed_archive(
                archive,
                envelope,
                signature,
                expected=self.expected,
                trust_config=trust,
                run_metadata_path=metadata_path,
                repository="example-org/example-repo",
            )

    def test_operator_signature_rejects_wrong_run_identity_and_revoked_key(self):
        from scripts.browser_runtime_artifact import (
            ArtifactError,
            sign_archive,
            verify_signed_archive,
        )

        (
            private,
            _public,
            trust,
            archive,
            envelope,
            signature,
            metadata,
            metadata_path,
            context,
        ) = self._operator_signing_fixture()
        with patch.dict(os.environ, context):
            sign_archive(
                archive,
                envelope,
                signature,
                expected=self.expected,
                trust_config=trust,
                private_key=private,
            )
        for field, value in (
            ("head_sha", "b" * 40),
            ("head_branch", "other"),
            ("path", ".github/workflows/untrusted.yml@refs/heads/main"),
            ("path", ".github/workflows/browser-runtime.yml@refs/tags/main"),
            ("status", "in_progress"),
            ("conclusion", "failure"),
            ("event", "pull_request"),
            ("run_attempt", 3),
            ("id", 999),
            ("repository", {"full_name": "another/repository"}),
        ):
            with self.subTest(field=field):
                changed = dict(metadata)
                changed[field] = value
                metadata_path.write_text(json.dumps(changed), encoding="utf-8")
                with self.assertRaises(ArtifactError):
                    verify_signed_archive(
                        archive,
                        envelope,
                        signature,
                        expected=self.expected,
                        trust_config=trust,
                        run_metadata_path=metadata_path,
                        repository="example-org/example-repo",
                    )
        revoked = json.loads(trust.read_text(encoding="utf-8"))
        revoked["revoked_key_ids"] = [revoked["active_key"]["key_id"]]
        trust.write_text(json.dumps(revoked), encoding="utf-8")
        with self.assertRaisesRegex(ArtifactError, "revoked"):
            verify_signed_archive(
                archive,
                envelope,
                signature,
                expected=self.expected,
                trust_config=trust,
                run_metadata_path=metadata_path,
                repository="example-org/example-repo",
            )

    def test_operator_signing_requires_explicit_mode_and_private_key_match(self):
        from scripts.browser_runtime_artifact import (
            ArtifactError,
            _load_trust_config,
            sign_archive,
        )

        (
            private,
            _public,
            trust,
            archive,
            envelope,
            signature,
            _metadata,
            _metadata_path,
            context,
        ) = self._operator_signing_fixture()
        native = self.root / "native-trust.json"
        native.write_text(
            json.dumps(
                {
                    "format": "palimpsest-browser-runtime-trust-v1",
                    "mode": "native",
                    "active_key": None,
                    "revoked_key_ids": [],
                }
            ),
            encoding="utf-8",
        )
        with (
            patch.dict(os.environ, context),
            self.assertRaisesRegex(ArtifactError, "not explicitly selected"),
        ):
            sign_archive(
                archive,
                envelope,
                signature,
                expected=self.expected,
                trust_config=native,
                private_key=private,
            )
        wrong_key = self.root / "wrong-ed25519.pem"
        subprocess.run(
            ["openssl", "genpkey", "-algorithm", "ED25519", "-out", str(wrong_key)],
            check=True,
            capture_output=True,
        )
        wrong_key.chmod(0o600)
        with (
            patch.dict(os.environ, context),
            self.assertRaisesRegex(ArtifactError, "does not match"),
        ):
            sign_archive(
                archive,
                envelope,
                signature,
                expected=self.expected,
                trust_config=trust,
                private_key=wrong_key,
            )
        rsa_private = self.root / "wrong-rsa.pem"
        rsa_public = self.root / "wrong-rsa-public.pem"
        subprocess.run(
            [
                "openssl",
                "genpkey",
                "-algorithm",
                "RSA",
                "-pkeyopt",
                "rsa_keygen_bits:2048",
                "-out",
                str(rsa_private),
            ],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["openssl", "pkey", "-in", str(rsa_private), "-pubout", "-out", str(rsa_public)],
            check=True,
            capture_output=True,
        )
        rsa_pem = rsa_public.read_text(encoding="ascii").strip()
        invalid_algorithm = json.loads(trust.read_text(encoding="utf-8"))
        invalid_algorithm["active_key"] = {
            "key_id": _sha256(rsa_pem.encode()),
            "public_key_pem": rsa_pem,
        }
        trust.write_text(json.dumps(invalid_algorithm), encoding="utf-8")
        with self.assertRaisesRegex(ArtifactError, "must be an Ed25519"):
            _load_trust_config(trust)


if __name__ == "__main__":
    unittest.main()
