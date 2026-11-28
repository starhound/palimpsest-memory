"""Compare static code-change test suggestions with fixture impact labels."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "evaluation/fixtures/change_test_impact_sequences_v1.json"
NAMESPACE = "changed-code-test-impact-fixture"
WORKSPACE = "changed-code-test-impact-fixture"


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
            "user.name=Impact Fixture",
            "-c",
            "user.email=impact-fixture@example.invalid",
            "commit",
            "-qm",
            label,
        ],
        env=env,
        check=True,
    )
    return _git(repo, "rev-parse", "HEAD")


def _write_change(repo: Path, change: dict):
    for old_path, new_path in change.get("rename", {}).items():
        destination = repo / new_path
        destination.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "-C", str(repo), "mv", old_path, new_path], check=True)
    for path, content in change.get("write", {}).items():
        target = repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")


def _score(sequence: dict, output: dict, revision: str) -> dict:
    expected = set(sequence["expected_impacted_tests"])
    suggestions = {item["file_path"] for item in output["suggested_tests"]}
    source_backed_paths = {
        item["file_path"]
        for item in output["dependents"]
        if item.get("basis") == "indexed_edge" and item.get("resolution") == "resolved"
    }
    true_positives = suggestions & expected
    false_positives = suggestions - expected
    false_negatives = expected - suggestions
    unsupported = suggestions - source_backed_paths
    return {
        "id": sequence["id"],
        "label_basis": sequence["label_basis"],
        "base_revision": output["base_revision"],
        "head_revision": output["head_revision"],
        "expected_impacted_tests": sorted(expected),
        "suggested_tests": sorted(suggestions),
        "source_backed_suggestions": sorted(suggestions & source_backed_paths),
        "unsupported_suggestions": sorted(unsupported),
        "true_positives": sorted(true_positives),
        "false_positives": sorted(false_positives),
        "false_negatives": sorted(false_negatives),
        "changed_files": output["changed_files"],
        "change_symbols": sorted(
            {
                f"{item['file_path']}::{item['qualified_name']}"
                for item in output["symbols"]
            }
        ),
        "test_execution_observed": False,
        "test_execution_claim": False,
        "revisions_match_git": output["head_revision"] == revision,
        "suggestions_are_heuristic": all(
            item["basis"] == "heuristic" for item in output["suggested_tests"]
        ),
    }


def _run_fixture_tests(repo: Path) -> dict:
    """Run only the fixture's fixed test directory; never execute a suggestion."""
    env = os.environ.copy()
    env.update(
        PYTHONPATH=str(repo),
        PYTHONDONTWRITEBYTECODE="1",
        PYTEST_ADDOPTS="-p no:cacheprovider",
    )
    argv = [
        sys.executable,
        "-m",
        "unittest",
        "discover",
        "-s",
        "tests",
        "-v",
    ]
    result = subprocess.run(
        argv,
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    cases = []
    for line in (result.stdout + result.stderr).splitlines():
        if " ... ok" in line or " ... FAIL" in line or " ... ERROR" in line:
            ident = line.split(" ", 1)[0]
            cases.append(
                {
                    "test_id": ident,
                    "status": "failed" if " ... ok" not in line else "passed",
                }
            )
    return {
        "argv": [
            "<canonical-python>",
            "-m",
            "unittest",
            "discover",
            "-s",
            "tests",
            "-v",
        ],
        "exit_code": result.returncode,
        "test_cases": cases,
        "test_case_count": len(cases),
        "tests_passed": sum(case["status"] == "passed" for case in cases),
        "tests_failed": sum(case["status"] == "failed" for case in cases),
        "execution_observed": bool(cases),
        "suite_passed": result.returncode == 0 and bool(cases),
    }


def run_benchmark() -> dict:
    fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
    with tempfile.TemporaryDirectory(prefix="changed-code-test-impact-") as temp:
        root = Path(temp)
        repo = root / "repository"
        repo.mkdir()
        subprocess.run(
            ["git", "init", "-q", "--initial-branch=main", str(repo)], check=True
        )
        for path, content in fixture["repository"]["files"].items():
            target = repo / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        baseline = _commit(repo, "fixture-baseline-v1", "2026-03-01T00:00:00+00:00")

        from palimpsest.service import Service
        from palimpsest.store import Store

        service = Service(
            Store(root / "index.sqlite3", namespace=NAMESPACE, workspace=WORKSPACE)
        )
        indexed = service.dispatch("code_index_repository", {"path": str(repo)})
        if indexed["revision"] != baseline:
            raise AssertionError("fixture index did not pin the baseline Git revision")

        results = []
        for number, sequence in enumerate(fixture["sequences"], start=1):
            _git(repo, "reset", "--hard", baseline)
            _git(repo, "clean", "-fd")
            _write_change(repo, sequence["change"])
            revision = _commit(
                repo,
                sequence["id"],
                f"2026-03-{number + 1:02d}T00:00:00+00:00",
            )
            output = service.dispatch(
                "code_change_analysis",
                {"repository": str(repo), "base_revision": baseline},
            )
            scored = _score(sequence, output, revision)
            scored["observed_test_execution"] = _run_fixture_tests(repo)
            if not scored["revisions_match_git"]:
                raise AssertionError(
                    "analysis revision differs from immutable Git HEAD"
                )
            if output["base_revision"] != baseline:
                raise AssertionError("analysis used a different baseline revision")
            results.append(scored)

    tp = sum(len(result["true_positives"]) for result in results)
    fp = sum(len(result["false_positives"]) for result in results)
    fn = sum(len(result["false_negatives"]) for result in results)
    unsupported = sum(len(result["unsupported_suggestions"]) for result in results)
    suggestion_instances = sum(len(result["suggested_tests"]) for result in results)
    unique_suggested_paths = sorted(
        {path for result in results for path in result["suggested_tests"]}
    )
    source_backed_instances = sum(
        len(result["source_backed_suggestions"]) for result in results
    )
    precision = tp / (tp + fp) if tp + fp else None
    recall = tp / (tp + fn) if tp + fn else None
    return {
        "benchmark_version": "changed-code-test-impact-v1",
        "dataset_version": fixture["dataset_version"],
        "scope": "synthetic-disposable-git-repository",
        "base_revision": baseline,
        "sequences": results,
        "summary": {
            "sequence_count": len(results),
            "positive_impact_sequences": sum(
                bool(row["expected_impacted_tests"]) for row in results
            ),
            "negative_impact_sequences": sum(
                not row["expected_impacted_tests"] for row in results
            ),
            "true_positives": tp,
            "false_positives": fp,
            "false_negatives": fn,
            "precision": precision,
            "recall": recall,
            "unsupported_suggestions": unsupported,
            "suggestion_denominators": {
                "change_suggestion_path_instances": suggestion_instances,
                "unique_suggested_paths_across_changes": len(unique_suggested_paths),
                "source_backed_suggestion_instances": source_backed_instances,
                "unsupported_suggestion_instances": unsupported,
                "unique_suggested_paths": unique_suggested_paths,
            },
            "sparse_labels_are_not_human_relevance_truth": True,
            "suggested_test_execution_observed": False,
            "suggested_tests_were_run": False,
            "fixture_test_execution_observed": all(
                result["observed_test_execution"]["execution_observed"]
                for result in results
            ),
            "fixture_test_executions": sum(
                result["observed_test_execution"]["test_case_count"]
                for result in results
            ),
            "fixture_test_suites_passed": sum(
                result["observed_test_execution"]["suite_passed"] for result in results
            ),
            "fixture_tests_were_run": True,
            "static_relevance_is_test_execution": False,
            "factual_correctness_claim": False,
        },
        "limitations": [
            "Impact labels are authored for the synthetic fixture and are not inferred from matching names.",
            "Only static indexed references and filename heuristics are measured; dynamic dispatch and compiler semantics are not established.",
            "No suggested test command was run, so this reports no execution coverage or passing-test claim.",
        ],
    }


def main():
    print(json.dumps(run_benchmark(), ensure_ascii=False, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
