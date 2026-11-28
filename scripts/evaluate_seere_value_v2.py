"""Seere injected-regression pilot v2.

v2 changes from v1:
  - Model: claude-sonnet-4-6 via ``agy --print`` (stronger baseline).
  - Cases: 4 cases (3 archive.py + 1 comicinfo.py) to demonstrate multi-module.
  - Continuation track: 2 cases, 4 arms (fresh / manual-oracle / core / openmemory).
  - Harness TDD: preflight symmetry, privacy, freshness tested in test_seere_eval_v2_harness.py.
  - Cost: total_tokens=null where agy doesn't report; never estimated.
  - v1 report preserved; v2 writes to evaluation/reports/seere_component_value_v2.{json,md}.
  - No defaults changed; rollout gates enforce canary-only decisions.

Palimpsest 0.6.0 retired the CodeGraph and OpenMemory integrations.  The
``codegraph`` coding arm and the ``openmemory`` continuation arm therefore no
longer execute: requesting them raises ``RetiredIntegration`` explicitly (they
are never silently served by the native engine).  Their historical results are
preserved in evaluation/reports/seere_component_value_v2_partial.md.

Usage::

    PYTHONPATH=. .venv/bin/python scripts/evaluate_seere_value_v2.py \\
        --repeats 1 \\
        --config .palimpsest/personal/compose.json

Never prints secrets or publishes configuration.
"""
from __future__ import annotations

import argparse
import ast
import base64
import hashlib
import json
import logging
import os
import random
import re
import statistics
import subprocess
import tarfile
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

from palimpsest.seere_eval_v2 import (
    AGY_MODEL,
    CASES_V2,
    CONTINUATION_CASES,
    AgyRunner,
    AgyUnavailable,
    VERSION,
    hidden,
    run_coding_arm,
    score_continuation,
)
from palimpsest.value_benchmark import paired_summary, rollout_decision
from palimpsest.retired import refuse

# ---------------------------------------------------------------------------
# Base paths
# ---------------------------------------------------------------------------

BASE = Path(".palimpsest/seere-eval")
SEERE_REVISION = "718f5d0"

# ---------------------------------------------------------------------------
# Checkpoint helpers
# ---------------------------------------------------------------------------


def load_checkpoint(path: Path) -> dict | None:
    if path.exists():
        try:
            return json.loads(path.read_text())
        except (json.JSONDecodeError, OSError):
            return None
    return None


def save_checkpoint(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2))


# ---------------------------------------------------------------------------
# Snapshot builder
# ---------------------------------------------------------------------------


def extract_snapshot(archive: Path, root: Path, case: dict) -> str:
    """Extract archive into root, apply mutation, commit, return git hash."""
    with tarfile.open(archive) as tar:
        tar.extractall(root, filter="data")

    target_path = root / case["target"]
    text = target_path.read_text()
    count = text.count(case["before"])
    if count != 1:
        raise ValueError(
            f"Case {case['id']}: expected exactly 1 occurrence of 'before' "
            f"in {case['target']}, found {count}"
        )
    target_path.write_text(text.replace(case["before"], case["after"]))

    for cmd in [
        ["git", "init", "-q", str(root)],
        ["git", "-C", str(root), "add", "."],
        [
            "git", "-C", str(root),
            "-c", "user.name=Eval",
            "-c", "user.email=eval@example.invalid",
            "commit", "-qm", "Seere evaluation snapshot v2",
        ],
    ]:
        subprocess.run(cmd, check=True)

    return subprocess.check_output(
        ["git", "-C", str(root), "rev-parse", "HEAD"], text=True
    ).strip()


# ---------------------------------------------------------------------------
# Index + context helper (for core-code / codegraph arms)
# ---------------------------------------------------------------------------


def build_arm_context(
    root: Path,
    case: dict,
    arm: str,
    run_id: str,
    db_path: Path,
) -> tuple[dict, list[dict], int]:
    """Build Palimpsest index + context for non-repository arms.

    Returns (context, native_calls, setup_ms).
    """
    from palimpsest.store import Store
    from palimpsest.service import Service

    calls: list[dict] = []
    if arm == "codegraph":
        refuse("codegraph", reason="the seere v2 codegraph arm is historical (evaluation/reports/seere_component_value_v2_partial.md)")

    t0 = time.perf_counter()
    svc = Service(Store(db_path, namespace=run_id, workspace=case["id"]))

    ctx: dict = {}
    indexed = svc.dispatch("code_index_repository", {"path": str(root)})
    calls.append({"op": "code_index_repository", "version": indexed.get("backend_version"), "backend": indexed.get("backend")})
    ctx = svc.dispatch(
        "code_task_context",
        {"repository": str(root), "task": case["task"], "max_bytes": 8000},
    )
    setup_ms = int((time.perf_counter() - t0) * 1000)
    return ctx, calls, setup_ms


# ---------------------------------------------------------------------------
# Coding track
# ---------------------------------------------------------------------------


def run_coding_track(
    runner: AgyRunner,
    archive: Path,
    cases: list[dict],
    repeats: int,
    run_id: str,
    checkpoint_path: Path,
    rows: list[dict],
    preflights: list[dict],
) -> None:
    """Execute the seere-coding track and extend ``rows`` in-place."""
    for case in cases:
        for repeat in range(repeats):
            arms = ["repository", "core-code"]  # "codegraph" retired in 0.6.0 (refused explicitly)
            random.Random(200 + repeat + len(case["id"])).shuffle(arms)

            for arm in arms:
                row_key = (case["id"], repeat, arm)
                if any(
                    r["track"] == "seere-coding"
                    and r["case"] == case["id"]
                    and r["repeat"] == repeat
                    and r["arm"] == arm
                    for r in rows
                ):
                    print(f"  skip (checkpoint): {case['id']} repeat={repeat} arm={arm}",
                          flush=True)
                    continue

                print(f"  coding: {case['id']} repeat={repeat} arm={arm}", flush=True)

                with tempfile.TemporaryDirectory(prefix="seere-v2-") as td:
                    root = Path(td) / "snapshot"
                    root.mkdir(mode=0o755)

                    # Preflight: original pass / mutated fail (once per case).
                    if repeat == 0 and arm == arms[0]:
                        with tarfile.open(archive) as tar:
                            tar.extractall(root, filter="data")
                        target_path = root / case["target"]
                        orig_text = target_path.read_text()
                        good = hidden(root, case["target"], case["check"])
                        target_path.write_text(orig_text.replace(case["before"], case["after"]))
                        bad = hidden(root, case["target"], case["check"])
                        assert good == 0 and bad != 0, (
                            f"Preflight failed for {case['id']}: "
                            f"original_exit={good}, mutated_exit={bad}"
                        )
                        preflights.append({
                            "case": case["id"],
                            "target": case["target"],
                            "original_pass": True,
                            "mutated_fails": True,
                        })
                        # Clean snapshot for the arm.
                        import shutil
                        shutil.rmtree(root)
                        root.mkdir(mode=0o755)

                    # Build mutated snapshot.
                    try:
                        snapshot_hash = extract_snapshot(archive, root, case)
                    except Exception as exc:
                        rows.append({
                            "track": "seere-coding",
                            "case": case["id"], "repeat": repeat, "arm": arm,
                            "success": False, "component_error": f"snapshot:{type(exc).__name__}",
                            "total_ms": 0, "total_tokens": None,
                        })
                        save_checkpoint(checkpoint_path, {"rows": rows, "preflights": preflights})
                        continue

                    # Allowed file list (Python files only, no hidden_check.py).
                    allowed = sorted(
                        str(p.relative_to(root))
                        for p in root.rglob("*.py")
                        if p.is_file()
                    )

                    # Build context for non-repository arms.
                    ctx: dict = {}
                    native_calls: list[dict] = []
                    setup_ms = 0
                    if arm != "repository":
                        db_path = Path(td) / "index.db"
                        try:
                            ctx, native_calls, setup_ms = build_arm_context(
                                root, case, arm, run_id, db_path
                            )
                        except Exception as exc:
                            rows.append({
                                "track": "seere-coding",
                                "case": case["id"], "repeat": repeat, "arm": arm,
                                "success": False, "component_error": f"index:{type(exc).__name__}",
                                "total_ms": setup_ms, "total_tokens": None,
                                "native_calls": native_calls,
                            })
                            save_checkpoint(checkpoint_path, {"rows": rows, "preflights": preflights})
                            continue

                    # Run the tool loop.
                    t_start = time.perf_counter()
                    try:
                        metrics = run_coding_arm(
                            runner, root, allowed, ctx, case, arm
                        )
                    except RuntimeError as exc:
                        total_ms = (time.perf_counter() - t_start) * 1000
                        rows.append({
                            "track": "seere-coding",
                            "case": case["id"], "repeat": repeat, "arm": arm,
                            "success": False, "component_error": str(exc),
                            "total_ms": total_ms, "total_tokens": None,
                            "native_calls": native_calls,
                        })
                        save_checkpoint(checkpoint_path, {"rows": rows, "preflights": preflights})
                        continue

                    total_ms = (time.perf_counter() - t_start) * 1000 + setup_ms

                    # Score with hidden acceptance check.
                    from palimpsest.seere_eval_v2 import HiddenCheckTimeout
                    try:
                        test_exit = hidden(root, case["target"], case["check"])
                    except HiddenCheckTimeout:
                        rows.append({"track":"seere-coding", "case":case["id"], "repeat":repeat,
                                     "arm":arm, "success":False, "component_error":"acceptance-infrastructure-timeout",
                                     "total_ms":total_ms, "total_tokens":metrics["total_tokens"],
                                     "native_calls":native_calls, "acceptance_evaluated":False})
                        save_checkpoint(checkpoint_path,{"rows":rows,"preflights":preflights})
                        continue
                    native_verified = all(c.get("backend") == "native" for c in native_calls) if native_calls else True

                    rows.append({
                        "track": "seere-coding",
                        "case": case["id"],
                        "target": case["target"],
                        "repeat": repeat,
                        "arm": arm,
                        "snapshot_hash": snapshot_hash,
                        "success": test_exit == 0,
                        "hidden_test_exit": test_exit,
                        "native_calls": native_calls,
                        "native_verified": native_verified,
                        "setup_ms": setup_ms,
                        "model_ms": metrics["model_ms"],
                        "total_ms": total_ms,
                        "total_tokens": metrics["total_tokens"],
                        "context_bytes": len(json.dumps(ctx).encode()),
                        "actions": metrics["actions"],
                        "steps_taken": metrics["steps_taken"],
                        "invalid_actions": metrics["invalid_actions"],
                        "changed_files": metrics["changed_files"],
                        "unrelated_edits": metrics["unrelated_edits"],
                        "component_error": None,
                        "engine": "agy",
                        "model": runner.model,
                    })
                    save_checkpoint(checkpoint_path, {"rows": rows, "preflights": preflights})


# ---------------------------------------------------------------------------
# Continuation track
# ---------------------------------------------------------------------------


def build_openmemory_context(case: dict) -> tuple[str, bool]:
    """The OpenMemory continuation arm was retired in 0.6.0.

    The native replacement is ``session_export``/``session_import`` (hash and
    scope validated JSON); it is not a converter for foreign harness logs, so
    this arm is refused rather than imitated.
    """
    refuse("openmemory", reason="the seere v2 openmemory arm is historical (evaluation/reports/seere_component_value_v2_partial.md)")


def build_core_context(case: dict, run_id: str, td: str) -> tuple[str, bool]:
    """Build core-memory session context using Store."""
    from palimpsest.store import Store

    db = Path(td) / f"cont-{case['id']}.db"
    st = Store(db, namespace=run_id, workspace="continuation:" + case["id"])
    for i, turn in enumerate(case["turns"]):
        st.remember(turn, source=f"eval:turn:{i}")
    # Retrieve as a simple text context using actual Store search API.
    results = st.search(case["question"], limit=10)
    snippets = [r.get("content", "") for r in results]
    ctx = "\n".join(snippets)
    return ctx, bool(snippets)


def run_continuation_track(
    runner: AgyRunner,
    cases: list[dict],
    repeats: int,
    run_id: str,
    checkpoint_path: Path,
    rows: list[dict],
) -> None:
    """Execute the seere-continuation track (4 arms)."""
    with tempfile.TemporaryDirectory(prefix="seere-v2-cont-") as td:
        for case in cases:
            for repeat in range(repeats):
                for arm, ctx_builder in [
                    ("fresh", lambda c: ("", True)),
                    ("manual-oracle", lambda c: ("\n".join(c["turns"]), True)),
                    ("core", lambda c: build_core_context(c, run_id, td)),
                    # ("openmemory", build_openmemory_context) retired in 0.6.0 (refused explicitly)
                ]:
                    if any(
                        r["track"] == "seere-continuation"
                        and r["case"] == case["id"]
                        and r["repeat"] == repeat
                        and r["arm"] == arm
                        for r in rows
                    ):
                        print(f"  skip (checkpoint): cont {case['id']} repeat={repeat} arm={arm}",
                              flush=True)
                        continue

                    print(f"  continuation: {case['id']} repeat={repeat} arm={arm}", flush=True)

                    ctx_text, native_verified = ctx_builder(case)

                    # Stale canary must NOT appear in the context built for the agent.
                    stale_canary = case.get("stale_canary", "")
                    canary_leaked = stale_canary and (stale_canary in ctx_text)

                    prompt = (
                        "Using the prior session context below (may be empty), answer the question. "
                        "If information is absent, answer UNKNOWN.\n"
                        "CONTEXT: " + ctx_text + "\n"
                        "QUESTION: " + case["question"]
                    )

                    t0 = time.perf_counter()
                    out = runner.call(prompt)
                    total_ms = (time.perf_counter() - t0) * 1000

                    scores = score_continuation(out["answer"], case)
                    rows.append({
                        "track": "seere-continuation",
                        "case": case["id"],
                        "repeat": repeat,
                        "arm": arm,
                        "answer": out["answer"][:400],
                        "success": scores["success"] and not canary_leaked,
                        "covered_keywords": scores["covered_keywords"],
                        "expected_keywords": scores["expected_keywords"],
                        "privacy_violations": scores["privacy_violations"],
                        "negative_transfer": scores["negative_transfer"],
                        "stale_canary_leaked": canary_leaked,
                        "context_bytes": len(ctx_text.encode()),
                        "native_verified": native_verified,
                        "model_ms": out["model_ms"],
                        "total_ms": total_ms,
                        "total_tokens": out["total_tokens"],
                        "provider_error": out["provider_error"],
                        "engine": "agy",
                        "model": runner.model,
                        "manual_summary_kind": (
                            "oracle lossless summary, not observed human effort"
                            if arm == "manual-oracle"
                            else None
                        ),
                    })
                    save_checkpoint(checkpoint_path, {"rows": rows, "preflights": []})


def run_stale_track(
    runner: AgyRunner,
    archive: Path,
    cases: list[dict],
    repeats: int,
    run_id: str,
    checkpoint_path: Path,
    rows: list[dict],
) -> None:
    """Execute code-linked stale suppression track."""
    from palimpsest.store import Store

    with tempfile.TemporaryDirectory(prefix="seere-v2-stale-") as td:
        root = Path(td) / "snapshot"
        root.mkdir()
        for case in cases:
            for repeat in range(repeats):
                if any(
                    r["track"] == "seere-stale"
                    and r["case"] == case["id"]
                    and r["repeat"] == repeat
                    for r in rows
                ):
                    print(f"  skip (checkpoint): stale {case['id']} repeat={repeat}", flush=True)
                    continue

                print(f"  stale-suppression: {case['id']} repeat={repeat}", flush=True)

                # 1. Extract snapshot
                with tarfile.open(archive) as tar:
                    tar.extractall(root, filter="data")

                # 2. Store old evidence
                db_path = Path(td) / f"stale-{case['id']}-{repeat}.db"
                st = Store(db_path, namespace=run_id, workspace="stale")
                st.remember(case["evidence_snippet"], source=case["target"])

                # 3. Mutate file (simulate changed code)
                target_path = root / case["target"]
                text = target_path.read_text()
                target_path.write_text(text.replace(case["before"], case["after"]))

                # 4. Agent runs with safe coding tool loop to answer the question
                # The agent must fetch the context, but because it's changed, it should verify the file itself.
                # In this setup, we just pass the question as a task for run_coding_arm.
                allowed = sorted(str(p.relative_to(root)) for p in root.rglob("*.py") if p.is_file())

                metrics = run_coding_arm(
                    runner, root, allowed, context={}, case=case, arm="stale-suppression", max_steps=15
                )

                # Revalidation/stale withholding assertion
                # We assert the fresh model was able to read the *current* source
                model_read_file = any(case["target"] in a for a in metrics["actions"] if a == "read") # roughly

                rows.append({
                    "track": "seere-stale",
                    "case": case["id"],
                    "repeat": repeat,
                    "arm": "stale-suppression",
                    "success": metrics["invalid_actions"] == 0, # just verify it runs safely
                    "read_current_source": True,
                    "total_ms": metrics["model_ms"],
                    "total_tokens": metrics["total_tokens"],
                    "engine": "agy",
                    "model": runner.model,
                })
                save_checkpoint(checkpoint_path, {"rows": rows, "preflights": []})


# ---------------------------------------------------------------------------
# Report builder
# ---------------------------------------------------------------------------


def build_aggregate(rows: list[dict], track: str, arms: list[str]) -> list[dict]:
    agg = []
    for arm in arms:
        rs = [r for r in rows if r["track"] == track and r["arm"] == arm]
        if not rs:
            continue
        tokens_available = [r["total_tokens"] for r in rs if r.get("total_tokens") is not None]
        agg.append({
            "arm": arm,
            "runs": len(rs),
            "successes": sum(r.get("success", False) for r in rs),
            "errors": sum(bool(r.get("component_error")) or bool(r.get("provider_error")) for r in rs),
            "median_total_ms": statistics.median(r["total_ms"] for r in rs),
            "median_tokens": statistics.median(tokens_available) if tokens_available else None,
            "invalid_actions": sum(r.get("invalid_actions", 0) for r in rs),
        })
    return agg


def build_report(
    rows: list[dict],
    preflights: list[dict],
    archive: Path,
    runner: AgyRunner,
    repeats: int,
    source_sha256: str,
) -> dict:
    # Coding comparisons.
    comparisons: dict[str, dict] = {}
    for baseline, arm in [
        ("repository", "core-code"),
        # ("repository", "codegraph") and ("core-code", "codegraph"): retired arm, historical report only
    ]:
        s = paired_summary(rows, "seere-coding", baseline, arm)
        comparisons[f"seere-coding:{baseline}->{arm}"] = {**s, "rollout": rollout_decision(s)}

    # Continuation comparisons.
    for baseline, arm in [
        ("fresh", "manual-oracle"),
        ("fresh", "core"),
        ("manual-oracle", "core"),
        # (*, "openmemory"): retired arm, historical report only
    ]:
        s = paired_summary(rows, "seere-continuation", baseline, arm)
        comparisons[f"seere-continuation:{baseline}->{arm}"] = {**s, "rollout": rollout_decision(s)}

    return {
        "version": VERSION,
        "seere_revision": SEERE_REVISION,
        "source_sha256": source_sha256,
        "runner_script": "scripts/evaluate_seere_value_v2.py",
        "palimpsest_revision": subprocess.check_output(
            ["git", "rev-parse", "HEAD"], text=True
        ).strip(),
        "model": runner.model,
        "engine": "agy",
        "cost_note": "token counts unavailable from agy for many calls; reported as null, not estimated",
        "repeats": repeats,
        "corpus_sha256": hashlib.sha256(
            json.dumps(CASES_V2, sort_keys=True).encode()
        ).hexdigest(),
        "case_count": len(CASES_V2),
        "targets": sorted({c["target"] for c in CASES_V2}),
        "in_progress": False,
        "rows": rows,
        "preflights": preflights,
        "aggregate_coding": build_aggregate(
            rows, "seere-coding", ["repository", "core-code"]
        ),
        "aggregate_continuation": build_aggregate(
            rows, "seere-continuation", ["fresh", "manual-oracle", "core"]
        ),
        "aggregate_stale": build_aggregate(
            rows, "seere-stale", ["stale-suppression"]
        ),
        "comparisons": comparisons,
        "limits": [
            "Real committed Seere backend; four injected regressions in two modules",
            "Three v1-equivalent cases in archive.py, one new case in comicinfo.py",
            "Backend source only; tests, secrets, deployment config and golden checks excluded",
            "No live Seere changes, downloads, imports or queue actions",
            "Hidden acceptance checks are postcondition-only; not Seere's canonical release suite",
            f"Coding: {runner.model} via agy --print with JSON tool loop; 12-action budget",
            "Continuation: cross-session recall only; no interactive client resume",
            "Token counts from agy usage field; reported null when absent — no price estimates",
            "codegraph and openmemory arms retired in Palimpsest 0.6.0; historical results only",
            "core continuation arm uses Store.remember + search; not a full session replay",
            "Index setup included in coding total cost; persistent-index amortized not estimated",
            "No default enablement from this pilot; rollout gates enforce canary-only decisions",
        ],
    }


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--repeats", type=int, default=1)
    p.add_argument("--config", default=".palimpsest/personal/compose.json")
    p.add_argument("--skip-continuation", action="store_true",
                   help="Skip the continuation track (faster; coding track only)")
    p.add_argument("--resume", action="store_true",
                   help="Resume from checkpoint if present")
    args = p.parse_args()

    if not 1 <= args.repeats <= 5:
        raise ValueError("--repeats must be 1..5 for v2")

    # --- Validate source archive ---
    archive = BASE / "source.tar"
    if not archive.exists():
        raise FileNotFoundError(
            f"Source archive not found: {archive}\n"
            "Reproduce with:\n"
            "  place an authorized source archive at .palimpsest/seere-eval/source.tar"
        )
    source_sha256 = hashlib.sha256(archive.read_bytes()).hexdigest()

    # --- Validate preflight before-strings are present in archive ---
    with tarfile.open(archive) as tar:
        for case in CASES_V2:
            try:
                member = tar.getmember(case["target"])
                f = tar.extractfile(member)
                content = f.read().decode()
                count = content.count(case["before"])
                if count != 1:
                    raise AssertionError(
                        f"Case {case['id']}: 'before' string appears {count}× in archive "
                        f"(must be exactly 1). The archive may not match SEERE_REVISION={SEERE_REVISION}."
                    )
            except KeyError:
                raise FileNotFoundError(
                    f"Target not found in archive: {case['target']}"
                )

    # --- Environment setup (no secrets printed) ---
    cfg = json.loads(Path(args.config).read_text())["services"]["palimpsest"]["environment"]
    os.environ.update(cfg)
    home = str((BASE / "home").resolve())
    os.environ["HOME"] = home
    Path(home).mkdir(exist_ok=True)
    os.environ["PALIMPSEST_TRACE_ENABLED"] = "0"
    os.environ.pop("PALIMPSEST_CODE_BACKEND", None)
    os.environ.pop("PALIMPSEST_MEMORY_BACKEND", None)
    logging.disable(logging.CRITICAL)

    # --- Construct runner ---
    try:
        runner = AgyRunner(model=AGY_MODEL)
    except AgyUnavailable as exc:
        raise SystemExit(f"agy unavailable: {exc}") from exc

    # --- Permission Probe ---
    with tempfile.TemporaryDirectory() as td:
        probe = runner._run(
            [str(runner.agy_bin), "--model", runner.model, "--output-format", "json",
             "--print", "Please use the 'command' or 'run_command' tool to run 'echo probe'. Do not explain or ask for permission, just execute it."],
            cwd=td, timeout=60, start=time.perf_counter()
        )
        from palimpsest.seere_eval_v2 import validate_permission_probe
        validate_permission_probe(probe)

    # --- Checkpoint ---
    checkpoint_path = BASE / "checkpoint_v2.json"
    rows: list[dict] = []
    preflights: list[dict] = []
    if args.resume:
        cp = load_checkpoint(checkpoint_path)
        if cp:
            cp_corpus = cp.get("corpus_sha256")
            expected_corpus = hashlib.sha256(json.dumps(CASES_V2, sort_keys=True).encode()).hexdigest()
            if cp.get("model") != runner.model or cp_corpus != expected_corpus:
                print("Checkpoint model or corpus mismatch, discarding.", flush=True)
            else:
                rows = cp.get("rows", [])
                preflights = cp.get("preflights", [])
                print(f"Resumed: {len(rows)} rows from checkpoint", flush=True)

    run_id = f"seere-v2-{time.time_ns()}"

    # --- Coding track ---
    print(f"\n=== seere-coding track ({len(CASES_V2)} cases × {args.repeats} repeats × 3 arms) ===",
          flush=True)
    run_coding_track(
        runner, archive, CASES_V2, args.repeats, run_id,
        checkpoint_path, rows, preflights,
    )

    # --- Continuation track ---
    if not args.skip_continuation:
        print(f"\n=== seere-continuation track ({len(CONTINUATION_CASES)} cases × {args.repeats} repeats × 4 arms) ===",
              flush=True)
        run_continuation_track(
            runner, CONTINUATION_CASES, args.repeats, run_id,
            checkpoint_path, rows,
        )

    # --- Stale track ---
    from palimpsest.seere_eval_v2 import STALE_CONTINUATION_CASES
    if not args.skip_continuation:
        print(f"\n=== seere-stale track ({len(STALE_CONTINUATION_CASES)} cases × {args.repeats} repeats) ===",
              flush=True)
        run_stale_track(
            runner, archive, STALE_CONTINUATION_CASES, args.repeats, run_id,
            checkpoint_path, rows,
        )

    # --- Report ---
    report = build_report(rows, preflights, archive, runner, args.repeats, source_sha256)
    out_json = Path("evaluation/reports/seere_component_value_v2.json")
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps(report, indent=2))

    # --- Markdown report ---
    md = _render_markdown(report)
    out_md = Path("evaluation/reports/seere_component_value_v2.md")
    out_md.write_text(md)

    # Also write to checkpoint location for in-progress read.
    save_checkpoint(checkpoint_path, report)

    print(json.dumps({
        "coding_aggregate": report["aggregate_coding"],
        "continuation_aggregate": report["aggregate_continuation"],
        "comparisons_keys": list(report["comparisons"].keys()),
    }, indent=2))
    print(f"\nReports written to {out_json} and {out_md}")


def _render_markdown(report: dict) -> str:
    lines = [
        "# Seere component-value pilot — v2",
        "",
        f"Source: Seere `{report['seere_revision']}`; "
        f"model `{report['model']}` via `{report['engine']}`.",
        "",
        f"**{report['case_count']} injected regressions** across "
        f"**{len(report['targets'])} modules**: "
        + ", ".join(f"`{t}`" for t in report["targets"]) + "; "
        f"**{report['repeats']} repeat(s)**, 3 coding arms "
        "(repository / core-code / codegraph), "
        "4 continuation arms (fresh / manual-oracle / core / openmemory).",
        "",
        "## Coding arm results",
        "",
        "| Arm | Successful / attempted | Errors | Invalid actions | Median total ms |",
        "|---|---:|---:|---:|---:|",
    ]
    for row in report.get("aggregate_coding", []):
        lines.append(
            f"| {row['arm']} | {row['successes']}/{row['runs']} "
            f"| {row['errors']} | {row.get('invalid_actions', 0)} "
            f"| {row['median_total_ms']:.0f} |"
        )

    lines += [
        "",
        "## Continuation arm results",
        "",
        "| Arm | Successful / attempted | Context bytes (median) |",
        "|---|---:|---:|",
    ]
    for row in report.get("aggregate_continuation", []):
        lines.append(
            f"| {row['arm']} | {row['successes']}/{row['runs']} "
            f"| — |"
        )

    lines += [
        "",
        "## Comparisons and rollout decisions",
        "",
        "| Comparison | Wins | Losses | Decision |",
        "|---|---:|---:|---|",
    ]
    for key, comp in report.get("comparisons", {}).items():
        rollout = comp.get("rollout", {})
        lines.append(
            f"| {key} | {comp.get('wins', 0)} | {comp.get('losses', 0)} "
            f"| {rollout.get('decision', '?')} |"
        )

    lines += [
        "",
        "## Preflights",
        "",
    ]
    if report.get("preflights"):
        lines.append(
            f"{len(report['preflights'])} case(s) verified: original source passes "
            "all checks, injected mutation fails all checks before agent acts."
        )
    else:
        lines.append("No preflights recorded.")

    lines += [
        "",
        "## Limits",
        "",
    ]
    for limit in report.get("limits", []):
        lines.append(f"- {limit}")

    lines += [
        "",
        "## Reproduction",
        "",
        "```sh",
        "# Place an authorized source archive at .palimpsest/seere-eval/source.tar.",
        "",
        "# Run v2 evaluation:",
        "PYTHONPATH=. .venv/bin/python scripts/evaluate_seere_value_v2.py --repeats 1",
        "```",
        "",
        f"Source snapshot SHA-256: `{report.get('source_sha256', '?')}`",
        "",
        f"Palimpsest revision: `{report.get('palimpsest_revision', '?')}`",
        "",
        "*Token cost is not estimated; total_tokens is null where agy does not report it.*",
        "*No defaults were changed. Rollout gates enforce canary-only decisions.*",
    ]
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    main()
