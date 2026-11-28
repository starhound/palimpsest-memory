"""Reproducible work-accounting benchmark for one-file code-index updates.

Run with: python benchmarks/bench_code_index_incremental.py --files 100 1000
Elapsed time is observational; SQL trace counts statements, not VM steps or bytes.
"""
import argparse
import hashlib
import json
import os
import subprocess
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from evaluation.benchmark_provenance import attach_provenance
from palimpsest import parser_identity
from palimpsest.code_index import CodeIndex
from palimpsest.store import Store


class MeasuredIndex(CodeIndex):
    def __init__(self, store):
        self.measurement = {"read_calls": 0, "read_bytes": 0, "parsed_files": 0, "sql_statements": 0}
        super().__init__(store)

    @contextmanager
    def _conn(self, write=True, budget=None):
        with super()._conn(write, budget=budget) as db:
            db.set_trace_callback(self._trace)
            try:
                yield db
            finally:
                db.set_trace_callback(None)

    def _trace(self, statement):
        self.measurement["sql_statements"] += 1

    def _read_source(self, root, rel, max_bytes=2_000_000):
        data = super()._read_source(root, rel, max_bytes=max_bytes)
        if data is not None:
            self.measurement["read_calls"] += 1
            self.measurement["read_bytes"] += len(data)
        return data

    def _extract_python(self, text, path):
        self.measurement["parsed_files"] += 1
        return super()._extract_python(text, path)

    def _extract_text_language(self, text, path, language):
        self.measurement["parsed_files"] += 1
        return super()._extract_text_language(text, path, language)


def snapshot(index):
    with index._conn(write=False) as db:
        return {
            table: [tuple(row) for row in db.execute(query)]
            for table, query in {
                "files": "SELECT path,hash,size,language FROM code_files ORDER BY path",
                "symbols": "SELECT f.path,s.name,s.qualified_name,s.kind,s.line,s.end_line,s.signature FROM code_symbols s JOIN code_files f ON f.id=s.file_id ORDER BY f.path,s.line,s.name",
                "edges": "SELECT f.path,e.target_name,e.kind,e.line,e.resolution,e.precision FROM code_edges e JOIN code_files f ON f.id=e.file_id ORDER BY f.path,e.line,e.target_name,e.kind",
            }.items()
        }


def run_case(files):
    with tempfile.TemporaryDirectory(prefix="palimpsest-index-bench-") as tmp:
        incremental = Path(tmp) / "incremental"
        incremental.mkdir()
        subprocess.run(["git", "init", "-q", str(incremental)], check=True)
        for n in range(files):
            (incremental / f"module_{n:05}.py").write_text(f"def stable_{n}():\n    return {n}\n")
        subprocess.run(["git", "-C", str(incremental), "add", "."], check=True)
        subprocess.run(["git", "-C", str(incremental), "-c", "user.name=Bench", "-c", "user.email=bench@example.invalid", "commit", "-qm", "fixture"], check=True)
        idx = MeasuredIndex(Store(str(Path(tmp) / "incremental.sqlite")))
        idx.index_repository(str(incremental))
        (incremental / "module_00000.py").write_text("def changed():\n    return 987654\n")
        subprocess.run(["git", "-C", str(incremental), "add", "."], check=True)
        subprocess.run(["git", "-C", str(incremental), "-c", "user.name=Bench", "-c", "user.email=bench@example.invalid", "commit", "-qm", "one-file-edit"], check=True)
        idx.measurement = dict.fromkeys(idx.measurement, 0)
        started = time.perf_counter(); result = idx.index_repository(str(incremental)); elapsed = time.perf_counter() - started
        inc_metrics = {**idx.measurement, "elapsed_seconds": elapsed, "result": result}
        inc_snapshot = snapshot(idx)
        idx.measurement = dict.fromkeys(idx.measurement, 0)
        started = time.perf_counter(); noop_result = idx.index_repository(str(incremental)); noop_elapsed = time.perf_counter() - started
        noop_metrics = {**idx.measurement, "elapsed_seconds": noop_elapsed, "result": noop_result}

        # Change the identity policy while keeping bytes fixed. Every existing
        # file must be re-extracted; compare against a fresh store under that identity.
        original_extractor_version = parser_identity.EXTRACTOR_VERSION
        changed_extractor_version = original_extractor_version + "+benchmark-policy-change"
        with patch.object(parser_identity, "EXTRACTOR_VERSION", changed_extractor_version):
            idx.measurement = dict.fromkeys(idx.measurement, 0)
            started = time.perf_counter(); identity_result = idx.index_repository(str(incremental)); identity_elapsed = time.perf_counter() - started
            identity_metrics = {**idx.measurement, "elapsed_seconds": identity_elapsed, "result": identity_result}
            identity_snapshot = snapshot(idx)
            rebuilt = MeasuredIndex(Store(str(Path(tmp) / "identity-full.sqlite")))
            started = time.perf_counter(); rebuilt.index_repository(str(incremental)); rebuilt_elapsed = time.perf_counter() - started
            rebuilt_snapshot = snapshot(rebuilt)
            rebuilt_metrics = {**rebuilt.measurement, "elapsed_seconds": rebuilt_elapsed}
        full = MeasuredIndex(Store(str(Path(tmp) / "full.sqlite")))
        started = time.perf_counter(); full.index_repository(str(incremental)); full_elapsed = time.perf_counter() - started
        full_snapshot = snapshot(full)
        return {"files": files, "incremental": inc_metrics,
                "no_op_control": noop_metrics,
                "identity_invalidation": {"identity_change": {"policy": parser_identity.POLICY,
                    "extractor_version_before": original_extractor_version,
                    "extractor_version_after": changed_extractor_version},
                    **identity_metrics, "fresh_rebuild": rebuilt_metrics,
                    "normalized_source_equal": identity_snapshot == rebuilt_snapshot},
                "full_reindex": {**full.measurement, "elapsed_seconds": full_elapsed},
                "normalized_source_equal": inc_snapshot == full_snapshot}


def fixture_manifest(file_counts):
    manifest = []
    for files in file_counts:
        initial = [
            (f"module_{n:05}.py", f"def stable_{n}():\n    return {n}\n")
            for n in range(files)
        ]
        edited = "def changed():\n    return 987654\n"
        manifest.append({
            "files": files,
            "initial_sha256": hashlib.sha256(
                json.dumps(initial, separators=(",", ":")).encode("utf-8")
            ).hexdigest(),
            "edit_path": "module_00000.py",
            "edit_sha256": hashlib.sha256(edited.encode("utf-8")).hexdigest(),
        })
    return json.dumps(manifest, sort_keys=True, separators=(",", ":"))


def build_report(file_counts):
    cases = [run_case(n) for n in file_counts]
    report = {
        "schema": "palimpsest-code-index-work-v2",
        "benchmark_id": "code-index-incremental-v2",
        "configuration": {"files": list(file_counts), "scenarios": ["one_file_edit", "no_op", "identity_invalidation", "full_reindex"]},
        "engine_base_revision": subprocess.check_output(["git", "merge-base", "HEAD", "origin/master"], text=True).strip(),
        "parser_identity": {
            "policy": parser_identity.POLICY,
            "extractor_version": parser_identity.EXTRACTOR_VERSION,
            "python_fingerprint": parser_identity.fingerprint("python", "module_00000.py"),
        },
        "method": "frozen synthetic Python repos; one-file edit, no-op control, and extractor identity invalidation; fresh SQLite databases; no embeddings are measured or implemented",
        "cases": cases,
        "semantic_outcomes": {
            str(case["files"]): {
                "incremental_matches_full": case["normalized_source_equal"],
                "identity_refresh_matches_full": case["identity_invalidation"]["normalized_source_equal"],
                "no_op_indexes_zero_files": case["no_op_control"]["result"]["files_indexed"] == 0,
            }
            for case in cases
        },
        "performance_metrics": {
            f"{case['files']}.{scenario}.elapsed_seconds": row["elapsed_seconds"]
            for case in cases
            for scenario, row in (
                ("incremental", case["incremental"]),
                ("no_op", case["no_op_control"]),
                ("identity_invalidation", case["identity_invalidation"]),
                ("full_reindex", case["full_reindex"]),
            )
        },
    }
    return attach_provenance(report, {"synthetic_fixture_manifest.json": fixture_manifest(file_counts)})


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--files", nargs="+", type=int, default=[100, 1000])
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    report = build_report(args.files)
    rendered = json.dumps(report, indent=2, sort_keys=True) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True); args.output.write_text(rendered)
    print(rendered, end="")


if __name__ == "__main__":
    main()
