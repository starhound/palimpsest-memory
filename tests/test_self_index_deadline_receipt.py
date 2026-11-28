"""The actual self-index CLI reports deadline refusal without partial success."""

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/index_self.py"


class SelfIndexDeadlineReceiptTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.database = self.root / "development.sqlite3"
        self.git("init", "-q")
        self.commit("original")
        baseline = self.invoke()
        self.assertEqual(baseline.returncode, 0, baseline.stderr)
        self.assertEqual(json.loads(baseline.stdout)["file_count"], 1)
        self.before = self.snapshot()
        self.commit("candidate")

    def git(self, *args):
        return subprocess.run(
            ["git", "-C", str(self.repo), *args],
            check=True,
            capture_output=True,
            text=True,
        )

    def commit(self, name):
        (self.repo / "app.py").write_text(f"def {name}():\n    return 1\n")
        self.git("add", "app.py")
        self.git(
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "-qm",
            name,
        )

    def snapshot(self):
        db = sqlite3.connect(self.database)
        try:
            names = [
                row[0]
                for row in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' "
                    "AND name LIKE 'code_%' ORDER BY name"
                )
            ]
            return {
                name: list(db.execute('SELECT * FROM "' + name + '" ORDER BY rowid'))
                for name in names
            }
        finally:
            db.close()

    def invoke(self, phase=None, *, as_json=True, unexpected=False):
        # Inject only the clock-expiry boundary; real Git, Store, parser,
        # transaction, CLI argument parsing and process exit still execute.
        bootstrap = (
            "import runpy; from palimpsest.code_index import _IngestionBudget; "
            "original = _IngestionBudget.check\n"
            "def check(self, phase=None):\n"
            + (
                "    raise RuntimeError('synthetic-unexpected-fault')\n"
                if unexpected
                else f"    if phase == {phase!r}: self.deadline = 0\n"
                "    return original(self, phase)\n"
            )
            + "_IngestionBudget.check = check\n"
            + f"runpy.run_path({str(SCRIPT)!r}, run_name='__main__')\n"
        )
        command = (
            [sys.executable, "-c", bootstrap]
            if phase or unexpected
            else [sys.executable, str(SCRIPT)]
        )
        command += [
            "--repo",
            str(self.repo),
            "--db",
            str(self.database),
            "--deadline-seconds",
            "1",
        ]
        if as_json:
            command.append("--json")
        env = {**os.environ, "PYTHONPATH": str(ROOT)}
        env.pop("REMOTE_GPU_EMBEDDING_URL", None)
        return subprocess.run(
            command,
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )

    def test_parser_deadline_returns_json_refusal_and_preserves_index(self):
        result = self.invoke("parser")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertEqual(
            json.loads(result.stdout),
            {
                "version": "self-index-refusal-v1",
                "status": "error",
                "error": {
                    "code": "repository_ingestion_deadline_exceeded",
                    "phase": "parser",
                    "message": "repository ingestion deadline exceeded",
                },
                "ingestion_deadline_seconds": 1,
            },
        )
        self.assertNotIn(str(self.repo), result.stdout)
        self.assertEqual(self.snapshot(), self.before)

    def test_text_deadline_has_fixed_stderr_and_no_success_output(self):
        result = self.invoke("parser", as_json=False)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertEqual(
            result.stderr, "repository ingestion deadline exceeded during parser\n"
        )
        self.assertEqual(self.snapshot(), self.before)

    def test_all_deadline_phases_preserve_rows_and_allow_explicit_recovery(self):
        for phase in ("git", "inventory", "source_read", "parser", "sql_or_validation"):
            with self.subTest(phase=phase):
                result = self.invoke(phase)
                self.assertEqual(result.returncode, 2, result.stderr)
                packet = json.loads(result.stdout)
                self.assertEqual(packet["error"]["phase"], phase)
                self.assertEqual(packet["status"], "error")
                self.assertNotIn("file_count", packet)
                self.assertEqual(result.stderr, "")
                self.assertEqual(self.snapshot(), self.before)
        recovered = self.invoke()
        self.assertEqual(recovered.returncode, 0, recovered.stderr)
        self.assertEqual(json.loads(recovered.stdout)["files_indexed"], 1)
        self.assertNotEqual(self.snapshot(), self.before)

    def test_unexpected_exception_is_not_mislabeled_as_deadline(self):
        result = self.invoke(unexpected=True)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertIn("synthetic-unexpected-fault", result.stderr)
        self.assertEqual(self.snapshot(), self.before)


if __name__ == "__main__":
    unittest.main()
