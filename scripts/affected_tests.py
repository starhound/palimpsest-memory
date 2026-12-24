"""Conservative changed-test selection for pull-request discovery."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path


def classify_paths(paths: list[str]) -> dict:
    """Select only explicit, present test files; everything else is exhaustive."""
    if not paths:
        return {"mode": "full", "tests": [], "reason": "empty diff"}
    tests = []
    for entry in paths:
        # --no-renames --name-status records deletions as D<TAB>path.
        if "\t" in entry:
            status, path = entry.split("\t", 1)
            if status not in {"A", "M"}:
                return {"mode": "full", "tests": [], "reason": "non-add/modify change"}
        else:
            path = entry
        candidate = Path(path)
        if (candidate.parts[:1] == ("tests",) and candidate.name.startswith("test_")
                and candidate.suffix == ".py" and len(candidate.parts) == 2):
            tests.append(".".join(candidate.with_suffix("").parts))
        else:
            return {"mode": "full", "tests": [], "reason": "unmapped change"}
    tests = sorted(set(tests))
    if not tests:
        return {"mode": "full", "tests": [], "reason": "empty selection"}
    return {"mode": "subset", "tests": tests, "reason": "test-only changes"}


def select_affected_tests(base_sha: str, head_sha: str, *, cwd: Path | None = None) -> dict:
    """Use merge-base and a no-renames name-status diff; fail closed on errors."""
    if not all(re.fullmatch(r"[0-9a-f]{40}", sha) for sha in (base_sha, head_sha)):
        return {"mode": "full", "tests": [], "reason": "invalid revision"}
    try:
        base = subprocess.run(
            ["git", "merge-base", base_sha, head_sha], cwd=cwd,
            check=True, capture_output=True, text=True,
        ).stdout.strip()
        if not base:
            raise ValueError("empty merge-base")
        diff = subprocess.run(
            ["git", "diff", "--no-renames", "--name-status", base, head_sha, "--"],
            cwd=cwd, check=True, capture_output=True, text=True,
        ).stdout.splitlines()
        result = classify_paths(diff)
        result["merge_base"] = base
        return result
    except (OSError, subprocess.CalledProcessError, ValueError) as exc:
        return {"mode": "full", "tests": [], "reason": f"diff unavailable: {exc}"}
