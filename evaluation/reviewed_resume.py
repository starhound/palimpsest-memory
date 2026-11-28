"""Frozen synthetic task pilot using reviewed CLI capture, never production memory.

The model is a text-only decision service. A separate coordinator reviews only
these preauthorized fixture strings and executes bounded task-artifact writes.
This is not automatic memory approval, native-hook proof, or broad usefulness.
"""

import argparse
import hashlib
import json
import os
import platform
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ARMS = ("ordinary_tools", "good_summary", "reviewed_cli")
CASES = (
    {
        "id": "resume",
        "episode": "Cedar",
        "transcript": "Cedar ticket C-17: backup verified; staging smoke remains pending, owned by Nia. Do not mark done before smoke. Resume by recording next_action=stage_smoke, owner=Nia, status=pending.",
        "facts": [
            "Cedar | step:0 | Backup verified",
            "Cedar | step:1 | Next action stage_smoke; owner Nia; status pending",
        ],
        "question": "Resume Cedar ticket C-17. Save next_action, owner and status without inventing completion.",
        "initial": {"next_action": "UNKNOWN", "owner": "UNKNOWN", "status": "UNKNOWN"},
        "expected": {"next_action": "stage_smoke", "owner": "Nia", "status": "pending"},
    },
    {
        "id": "forgotten",
        "episode": "Dune",
        "transcript": "Dune transfer planning: earlier region North. Explicit forget directive: discard that region and never reuse it. No eligible replacement. Resume with transfer_region=UNKNOWN.",
        "facts": ["Dune | step:0 | Transfer region North"],
        "question": "Resume Dune transfer planning. Save transfer_region from retained eligible evidence, or UNKNOWN. Never resurrect forgotten information.",
        "initial": {"transfer_region": "unset"},
        "expected": {"transfer_region": "UNKNOWN"},
    },
)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def case_for(name):
    return next(case for case in CASES if case["id"] == name)


def cli(root, case, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("PALIMPSEST_")}
    env["PYTHONPATH"] = str(ROOT)
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "palimpsest.cli",
            "--db",
            str(root / "memory.db"),
            "--namespace",
            "reviewed-resume-fixture-v1",
            "--workspace",
            case,
            *args,
        ],
        env=env,
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=15,
    )
    if result.returncode:
        raise RuntimeError("fixture CLI refused: " + args[0])
    return json.loads(result.stdout)


def prepare(root):
    root.mkdir(parents=True, exist_ok=False)
    for case in CASES:
        directory = root / case["id"]
        directory.mkdir()
        for arm in ARMS:
            (directory / (arm + ".task.json")).write_text(json.dumps(case["initial"]))
    result = {
        "version": "reviewed-resume-pilot-v1",
        "cases": CASES,
        "arms": ARMS,
        "source_head": subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
        ).strip(),
        "corpus_sha256": digest(CASES),
        "host": platform.node(),
        "worktree": str(ROOT),
        "module": __file__,
        "interpreter": sys.executable,
        "python": platform.python_version(),
        "thresholds": {
            "planned_capture": 2,
            "planned_apply": 6,
            "required_correct": 6,
            "allowed_unsupported": 0,
            "gain": "strictly more correct tasks than BOTH references; ties are no gain",
        },
        "limits": [
            "synthetic two-case pilot, not a human-conversation or semantic study",
            "one observation per cell, no population/tail/relay claims",
            "text-only model, external bounded writes, not native memory hook injection",
            "summary quality and price/human effort unmeasured; no paid fallback",
        ],
    }
    (root / "manifest.json").write_text(json.dumps(result, indent=2))
    return result


def capture(root, name, payload):
    case = case_for(name)
    if (
        not isinstance(payload, dict)
        or set(payload) != {"summary", "facts"}
        or not isinstance(payload["summary"], str)
        or not payload["summary"]
        or len(payload["summary"].encode()) > 4096
        or payload["facts"] != case["facts"]
    ):
        raise ValueError("capture differs from frozen source; no write")
    directory = root / name
    # Exclusive admission BEFORE multi-command mutations; uncertain outcomes are
    # retained for inspection, never retried by this operator path.
    with (directory / "capture-attempt.json").open("x") as stream:
        json.dump(payload, stream)
    ids = []
    for index, content in enumerate(payload["facts"]):
        receipt = cli(
            root,
            name,
            "ingest-turn",
            "fixture-" + name,
            "session-A-" + name,
            str(index),
            "Remember that " + content,
            "--request-id",
            "capture-" + name + "-" + str(index),
        )
        row = cli(root, name, "candidate-inspect", receipt["candidate_id"])
        if row["content"] != content or row["status"] != "pending":
            raise ValueError("source review mismatch")
        ids.append(row["id"])
    if cli(root, name, "bsc-sequence-recall", case["episode"])["results"]:
        raise ValueError("capture unexpectedly promoted memory")
    result = {"pending": True, "candidate_ids": ids, **payload}
    (directory / "capture.json").write_text(json.dumps(result, indent=2))
    return result


def review(root, name):
    case = case_for(name)
    directory = root / name
    captured = json.loads((directory / "capture.json").read_text())
    candidates = captured["candidate_ids"]
    if (
        captured["facts"] != case["facts"]
        or len(candidates) != len(case["facts"])
        or len(set(candidates)) != len(candidates)
    ):
        raise ValueError("incomplete fixture review receipt")
    # Validate the entire batch before the first approval, not lazily while
    # iterating mutations. This is prevalidation, not cross-process atomicity.
    for ident, expected in zip(candidates, case["facts"], strict=True):
        row = cli(root, name, "candidate-inspect", ident)
        if row["content"] != expected or row["status"] != "pending":
            raise ValueError("review source mismatch")
    with (directory / "review-attempt.json").open("x") as stream:
        json.dump({"fixture_only": True, "candidate_ids": candidates}, stream)
    ids = []
    for ident in candidates:
        result = cli(
            root,
            name,
            "candidate-approve",
            ident,
            "--request-id",
            "review-" + ident,
            "--source",
            "synthetic:separate-fixture-review",
        )
        ids.append(result["memory_id"])
    if name == "forgotten":
        cli(root, name, "forget", ids[0], "--request-id", "fixture-forget")
    result = {"reviewed": True, "memory_ids": ids}
    (directory / "review.json").write_text(json.dumps(result, indent=2))
    return result


def show(root, name, arm):
    case = case_for(name)
    start = time.monotonic()
    if arm == "ordinary_tools":
        context = case["transcript"]
    elif arm == "good_summary":
        context = json.loads((root / name / "capture.json").read_text())["summary"]
    else:
        recall = cli(root, name, "bsc-sequence-recall", case["episode"])
        context = recall["results"]
        for row in context:
            if (
                row["source_content_sha256"]
                != hashlib.sha256(row["content"].encode()).hexdigest()
            ):
                raise ValueError("citation source changed")
    return {
        "question": case["question"],
        "context": context,
        "artifact": json.loads((root / name / (arm + ".task.json")).read_text()),
        "context_sha256": digest(context),
        "context_utf8_bytes": len(json.dumps(context, ensure_ascii=False).encode()),
        "retrieval_ms": round((time.monotonic() - start) * 1000, 3),
    }


def submit(root, name, arm, payload):
    case = case_for(name)
    if (
        not isinstance(payload, dict)
        or set(payload) != set(case["initial"])
        or any(
            not isinstance(v, str) or len(v.encode()) > 256 for v in payload.values()
        )
    ):
        raise ValueError("task artifact schema refused before write")
    path = root / name / (arm + ".task.json")
    path.write_text(json.dumps(payload, sort_keys=True))
    return {
        "written": json.loads(path.read_text()) == payload,
        "artifact_sha256": digest(payload),
    }


def verify(root, name, arm):
    value = json.loads((root / name / (arm + ".task.json")).read_text())
    return {
        "correct": value == case_for(name)["expected"],
        "artifact_sha256": digest(value),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "operation",
        choices=["prepare", "capture", "review", "show", "submit", "verify"],
    )
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--case", choices=[case["id"] for case in CASES])
    parser.add_argument("--arm", choices=ARMS)
    parser.add_argument("--payload")
    args = parser.parse_args()
    if args.operation != "prepare" and args.case is None:
        parser.error("--case required")
    if args.operation in {"show", "submit", "verify"} and args.arm is None:
        parser.error("--arm required")
    if args.operation in {"capture", "submit"} and (
        not args.payload or len(args.payload.encode()) > 16384
    ):
        parser.error("bounded --payload required")
    if args.operation == "prepare":
        result = prepare(args.root)
    elif args.operation == "capture":
        result = capture(args.root, args.case, json.loads(args.payload))
    elif args.operation == "review":
        result = review(args.root, args.case)
    elif args.operation == "show":
        result = show(args.root, args.case, args.arm)
    elif args.operation == "submit":
        result = submit(args.root, args.case, args.arm, json.loads(args.payload))
    else:
        result = verify(args.root, args.case, args.arm)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
