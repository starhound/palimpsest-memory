"""Executable synthetic local capture/review/resume, not a model-benefit study.

All approvals below are of this frozen synthetic fixture in a new temporary DB.
No endpoint, live database, provider, production credentials or model is used.
"""

import hashlib
import json
import os
import platform
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ["Cedar | step:0 | Verify backup", "Cedar | step:1 | Run staging smoke"]
EXPECTED = {"0": "Verify backup", "1": "Run staging smoke"}


def main():
    with tempfile.TemporaryDirectory(prefix="reviewed-cli-") as directory:
        root = Path(directory)
        env = {k: v for k, v in os.environ.items() if not k.startswith("PALIMPSEST_")}
        env["PYTHONPATH"] = str(ROOT)

        def cli(*args):
            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "palimpsest.cli",
                    "--db",
                    str(root / "memory.db"),
                    "--namespace",
                    "synthetic-resume",
                    "--workspace",
                    "study",
                    *args,
                ],
                cwd=ROOT,
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
            )
            if result.returncode:
                raise RuntimeError("synthetic CLI workflow failed: " + args[0])
            return json.loads(result.stdout)

        start = time.perf_counter()
        approved = []
        prior = []
        for index, content in enumerate(SOURCE):
            receipt = cli(
                "ingest-turn",
                "synthetic-conversation",
                "session-A",
                str(index),
                "Remember that " + content,
                "--request-id",
                f"capture-{index}",
            )
            candidate = cli("candidate-inspect", receipt["candidate_id"])
            assert candidate["content"] == content and candidate["status"] == "pending"
            assert cli("bsc-sequence-recall", "Cedar")["results"] == prior
            approved.append(
                cli(
                    "candidate-approve",
                    candidate["id"],
                    "--request-id",
                    f"review-{index}",
                )
            )
            prior = cli("bsc-sequence-recall", "Cedar")["results"]
        capture_seconds = time.perf_counter() - start
        (root / "source.txt").write_text("\n".join(SOURCE) + "\n")
        (root / "good-summary.json").write_text(json.dumps(EXPECTED))
        arms = []
        outputs = []
        for name in ("ordinary_tools", "good_summary", "reviewed_cli"):
            start = time.perf_counter()
            if name == "ordinary_tools":
                context = (root / "source.txt").read_text()
                # Capable deterministic ordinary tool for this literal-only task.
                artifact = {}
                for line in context.splitlines():
                    episode, step, value = line.split(" | ")
                    assert episode == "Cedar"
                    artifact[step.removeprefix("step:")] = value
            elif name == "good_summary":
                context = (root / "good-summary.json").read_text()
                artifact = json.loads(context)
            else:
                # Separate process, no Session A Python objects or Store instance.
                result = cli("bsc-sequence-recall", "Cedar")
                assert not result["complete_sequence"] and not result["exhaustive"]
                rows = result["results"]
                assert {r["citation"]["fact_id"] for r in rows} == {
                    a["memory_id"] for a in approved
                }
                assert all(
                    r["source_content_sha256"]
                    == hashlib.sha256(r["content"].encode()).hexdigest()
                    for r in rows
                )
                context = json.dumps(result, ensure_ascii=False)
                artifact = {str(r["position"]): r["value"] for r in rows}
            path = root / (name + "-task.json")
            path.write_text(json.dumps(artifact, sort_keys=True))
            readback = json.loads(path.read_text())
            outputs.append(readback)
            arms.append(
                {
                    "name": name,
                    "artifact_correct": readback == EXPECTED,
                    "artifact_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                    "context_utf8_bytes": len(context.encode()),
                    "local_wall_ms": round((time.perf_counter() - start) * 1000, 3),
                }
            )
        assert all(output == EXPECTED for output in outputs)
        assert cli("bsc-sequence-recall", "Unknown")["results"] == []
        cli("forget", approved[0]["memory_id"], "--request-id", "forget-first")
        remaining = [
            r["position"] for r in cli("bsc-sequence-recall", "Cedar")["results"]
        ]
        assert remaining == [1]
        print(
            json.dumps(
                {
                    "version": "reviewed-cli-resume-v1",
                    "source_records": len(SOURCE),
                    "corpus_sha256": hashlib.sha256(
                        json.dumps(SOURCE, separators=(",", ":")).encode()
                    ).hexdigest(),
                    "all_artifacts_equal": outputs[0] == outputs[1] == outputs[2],
                    "arms": arms,
                    "citation_bindings_verified": True,
                    "after_forget_positions": remaining,
                    "capture_review_seconds": round(capture_seconds, 3),
                    "model_task_gain_measured": False,
                    "semantic_gain_measured": False,
                    "scope": "synthetic-literal-task-artifact-preflight-not-model-or-relay-benefit",
                    "limitations": [
                        "one observation per arm; no tail-latency claim",
                        "ordinary and lossless summary arms tie; no demonstrated task gain",
                        "fixture-only approval is not automatic production memory approval",
                        "trusted local CLI is not authenticated multi-tenant isolation",
                    ],
                    "host": platform.node(),
                    "worktree": str(ROOT),
                    "interpreter": sys.executable,
                    "python": platform.python_version(),
                    "source_head": subprocess.check_output(
                        ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
                    ).strip(),
                },
                indent=2,
            )
        )


if __name__ == "__main__":
    main()
