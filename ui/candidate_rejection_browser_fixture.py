"""Real disposable engine and viewer for candidate rejection browser acceptance."""

import json
import sys
import tempfile
import threading
from pathlib import Path

from adapters.global_http import serve
from adapters.local_ui import Backend, Viewer
from palimpsest.knowledge_sources import KnowledgeSources


def main():
    temporary = tempfile.TemporaryDirectory(prefix="palimpsest-candidate-rejection-")
    root = Path(temporary.name)
    owner_token = "disposable-rejection-owner-token"
    reader_token = "disposable-rejection-reader-token"
    engine = serve(
        root / "engine.sqlite3",
        "127.0.0.1",
        0,
        owner_token,
        agent="candidate-owner",
        deployment="browser-acceptance",
        workspace="review-workspace",
    )
    service = engine.RequestHandlerClass.service
    owner = service.security.authenticate(owner_token)
    service.security.provision(
        "review-reader",
        "browser-acceptance",
        "review-workspace",
        "read-write",
        token=reader_token,
    )
    proposed = service.dispatch(
        "candidate_propose_batch",
        {
            "content": "A candidate that needs an explicit rejection reason.",
            "source": "browser-acceptance:review-turn",
            "facts": ["Keep this draft release note out of durable memory."],
        },
        principal=owner,
    )
    candidate = proposed["candidates"][0]
    duplicate_candidates = [
        service.dispatch(
            "candidate_enqueue",
            {"content": "I prefer synthetic review grouping.", "source": "browser-acceptance:duplicates"},
            principal=owner,
        )
        for _ in range(2)
    ]
    duplicate_group = service.dispatch(
        "candidate_duplicate_groups", {}, principal=owner
    )["groups"][0]
    knowledge = KnowledgeSources(service.store)
    knowledge.initialize()
    source = knowledge.dispatch(
        "source_register",
        {"provider": "local", "label": "Review source", "acl": [{"workspace": "review-workspace"}]},
        owner,
    )["source_id"]
    knowledge.dispatch(
        "source_sync",
        {
            "source_id": source,
            "expected_generation": 0,
            "items": [{"external_id": "policy", "path": "policy.md", "revision": "r1", "content": "Retention is thirty days.", "mime": "text/markdown", "acl": [{"workspace": "review-workspace"}]}],
        },
        owner,
    )
    passage = knowledge.dispatch("source_search", {"query": "retention"}, owner)["results"][0]
    proposal = knowledge.dispatch(
        "source_memory_propose",
        {"statement": "Thirty day retention.", "evidence": [{"chunk_id": passage["chunk_id"]}]},
        owner,
    )
    memory = knowledge.dispatch(
        "source_memory_review",
        {"proposal_id": proposal["proposal_id"], "decision": "approve", "evidence_hash": proposal["evidence_hash"]},
        owner,
    )
    knowledge.dispatch(
        "source_sync",
        {
            "source_id": source,
            "expected_generation": 1,
            "items": [{"external_id": "policy", "path": "policy.md", "revision": "r2", "content": "A new retention policy.", "mime": "text/markdown", "acl": [{"workspace": "review-workspace"}]}],
        },
        owner,
    )
    support_change = knowledge.dispatch("source_memory_list", {"state": "all"}, owner)["support_changes"][0]
    engine_thread = threading.Thread(target=engine.serve_forever, daemon=True)
    engine_thread.start()
    origin = f"http://127.0.0.1:{engine.server_port}"
    viewer = Viewer(
        0,
        Backend(origin, reader_token),
        root / "viewer-code",
        admin_backend=Backend(origin, owner_token),
        admin_code_file=root / "admin-code",
    )
    viewer_thread = threading.Thread(target=viewer.serve_forever, daemon=True)
    viewer_thread.start()
    print(
        json.dumps(
            {
                "url": f"http://127.0.0.1:{viewer.server_port}",
                "viewer_code_file": str(root / "viewer-code"),
                "admin_code_file": str(root / "admin-code"),
                "candidate_id": candidate["id"],
                "candidate_content": candidate["content"],
                "duplicate_candidate_ids": [row["id"] for row in duplicate_candidates],
                "duplicate_group_id": duplicate_group["group_id"],
                "support_change_id": support_change["change_id"],
                "support_memory_id": memory["memory_id"],
                "support_old_revision": support_change["old_revision"],
                "support_new_revision": support_change["new_revision"],
            }
        ),
        flush=True,
    )
    try:
        sys.stdin.readline()
    finally:
        viewer.shutdown()
        viewer.server_close()
        engine.shutdown()
        engine.server_close()
        temporary.cleanup()


if __name__ == "__main__":
    main()
