"""Kill a subprocess at repository-index transaction boundaries and verify recovery."""

from __future__ import annotations

import json
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "evaluation/fixtures/code_index_crash_history_v1.json"
NAMESPACE = "code-index-crash-fixture"
WORKSPACE = "code-index-crash-fixture"

_CHILD = r"""
import sys, time
from contextlib import contextmanager
from pathlib import Path
from palimpsest.store import Store
from palimpsest.code_index import CodeIndex

db_path, repo, phase, marker = sys.argv[1:]
store = Store(db_path, namespace="code-index-crash-fixture", workspace="code-index-crash-fixture")
original_unit = store.unit_of_work

class CrashAtWrite:
    def __init__(self, connection):
        self.connection = connection
        self.fired = False
    def __getattr__(self, name):
        return getattr(self.connection, name)
    def execute(self, sql, parameters=()):
        normalized = " ".join(sql.lower().split())
        file_write = normalized.startswith(("insert into code_files", "update code_files"))
        edge_write = normalized.startswith("insert into code_edges")
        trigger = (
            phase in {"before_first_file_write", "after_first_file_write"} and file_write
        ) or (
            phase in {"before_first_edge_write", "after_first_edge_write"} and edge_write
        )
        if trigger and not self.fired and phase.startswith("before_"):
            self.fired = True
            Path(marker).write_text("reached:" + phase, encoding="ascii")
            while True:
                time.sleep(0.1)
        result = self.connection.execute(sql, parameters)
        if trigger and not self.fired and phase.startswith("after_"):
            self.fired = True
            Path(marker).write_text("reached:" + phase, encoding="ascii")
            while True:
                time.sleep(0.1)
        return result

@contextmanager
def instrumented_unit(*, deadline=None):
    with original_unit(deadline=deadline) as connection:
        yield CrashAtWrite(connection)

store.unit_of_work = instrumented_unit
index = CodeIndex(store)
result = index.index_repository(repo)
if phase == "after_commit":
    Path(marker).write_text("reached:" + phase + ":" + result["revision"], encoding="ascii")
    while True:
        time.sleep(0.1)
raise SystemExit("requested crash phase was not reached")
"""


def _git(repo: Path, *args: str, timestamp: str | None = None) -> str:
    env = os.environ.copy()
    if timestamp:
        env["GIT_AUTHOR_DATE"] = timestamp
        env["GIT_COMMITTER_DATE"] = timestamp
    return subprocess.check_output(
        ["git", "-C", str(repo), *args],
        text=True,
        stderr=subprocess.DEVNULL,
        env=env,
    ).strip()


def _commit(repo: Path, label: str, timestamp: str) -> str:
    _git(repo, "add", "-A")
    env = os.environ.copy()
    env["GIT_AUTHOR_DATE"] = timestamp
    env["GIT_COMMITTER_DATE"] = timestamp
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=Crash Fixture",
            "-c",
            "user.email=crash-fixture@example.invalid",
            "commit",
            "-qm",
            label,
        ],
        env=env,
        check=True,
    )
    return _git(repo, "rev-parse", "HEAD")


def _snapshot(db_path: Path) -> dict:
    with closing(sqlite3.connect(db_path)) as db, db:
        db.row_factory = sqlite3.Row

        def rows(query):
            return [dict(row) for row in db.execute(query).fetchall()]

        return {
            "repositories": rows(
                "SELECT name,revision,branch FROM code_repositories ORDER BY name"
            ),
            "files": rows(
                "SELECT path,hash,size,language,revision FROM code_files ORDER BY path"
            ),
            "symbols": rows(
                "SELECT f.path,s.name,s.qualified_name,s.kind,s.line,s.end_line,s.signature "
                "FROM code_symbols s JOIN code_files f ON f.id=s.file_id "
                "ORDER BY f.path,s.line,s.qualified_name"
            ),
            "edges": rows(
                "SELECT f.path,e.target_name,e.kind,e.line,e.resolution "
                "FROM code_edges e JOIN code_files f ON f.id=e.file_id "
                "ORDER BY f.path,e.line,e.kind,e.target_name"
            ),
            "search_documents": rows(
                "SELECT f.path,s.name,d.fingerprint,d.names,d.path_terms,d.body_terms,d.identifiers "
                "FROM code_context_documents d JOIN code_symbols s ON s.id=d.symbol_id "
                "JOIN code_files f ON f.id=s.file_id ORDER BY f.path,s.line,s.qualified_name"
            ),
            "search_posting_count": db.execute(
                "SELECT count(*) FROM code_context_postings"
            ).fetchone()[0],
        }


def _wait_for_marker(process, marker: Path, timeout: float = 15.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if marker.exists():
            return marker.read_text(encoding="ascii")
        if process.poll() is not None:
            raise AssertionError(
                f"indexing child exited before crash phase marker ({process.returncode})"
            )
        time.sleep(0.025)
    process.kill()
    process.wait(timeout=5)
    raise AssertionError("indexing child did not reach its requested crash phase")


def _kill_at_phase(db_path: Path, repo: Path, phase: str, marker: Path) -> dict:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT)
    process = subprocess.Popen(
        [
            sys.executable,
            "-c",
            _CHILD,
            str(db_path),
            str(repo),
            phase,
            str(marker),
        ],
        cwd=ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    marker_value = _wait_for_marker(process, marker)
    os.kill(process.pid, signal.SIGKILL)
    stdout, stderr = process.communicate(timeout=10)
    return {
        "phase": phase,
        "marker": marker_value,
        "signal": "SIGKILL",
        "returncode": process.returncode,
        "child_stdout_empty": not stdout,
        "child_stderr_empty": not stderr,
    }


def run_experiment() -> dict:
    fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
    commits = fixture["commits"]
    phases = fixture["crash_phases"]
    with tempfile.TemporaryDirectory(prefix="code-index-crash-") as temp:
        root = Path(temp)
        repo = root / "repository"
        repo.mkdir()
        db_path = root / "memory.sqlite3"
        subprocess.run(
            ["git", "init", "-q", "--initial-branch=main", str(repo)], check=True
        )
        for path, content in commits[0]["files"].items():
            target = repo / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        baseline_revision = _commit(repo, commits[0]["id"], "2026-02-01T00:00:00+00:00")

        from palimpsest.code_index import CodeIndex
        from palimpsest.store import Store

        store = Store(db_path, namespace=NAMESPACE, workspace=WORKSPACE)
        index = CodeIndex(store)
        baseline_index = index.index_repository(str(repo))
        baseline = _snapshot(db_path)
        with closing(sqlite3.connect(db_path)) as db, db:
            journal_mode = db.execute("PRAGMA journal_mode").fetchone()[0]
            synchronous = db.execute("PRAGMA synchronous").fetchone()[0]

        for path, content in commits[1]["files"].items():
            target = repo / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        target_revision = _commit(repo, commits[1]["id"], "2026-02-02T00:00:00+00:00")
        killed_phases = []
        for phase in phases:
            marker = root / f"phase-{phase}.marker"
            result = _kill_at_phase(db_path, repo, phase, marker)
            killed_phases.append(result)
            recovered = _snapshot(db_path)
            if phase == "after_commit":
                if recovered["repositories"][0]["revision"] != target_revision:
                    raise AssertionError("committed target revision was not recovered")
                if recovered["files"] == baseline["files"]:
                    raise AssertionError("post-commit target rows were not recovered")
                result["recovered_state"] = "complete_target"
                result["baseline_snapshot_match"] = False
            elif recovered != baseline:
                raise AssertionError(
                    f"partial repository snapshot visible after {phase}"
                )
            else:
                result["recovered_state"] = "committed_baseline"
                result["baseline_snapshot_match"] = True

        target_snapshot = _snapshot(db_path)
        expected_files = set(commits[1]["files"])
        target_files = {item["path"] for item in target_snapshot["files"]}
        if target_files != expected_files:
            raise AssertionError(
                "recovered post-commit repository inventory is incomplete"
            )
        if target_snapshot["repositories"][0]["revision"] != target_revision:
            raise AssertionError(
                "recovered repository revision does not match Git target"
            )
        if not any(edge["path"] == "added.py" for edge in target_snapshot["edges"]):
            raise AssertionError("post-commit edge rows were not recovered")
        if not any(
            doc["path"] == "added.py" for doc in target_snapshot["search_documents"]
        ):
            raise AssertionError("post-commit search documents were not recovered")

    return {
        "experiment_version": "code-index-crash-recovery-v1",
        "dataset_version": fixture["dataset_version"],
        "scope": "synthetic-disposable-repository",
        "baseline_revision": baseline_revision,
        "target_revision": target_revision,
        "baseline_index": {
            key: baseline_index[key]
            for key in (
                "revision",
                "branch",
                "file_count",
                "files_indexed",
                "files_skipped",
                "backend",
                "backend_version",
            )
        },
        "sqlite_settings": {
            "journal_mode": str(journal_mode).lower(),
            "synchronous": int(synchronous),
            "synchronous_name": {0: "OFF", 1: "NORMAL", 2: "FULL", 3: "EXTRA"}.get(
                int(synchronous), "UNKNOWN"
            ),
        },
        "killed_phases": killed_phases,
        "summary": {
            "requested_crash_phases": len(phases),
            "sigkill_phases_reached": sum(
                item["signal"] == "SIGKILL" and item["returncode"] == -signal.SIGKILL
                for item in killed_phases
            ),
            "precommit_phases_preserved_baseline": sum(
                item["baseline_snapshot_match"] for item in killed_phases
            ),
            "postcommit_phase_recovered_complete_target": True,
            "target_files": len(target_snapshot["files"]),
            "target_symbols": len(target_snapshot["symbols"]),
            "target_edges": len(target_snapshot["edges"]),
            "target_search_documents": len(target_snapshot["search_documents"]),
            "power_loss_certification": False,
        },
        "limitations": [
            "SIGKILL evidence covers process death on this host and filesystem; it is not power-loss or storage-device certification.",
            "A disposable local Git repository and SQLite database were used; no production state was opened.",
        ],
    }


def main():
    print(json.dumps(run_experiment(), ensure_ascii=False, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
