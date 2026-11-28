from __future__ import annotations

import hashlib
import io
import os
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BOOTSTRAP = ROOT / "scripts/bootstrap-github-cli.sh"


class GitHubCliBootstrapTests(unittest.TestCase):
    def _path_with_tools(self, directory: Path, names: tuple[str, ...]) -> str:
        for name in names:
            source = shutil.which(name)
            if source:
                (directory / name).symlink_to(source)
        return str(directory)

    def _run_bootstrap(self, *, uname: str = "x86_64", curl_status: int = 0,
                       cache: bytes | None = None) -> tuple[subprocess.CompletedProcess[str], Path, list[str]]:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            runner_temp = root / "runner"
            runner_temp.mkdir()
            tools = root / "bin"
            tools.mkdir()
            path = self._path_with_tools(
                tools, ("id", "mkdir", "rm", "chmod", "mktemp", "sha256sum", "cut", "python3")
            )
            (tools / "uname").write_text(f"#!/bin/sh\nprintf '%s\\n' '{uname}'\n")
            (tools / "uname").chmod(0o700)
            curl_log = root / "curl.log"
            (tools / "curl").write_text(
                "#!/bin/sh\n"
                f"printf '%s\\n' \"$*\" >> '{curl_log}'\n"
                f"out=''\nwhile [ $# -gt 0 ]; do if [ \"$1\" = --output ]; then shift; out=$1; fi; shift; done\n"
                f"[ -z \"$out\" ] || printf 'corrupt archive' > \"$out\"\nexit {curl_status}\n"
            )
            (tools / "curl").chmod(0o700)
            cache_dir = runner_temp / "palimpsest-gh-cli-cache-v2.103.3-amd64"
            if cache is not None:
                cache_dir.mkdir()
                (cache_dir / "gh_2.103.3_linux_amd64.tar.gz").write_bytes(cache)
            env = os.environ | {"PATH": path, "RUNNER_TEMP": str(runner_temp)}
            result = subprocess.run(
                ["/bin/bash", str(BOOTSTRAP)], text=True, capture_output=True,
                env=env, check=False, timeout=10,
            )
            calls = curl_log.read_text().splitlines() if curl_log.exists() else []
            # Copy only the evidence needed by assertions before the temp tree is removed.
            return result, Path(result.stdout.strip()) if result.stdout.strip() else Path(), calls

    def _run_extraction_fixture(
        self, member_count: int
    ) -> tuple[subprocess.CompletedProcess[str], str | None, bool, bool]:
        if os.geteuid() == 0:
            self.skipTest("the bootstrap intentionally refuses to run as root")
        archive_io = io.BytesIO()
        expected_member = "gh_2.103.3_linux_amd64/bin/gh"
        gh_script = b"#!/bin/sh\nprintf 'gh version 2.103.3 (fixture)\\n'\n"
        with tarfile.open(fileobj=archive_io, mode="w:gz", format=tarfile.PAX_FORMAT) as bundle:
            for index in range(member_count):
                name = expected_member if index == 0 else f"fixture/member-{index:04d}"
                payload = gh_script if index == 0 else b""
                info = tarfile.TarInfo(name)
                info.mode = 0o755 if index == 0 else 0o644
                info.size = len(payload)
                bundle.addfile(info, io.BytesIO(payload))
        archive = archive_io.getvalue()
        archive_sha = hashlib.sha256(archive).hexdigest()

        with tempfile.TemporaryDirectory(prefix="gh-cli-extraction-fixture-") as temporary:
            root = Path(temporary)
            runner_temp = root / "runner"
            cache_dir = runner_temp / "palimpsest-gh-cli-cache-v2.103.3-amd64"
            cache_dir.mkdir(parents=True)
            (cache_dir / "gh_2.103.3_linux_amd64.tar.gz").write_bytes(archive)
            tools = root / "bin"
            tools.mkdir()
            self._path_with_tools(
                tools, ("id", "mkdir", "rm", "chmod", "mktemp", "sha256sum", "cut", "python3")
            )
            curl_marker = root / "curl-called"
            curl = tools / "curl"
            curl.write_text(f"#!/bin/sh\nprintf called > '{curl_marker}'\nexit 97\n", encoding="utf-8")
            curl.chmod(0o700)
            uname = tools / "uname"
            uname.write_text("#!/bin/sh\nprintf 'x86_64\\n'\n", encoding="utf-8")
            uname.chmod(0o700)

            # Keep production checksum verification intact while substituting a
            # deterministic local archive digest in this isolated script copy.
            script = root / "bootstrap-github-cli.sh"
            source = BOOTSTRAP.read_text(encoding="utf-8")
            pinned_digest = "4c806978ffce1cec70853302a56d70ac6da4f19bae7adca4e1a8ab00633dd91d"
            self.assertEqual(source.count(pinned_digest), 1)
            script.write_text(source.replace(pinned_digest, archive_sha), encoding="utf-8")
            env = os.environ | {"PATH": str(tools), "RUNNER_TEMP": str(runner_temp)}
            result = subprocess.run(
                ["/bin/bash", str(script)], text=True, capture_output=True,
                env=env, check=False, timeout=15,
            )
            executable = cache_dir / "gh"
            if curl_marker.exists():
                self.fail("valid cached extraction fixture unexpectedly attempted a download")
            version_output = None
            output_path_matches = False
            executable_exists = executable.is_file()
            if result.returncode == 0:
                executable_exists = executable.is_file()
                output_path_matches = Path(result.stdout.strip()) == executable and executable_exists
                version = subprocess.run(
                    [str(executable), "version"], text=True, capture_output=True,
                    check=False, timeout=5,
                )
                if version.returncode == 0:
                    version_output = version.stdout.strip()
            return result, version_output, output_path_matches, executable_exists

    def test_corrupt_exact_cache_is_replaced_and_bad_download_refused(self):
        result, _, calls = self._run_bootstrap(cache=b"stale/corrupt cached data")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("checksum mismatch", result.stderr)
        self.assertEqual(len(calls), 1, "corrupt cache should be discarded and fetched once")
        self.assertIn("github.com/cli/cli/releases/download/v2.103.3/gh_2.103.3_linux_amd64.tar.gz", calls[0])

    def test_failed_download_is_a_clean_fallback_condition(self):
        result, _, calls = self._run_bootstrap(curl_status=7)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("download failed", result.stderr)
        self.assertEqual(len(calls), 1)

    def test_unsupported_architecture_refuses_before_network(self):
        result, _, calls = self._run_bootstrap(uname="riscv64")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("unsupported GitHub CLI bootstrap architecture", result.stderr)
        self.assertEqual(calls, [])

    def test_consumer_bootstraps_missing_gh_then_keeps_signed_apt_fallback(self):
        # Isolated script fixture: no real download, GitHub API access, or apt action.
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            repo = root / "repo"
            scripts = repo / "scripts"
            scripts.mkdir(parents=True)
            shutil.copy(ROOT / "scripts/use-browser-runtime-artifact.sh", scripts)
            (scripts / "bootstrap-github-cli.sh").write_text(
                "#!/bin/sh\nprintf 'bootstrap-called\\n' > \"$RUNNER_TEMP/bootstrap.log\"\nexit 1\n"
            )
            (scripts / "prepare-browser-libs.sh").write_text(
                "#!/bin/sh\nprintf 'signed-apt-fallback-called\\n'\n"
            )
            tools = root / "bin"
            tools.mkdir()
            path = self._path_with_tools(tools, ("bash", "date", "dirname", "mktemp", "rm", "sed", "sort", "head"))
            env = os.environ | {
                "PATH": path,
                "RUNNER_TEMP": str(root),
                "GITHUB_REPOSITORY": "example-org/example-repo",
            }
            result = subprocess.run(
                ["/bin/bash", str(scripts / "use-browser-runtime-artifact.sh")],
                text=True, capture_output=True, env=env, check=False, timeout=10,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual((root / "bootstrap.log").read_text().strip(), "bootstrap-called")
            self.assertIn("signed-apt-fallback-called", result.stdout)
            self.assertIn("source=signed-apt-fallback", result.stdout)

    def test_unverified_operator_signature_uses_signed_apt_fallback(self):
        # An operator-key signature failure must never reach the installer.
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            repo = root / "repo"
            scripts = repo / "scripts"
            scripts.mkdir(parents=True)
            shutil.copy(ROOT / "scripts/use-browser-runtime-artifact.sh", scripts)
            (scripts / "browser-runtime-trust.json").write_text(
                '{"format":"palimpsest-browser-runtime-trust-v1",'
                '"mode":"operator-key","active_key":{"key_id":"x",'
                '"public_key_pem":"test"},"revoked_key_ids":[]}\n',
                encoding="utf-8",
            )
            (scripts / "bootstrap-github-cli.sh").write_text("#!/bin/sh\nexit 1\n")
            (scripts / "prepare-browser-libs.sh").write_text(
                "#!/bin/sh\nprintf 'signed-apt-fallback-called\\n'\n"
            )
            fake_artifact_tool = scripts / "browser_runtime_artifact.py"
            fake_artifact_tool.write_text("# consumed by python shim\n", encoding="utf-8")
            tools = root / "bin"
            tools.mkdir()
            self._path_with_tools(
                tools,
                ("bash", "date", "dirname", "mktemp", "rm", "sed", "sort", "head", "python3"),
            )
            real_python = shutil.which("python3")
            self.assertIsNotNone(real_python)
            (tools / "python").write_text(
                "#!/bin/sh\n"
                "case \"$1\" in\n"
                "  */browser_runtime_artifact.py)\n"
                "    command=$2\n"
                "    case \"$command\" in\n"
                "      trust-mode) printf '{\"mode\":\"operator-key\"}\\n' ;;\n"
                "      verify) printf '{\"producer_commit\":\"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\"}\\n' ;;\n"
                "      verify-signature) exit 2 ;;\n"
                "      install) printf 'installer must not run\\n' >&2; exit 9 ;;\n"
                "    esac\n"
                "    ;;\n"
                f"  *) exec '{real_python}' \"$@\" ;;\n"
                "esac\n"
            )
            (tools / "python").chmod(0o700)
            (tools / "gh").write_text(
                "#!/bin/sh\n"
                "if [ \"$1 $2\" = 'run list' ]; then printf '42\\n'; exit 0; fi\n"
                "if [ \"$1 $2\" = 'run download' ]; then\n"
                "  while [ $# -gt 0 ]; do if [ \"$1\" = '--dir' ]; then shift; dest=$1; fi; shift; done\n"
                "  printf 'archive' > \"$dest/browser-runtime.tar.gz\"; exit 0;\n"
                "fi\n"
                "if [ \"$1\" = 'api' ]; then printf '{}\\n'; exit 0; fi\n"
                "exit 1\n"
            )
            (tools / "gh").chmod(0o700)
            (scripts / "bootstrap-github-cli.sh").chmod(0o700)
            env = os.environ | {
                "PATH": str(tools),
                "RUNNER_TEMP": str(root),
                "GITHUB_REPOSITORY": "example-org/example-repo",
            }
            result = subprocess.run(
                ["/bin/bash", str(scripts / "use-browser-runtime-artifact.sh")],
                text=True,
                capture_output=True,
                env=env,
                check=False,
                timeout=10,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("signed-apt-fallback-called", result.stdout)
            self.assertIn("source=signed-apt-fallback", result.stdout)
            self.assertNotIn("installer must not run", result.stderr)

    def test_native_run_attestation_precedes_archive_parser_and_install(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            repo = root / "repo"
            scripts = repo / "scripts"
            scripts.mkdir(parents=True)
            shutil.copy(ROOT / "scripts/use-browser-runtime-artifact.sh", scripts)
            (scripts / "browser-runtime-trust.json").write_text(
                '{"format":"palimpsest-browser-runtime-trust-v1",'
                '"mode":"native","active_key":null,"revoked_key_ids":[]}\n',
                encoding="utf-8",
            )
            (scripts / "browser_runtime_artifact.py").write_text("# consumed by python shim\n")
            (scripts / "bootstrap-github-cli.sh").write_text("#!/bin/sh\nexit 1\n")
            (scripts / "prepare-browser-libs.sh").write_text("#!/bin/sh\nexit 8\n")
            tools = root / "bin"
            tools.mkdir()
            self._path_with_tools(
                tools,
                ("date", "dirname", "mktemp", "rm", "sed", "sort", "head", "python3"),
            )
            real_python = shutil.which("python3")
            order_log = root / "order.log"
            (tools / "python").write_text(
                "#!/bin/sh\n"
                "case \"$1\" in\n"
                "  */browser_runtime_artifact.py)\n"
                "    case \"$2\" in\n"
                "      trust-mode) printf '{\"mode\":\"native\"}\\n' ;;\n"
                f"      verify-run) printf 'run\\n' >> '{order_log}'; printf '{{\"head_sha\":\"{'a' * 40}\"}}\\n' ;;\n"
                f"      verify) printf 'verify\\n' >> '{order_log}' ;;\n"
                f"      install) printf 'install\\n' >> '{order_log}' ;;\n"
                "    esac\n"
                "    ;;\n"
                f"  *) exec '{real_python}' \"$@\" ;;\n"
                "esac\n",
                encoding="utf-8",
            )
            (tools / "python").chmod(0o700)
            (tools / "gh").write_text(
                "#!/bin/sh\n"
                "if [ \"$1\" = version ]; then printf 'gh version 2.103.3\\n'; exit 0; fi\n"
                "if [ \"$1 $2\" = 'run list' ]; then printf '42\\n'; exit 0; fi\n"
                "if [ \"$1 $2\" = 'run download' ]; then\n"
                f"  printf 'download\\n' >> '{order_log}'\n"
                "  while [ $# -gt 0 ]; do if [ \"$1\" = '--dir' ]; then shift; dest=$1; fi; shift; done\n"
                "  printf 'archive' > \"$dest/browser-runtime.tar.gz\"; exit 0;\n"
                "fi\n"
                f"if [ \"$1\" = api ]; then printf 'api\\n' >> '{order_log}'; printf '{{}}\\n'; exit 0; fi\n"
                f"if [ \"$1 $2\" = 'attestation verify' ]; then printf 'attest\\n' >> '{order_log}'; exit 0; fi\n"
                "exit 1\n"
            )
            (tools / "gh").chmod(0o700)
            (scripts / "bootstrap-github-cli.sh").chmod(0o700)
            env = os.environ | {
                "PATH": str(tools),
                "RUNNER_TEMP": str(root),
                "GITHUB_REPOSITORY": "example-org/example-repo",
                "GITHUB_ENV": str(root / "github.env"),
                "ORDER_LOG": str(order_log),
            }
            result = subprocess.run(
                ["/bin/bash", str(scripts / "use-browser-runtime-artifact.sh")],
                text=True,
                capture_output=True,
                env=env,
                check=False,
                timeout=10,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                order_log.read_text().splitlines(),
                ["api", "run", "download", "attest", "verify", "install"],
            )
            self.assertIn("source=verified-artifact", result.stdout)

    def test_bootstrap_is_job_local_and_pinned_to_official_release_assets(self):
        source = BOOTSTRAP.read_text(encoding="utf-8")
        self.assertIn("https://api.github.com/repos/cli/cli/releases/tags/v2.103.3", source)
        self.assertIn("4c806978ffce1cec70853302a56d70ac6da4f19bae7adca4e1a8ab00633dd91d", source)
        self.assertIn("ee32df2323c8847f5fac6cb6b4b69ca75828e9329a8f22f677021f7b3306ce63", source)
        self.assertLess(source.index("sha256sum"), source.index("python3 - \"$archive\""))
        self.assertIn("RUNNER_TEMP", source)
        self.assertNotIn("sudo", source)
        self.assertNotIn("HOME", source)

    def test_238_member_archive_extracts_expected_binary_offline(self):
        result, version, output_path_matches, executable_exists = self._run_extraction_fixture(238)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(executable_exists)
        self.assertTrue(output_path_matches)
        self.assertEqual(version, "gh version 2.103.3 (fixture)")

    def test_513_member_archive_refuses_before_writing_binary(self):
        result, version, output_path_matches, executable_exists = self._run_extraction_fixture(513)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("archive exceeds extraction limits", result.stderr)
        self.assertIsNone(version)
        self.assertFalse(output_path_matches)
        self.assertFalse(executable_exists)


if __name__ == "__main__":
    unittest.main()
