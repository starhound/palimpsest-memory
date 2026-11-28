"""Pinned scoped lint/format gate; inventory is diagnostic, never a waiver."""

import argparse
import json
import os
import shutil
import subprocess
import sys
from collections import Counter
from pathlib import Path

VERSION = "0.14.3"
RULES = "E4,E7,E9,F,I,B,UP,RUF,SIM905"
ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inventory", action="store_true")
    args = parser.parse_args()
    ruff = os.environ.get("RUFF_BIN") or shutil.which("ruff")
    if not ruff:
        parser.exit(2, "Install requirements-lint.txt in an isolated tool venv.\n")
    version = subprocess.run(
        [ruff, "--version"], capture_output=True, text=True, check=True
    )
    if version.stdout.strip() != f"ruff {VERSION}":
        parser.exit(2, f"This gate requires ruff {VERSION}.\n")
    if args.inventory:
        paths = subprocess.check_output(
            ["git", "ls-files", "--", "*.py"], cwd=ROOT, text=True
        ).splitlines()
        result = subprocess.run(
            [
                ruff,
                "check",
                "--isolated",
                "--target-version",
                "py310",
                "--select",
                RULES,
                "--output-format",
                "json",
                *paths,
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode not in (0, 1):
            sys.stderr.write(result.stderr)
            return result.returncode
        findings = json.loads(result.stdout)
        by_file = Counter(
            str(Path(item["filename"]).relative_to(ROOT)) for item in findings
        )
        print(
            json.dumps(
                {
                    "ruff": VERSION,
                    "rules": RULES,
                    "tracked_python_files": len(paths),
                    "total": len(findings),
                    "by_rule": dict(
                        sorted(Counter(item["code"] for item in findings).items())
                    ),
                    "by_file": dict(sorted(by_file.items())),
                },
                indent=2,
            )
        )
        return 0
    config = str(ROOT / "ruff.toml")
    for command in (
        [ruff, "check", "--config", config, "."],
        [ruff, "format", "--check", "--config", config, "."],
    ):
        result = subprocess.run(command, cwd=ROOT, check=False)
        if result.returncode:
            return result.returncode
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
