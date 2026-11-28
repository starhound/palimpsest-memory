"""The npm download cache is exact-keyed and falls back on lock integrity errors."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class NpmCacheTests(unittest.TestCase):
    def test_corrupt_cache_failure_retries_with_fresh_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runner_temp = root / "runner-temp"
            runner_temp.mkdir()
            cache = runner_temp / "palimpsest-npm-cache"
            cache.mkdir()
            (cache / "corrupt").write_text("bad")
            bindir = root / "bin"
            bindir.mkdir()
            record = root / "calls"
            fake_npm = bindir / "npm"
            fake_npm.write_text(
                "#!/bin/sh\n"
                f"printf '%s\\n' \"$*\" >> '{record}'\n"
                f"if [ ! -f '{record}.failed' ]; then touch '{record}.failed'; exit 1; fi\n"
                "exit 0\n"
            )
            fake_npm.chmod(0o700)
            env = dict(os.environ, PATH=f"{bindir}:{os.environ['PATH']}",
                       RUNNER_TEMP=str(runner_temp), NPM_CONFIG_CACHE=str(cache), NPM_CACHE_HIT="true")
            result = subprocess.run(["bash", "../scripts/install_ci_npm.sh"], cwd=ROOT / "ui",
                                    env=env, capture_output=True, text=True, check=True)
            calls = record.read_text().splitlines()
            self.assertEqual(calls[0], "ci --ignore-scripts")
            self.assertIn("--prefer-online", calls[1])
            self.assertIn("--cache", calls[1])
            self.assertIn("cache=hit retry=clean-cache", result.stdout)
            self.assertFalse(cache.exists())

    def test_cache_must_be_job_local_expected_path(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runner_temp = root / "runner-temp"
            runner_temp.mkdir()
            env = dict(os.environ, RUNNER_TEMP=str(runner_temp), NPM_CONFIG_CACHE=str(root / "shared"))
            result = subprocess.run(["bash", "../scripts/install_ci_npm.sh"], cwd=ROOT / "ui",
                                    env=env, capture_output=True, text=True, check=False)
            self.assertEqual(result.returncode, 2)
            self.assertIn("unexpected npm cache path", result.stderr)


if __name__ == "__main__":
    unittest.main()
