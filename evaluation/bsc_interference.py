"""Frozen synthetic BSC bundle characterization; not engine/task evaluation."""

import hashlib
import json
import platform
import subprocess
import sys
from pathlib import Path

from palimpsest import holographic
from palimpsest.holographic import atomic, bundle, similarity


def run():
    manifest = {
        "seed": "palimpsest-bsc-interference-v1",
        "dimensions": [256, 257, 1024, 8192],
        "member_counts": [1, 2, 3, 8, 16, 32],
        "repetitions": 3,
        "nonmembers_per_case": 32,
        "threshold": 0.2,
        "tie_policies": ["native-content-derived", "zero", "one"],
        "symbol_policy": "seed/repetition/member-or-nonmember/ordinal",
        "ranking_tie_policy": "literal-symbol-ascending",
    }
    cases = []
    for repetition in range(manifest["repetitions"]):
        prefix = f"{manifest['seed']}/{repetition}"
        for dimensions in manifest["dimensions"]:
            nonmembers = [f"{prefix}/nonmember/{i}" for i in range(32)]
            for count in manifest["member_counts"]:
                members = [f"{prefix}/member/{i}" for i in range(count)]
                vectors = [atomic(s, dimensions) for s in members]
                for policy in manifest["tie_policies"]:
                    if policy == "native-content-derived":
                        encoded = bundle(vectors, dimensions)
                    else:
                        encoded = 0
                        for bit in range(dimensions):
                            votes = sum((v >> bit) & 1 for v in vectors)
                            if votes * 2 > count or (
                                votes * 2 == count and policy == "one"
                            ):
                                encoded |= 1 << bit
                    scores = [similarity(encoded, v, dimensions) for v in vectors]
                    negatives = [
                        similarity(encoded, atomic(s, dimensions), dimensions)
                        for s in nonmembers
                    ]
                    ranked = sorted(
                        zip(members + nonmembers, scores + negatives, strict=True),
                        key=lambda item: (-item[1], item[0]),
                    )
                    cases.append(
                        {
                            "members_in_top_k": sum(
                                s in members for s, _ in ranked[:count]
                            ),
                            "repetition": repetition,
                            "dimensions": dimensions,
                            "member_count": count,
                            "tie_policy": policy,
                            "members": members,
                            "nonmembers": nonmembers,
                            "member_similarities": scores,
                            "nonmember_similarities": negatives,
                            "members_above_threshold": sum(
                                s >= manifest["threshold"] for s in scores
                            ),
                            "nonmembers_above_threshold": sum(
                                s >= manifest["threshold"] for s in negatives
                            ),
                        }
                    )
    summaries = []
    for dimensions in manifest["dimensions"]:
        for count in manifest["member_counts"]:
            for policy in manifest["tie_policies"]:
                cohort = [
                    c
                    for c in cases
                    if (c["dimensions"], c["member_count"], c["tie_policy"])
                    == (dimensions, count, policy)
                ]
                summary = {
                    "dimensions": dimensions,
                    "member_count": count,
                    "tie_policy": policy,
                    "member_trials": count * manifest["repetitions"],
                    "nonmember_trials": 32 * manifest["repetitions"],
                }
                for field in (
                    "members_above_threshold",
                    "nonmembers_above_threshold",
                    "members_in_top_k",
                ):
                    summary[field] = sum(c[field] for c in cohort)
                summaries.append(summary)
    controls = []
    for dimensions in manifest["dimensions"]:
        a, b, c = [atomic("interference-control:" + s, dimensions) for s in "abc"]
        controls.append(
            {
                "dimensions": dimensions,
                "symbols": ["interference-control:" + s for s in "abc"],
                "repeated_vote_preserves_majority": bundle([a, a, b], dimensions) == a,
                "non_associative": bundle([a, b, c], dimensions)
                != bundle([bundle([a, b], dimensions), c], dimensions),
            }
        )
    canonical = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
    root = Path(__file__).resolve().parents[1]
    head = subprocess.check_output(
        ["git", "-C", str(root), "rev-parse", "HEAD"], text=True, timeout=5
    ).strip()
    dirty = subprocess.check_output(
        ["git", "-C", str(root), "status", "--porcelain", "--untracked-files=normal"],
        text=True,
        timeout=5,
    ).splitlines()
    provenance = {
        "host": platform.node(),
        "cwd": str(Path.cwd().resolve()),
        "repository": str(root),
        "engine_module": str(Path(holographic.__file__).resolve()),
        "python": platform.python_version(),
        "interpreter": sys.executable,
        "git_head": head,
        "dirty": dirty,
        "source_sha256": {
            p: hashlib.sha256((root / p).read_bytes()).hexdigest()
            for p in (
                "palimpsest/domains/bsc/holographic.py",
                "evaluation/bsc_interference.py",
                "scripts/benchmark_bsc_interference.py",
            )
        },
    }
    return {
        "provenance": provenance,
        "controls": controls,
        "summaries": summaries,
        "version": "bsc-interference-v1",
        "manifest": manifest,
        "manifest_sha256": hashlib.sha256(canonical).hexdigest(),
        "cases": cases,
        "semantic_or_task_benefit_measured": False,
        "production_writes": False,
    }
