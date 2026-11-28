"""Score code citation freshness across the actual CLI, HTTP and MCP surfaces."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "evaluation/fixtures/code_rename_citation_history_v1.json"
NAMESPACE = "citation-accuracy-fixture"
WORKSPACE = "citation-accuracy-fixture"
AGENT = "citation-reviewer"
DEPLOYMENT = "citation-fixture"


def _git(repo: Path, *args: str, commit_time: str | None = None) -> str:
    env = os.environ.copy()
    if commit_time:
        env["GIT_AUTHOR_DATE"] = commit_time
        env["GIT_COMMITTER_DATE"] = commit_time
    return subprocess.check_output(
        ["git", "-C", str(repo), *args],
        env=env,
        stderr=subprocess.DEVNULL,
        text=True,
    ).strip()


def _commit(repo: Path, name: str, timestamp: str) -> str:
    _git(repo, "add", "-A")
    env = os.environ.copy()
    env["GIT_AUTHOR_DATE"] = timestamp
    env["GIT_COMMITTER_DATE"] = timestamp
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=Citation Fixture",
            "-c",
            "user.email=citation-fixture@example.invalid",
            "commit",
            "-qm",
            name,
        ],
        check=True,
        env=env,
    )
    return _git(repo, "rev-parse", "HEAD")


def _cli(db: Path, *args: str) -> dict:
    raw = subprocess.check_output(
        [
            sys.executable,
            str(ROOT / "palimpsest/cli.py"),
            "--db",
            str(db),
            "--namespace",
            NAMESPACE,
            "--workspace",
            WORKSPACE,
            *args,
        ],
        cwd=ROOT,
        timeout=30,
    )
    return json.loads(raw)


class _HttpClient:
    def __init__(self, db: Path):
        from unittest.mock import patch

        from adapters.global_http import serve

        with patch.dict(
            os.environ,
            {"PALIMPSEST_NAMESPACE": NAMESPACE, "PALIMPSEST_WORKSPACE": WORKSPACE},
        ):
            self.server = serve(
                db,
                "127.0.0.1",
                0,
                "synthetic-loopback-bearer-fixture",
                agent=AGENT,
                deployment=DEPLOYMENT,
                workspace=WORKSPACE,
            )
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_port}/v1/dispatch"

    def call(self, operation: str, args: dict) -> dict:
        request = Request(
            self.url,
            data=json.dumps({"operation": operation, "args": args}).encode(),
            headers={
                "Authorization": "Bearer synthetic-loopback-bearer-fixture",
                "Content-Type": "application/json",
            },
        )
        with urlopen(request, timeout=10) as response:
            return json.loads(response.read())["result"]

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


class _McpClient:
    def __init__(self, db: Path):
        self.db = db

    async def __aenter__(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        env = {"PYTHONPATH": str(ROOT)}
        if "LD_LIBRARY_PATH" in os.environ:
            env["LD_LIBRARY_PATH"] = os.environ["LD_LIBRARY_PATH"]
        self._stdio = stdio_client(
            StdioServerParameters(
                command=sys.executable,
                args=[
                    str(ROOT / "adapters/palimpsest_mcp.py"),
                    "--db",
                    str(self.db),
                    "--namespace",
                    NAMESPACE,
                    "--workspace",
                    WORKSPACE,
                ],
                env=env,
            )
        )
        self.read, self.write = await self._stdio.__aenter__()
        self.session = ClientSession(self.read, self.write)
        await self.session.__aenter__()
        await self.session.initialize()
        return self

    async def __aexit__(self, exc_type, exc, tb):
        await self.session.__aexit__(exc_type, exc, tb)
        await self._stdio.__aexit__(exc_type, exc, tb)

    async def call(self, operation: str, args: dict) -> dict:
        result = await self.session.call_tool(operation, args)
        if result.isError:
            raise AssertionError(f"MCP {operation} failed: {result.content!r}")
        return json.loads(result.content[0].text)


def _citation_score(output: dict, scenario: dict, revision: str, repo: Path) -> dict:
    expected_hash = hashlib.sha256(scenario["content"].encode()).hexdigest()
    evidence = output.get("evidence", [])
    correct = [
        item
        for item in evidence
        if item.get("file_path") == scenario["path"]
        and item.get("line_start") == scenario["expected_line_start"]
        and item.get("line_end") == scenario["expected_line_end"]
        and item.get("symbol") == scenario["expected_symbol"]
        and item.get("content_hash") == expected_hash
        and item.get("indexed_revision") == revision
        and hashlib.sha256((repo / item["file_path"]).read_bytes()).hexdigest()
        == item.get("content_hash")
    ]
    return {
        "correct_citation": bool(correct),
        "returned_evidence_count": len(evidence),
        "file_correct": any(
            item.get("file_path") == scenario["path"] for item in evidence
        ),
        "line_range_correct": any(
            item.get("line_start") == scenario["expected_line_start"]
            and item.get("line_end") == scenario["expected_line_end"]
            for item in evidence
        ),
        "symbol_correct": any(
            item.get("symbol") == scenario["expected_symbol"] for item in evidence
        ),
        "content_hash_correct": any(
            item.get("content_hash") == expected_hash for item in evidence
        ),
        "revision_correct": any(
            item.get("indexed_revision") == revision for item in evidence
        ),
        "freshness_revision_stale": output["freshness"]["revision_stale"],
        "retrieval_status": output["retrieval_status"],
    }


async def run_benchmark() -> dict:
    fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
    scenarios = fixture["scenarios"]
    with tempfile.TemporaryDirectory(prefix="code-rename-citation-") as temp:
        root = Path(temp)
        repo = root / "repository"
        repo.mkdir()
        db = root / "citation.sqlite3"
        subprocess.run(
            ["git", "init", "-q", "--initial-branch=main", str(repo)], check=True
        )
        revisions = []
        initial = scenarios[0]
        (repo / initial["path"]).write_text(initial["content"], encoding="utf-8")
        revisions.append(_commit(repo, initial["id"], "2026-01-01T00:00:00+00:00"))
        _cli(db, "code_index_repository", str(repo))

        http = _HttpClient(db)
        try:
            async with _McpClient(db) as mcp:
                surfaces = {
                    "cli": lambda scenario: _cli(
                        db,
                        "code_task_context",
                        str(repo),
                        scenario["query"],
                        "--detail",
                        "expanded",
                    ),
                    "http": lambda scenario: http.call(
                        "code_task_context",
                        {
                            "repository": str(repo),
                            "task": scenario["query"],
                            "detail": "expanded",
                        },
                    ),
                }
                snapshots = []

                async def collect(scenario, revision, expected_fresh):
                    outputs = {name: call(scenario) for name, call in surfaces.items()}
                    outputs["mcp"] = await mcp.call(
                        "code_task_context",
                        {
                            "repository": str(repo),
                            "task": scenario["query"],
                            "detail": "expanded",
                        },
                    )
                    scores = {
                        name: _citation_score(output, scenario, revision, repo)
                        for name, output in outputs.items()
                    }
                    if expected_fresh and not all(
                        score["correct_citation"] for score in scores.values()
                    ):
                        raise AssertionError(f"fresh citation mismatch: {scores}")
                    if not expected_fresh and not all(
                        score["freshness_revision_stale"]
                        and score["returned_evidence_count"] == 0
                        for score in scores.values()
                    ):
                        raise AssertionError(
                            f"stale evidence was not withheld: {scores}"
                        )
                    snapshots.append(
                        {
                            "scenario": scenario["id"],
                            "state": "fresh" if expected_fresh else "stale_unindexed",
                            "expected_revision": revision,
                            "surfaces": scores,
                        }
                    )

                await collect(initial, revisions[0], expected_fresh=True)

                moved = scenarios[1]
                (repo / moved["path"]).parent.mkdir(parents=True, exist_ok=True)
                subprocess.run(
                    ["git", "-C", str(repo), "mv", initial["path"], moved["path"]],
                    check=True,
                )
                revisions.append(
                    _commit(repo, moved["id"], "2026-01-02T00:00:00+00:00")
                )
                await collect(moved, revisions[1], expected_fresh=False)
                _cli(db, "code_refresh", str(repo))
                await collect(moved, revisions[1], expected_fresh=True)

                refactored = scenarios[2]
                (repo / refactored["path"]).write_text(
                    refactored["content"], encoding="utf-8"
                )
                revisions.append(
                    _commit(repo, refactored["id"], "2026-01-03T00:00:00+00:00")
                )
                await collect(refactored, revisions[2], expected_fresh=False)
                _cli(db, "code_refresh", str(repo))
                await collect(refactored, revisions[2], expected_fresh=True)
        finally:
            http.close()

    fresh = [row for row in snapshots if row["state"] == "fresh"]
    stale = [row for row in snapshots if row["state"] == "stale_unindexed"]
    surface_names = ["cli", "http", "mcp"]
    fresh_scores = [row["surfaces"][name] for row in fresh for name in surface_names]
    stale_scores = [row["surfaces"][name] for row in stale for name in surface_names]
    return {
        "benchmark_version": "code-rename-citation-accuracy-v1",
        "dataset_version": fixture["dataset_version"],
        "history_revisions": revisions,
        "scope": "synthetic-only",
        "surfaces": surface_names,
        "snapshots": snapshots,
        "summary": {
            "fresh_surface_citations": len(fresh_scores),
            "fresh_correct_citations": sum(
                score["correct_citation"] for score in fresh_scores
            ),
            "file_correct": sum(score["file_correct"] for score in fresh_scores),
            "line_range_correct": sum(
                score["line_range_correct"] for score in fresh_scores
            ),
            "symbol_correct": sum(score["symbol_correct"] for score in fresh_scores),
            "content_hash_correct": sum(
                score["content_hash_correct"] for score in fresh_scores
            ),
            "revision_correct": sum(
                score["revision_correct"] for score in fresh_scores
            ),
            "stale_surface_responses": len(stale_scores),
            "stale_evidence_withheld": sum(
                score["returned_evidence_count"] == 0
                and score["freshness_revision_stale"]
                for score in stale_scores
            ),
            "fresh_missing_recall": sum(
                not score["correct_citation"] for score in fresh_scores
            ),
            "factual_correctness_claim": False,
        },
    }


def main():
    report = asyncio.run(run_benchmark())
    print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
