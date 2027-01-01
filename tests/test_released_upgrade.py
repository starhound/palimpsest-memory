"""Opt-in, offline tests of immutable release wheels, not rebuilt source archives."""

import hashlib
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PINS = {
    "0.20.0": "f45ffd131c16c81f387a7bd54f3c8d9f101ebb6eab12e0efd2449907f3507a61",
    "0.20.1": "e896c1c267f233270e361f2b94742b881378a802b7eafacf8fd4f6d4d04babf5",
    "0.21.0": "554c444b9460d7df83c22891debec292004443916a49604ac9807cc8b9097d28",
    "0.22.0": "493a1b27c52cd3d1c3314c8516824cdf087a13def878aacf70da8a051b4227b9",
}
FIXTURE = Path(__file__).resolve().with_name("upgrade_binding_fixture.py")


class PublishedUpgrade(unittest.TestCase):
    def test_released_wheels(self):
        location = os.environ.get("PALIMPSEST_RELEASED_WHEELS")
        if not location:
            self.skipTest(
                "set PALIMPSEST_RELEASED_WHEELS to the offline release asset directory"
            )
        self.assertEqual(os.name, "posix")
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch).resolve()
            wheels = {}
            for version, digest in PINS.items():
                name = f"palimpsest_memory-{version}-py3-none-any.whl"
                raw = (Path(location) / f"v{version}" / name).read_bytes()
                self.assertEqual(hashlib.sha256(raw).hexdigest(), digest)
                wheels[version] = root / name
                wheels[version].write_bytes(raw)
            env = {"PATH": os.environ["PATH"], "HOME": str(root), "TMPDIR": str(root)}

            def execute(*args, home=root):
                proc = subprocess.run(
                    args,
                    cwd=home,
                    env={**env, "HOME": str(home)},
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr[-1500:])
                return proc.stdout.strip()

            runtimes = {}
            for version, wheel in wheels.items():
                prefix = root / version
                python = prefix / "bin/python"
                execute(sys.executable, "-I", "-m", "venv", "--without-pip", prefix)
                execute(
                    sys.executable,
                    "-I",
                    "-m",
                    "pip",
                    "--isolated",
                    "--python",
                    python,
                    "install",
                    "--no-index",
                    "--no-deps",
                    "--no-cache-dir",
                    wheel,
                )
                self.assertEqual(
                    execute(
                        python,
                        "-IB",
                        "-c",
                        "from importlib.metadata import version; import palimpsest, sys; "
                        "from pathlib import Path; assert Path(palimpsest.__file__).resolve().is_relative_to(sys.prefix); "
                        "print(version('palimpsest-memory'))",
                    ),
                    version,
                )
                execute(python, "-IB", prefix / "bin/palimpsest", "--help")
                runtimes[version] = python

            target = runtimes["0.22.0"]
            for version, previous in runtimes.items():
                if previous == target:
                    continue
                with self.subTest(previous=version):
                    home = root / f"case-{version}"
                    home.mkdir(mode=0o700)

                    # Exactly one process at a time; no shared service or existing profile.
                    def phase(runtime, operation, home=home):
                        return execute(runtime, "-IB", FIXTURE, operation, home=home)

                    phase(previous, "seed")
                    phase(previous, "backup")
                    self.assertTrue((home / "restored.db").is_file())
                    archive = home / "backup.db"
                    expected = hashlib.sha256(archive.read_bytes()).digest()
                    phase(target, "check-restore")
                    phase(previous, "check-restore")
                    phase(target, "verify")
                    phase(target, "write-after-switch")
                    for runtime in (target, previous, target):
                        phase(runtime, "check-after-switch")
                    self.assertEqual(
                        hashlib.sha256(archive.read_bytes()).digest(), expected
                    )
