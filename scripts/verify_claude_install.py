"""Check Claude Code user registration and installed content against this checkout."""

import argparse
import hashlib
import json
import sys
from pathlib import Path

from scripts import build_claude_code_plugin as builder


def _unique(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError
    return result


def verify(rows, local_marketplace=None):
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ValueError
    ident = "palimpsest@" + (local_marketplace or "palimpsest")
    (row,) = [item for item in rows if item.get("id") == ident]
    version = builder.project_version()
    if (
        row.get("enabled") is not True
        or row.get("scope") != "user"
        or row.get("version") != version
    ):
        raise ValueError
    if local_marketplace:
        if row.get("folderVersion") != version:
            raise ValueError
        location = row["readFromFolder"]
    else:
        if row.get("readFromFolder") is not None:
            raise ValueError
        location = row["installPath"]
    root = Path(location)
    if not root.is_absolute() or root.resolve(strict=True) != root:
        raise ValueError
    payload = builder.expected_files()
    # Walk only the expected directories. Never follow plugin symlinks or execute its files.
    files = {Path(name) for name in payload}
    directories = {parent for path in files for parent in path.parents}
    for directory in sorted(directories, key=lambda p: len(p.parts)):
        expected = {
            p.name
            for p in directories | files
            if p != Path(".") and p.parent == directory
        }
        for entry in (root / directory).iterdir():
            expected.remove(entry.name)
            if entry.is_symlink():
                raise ValueError
            relative = entry.relative_to(root)
            if relative in directories:
                if not entry.is_dir():
                    raise ValueError
                continue
            data = payload[relative.as_posix()]
            if (
                not entry.is_file()
                or entry.stat().st_size != len(data)
                or entry.read_bytes() != data
            ):
                raise ValueError
        if expected:
            raise ValueError
    return {
        "id": ident,
        "version": version,
        "source": "local-folder" if local_marketplace else "cache",
        "skill": "palimpsest-memory",
        "sha256": {
            name: hashlib.sha256(data).hexdigest() for name, data in payload.items()
        },
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--local-marketplace",
        help="test a named folder marketplace, not release delivery",
    )
    args = parser.parse_args()
    try:
        rows = json.load(sys.stdin, object_pairs_hook=_unique)
        report = verify(rows, args.local_marketplace)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError):
        print(
            "Claude plugin verification failed: check registration, source and content",
            file=sys.stderr,
        )
        return 1
    print(json.dumps(report, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
