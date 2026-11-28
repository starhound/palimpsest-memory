"""Check source and reachable Git objects against a private redaction policy.

The JSON policy maps neutral rule IDs to regular expressions. Keep identifying
patterns and this command's reports outside the repository. Findings contain
locations and rule IDs, never matching content. Binary matches are checked, but
image contents and compressed payloads still require independent review.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
from pathlib import Path


def git(root: Path, *args: str) -> bytes:
    return subprocess.check_output(["git", "-C", str(root), *args])


def audit(root: Path, rules: dict[str, str], *, history: bool = False) -> dict:
    patterns = {key: re.compile(value.encode()) for key, value in rules.items()}
    findings = []
    checked = 0
    binary = 0

    def inspect(data: bytes, kind: str, location: str, object_id: str = "") -> None:
        nonlocal checked, binary
        checked += 1
        binary += int(b"\0" in data[:8192])
        matched = [key for key, rule in patterns.items() if rule.search(data)]
        if matched:
            findings.append(
                {
                    "kind": kind,
                    "location": location,
                    "object": object_id,
                    "rules": matched,
                }
            )

    if not history:
        paths = git(
            root, "ls-files", "-z", "--cached", "--others", "--exclude-standard"
        )
        for raw in sorted(set(paths.split(b"\0")) - {b""}):
            path = root / raw.decode("utf-8", "surrogateescape")
            if path.is_symlink():
                inspect(str(path.readlink()).encode(), "symlink", raw.decode())
            elif path.is_file():
                inspect(raw + b"\n" + path.read_bytes(), "file", raw.decode())
    else:
        for ref in git(root, "for-each-ref", "--format=%(refname)").splitlines():
            inspect(ref, "ref", ref.decode())
        objects = {}
        for row in git(root, "rev-list", "--objects", "--all").splitlines():
            sha, _, path = row.partition(b" ")
            objects[sha] = path
        process = subprocess.Popen(
            ["git", "-C", str(root), "cat-file", "--batch"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        )
        try:
            for sha, path in objects.items():
                process.stdin.write(sha + b"\n")
                process.stdin.flush()
                header = process.stdout.readline().split()
                if len(header) != 3:
                    raise RuntimeError("Git object could not be read")
                size = int(header[2])
                data = process.stdout.read(size)
                terminator = process.stdout.read(1)
                if len(data) != size or terminator != b"\n":
                    raise RuntimeError("Git object read was incomplete")
                if header[1] in (b"blob", b"commit", b"tag"):
                    inspect(
                        path + b"\n" + data,
                        header[1].decode(),
                        path.decode("utf-8", "replace"),
                        sha.decode(),
                    )
            process.stdin.close()
            if process.wait() != 0:
                raise RuntimeError("Git object reader failed")
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
            process.stdout.close()
    return {
        "scope": "reachable-history" if history else "working-tree",
        "checked": checked,
        "binary_objects": binary,
        "findings": findings,
        "passed": not findings,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    parser.add_argument("--patterns-file", type=Path, required=True)
    parser.add_argument("--history", action="store_true")
    args = parser.parse_args()
    rules = json.loads(args.patterns_file.read_text())
    if (
        not isinstance(rules, dict)
        or not rules
        or not all(
            isinstance(k, str) and isinstance(v, str) and v for k, v in rules.items()
        )
    ):
        parser.error("policy must be a nonempty JSON object of rule IDs and regexes")
    result = audit(args.repo.resolve(), rules, history=args.history)
    print(json.dumps(result, indent=2))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
