"""Representative Palimpsest-history test suggestion and execution probe (#299)."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE_REVISION = "913877dd424b646455238615de7070c877dbd935"
TARGET_REVISION = "34e4a37c0c8e55fcb4f40ee5a7aeca50185894bb"
BASE_REVISION = "36c1cd415bf39a6c06345742d77d66249530eee0"
FIXED_TESTS = ["tests/test_code_scope_preview.py"]


def _git(path: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(path), *args], text=True, stderr=subprocess.DEVNULL
    ).strip()


def run_history_probe(source_repo: Path = ROOT) -> dict:
    source_repo = source_repo.resolve()
    current = _git(source_repo, "rev-parse", "HEAD")
    if current != SOURCE_REVISION:
        raise RuntimeError("source tree revision differs from the frozen study input")
    with tempfile.TemporaryDirectory(prefix="changed-code-history-impact-") as temp:
        tmp = Path(temp)
        repo = tmp / "palimpsest"
        subprocess.run(
            [
                "git",
                "clone",
                "-q",
                "--shared",
                "--no-checkout",
                str(source_repo),
                str(repo),
            ],
            check=True,
        )
        subprocess.run(
            ["git", "-C", str(repo), "checkout", "-q", "--detach", TARGET_REVISION],
            check=True,
        )
        tests_changed = sorted(
            path
            for path in _git(
                repo,
                "diff-tree",
                "--no-commit-id",
                "--name-only",
                "-r",
                TARGET_REVISION,
            ).splitlines()
            if path.startswith("tests/") and path.endswith(".py")
        )
        if tests_changed != FIXED_TESTS:
            raise RuntimeError(
                "frozen history label changed; review the task before scoring"
            )

        from palimpsest.service import Service
        from palimpsest.store import Store

        service = Service(
            Store(
                tmp / "index.sqlite3",
                namespace="change-impact-history",
                workspace="fixture",
            )
        )
        start = time.perf_counter()
        indexed = service.dispatch("code_index_repository", {"path": str(repo)})
        index_ms = round((time.perf_counter() - start) * 1000, 3)
        if indexed.get("revision") != TARGET_REVISION:
            raise RuntimeError(
                "repository index did not match the frozen target revision"
            )
        start = time.perf_counter()
        analysis = service.dispatch(
            "code_change_analysis",
            {"repository": str(repo), "base_revision": BASE_REVISION},
        )
        analysis_ms = round((time.perf_counter() - start) * 1000, 3)
        if (
            analysis.get("head_revision") != TARGET_REVISION
            or analysis.get("base_revision") != BASE_REVISION
        ):
            raise RuntimeError("analysis did not use the pinned history range")

        expected = set(tests_changed)
        suggested = {row["file_path"] for row in analysis["suggested_tests"]}
        indexed_tests = {
            row["file_path"]
            for row in analysis["dependents"]
            if row.get("basis") == "indexed_edge"
            and row.get("resolution") == "resolved"
        }
        tp, fp, fn = (
            len(suggested & expected),
            len(suggested - expected),
            len(expected - suggested),
        )

        env = os.environ.copy()
        env.update(PYTHONPATH=str(repo), PYTHONDONTWRITEBYTECODE="1")
        argv = [sys.executable, "-m", "unittest", "tests.test_code_scope_preview"]
        test_start = time.perf_counter()
        test_result = subprocess.run(
            argv,
            cwd=repo,
            env=env,
            capture_output=True,
            text=True,
            timeout=90,
            check=False,
        )
        test_ms = round((time.perf_counter() - test_start) * 1000, 3)
        output_text = test_result.stdout + test_result.stderr
        match = re.search(r"Ran (\d+) tests? in ([0-9.]+)s", output_text)
        observed_test_count = int(match.group(1)) if match else 0
        test_passed = test_result.returncode == 0 and observed_test_count > 0

        return {
            "benchmark_version": "changed-code-test-impact-history-v1",
            "dataset_version": "palimpsest-history-label-v1",
            "source_repo_revision": current,
            "target_revision": TARGET_REVISION,
            "base_revision": BASE_REVISION,
            "changed_files": analysis["changed_files"],
            "changed_symbols": sorted(
                f"{row['file_path']}::{row['qualified_name']}"
                for row in analysis["symbols"]
            ),
            "label_basis": "test files co-modified with the production change in the immutable target commit; sparse author-edited positives, not a claim of exhaustive runtime impact",
            "expected_test_paths": sorted(expected),
            "suggested_test_paths": sorted(suggested),
            "suggestion_denominators": {
                "expected_unique_test_paths": len(expected),
                "suggested_unique_test_paths": len(suggested),
                "source_backed_unique_test_paths": len(suggested & indexed_tests),
                "unsupported_unique_test_paths": len(suggested - indexed_tests),
            },
            "source_backed_suggestions": sorted(suggested & indexed_tests),
            "unsupported_suggestions": sorted(suggested - indexed_tests),
            "true_positives": tp,
            "false_positives_against_sparse_labels": fp,
            "false_negatives_against_sparse_labels": fn,
            "precision_against_sparse_labels": tp / (tp + fp) if tp + fp else None,
            "recall_against_sparse_labels": tp / (tp + fn) if tp + fn else None,
            "index_elapsed_ms": index_ms,
            "analysis_elapsed_ms": analysis_ms,
            "observed_test_execution": {
                "argv": [
                    "<canonical-python>",
                    "-m",
                    "unittest",
                    FIXED_TESTS[0].replace("/", ".").removesuffix(".py"),
                ],
                "test_paths": FIXED_TESTS,
                "test_case_count": observed_test_count,
                "elapsed_ms": test_ms,
                "exit_code": test_result.returncode,
                "passed": test_passed,
            },
            "changed_symbol_count": len(analysis["symbols"]),
            "changed_symbol_count_is_not_suggestion_count": True,
            "suggested_tests_were_executed": False,
            "limitations": [
                "The pinned repository is consent-free Palimpsest source; no production data is indexed.",
                "Co-modified test paths are a sparse author-edited positive label set, not exhaustive runtime impact labels; recall is conditional on that set.",
                "Observed unittest execution is reported separately and is not inferred from static relevance or a passing suite.",
            ],
        }


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-repo", type=Path, default=ROOT)
    args = parser.parse_args()
    print(
        json.dumps(
            run_history_probe(args.source_repo),
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        )
    )


if __name__ == "__main__":
    main()
