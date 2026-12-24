"""Conservative PR runner for UI tests; workflows own invocation policy."""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path


def repository_root(cwd: Path | None = None) -> Path:
    here = (cwd or Path.cwd()).resolve()
    for candidate in (here, *here.parents):
        if (candidate / ".git").exists() or (candidate / ".git").is_file():
            return candidate
    return Path(__file__).resolve().parents[1]


def diff_paths(base: str, head: str, root: Path) -> list[str]:
    if not re.fullmatch(r"[0-9a-fA-F]{40,64}", base) or not re.fullmatch(r"[0-9a-fA-F]{40,64}", head):
        raise ValueError("missing or invalid PR revisions")
    merge = subprocess.run(["git", "merge-base", base, head], cwd=root, check=True, capture_output=True, text=True).stdout.strip()
    output = subprocess.run(["git", "diff", "--no-renames", "--name-status", merge, head, "--"], cwd=root, check=True, capture_output=True, text=True).stdout
    return output.splitlines()


def command_for_test(path: str, package: dict) -> tuple[str, ...] | None:
    """Return a literal command only when package.json declares it exactly."""
    if not path.startswith("ui/test-") or Path(path).suffix not in {".cjs", ".mjs"}:
        return None
    name = Path(path).name
    scripts = package.get("scripts", {})
    # Expand only declared npm scripts; avoid interpreting shell syntax or executing PR text.
    candidates = []
    for script_name, text in scripts.items():
        if not isinstance(text, str):
            continue
        for segment in text.split("&&"):
            try:
                tokens = shlex.split(segment.strip())
            except ValueError:
                continue
            if not re.fullmatch(r"test-[\w.-]+\.[cm]js", name):
                return None
            if tokens == ["node", name]:
                candidates.append(("node", name))
            elif tokens[:2] == ["node", "--test"] and name in tokens[2:] and all(
                re.fullmatch(r"test-[\w.-]+\.[cm]js", t) for t in tokens[2:]
            ):
                candidates.append(tuple(tokens))
    # Require unique invocation; use actual package script when the invocation is indirect.
    unique = set(candidates)
    return next(iter(unique)) if len(unique) == 1 else None


def classify(paths: list[str]) -> str:
    if len(paths) != 1:
        return "full"
    entry = paths[0]
    if "\t" in entry:
        status, path = entry.split("\t", 1)
        if status not in {"A", "M"}:
            return "full"
    else:
        path = entry
    return "candidate" if path.startswith("ui/test-") and Path(path).suffix in {".cjs", ".mjs"} else "full"


def choose(paths: list[str], package: dict) -> tuple[list[tuple[str, ...]], str]:
    mode = classify(paths)
    cmd = None
    # Defensive: only one isolated test changed, and package.json gives its exact runner.
    if mode == "candidate":
        cmd = command_for_test(paths[0].split("\t", 1)[-1], package)
    selected = [cmd] if cmd else [("npm", "test")]
    return selected, "isolated declared invocation" if cmd else "full suite: shared, uncertain, combined, missing, deleted or manual"


def main() -> int:
    root = repository_root()
    base, head = os.getenv("PR_BASE_SHA", ""), os.getenv("GITHUB_SHA", "")
    event = os.getenv("GITHUB_EVENT_NAME", "")
    try:
        paths = diff_paths(base, head, root) if event == "pull_request" else []
        package = json.loads((root / "ui/package.json").read_text(encoding="utf-8"))
        commands, reason = choose(paths, package)
    except (OSError, ValueError, json.JSONDecodeError, subprocess.SubprocessError) as exc:
        commands, reason = [("npm", "test")], f"full suite: diff unavailable ({exc})"
    print(f"UI selection: {reason}")
    for command in commands:
        print("Running:", " ".join(command), flush=True)
        try:
            result = subprocess.run(command, cwd=root / "ui", check=False)
        except OSError as exc:
            print(f"Unable to run {command[0]}: {exc}", file=sys.stderr)
            return 1
        if result.returncode:
            return result.returncode
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
