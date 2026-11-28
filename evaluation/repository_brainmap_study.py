"""Frozen, read-only study protocol for text vs WholeAtlas source navigation.

This module prepares evidence and provides a bounded read-only evidence
broker. It never calls a model. Subscription trials are a separate, explicitly
gated operation run by the approved manager after protocol review.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE_REVISION = "4b3fa04797088369baaf8f19ad71d8d9aebf3958"
TASK_PATH = ROOT / "evaluation/repository_brainmap_tasks_v1.json"
HISTORICAL_CORPUS_PATH = ROOT / "evaluation/repository_tasks.json"
MAX_LINE_COUNT = 80
MAX_EVIDENCE_BYTES = 12_000
SOURCE_GROUPS = {
    "Replay contracts": {
        "evaluation/replay_harness.py",
        "evaluation/test_replay_harness.py",
    },
    "Memory evidence budgets": {
        "palimpsest/improvements.py",
        "tests/test_p1_memory_semantics.py",
    },
    "Remote client contracts": {
        "palimpsest/client.py",
        "tests/test_global_server.py",
    },
}


def digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def git_show(path: str) -> bytes:
    return subprocess.check_output(
        ["git", "-C", str(ROOT), "show", f"{SOURCE_REVISION}:{path}"],
        stderr=subprocess.PIPE,
    )


def load_tasks() -> dict:
    tasks = json.loads(TASK_PATH.read_text())
    historical = json.loads(HISTORICAL_CORPUS_PATH.read_text())
    historic_ids = {case["id"] for case in historical["cases"]}
    cases = tasks.get("cases")
    if tasks.get("schema_version") != "repository-brainmap-tasks-v1" or not cases:
        raise ValueError("unsupported or empty brain-map task corpus")
    ids = [case.get("id") for case in cases]
    if len(set(ids)) != len(ids) or set(ids) != historic_ids:
        raise ValueError("study cases must match the pinned historical repository corpus")
    allowed = {path for group in SOURCE_GROUPS.values() for path in group}
    for case in cases:
        if case.get("target") not in allowed or case.get("test_file") not in allowed:
            raise ValueError("task file is outside the indexed fixture allowlist")
        if not case.get("query") or not case.get("symbol"):
            raise ValueError("task question and rubric target are required")
    return tasks


def text_graph_context() -> dict:
    """Plain-text equivalent of the source/document points shown in the UI."""
    nodes = []
    edges = []
    for label, paths in SOURCE_GROUPS.items():
        source_id = "source:" + label
        nodes.append({"type": "source", "label": label})
        for path in sorted(paths):
            nodes.append({"type": "document", "path": path})
            edges.append({"from": source_id, "to": "document:" + path, "type": "contains"})
    return {"nodes": nodes, "edges": edges}


def evidence(task_id: str, path: str, start_line: int, line_count: int) -> dict:
    tasks = load_tasks()
    if task_id not in {case["id"] for case in tasks["cases"]}:
        raise ValueError("unknown task")
    allowed = {file for group in SOURCE_GROUPS.values() for file in group}
    if path not in allowed:
        raise ValueError("path is outside the public repository fixture")
    if type(start_line) is not int or start_line < 1:
        raise ValueError("start_line must be a positive integer")
    if type(line_count) is not int or not 1 <= line_count <= MAX_LINE_COUNT:
        raise ValueError(f"line_count must be from 1 to {MAX_LINE_COUNT}")
    body = git_show(path)
    lines = body.decode("utf-8").splitlines()
    start = min(start_line, len(lines) + 1)
    end = min(len(lines), start + line_count - 1)
    rendered = "\n".join(f"{number}: {lines[number - 1]}" for number in range(start, end + 1))
    response = {
        "task_id": task_id,
        "path": path,
        "source_revision": SOURCE_REVISION,
        "content_sha256": digest(body),
        "start_line": start,
        "end_line": end,
        "text": rendered,
    }
    encoded = json.dumps(response, ensure_ascii=False).encode("utf-8")
    if len(encoded) > MAX_EVIDENCE_BYTES:
        raise ValueError("evidence response exceeds the per-call byte budget")
    return response


def task_prompt(task_id: str, arm: str) -> str:
    tasks = load_tasks()
    case = next((item for item in tasks["cases"] if item["id"] == task_id), None)
    if case is None:
        raise ValueError("unknown task")
    if arm not in {"text", "brainmap"}:
        raise ValueError("arm must be text or brainmap")
    # Keep the user prompt byte-identical across arms. Image presence is the
    # treatment; mentioning the arm would tell the model which condition it is
    # in and confound the comparison.
    visual = (
        "A reference image may be attached. The text graph below is available "
        "in every run and defines the authorized source/document membership."
    )
    graph = json.dumps(text_graph_context(), indent=2, sort_keys=True)
    return (
        "Read-only repository investigation. Do not edit files, run tests, use network, "
        "or consult general memory. Use only the listed public repository snapshot and "
        "the single bounded `evidence` read/search tool. Do not use "
        "shell, terminal, web, delegation, or any other tool.\n"
        + visual
        + "\nText graph (available identically in both arms):\n"
        + graph
        + "\nTask ID: "
        + case["id"]
        + "\nTask: "
        + case["query"]
        + "\nOpen only the files needed to answer. Return JSON only with keys `answer` "
        "and `citations`; answer in at most 120 words and support each factual claim "
        "with one or more path:line citations. Cite both the implementation and the "
        "regression test when available. If the snapshot does not support a claim, "
        "say UNKNOWN. The only allowed tool is `evidence` with "
        "arguments `task_id`, `path`, `start_line`, and `line_count`."
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="operation", required=True)
    evidence_parser = subparsers.add_parser("evidence")
    evidence_parser.add_argument("--task", required=True)
    evidence_parser.add_argument("--path", required=True)
    evidence_parser.add_argument("--start-line", type=int, default=1)
    evidence_parser.add_argument("--line-count", type=int, default=60)
    context_parser = subparsers.add_parser("text-context")
    context_parser.add_argument("--task", required=True)
    context_parser.add_argument("--arm", choices=["text", "brainmap"], required=True)
    args = parser.parse_args()
    if args.operation == "evidence":
        result = evidence(args.task, args.path, args.start_line, args.line_count)
    else:
        result = {"task": args.task, "prompt": task_prompt(args.task, args.arm)}
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
