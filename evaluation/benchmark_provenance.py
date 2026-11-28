"""Runtime provenance and conservative comparison for synthetic benchmarks.

Comparisons establish fixture/configuration and semantic agreement first.
Timing is comparable only when the recorded interpreter, SQLite build, and
platform match exactly. This module never updates benchmark baselines.
"""

from __future__ import annotations

import ast
import hashlib
import platform
import sqlite3
import sys
from collections.abc import Mapping

PROVENANCE_SCHEMA = "benchmark-reproducibility-v1"


def fixture_hashes(fixtures: Mapping[str, bytes | str]) -> dict[str, str]:
    """Hash named fixture bytes without embedding fixture content in reports."""
    if not isinstance(fixtures, Mapping) or not fixtures:
        raise ValueError("fixtures must be a non-empty mapping")
    hashes = {}
    for name, value in fixtures.items():
        if not isinstance(name, str) or not name or len(name) > 240:
            raise ValueError("fixture names must be non-empty bounded strings")
        if isinstance(value, str):
            encoded = value.encode("utf-8")
        elif isinstance(value, bytes):
            encoded = value
        else:
            raise ValueError("fixture values must be bytes or text")
        hashes[name] = hashlib.sha256(encoded).hexdigest()
    return dict(sorted(hashes.items()))


def behavior_probes() -> dict:
    """Record stable timestamp/transaction observations without migration."""
    timestamp = sqlite3.connect(":memory:")
    try:
        rendered = timestamp.execute(
            "SELECT strftime('%Y-%m-%dT%H:%M:%fZ', ?)",
            ("2024-02-29T12:34:56.123456Z",),
        ).fetchone()[0]
    finally:
        timestamp.close()

    connection = sqlite3.connect(":memory:")
    try:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("CREATE TABLE explicit_ddl(value TEXT)")
        connection.rollback()
        explicit_ddl_rolled_back = (
            connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='explicit_ddl'"
            ).fetchone()
            is None
        )

        connection.execute("CREATE TABLE implicit_dml(value TEXT)")
        connection.execute("INSERT INTO implicit_dml VALUES('probe')")
        implicit_dml_opened_transaction = connection.in_transaction
        connection.rollback()
        implicit_dml_rolled_back = (
            connection.execute("SELECT count(*) FROM implicit_dml").fetchone()[0] == 0
        )
        autocommit = getattr(connection, "autocommit", None)
        autocommit_description = repr(autocommit)
    finally:
        connection.close()

    return {
        "sqlite_timestamp_input": "2024-02-29T12:34:56.123456Z",
        "sqlite_timestamp_output": rendered,
        "explicit_ddl_rollback": explicit_ddl_rolled_back,
        "implicit_dml_opened_transaction": implicit_dml_opened_transaction,
        "implicit_dml_rollback": implicit_dml_rolled_back,
        "connection_autocommit_api": autocommit_description,
    }


def runtime_provenance() -> dict:
    """Report actual runtime, grammar, platform and SQLite build facts."""
    version = sys.version_info
    grammar_example = ast.parse("value = 1\n")
    connection = sqlite3.connect(":memory:")
    try:
        compile_options = sorted(
            row[0] for row in connection.execute("PRAGMA compile_options")
        )
    finally:
        connection.close()
    return {
        "schema": PROVENANCE_SCHEMA,
        "runtime": {
            "python": {
                "implementation": platform.python_implementation(),
                "version": platform.python_version(),
                "version_full": sys.version,
                "version_info": [version.major, version.minor, version.micro],
                "cache_tag": sys.implementation.cache_tag,
                "grammar_major_minor": f"{version.major}.{version.minor}",
                "ast_probe_type": type(grammar_example).__name__,
            },
            "sqlite": {
                "runtime_version": sqlite3.sqlite_version,
                "runtime_version_info": list(sqlite3.sqlite_version_info),
                "dbapi_level": sqlite3.apilevel,
                "threadsafety": sqlite3.threadsafety,
                "compile_options": compile_options,
            },
            "platform": {
                "system": platform.system(),
                "release": platform.release(),
                "machine": platform.machine(),
                "architecture": platform.architecture()[0],
            },
        },
        "behavior_probes": behavior_probes(),
    }


def attach_provenance(report: dict, fixtures: Mapping[str, bytes | str]) -> dict:
    """Attach reproducibility facts to one report and return the same report."""
    if not isinstance(report, dict):
        raise ValueError("report must be an object")
    report["reproducibility"] = {
        **runtime_provenance(),
        "fixture_sha256": fixture_hashes(fixtures),
    }
    return report


def _performance_environment(report: dict) -> tuple:
    provenance = report.get("reproducibility")
    if (
        not isinstance(provenance, dict)
        or provenance.get("schema") != PROVENANCE_SCHEMA
    ):
        return ()
    runtime = provenance.get("runtime", {})
    python = runtime.get("python", {})
    sqlite = runtime.get("sqlite", {})
    host = runtime.get("platform", {})
    if not all(
        isinstance(value, str) and value
        for value in (
            python.get("implementation"),
            python.get("version_full"),
            sqlite.get("runtime_version"),
            host.get("system"),
            host.get("release"),
            host.get("machine"),
            host.get("architecture"),
        )
    ) or not isinstance(sqlite.get("compile_options"), list):
        return ()
    return (
        python["implementation"],
        python["version_full"],
        sqlite["runtime_version"],
        tuple(sqlite["compile_options"]),
        host["system"],
        host["release"],
        host["machine"],
        host["architecture"],
    )


def compare_benchmark_reports(baseline: dict, candidate: dict) -> dict:
    """Compare semantics before offering any timing comparison."""
    same_benchmark = baseline.get("benchmark_id") == candidate.get("benchmark_id")
    same_config = baseline.get("configuration") == candidate.get("configuration")
    old_provenance = baseline.get("reproducibility", {})
    new_provenance = candidate.get("reproducibility", {})
    same_fixtures = old_provenance.get("fixture_sha256") == new_provenance.get(
        "fixture_sha256"
    ) and bool(old_provenance.get("fixture_sha256"))
    outcomes_present = (
        "semantic_outcomes" in baseline and "semantic_outcomes" in candidate
    )
    outcomes_equal = (
        outcomes_present
        and baseline["semantic_outcomes"] == candidate["semantic_outcomes"]
    )
    inputs_equal = same_benchmark and same_config and same_fixtures
    semantic_passed = inputs_equal and outcomes_equal
    if not semantic_passed:
        status = "blocked_semantic_or_input_mismatch"
        metrics = []
    elif not _performance_environment(baseline) or (
        _performance_environment(baseline) != _performance_environment(candidate)
    ):
        status = "incomparable_environment"
        metrics = []
    else:
        status = "comparable"
        before = baseline.get("performance_metrics", {})
        after = candidate.get("performance_metrics", {})
        metrics = []
        if (
            not isinstance(before, dict)
            or not isinstance(after, dict)
            or set(before) != set(after)
        ):
            status = "invalid_performance_metrics"
        else:
            for name in sorted(before):
                old_value, new_value = before[name], after[name]
                if (
                    isinstance(old_value, bool)
                    or isinstance(new_value, bool)
                    or not isinstance(old_value, (int, float))
                    or not isinstance(new_value, (int, float))
                ):
                    status = "invalid_performance_metrics"
                    metrics = []
                    break
                metrics.append(
                    {
                        "name": name,
                        "baseline": old_value,
                        "candidate": new_value,
                        "delta": new_value - old_value,
                        "ratio": new_value / old_value if old_value else None,
                    }
                )
    return {
        "semantic": {
            "inputs_equal": inputs_equal,
            "outcomes_equal": outcomes_equal,
            "passed": semantic_passed,
        },
        "performance": {
            "status": status,
            "metrics": metrics,
            "environment_policy": "exact Python implementation/version, SQLite runtime/compile options, and platform match",
        },
    }
