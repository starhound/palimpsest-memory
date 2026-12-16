#!/usr/bin/env python3
"""Check audit-table structure, source links, and optional-extra coverage."""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOC = ROOT / "docs/020-defaults-matrix.md"


def fail(message: str) -> None:
    print(f"coverage error: {message}", file=sys.stderr)
    raise SystemExit(1)


def main() -> int:
    text = DOC.read_text(encoding="utf-8")
    lines = text.splitlines()
    header_index = next((i for i, line in enumerate(lines) if line.startswith("| ID |")), None)
    if header_index is None:
        fail("matrix table header not found")
    header = [cell.strip() for cell in lines[header_index].strip().strip("|").split("|")]
    required = ["ID", "Optional capability / controls", "Default", "Prerequisite", "Override / opt-out", "Safe fallback", "Acceptance command", "Source evidence"]
    if header != required:
        fail(f"table columns differ: {header!r}")
    rows = []
    for line in lines[header_index + 2:]:
        if not line.startswith("|"):
            break
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) != len(required):
            fail(f"malformed row: {line}")
        rows.append(cells)
    if not rows:
        fail("no capability rows")
    ids = [row[0] for row in rows]
    if len(ids) != len(set(ids)):
        fail("duplicate capability ID")
    for row in rows:
        if not re.fullmatch(r"[a-z][a-z0-9-]+", row[0]):
            fail(f"invalid capability ID {row[0]!r}")
        for label, value in zip(required[1:], row[1:]):
            if not value or value == "—":
                fail(f"{row[0]} has empty {label}")
        if "`" not in row[6]:
            fail(f"{row[0]} has no executable acceptance command")
        for module in re.findall(r"tests\.([a-zA-Z0-9_]+)", row[6]):
            if not (ROOT / "tests" / f"{module}.py").is_file():
                fail(f"{row[0]} acceptance test module does not exist: tests.{module}")
        links = re.findall(r"\[[^\]]+\]\(([^)]+)\)", row[7])
        if not links:
            fail(f"{row[0]} has no linked source evidence")
        for link in links:
            if link.startswith(("http://", "https://", "#")):
                continue
            target = (DOC.parent / link.split("#", 1)[0]).resolve()
            if not target.is_file():
                fail(f"{row[0]} source link does not exist: {link}")

    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    match = re.search(r"(?ms)^\[project\.optional-dependencies\]\s*\n(.*?)(?=^\[|\Z)", pyproject)
    if not match:
        fail("optional dependency table missing")
    extras = re.findall(r"(?m)^([a-zA-Z0-9_-]+)\s*=\s*\[", match.group(1))
    for extra in extras:
        if not any(f"extra:{extra}" in row[0] or re.search(rf"\b{re.escape(extra)}\b", row[1]) for row in rows):
            fail(f"declared optional extra is not represented: {extra}")
    print(f"coverage OK: {len(rows)} capability rows; {len(extras)} optional extras; {len(ids)} unique IDs; all source links resolve")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
