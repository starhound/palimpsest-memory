"""Read-only full-suite prerequisites; no installs, services or engine DB access."""

import argparse
import hashlib
import importlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HERMES_HASHES = json.loads(
    (ROOT / "tests/fixtures/hermes_context_eb8421b.json").read_text()
)["source_sha256"]
MODULES = (
    "yaml",
    "mcp",
    "httpx",
    "cryptography",
    "tree_sitter",
    "tree_sitter_javascript",
    "tree_sitter_typescript",
    "tree_sitter_go",
    "tree_sitter_rust",
    "tree_sitter_java",
)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--hermes-source", default=os.environ.get("PALIMPSEST_HERMES_SOURCE")
    )
    parser.add_argument("--temp-dir", default=os.environ.get("TMPDIR"))
    parser.add_argument("--min-temp-free-bytes", type=int, default=268435456)
    parser.add_argument(
        "--fixture-workers",
        type=int,
        default=2,
        help="number of concurrent discovery workers that may use temporary storage",
    )
    args = parser.parse_args(argv)
    if args.min_temp_free_bytes <= 0:
        parser.error("--min-temp-free-bytes must be positive")
    if args.fixture_workers <= 0:
        parser.error("--fixture-workers must be positive")
    checks = []

    def record(ident, ok, action):
        checks.append({"id": ident, "ok": bool(ok), "action": action if not ok else ""})

    record(
        "python",
        sys.version_info >= (3, 10),
        "Run this command with the suite's Python >=3.10 interpreter.",
    )
    for module in MODULES:
        try:
            importlib.import_module(module)
            ok = True
        except Exception:
            ok = False
        record(
            "module." + module,
            ok,
            "Install requirements-hermes-test.txt (PyYAML) into the isolated suite interpreter."
            if module == "yaml"
            else "Install .[mcp,audit,code] into the isolated suite interpreter (httpx included by MCP).",
        )
    for tool in ("git", "ruff"):
        executable = (
            os.environ.get("RUFF_BIN") if tool == "ruff" else None
        ) or shutil.which(tool)
        ok = False
        if executable:
            try:
                result = subprocess.run(
                    [executable, "--version"],
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=False,
                )
                ok = result.returncode == 0 and (
                    result.stdout.strip() == "ruff 0.14.3"
                    if tool == "ruff"
                    else result.stdout.startswith("git version ")
                )
            except (OSError, subprocess.SubprocessError):
                pass
        action = (
            "Install requirements-lint.txt in an isolated tool venv; put ruff 0.14.3 on PATH or set RUFF_BIN."
            if tool == "ruff"
            else "Install Git and make its executable available on PATH."
        )
        record(tool, ok, action)

    source = Path(args.hermes_source) if args.hermes_source else None
    record(
        "hermes.source",
        source is not None and source.is_dir(),
        "Set PALIMPSEST_HERMES_SOURCE (or --hermes-source) to the read-only eb8421b Hermes checkout.",
    )
    for name, expected in sorted(HERMES_HASHES.items()):
        ok = False
        try:
            if source is not None:
                with (source / name).open("rb") as stream:
                    digest = hashlib.sha256()
                    for block in iter(lambda: stream.read(65536), b""):
                        digest.update(block)
                ok = digest.hexdigest() == expected
        except OSError:
            pass
        record(
            "hermes." + name,
            ok,
            "Restore the pinned eb8421ba9864cd58b0cf246cdffc6d45f6949372 source in a separate checkout; do not patch the active runtime.",
        )

    directory = args.temp_dir if args.temp_dir is not None else tempfile.gettempdir()
    total = None
    try:
        usage = shutil.disk_usage(directory)
        free = usage.free
        total = usage.total
        capacity_ok = free >= args.min_temp_free_bytes
    except OSError:
        free = None
        capacity_ok = False
    record(
        "temp.capacity",
        capacity_ok,
        "Select an existing temporary directory with the requested free bytes; no space is reserved by this check.",
    )
    try:
        with tempfile.TemporaryFile(dir=directory) as probe:
            probe.write(b"palimpsest-suite-preflight")
            probe.flush()
        writable = True
    except OSError:
        writable = False
    record(
        "temp.writable",
        writable,
        "Set TMPDIR (or --temp-dir) to a writable disposable local directory; the probe cleans up only its own file.",
    )
    report = {
        "version": "suite-preflight-v1",
        "ready": all(c["ok"] for c in checks),
        "interpreter": sys.executable,
        "python": list(sys.version_info[:3]),
        "temp_free_bytes": free,
        "temp_total_bytes": total,
        "min_temp_free_bytes": args.min_temp_free_bytes,
        "fixture_workers": args.fixture_workers,
        "checks": checks,
    }
    print(json.dumps(report, sort_keys=True))
    return 0 if report["ready"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
