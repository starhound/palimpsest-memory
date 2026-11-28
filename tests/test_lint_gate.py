"""Exercise the actual scoped gate in disposable source trees, never production."""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


class LintGateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        source = Path(__file__).resolve().parents[1]
        for name in ("scripts/lint.py", "ruff.toml"):
            target = self.root / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source / name, target)
        self.owned = self.root / "palimpsest/storage.py"
        self.owned.parent.mkdir()
        self.owned.write_text("value = 1\n")

    def run_gate(self):
        return subprocess.run(
            [sys.executable, str(self.root / "scripts/lint.py")],
            capture_output=True,
            text=True,
            timeout=30,
        )

    def test_clean_tree_passes(self):
        result = self.run_gate()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_unused_import_is_rejected(self):
        self.owned.write_text("import math\n")
        result = self.run_gate()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("F401", result.stdout)

    def test_undefined_name_is_rejected(self):
        self.owned.write_text("value = missing_name\n")
        result = self.run_gate()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("F821", result.stdout)

    def test_shadowed_import_is_rejected(self):
        self.owned.write_text("import math\ndef math():\n    return 1\n")
        result = self.run_gate()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("F811", result.stdout)

    def test_format_drift_is_rejected(self):
        self.owned.write_text("value=1\n")
        result = self.run_gate()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Would reformat", result.stdout)

    def test_unowned_debt_does_not_disable_the_gate(self):
        (self.owned.parent / "store.py").write_text("value = missing_name\n")
        result = self.run_gate()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_wrong_tool_version_fails_closed(self):
        fake = self.root / "wrong-ruff"
        fake.write_text("#!/bin/sh\nprintf 'ruff 0.0.0\\n'\n")
        fake.chmod(0o700)
        with patch.dict(os.environ, {"RUFF_BIN": str(fake)}):
            result = self.run_gate()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("requires ruff 0.14.3", result.stderr)
