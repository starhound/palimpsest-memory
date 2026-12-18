"""Offline guard tests: pinned bootstraps must not misstate or drop the install profile.

The reviewed pin (get.sh / docs/site/install.ps1) may name a source that predates the
full/minimal profile contract. These tests run the real get.sh against synthetic
archives (fake curl, stub install.sh; no network, venv or pip) and test the real
PowerShell profile probe against the same archives. Real PowerShell runs only if installed.
"""
import hashlib
import io
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GET_SH = ROOT / "get.sh"
PS1 = ROOT / "docs/site/install.ps1"
PWSH = shutil.which("pwsh") or shutil.which("powershell")
REVISION = re.search(r"^\s*revision=(\w+)$", GET_SH.read_text(), re.M).group(1)
DIGEST = re.search(r"^\s*digest=(\w+)$", GET_SH.read_text(), re.M).group(1)
STUB = "#!/usr/bin/env bash\n{marker}\nprintf 'RAN %s\\n' \"$*\" >> \"$PAL_LOG\"\n"
LEGACY_PYPROJECT = '[project.optional-dependencies]\nmcp = ["mcp"]\nall = ["mcp"]\n'
AWARE_PYPROJECT = LEGACY_PYPROJECT + "minimal = []\n"


def build_archive(path: Path, pyproject: str, aware: bool, revision: str = REVISION) -> str:
    install = STUB.format(marker="# palimpsest-install-profile" if aware else "# legacy")
    with tarfile.open(path, "w:gz") as tar:
        for name, text in (("pyproject.toml", pyproject), ("install.sh", install)):
            data = text.encode()
            info = tarfile.TarInfo(f"palimpsest-memory-{revision}/{name}")
            info.size = len(data)
            info.mode = 0o755
            tar.addfile(info, io.BytesIO(data))
    return hashlib.sha256(path.read_bytes()).hexdigest()


class PinTests(unittest.TestCase):
    def test_bootstraps_use_the_same_exact_reviewed_pin(self):
        self.assertEqual(GET_SH.read_bytes(), (ROOT / 'docs/site/install.sh').read_bytes())
        self.assertEqual(REVISION, "6ce251cb58d90b2e27886886c73570860529ab83")
        self.assertEqual(DIGEST, "faed68653889882142f4be0706c5f44987a31f0e3a1180ab8f437ddd58fef700")
        ps = PS1.read_text()
        self.assertEqual(re.findall(r"^\$revision\s*=\s*'(\w+)'\s*$", ps, re.M), [REVISION])
        self.assertEqual(re.findall(r"^\$digest\s*=\s*'(\w+)'\s*$", ps, re.M), [DIGEST])


class GetShGuardTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="pal-bootstrap-")
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.log = self.tmp / "calls.log"
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        (bin_dir / "curl").write_text(
            '#!/usr/bin/env bash\nwhile [[ $# -gt 0 ]]; do [[ $1 == -o ]] && out=$2; shift; done\n'
            'cp "$PAL_ARCHIVE" "$out"\n')
        (bin_dir / "curl").chmod(0o755)
        self.bin = bin_dir

    def run_get(self, *, aware: bool, args=(), **env):
        archive = self.tmp / "source.tar.gz"
        digest = build_archive(archive, AWARE_PYPROJECT if aware else LEGACY_PYPROJECT, aware)
        script = self.tmp / "get.sh"
        # Same script text; only the digest is swapped for the synthetic archive's.
        script.write_text(GET_SH.read_text().replace(DIGEST, digest))
        environ = {k: v for k, v in os.environ.items() if not k.startswith("PALIMPSEST_")}
        environ.update(PATH=f"{self.bin}:{environ['PATH']}", PAL_ARCHIVE=str(archive),
                       PAL_LOG=str(self.log), TMPDIR=str(self.tmp), PYTHON=sys.executable, **env)
        return subprocess.run(["bash", str(script), *args], env=environ, text=True, capture_output=True,
                              timeout=60, stdin=subprocess.DEVNULL)

    def ran(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def test_legacy_minimal_flag_is_refused_not_dropped(self):
        result = self.run_get(aware=False, args=("--minimal", "--non-interactive", "doctor"))
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("minimal", result.stderr)
        self.assertEqual(self.ran(), [])

    def test_legacy_minimal_environment_is_refused_even_when_subset_accepted(self):
        result = self.run_get(aware=False, args=("--non-interactive", "doctor"),
                              PALIMPSEST_INSTALL_PROFILE="minimal", PALIMPSEST_ACCEPT_LEGACY_SUBSET="1")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(self.ran(), [])

    def test_legacy_default_is_refused_instead_of_claiming_full(self):
        result = self.run_get(aware=False, args=("--non-interactive", "doctor"))
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("PALIMPSEST_ACCEPT_LEGACY_SUBSET=1", result.stderr)
        self.assertEqual(self.ran(), [])

    def test_legacy_unknown_profile_is_refused(self):
        result = self.run_get(aware=False, args=("x",), PALIMPSEST_INSTALL_PROFILE="everything",
                              PALIMPSEST_ACCEPT_LEGACY_SUBSET="1")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(self.ran(), [])

    def test_legacy_subset_requires_exact_opt_in_and_says_it_is_not_full(self):
        result = self.run_get(aware=False, args=("--non-interactive", "doctor"),
                              PALIMPSEST_ACCEPT_LEGACY_SUBSET="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("NOT the full profile", result.stderr)
        self.assertEqual(self.ran(), ["RAN --non-interactive doctor"])

    def test_profile_aware_archive_receives_arguments_and_environment_untouched(self):
        for args in (("--non-interactive", "doctor"), ("--minimal", "--non-interactive", "doctor")):
            with self.subTest(args=args):
                self.log.unlink(missing_ok=True)
                result = self.run_get(aware=True, args=args)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.ran(), ["RAN " + " ".join(args)])
                self.assertNotIn("Refusing", result.stderr)

    def test_checksum_mismatch_still_refuses_before_the_guard(self):
        archive = self.tmp / "source.tar.gz"
        build_archive(archive, LEGACY_PYPROJECT, False)
        script = self.tmp / "get.sh"
        script.write_text(GET_SH.read_text())  # real pinned digest: synthetic archive must not match
        environ = dict(os.environ, PATH=f"{self.bin}:{os.environ['PATH']}", PAL_ARCHIVE=str(archive),
                       PAL_LOG=str(self.log), TMPDIR=str(self.tmp), PYTHON=sys.executable)
        result = subprocess.run(["bash", str(script), "x"], env=environ, text=True, capture_output=True,
                                timeout=60, stdin=subprocess.DEVNULL)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("checksum mismatch", result.stderr)
        self.assertEqual(self.ran(), [])


class PowerShellGuardTests(unittest.TestCase):
    """Policy and probe tests that run without PowerShell, plus real execution when installed."""

    text = PS1.read_text()

    def probe_code(self) -> str:
        match = re.search(r"\$probe = @'\n(.*?)\n'@", self.text, re.S)
        self.assertIsNotNone(match)
        return match.group(1)

    def probe(self, pyproject: str) -> int:
        with tempfile.TemporaryDirectory(prefix="pal-probe-") as tmp:
            archive = Path(tmp) / "a.tar.gz"
            build_archive(archive, pyproject, False)
            return subprocess.run([sys.executable, "-I", "-c", self.probe_code(), str(archive)]).returncode

    def test_probe_distinguishes_legacy_from_profile_aware_archives(self):
        self.assertEqual(self.probe(LEGACY_PYPROJECT), 1)
        self.assertEqual(self.probe(AWARE_PYPROJECT), 0)
        # A comment or extra whose name merely contains "minimal" is not the profile extra.
        self.assertEqual(self.probe(LEGACY_PYPROJECT + "# minimal = []\nnot-minimal = []\n"), 1)

    def test_guard_runs_after_digest_and_before_environment_creation(self):
        order = [self.text.index(token) for token in (
            "-ne $digest", "$probe = @'", "-not $AcceptLegacySubset", "-m venv $dest", "install --only-binary")]
        self.assertEqual(order, sorted(order))

    def test_legacy_paths_never_record_full_or_minimal(self):
        self.assertIn("[switch]$AcceptLegacySubset", self.text)
        self.assertIn("$profile = 'legacy-subset'", self.text)
        self.assertIn("-Value $profile", self.text)
        self.assertNotRegex(self.text, r"-Value \$\(if")
        legacy = self.text[self.text.index("if ($Minimal) { throw 'Refusing"):self.text.index("-m venv $dest")]
        self.assertIn("throw", legacy)
        self.assertNotIn("'full'", legacy)
        self.assertNotIn("'minimal'", legacy)
        self.assertEqual(self.text.count("[mcp,code,audit]"), 3)  # two messages and the accepted subset

    @unittest.skipUnless(PWSH, "PowerShell not installed")
    def test_real_powershell_refuses_legacy_minimal_and_default_offline(self):
        for flags, expect in (("-Minimal", "predates the minimal profile"), ("", "predates the full profile")):
            with self.subTest(flags=flags), tempfile.TemporaryDirectory(prefix="pal-ps-") as tmp:
                home = Path(tmp)
                archive = home / "src.tar.gz"
                digest = build_archive(archive, LEGACY_PYPROJECT, False)
                script = home / "install.ps1"
                body = self.text.replace(DIGEST, digest).replace("-ne $digest", "-ne '%s'" % digest)
                script.write_text(body)
                stub = ("function Invoke-WebRequest { param($OutFile) Copy-Item -LiteralPath $env:PAL_ARCHIVE "
                        "-Destination $OutFile }; & $env:PAL_SCRIPT -Doctor " + flags)
                result = subprocess.run(
                    [PWSH, "-NoProfile", "-Command", stub], text=True, capture_output=True, timeout=120,
                    stdin=subprocess.DEVNULL,
                    env=os.environ | dict(LOCALAPPDATA=tmp, HOME=tmp, PYTHON=sys.executable,
                                          PAL_ARCHIVE=str(archive), PAL_SCRIPT=str(script)))
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(expect, result.stdout + result.stderr)
                self.assertFalse((home / "Palimpsest" / "cli").exists())


if __name__ == "__main__":
    unittest.main()
