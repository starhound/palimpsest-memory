"""Synthetic later-session BSC Python-client workflow, not model-task benefit."""

import hashlib
import json
import platform
import socket
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

from adapters.global_http import serve
from palimpsest.client import LocalClient, OfflineClient, RemoteClient
from palimpsest.identity import Identity, Policy
from palimpsest.service import Service
from palimpsest.store import Store

CORPUS = [
    "Cedar | owner | Mira",
    "Cedar | step:0 | Capture evidence",
    "Cedar | step:1 | Review candidate",
]


def main():
    root = Path(__file__).resolve().parents[1]
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "memory.db"
        writer = Service(Store(path))
        facts = []
        for content in CORPUS:
            fact = writer.dispatch(
                "remember", {"content": content, "source": "synthetic:bsc-clients-v1"}
            )
            writer.dispatch(
                "provenance_repair", {"id": fact["id"], "user_confirmed": True}
            )
            facts.append(fact)
        writer.dispatch("bsc_rebuild", {"fact_ids": [f["id"] for f in facts]})
        identity = Identity("reader", "fixture", "global")
        later = Service(Store(path, read_only=True, initialize=False))
        outbox = path.with_name("outbox.jsonl")
        local = LocalClient(later, identity)
        offline = OfflineClient(later, identity, Policy(), outbox)
        before_outbox = outbox.read_bytes() if outbox.exists() else None
        server = serve(
            path,
            "127.0.0.1",
            0,
            "synthetic-workflow-token",
            agent="writer",
            deployment="fixture",
            workspace="global",
        )
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            credential = server.RequestHandlerClass.security.provision(
                "reader", "fixture", "global", "agent"
            )
            endpoint = f"http://127.0.0.1:{server.server_port}"
            remote = RemoteClient(endpoint, credential["token"], identity)
            canonical = [
                later.dispatch(
                    "bsc_association_recall",
                    {
                        "subject": "Cedar",
                        "relation": "owner",
                        "limit": 5,
                        "prefetch": False,
                    },
                    principal=identity,
                ),
                later.dispatch(
                    "bsc_sequence_recall",
                    {"episode": "Cedar", "limit": 32, "prefetch": False},
                    principal=identity,
                ),
            ]
            assert [r["id"] for r in canonical[0]["results"]] == [facts[0]["id"]]
            assert [r["position"] for r in canonical[1]["results"]] == [0, 1]
            equalities = []
            exercised = []
            for client in (local, offline, remote):
                actual = [
                    client.bsc_association_recall("Cedar", "owner"),
                    client.bsc_sequence_recall("Cedar"),
                ]
                equalities.extend(
                    a == b for a, b in zip(actual, canonical, strict=True)
                )
                for response in actual:
                    for row in response["results"]:
                        assert row["citation"]["fact_id"] == row["id"]
                        assert (
                            row["source_content_sha256"]
                            == hashlib.sha256(row["content"].encode()).hexdigest()
                        )
                exercised.append(type(client).__name__)
            assert all(equalities)
            unchanged = before_outbox == (
                outbox.read_bytes() if outbox.exists() else None
            )
            assert unchanged
            for fact in facts:
                writer.dispatch("forget", {"id": fact["id"]})
            fresh = RemoteClient(endpoint, credential["token"], identity)
            after = len(
                fresh.bsc_association_recall("Cedar", "owner")["results"]
            ) + len(fresh.bsc_sequence_recall("Cedar")["results"])
            assert after == 0
            report = {
                "version": "bsc-client-workflow-v1",
                "reviewed_synthetic_records": len(facts),
                "corpus_sha256": hashlib.sha256(
                    json.dumps(
                        CORPUS, ensure_ascii=False, separators=(",", ":")
                    ).encode()
                ).hexdigest(),
                "clients_exercised": exercised,
                "canonical_response_equalities": sum(equalities),
                "fresh_remote_after_forget_rows": after,
                "outbox_unchanged": unchanged,
                "model_task_gain_measured": False,
                "production_activation": False,
                "scope": "disposable-authenticated-loopback-later-client-contract-not-Hermes-prompt-or-model-benefit",
                "host": socket.gethostname(),
                "cwd": str(Path.cwd()),
                "engine_module": str(
                    Path(sys.modules[Store.__module__].__file__).resolve()
                ),
                "interpreter": sys.executable,
                "python": platform.python_version(),
                "source_commit": subprocess.check_output(
                    ["git", "rev-parse", "HEAD"], cwd=root, text=True
                ).strip(),
                "source_dirty": bool(
                    subprocess.check_output(
                        ["git", "status", "--porcelain", "--untracked-files=normal"],
                        cwd=root,
                        text=True,
                    ).strip()
                ),
                "source_sha256": {
                    name: hashlib.sha256((root / name).read_bytes()).hexdigest()
                    for name in (
                        "palimpsest/domains/operations/client.py",
                        "tests/test_bsc_clients.py",
                        "scripts/benchmark_bsc_clients.py",
                    )
                },
            }
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
        assert not thread.is_alive()
        print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
