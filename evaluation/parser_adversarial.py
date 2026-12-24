"""Measure bounded parser work and refusal rollback on synthetic code fixtures."""

from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import importlib.util
import json
import os
import platform
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_PATH = ROOT / "evaluation/corpora/parser_adversarial_v1.json"
FIXTURE_SCHEMA = "parser-adversarial-fixtures-v1"
WALL_DEADLINE_SECONDS = 6.0
CPU_LIMIT_SECONDS = 4
RSS_SAMPLE_INTERVAL_SECONDS = 0.01
MAX_SOURCE_BYTES = 2_000_000
MAX_WORKER_OUTPUT_ROWS = 5_000
DECLARATION_COUNT = 12_000
NESTED_DEPTH = 600
PYTHON_NESTED_DEPTH = 80
MALFORMED_PREFIX_DECLARATIONS = 200

LANGUAGE_SPECS = {
    "python": {"suffix": ".py", "grammar_module": None, "package": None},
    "javascript": {
        "suffix": ".js",
        "grammar_module": "tree_sitter_javascript",
        "package": "tree-sitter-javascript",
    },
    "typescript": {
        "suffix": ".ts",
        "grammar_module": "tree_sitter_typescript",
        "package": "tree-sitter-typescript",
    },
    "java": {
        "suffix": ".java",
        "grammar_module": "tree_sitter_java",
        "package": "tree-sitter-java",
    },
    "go": {
        "suffix": ".go",
        "grammar_module": "tree_sitter_go",
        "package": "tree-sitter-go",
    },
    "rust": {
        "suffix": ".rs",
        "grammar_module": "tree_sitter_rust",
        "package": "tree-sitter-rust",
    },
}


def _python_source(kind: str) -> str:
    if kind == "nested":
        body = "    " * PYTHON_NESTED_DEPTH + "return 1\n"
        for depth in reversed(range(PYTHON_NESTED_DEPTH)):
            body = "    " * depth + f"def nested_{depth}():\n" + body
        return body
    if kind == "generated":
        return "".join(
            f"def generated_{index:05d}(value):\n    return value + {index}\n"
            for index in range(DECLARATION_COUNT)
        )
    return (
        _python_source("generated")[:0]
        + "".join(
            f"def generated_{index:03d}():\n    return {index}\n"
            for index in range(MALFORMED_PREFIX_DECLARATIONS)
        )
        + "def malformed(:\n    return None\n"
    )


def _javascript_source(kind: str) -> str:
    if kind == "nested":
        return (
            "function nested_0() {\n"
            + "".join(
                f"function nested_{index}() {{\n" for index in range(1, NESTED_DEPTH)
            )
            + "return 1;\n"
            + "}\n" * NESTED_DEPTH
        )
    if kind == "generated":
        return "".join(
            f"function generated_{index:05d}(value) {{ return value + {index}; }}\n"
            for index in range(DECLARATION_COUNT)
        )
    return (
        "".join(
            f"function generated_{index:03d}() {{ return {index}; }}\n"
            for index in range(MALFORMED_PREFIX_DECLARATIONS)
        )
        + "function malformed( { return 1;\n"
    )


def _typescript_source(kind: str) -> str:
    if kind == "nested":
        return (
            "".join(f"namespace Nested{index} {{\n" for index in range(NESTED_DEPTH))
            + "const value: number = 1;\n"
            + "}\n" * NESTED_DEPTH
        )
    if kind == "generated":
        return "".join(
            f"function generated_{index:05d}(value: number): number {{ return value + {index}; }}\n"
            for index in range(DECLARATION_COUNT)
        )
    return (
        "".join(
            f"function generated_{index:03d}(): number {{ return {index}; }}\n"
            for index in range(MALFORMED_PREFIX_DECLARATIONS)
        )
        + "function malformed(: number { return 1; }\n"
    )


def _java_source(kind: str) -> str:
    if kind == "nested":
        return (
            "".join(f"class Nested{index} {{\n" for index in range(NESTED_DEPTH))
            + "int value;\n"
            + "}\n" * NESTED_DEPTH
        )
    if kind == "generated":
        return "\n".join(
            f"class Generated{index:05d} {{ int value() {{ return {index}; }} }}"
            for index in range(DECLARATION_COUNT)
        )
    return (
        "\n".join(
            f"class Generated{index:03d} {{ int value() {{ return {index}; }} }}"
            for index in range(MALFORMED_PREFIX_DECLARATIONS)
        )
        + "\nclass Malformed { int broken( { }\n"
    )


def _go_source(kind: str) -> str:
    if kind == "nested":
        return (
            "package main\nfunc nested() int { return "
            + "f(" * NESTED_DEPTH
            + "1"
            + ")" * NESTED_DEPTH
            + " }\n"
        )
    if kind == "generated":
        return "package main\n" + "".join(
            f"func generated_{index:05d}(value int) int {{ return value + {index} }}\n"
            for index in range(DECLARATION_COUNT)
        )
    return (
        "package main\n"
        + "".join(
            f"func generated_{index:03d}() int {{ return {index} }}\n"
            for index in range(MALFORMED_PREFIX_DECLARATIONS)
        )
        + "func malformed( { return 1 }\n"
    )


def _rust_source(kind: str) -> str:
    if kind == "nested":
        return (
            "".join(f"mod nested_{index} {{\n" for index in range(NESTED_DEPTH))
            + "pub const VALUE: i32 = 1;\n"
            + "}\n" * NESTED_DEPTH
        )
    if kind == "generated":
        return "".join(
            f"pub fn generated_{index:05d}(value: i32) -> i32 {{ value + {index} }}\n"
            for index in range(DECLARATION_COUNT)
        )
    return (
        "".join(
            f"pub fn generated_{index:03d}() -> i32 {{ {index} }}\n"
            for index in range(MALFORMED_PREFIX_DECLARATIONS)
        )
        + "pub fn malformed( -> i32 { 1 }\n"
    )


GENERATORS = {
    "python": _python_source,
    "javascript": _javascript_source,
    "typescript": _typescript_source,
    "java": _java_source,
    "go": _go_source,
    "rust": _rust_source,
}


def _parser_availability(language: str) -> dict:
    spec = LANGUAGE_SPECS[language]
    if language == "python":
        return {
            "status": "available",
            "implementation": "python-ast",
            "version": platform.python_version(),
        }
    try:
        tree_sitter_available = importlib.util.find_spec("tree_sitter") is not None
        grammar_available = importlib.util.find_spec(spec["grammar_module"]) is not None
    except (ImportError, ValueError):
        tree_sitter_available = grammar_available = False
    if not tree_sitter_available or not grammar_available:
        return {
            "status": "unavailable",
            "implementation": "fallback-lexer",
            "reason": "tree-sitter runtime or language grammar not installed",
            "runtime_available": tree_sitter_available,
            "grammar_available": grammar_available,
        }
    try:
        version = importlib.metadata.version(spec["package"])
    except importlib.metadata.PackageNotFoundError:
        return {
            "status": "unidentifiable",
            "implementation": "tree-sitter-unversioned",
            "reason": "installed grammar has no package version metadata",
        }
    return {
        "status": "available",
        "implementation": spec["package"],
        "version": version,
        "runtime_version": importlib.metadata.version("tree-sitter"),
    }


def _baseline_source(language: str) -> str:
    return {
        "python": "def baseline():\n    return 1\n",
        "javascript": "function baseline() { return 1; }\n",
        "typescript": "function baseline(): number { return 1; }\n",
        "java": "class Baseline { int baseline() { return 1; } }\n",
        "go": "package main\nfunc baseline() int { return 1 }\n",
        "rust": "fn baseline() -> i32 { 1 }\n",
    }[language]


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _commit_fixture(repo: Path, relative_path: str, source: str, label: str) -> None:
    target = repo / relative_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(source, encoding="utf-8")
    _git(repo, "add", relative_path)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "-qm",
            label,
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _index_snapshot(database: Path) -> tuple[str, dict[str, int]]:
    with closing(sqlite3.connect(database)) as db:
        table_names = [
            row[0]
            for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'code_%' ORDER BY name"
            )
        ]
        data = {}
        counts = {}
        for name in table_names:
            quoted = '"' + name.replace('"', '""') + '"'
            rows = db.execute(f"SELECT * FROM {quoted} ORDER BY rowid").fetchall()
            normalized = [
                [value.hex() if isinstance(value, bytes) else value for value in row]
                for row in rows
            ]
            data[name] = normalized
            counts[name] = len(rows)
    digest = hashlib.sha256(
        json.dumps(
            data, sort_keys=True, separators=(",", ":"), ensure_ascii=True
        ).encode()
    ).hexdigest()
    return digest, counts


def _indexed_parser_outcome(
    database: Path, repository: Path, relative_path: str
) -> str | None:
    with closing(sqlite3.connect(database)) as db:
        row = db.execute(
            "SELECT b.snapshot FROM code_upstream_backends b "
            "JOIN code_repositories r ON r.id=b.repository_id WHERE r.path=?",
            (str(repository.resolve()),),
        ).fetchone()
    if row is None:
        return None
    try:
        manifest = json.loads(row[0])
    except (TypeError, ValueError):
        return None
    outcomes = manifest.get("parse_outcomes") if isinstance(manifest, dict) else None
    item = outcomes.get(relative_path) if isinstance(outcomes, dict) else None
    return item.get("outcome") if isinstance(item, dict) else None


def _process_memory(pid: int) -> tuple[int, int] | None:
    try:
        lines = Path(f"/proc/{pid}/status").read_text().splitlines()
    except OSError:
        return None
    values = {}
    for line in lines:
        if line.startswith(("VmHWM:", "VmRSS:")):
            parts = line.split()
            if len(parts) >= 3:
                values[parts[0][:-1]] = int(parts[1]) * 1024
    rss = values.get("VmRSS")
    high_water = values.get("VmHWM", rss)
    return (rss, high_water) if rss is not None and high_water is not None else None


def _process_tree_memory(root_pid: int) -> tuple[int, int] | None:
    """Sample live process-tree RSS and sum each process's observed high-water."""
    pending = [root_pid]
    seen = set()
    live_rss = 0
    high_water_sum = 0
    found = False
    while pending:
        pid = pending.pop()
        if pid in seen:
            continue
        seen.add(pid)
        memory = _process_memory(pid)
        if memory is not None:
            live_rss += memory[0]
            high_water_sum += memory[1]
            found = True
        try:
            children = Path(f"/proc/{pid}/task/{pid}/children").read_text().split()
        except OSError:
            children = []
        pending.extend(int(child) for child in children if child.isdigit())
    return (live_rss, high_water_sum) if found else None


def _preexec_cpu_limit() -> None:
    try:
        import resource

        resource.setrlimit(
            resource.RLIMIT_CPU, (CPU_LIMIT_SECONDS, CPU_LIMIT_SECONDS + 1)
        )
    except (ImportError, OSError, ValueError):
        pass


def _run_worker(database: Path, repo: Path) -> dict:
    command = [
        sys.executable,
        "-m",
        "evaluation.parser_probe_worker",
        str(database),
        str(repo),
    ]
    started = time.monotonic()
    process = subprocess.Popen(
        command,
        cwd=ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
        preexec_fn=_preexec_cpu_limit if os.name == "posix" else None,
    )
    peak = None
    process_tree_high_water_sum = None
    deadline_hit = False
    while process.poll() is None:
        sampled = _process_tree_memory(process.pid)
        if sampled is not None:
            peak = max(peak or 0, sampled[0])
            process_tree_high_water_sum = max(
                process_tree_high_water_sum or 0, sampled[1]
            )
        if time.monotonic() - started >= WALL_DEADLINE_SECONDS:
            deadline_hit = True
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, AttributeError):
                process.kill()
            break
        time.sleep(RSS_SAMPLE_INTERVAL_SECONDS)
    try:
        stdout, stderr = process.communicate(timeout=1)
    except subprocess.TimeoutExpired:
        process.kill()
        stdout, stderr = process.communicate()
    elapsed = time.monotonic() - started
    sampled = _process_tree_memory(process.pid)
    if sampled is not None:
        peak = max(peak or 0, sampled[0])
        process_tree_high_water_sum = max(process_tree_high_water_sum or 0, sampled[1])
    worker_report = None
    if stdout.strip():
        try:
            worker_report = json.loads(stdout.strip().splitlines()[-1])
        except ValueError:
            worker_report = None
    leader_peak = worker_report.get("peak_rss_bytes") if worker_report else None
    if type(leader_peak) is int:
        peak = max(peak or 0, leader_peak)
    if deadline_hit:
        status = "deadline_exceeded"
    elif worker_report and worker_report.get("status") == "refused":
        status = "parser_refused"
    elif process.returncode == -getattr(signal, "SIGXCPU", 24):
        status = "cpu_limit_exceeded"
    elif (
        process.returncode == 0
        and worker_report
        and worker_report.get("status") == "completed"
    ):
        status = "completed"
    else:
        status = "worker_exited_nonzero"
    return {
        "status": status,
        "exception": worker_report.get("exception") if worker_report else None,
        "error_code": worker_report.get("error_code") if worker_report else None,
        "parser_outcome": worker_report.get("parser_outcome")
        if worker_report
        else None,
        "returncode": process.returncode,
        "elapsed_ms": round(elapsed * 1000, 3),
        "deadline_seconds": WALL_DEADLINE_SECONDS,
        "deadline_hit": deadline_hit,
        "peak_rss_bytes": peak,
        "rss_method": "linux-proc-process-tree-vmrss-sample+sum-vmhwm"
        if Path("/proc").exists()
        else "index-worker-ru_maxrss",
        "process_tree_high_water_sum_bytes": process_tree_high_water_sum,
        "worker_files_indexed": (
            worker_report.get("result", {}).get("files_indexed")
            if worker_report
            else None
        ),
        "worker_file_count": (
            worker_report.get("result", {}).get("file_count") if worker_report else None
        ),
        "stderr_nonempty": bool(stderr.strip()),
    }


def _run_case(language: str, kind: str, spec: dict) -> dict:
    source = GENERATORS[language](kind)
    encoded = source.encode("utf-8")
    fixture = spec["fixtures"][kind]
    availability = _parser_availability(language)
    if len(encoded) > MAX_SOURCE_BYTES:
        return {
            "language": language,
            "fixture": kind,
            "fixture_version": fixture["version"],
            "fixture_sha256": hashlib.sha256(encoded).hexdigest(),
            "source_bytes": len(encoded),
            "status": "fixture_exceeds_fixed_input_limit",
            "parser_availability": availability,
            "test_status": "invalid_fixture",
        }
    with tempfile.TemporaryDirectory(prefix="parser-adversarial-") as directory:
        root = Path(directory)
        repo = root / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        relative_path = "src/probe" + LANGUAGE_SPECS[language]["suffix"]
        _commit_fixture(repo, relative_path, _baseline_source(language), "baseline")
        from palimpsest.code_index import CodeIndex
        from palimpsest.store import Store

        database = root / "memory.sqlite3"
        baseline_index = CodeIndex(Store(database))
        baseline_index.index_repository(repo)
        before_digest, before_counts = _index_snapshot(database)
        _commit_fixture(repo, relative_path, source, kind)
        outcome = _run_worker(database, repo)
        after_digest, after_counts = _index_snapshot(database)
        indexed_outcome = _indexed_parser_outcome(database, repo, relative_path)
        refused = outcome["status"] in {
            "parser_refused",
            "deadline_exceeded",
            "cpu_limit_exceeded",
            "worker_exited_nonzero",
        }
        table_equal = after_digest == before_digest if refused else None
        if outcome["status"] == "completed":
            test_status = "measured"
        elif (
            outcome["status"]
            in {
                "parser_refused",
                "deadline_exceeded",
                "cpu_limit_exceeded",
            }
            and table_equal
        ):
            test_status = "refusal_rollback_verified"
        elif outcome["status"] in {
            "parser_refused",
            "deadline_exceeded",
            "cpu_limit_exceeded",
        }:
            test_status = "refusal_rollback_failed"
        else:
            test_status = "worker_failure"
        if availability["status"] == "unavailable":
            test_status = "grammar_unavailable_fallback_" + test_status
        elif availability["status"] == "unidentifiable":
            test_status = "grammar_unidentifiable_" + test_status
        return {
            "language": language,
            "fixture": kind,
            "fixture_version": fixture["version"],
            "fixture_sha256": hashlib.sha256(encoded).hexdigest(),
            "source_bytes": len(encoded),
            "parser_availability": availability,
            "status": outcome["status"],
            "test_status": test_status,
            "exception": outcome["exception"],
            "error_code": outcome["error_code"],
            "parser_outcome": outcome["parser_outcome"] or indexed_outcome,
            "returncode": outcome["returncode"],
            "elapsed_ms": outcome["elapsed_ms"],
            "deadline_seconds": outcome["deadline_seconds"],
            "deadline_hit": outcome["deadline_hit"],
            "peak_rss_bytes": outcome["peak_rss_bytes"],
            "process_tree_high_water_sum_bytes": outcome[
                "process_tree_high_water_sum_bytes"
            ],
            "rss_method": outcome["rss_method"],
            "worker_files_indexed": outcome["worker_files_indexed"],
            "worker_file_count": outcome["worker_file_count"],
            "index_tables_before_sha256": before_digest,
            "index_tables_after_sha256": after_digest,
            "index_table_row_counts_before": before_counts,
            "index_table_row_counts_after": after_counts,
            "index_equal_after_refusal": table_equal,
            "refusal_rollback_verified": table_equal is True,
            "stderr_nonempty": outcome["stderr_nonempty"],
        }


def run_suite(fixture_path: Path = FIXTURE_PATH) -> dict:
    fixture_bytes = fixture_path.read_bytes()
    if len(fixture_bytes) > 128_000:
        raise ValueError("fixture registry exceeds the fixed size limit")
    fixture = json.loads(fixture_bytes)
    if fixture.get("schema_version") != FIXTURE_SCHEMA:
        raise ValueError("unknown parser adversarial fixture registry")
    limits = fixture.get("limits")
    if (
        not isinstance(limits, dict)
        or limits.get("max_source_bytes") != MAX_SOURCE_BYTES
        or limits.get("max_worker_output_rows") != MAX_WORKER_OUTPUT_ROWS
        or limits.get("worker_wall_deadline_seconds") != WALL_DEADLINE_SECONDS
        or limits.get("worker_cpu_limit_seconds") != CPU_LIMIT_SECONDS
        or limits.get("max_declaration_count") != DECLARATION_COUNT
        or limits.get("nested_depth") != NESTED_DEPTH
        or limits.get("python_nested_depth") != PYTHON_NESTED_DEPTH
        or limits.get("malformed_prefix_declarations") != MALFORMED_PREFIX_DECLARATIONS
    ):
        raise ValueError("fixture registry does not match fixed safety thresholds")
    try:
        from palimpsest.parser_worker import MAX_OUTPUT_ROWS
    except ImportError:
        MAX_OUTPUT_ROWS = None
    if MAX_OUTPUT_ROWS is not None and MAX_OUTPUT_ROWS != MAX_WORKER_OUTPUT_ROWS:
        raise ValueError("parser worker row ceiling differs from fixture registry")
    if set(fixture.get("languages", {})) != set(LANGUAGE_SPECS):
        raise ValueError("fixture languages do not match the pinned language matrix")
    cases = [
        _run_case(language, kind, spec)
        for language, spec in fixture["languages"].items()
        for kind in ("nested", "generated", "malformed")
    ]
    unavailable = [
        row["language"]
        for row in cases
        if row["parser_availability"]["status"] != "available"
    ]
    return {
        "schema_version": "parser-adversarial-report-v1",
        "source_revision": subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
        ).strip(),
        "source_files_sha256": {
            name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest()
            if (ROOT / name).is_file()
            else None
            for name in (
                "palimpsest/domains/repositories/code_index.py",
                "palimpsest/domains/operations/parsers.py",
                "palimpsest/parser_worker.py",
            )
        },
        "harness_files_sha256": {
            name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest()
            for name in (
                "evaluation/parser_adversarial.py",
                "evaluation/parser_probe_worker.py",
                "evaluation/corpora/parser_adversarial_v1.json",
            )
        },
        "fixture_registry_sha256": hashlib.sha256(fixture_bytes).hexdigest(),
        "runtime": {
            "python_version": platform.python_version(),
            "python_implementation": platform.python_implementation(),
            "sqlite_version": sqlite3.sqlite_version,
            "platform": sys.platform,
        },
        "fixed_limits": {
            "max_source_bytes": MAX_SOURCE_BYTES,
            "max_worker_output_rows": MAX_WORKER_OUTPUT_ROWS,
            "declaration_count": DECLARATION_COUNT,
            "nested_depth": NESTED_DEPTH,
            "python_nested_depth": PYTHON_NESTED_DEPTH,
            "malformed_prefix_declarations": MALFORMED_PREFIX_DECLARATIONS,
            "worker_wall_deadline_seconds": WALL_DEADLINE_SECONDS,
            "worker_cpu_limit_seconds": CPU_LIMIT_SECONDS,
            "rss_sample_interval_ms": int(RSS_SAMPLE_INTERVAL_SECONDS * 1000),
        },
        "summary": {
            "attempted": len(cases),
            "completed": sum(row["status"] == "completed" for row in cases),
            "parser_refused": sum(row["status"] == "parser_refused" for row in cases),
            "deadline_exceeded": sum(
                row["status"] == "deadline_exceeded" for row in cases
            ),
            "cpu_limit_exceeded": sum(
                row["status"] == "cpu_limit_exceeded" for row in cases
            ),
            "refusal_rollbacks_verified": sum(
                row["refusal_rollback_verified"] for row in cases
            ),
            "refusal_rollback_failures": sum(
                row["test_status"] == "refusal_rollback_failed" for row in cases
            ),
            "unavailable_or_unidentifiable_languages": sorted(set(unavailable)),
            "unavailable_is_not_a_pass": True,
        },
        "cases": cases,
        "limitations": [
            "One isolated local run per generated source per language; RSS and elapsed values are observations, not service-level guarantees.",
            "A deadline is the fixed parent wall-clock kill boundary; it does not prove a native parser has an internal deadline.",
            "The corpus is synthetic and bounded below the existing 2,000,000-byte file admission cap.",
            "Unavailable or unidentifiable optional grammars are marked unavailable/unidentifiable rather than passed via fallback.",
            "Malformed syntax that completes with zero symbols is a completed parse outcome, not a refusal or rollback case.",
        ],
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    report = run_suite()
    rendered = json.dumps(report, indent=2, sort_keys=True) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered)
    print(rendered, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
