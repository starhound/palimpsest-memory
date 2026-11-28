"""Run a disposable engine + real local viewer for browser acceptance tests."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
from pathlib import Path

from adapters.global_http import serve
from adapters.local_ui import Backend, Viewer


def main() -> None:
    temp = tempfile.TemporaryDirectory(prefix="palimpsest-ui-knowledge-")
    root = Path(temp.name)
    owner_token = "disposable-knowledge-owner-token"
    reader_token = "disposable-read-agent-token"
    engine = serve(
        root / "engine.sqlite3",
        "127.0.0.1",
        0,
        owner_token,
        agent="knowledge-owner",
        deployment="browser-acceptance",
        workspace="ui-fixture",
    )
    engine_thread = threading.Thread(target=engine.serve_forever, daemon=True)
    engine_thread.start()
    engine.RequestHandlerClass.service.security.provision(
        "knowledge-reader",
        "browser-acceptance",
        "ui-fixture",
        "agent",
        token=reader_token,
    )
    owner_principal = engine.RequestHandlerClass.service.security.authenticate(owner_token)
    synthetic_refresh_source_id = None
    if os.environ.get("PALIMPSEST_REFRESH_HISTORY_FIXTURE") == "1":
        from palimpsest.knowledge_sources import KnowledgeSources
        from palimpsest.source_refresh import record_refresh_run

        history_sources = KnowledgeSources(engine.RequestHandlerClass.service.store)
        history_sources.initialize()
        synthetic = history_sources.register_attached_source(
            receipt={
                "provider": "google_drive",
                "principal": {
                    "agent": owner_principal.agent,
                    "deployment": owner_principal.deployment,
                    "workspace": owner_principal.workspace,
                },
                "external_account_id": "synthetic-browser-account",
                "authorized_at": "2026-01-01T00:00:00Z",
                "method": "synthetic browser fixture",
                "credential_ref": "synthetic-fixture-only",
            },
            label="Synthetic refresh history source",
            principal=owner_principal,
        )
        source_id = synthetic["source_id"]
        synthetic_refresh_source_id = source_id
        second_synthetic = history_sources.register_attached_source(
            receipt={
                "provider": "onedrive",
                "principal": {
                    "agent": owner_principal.agent,
                    "deployment": owner_principal.deployment,
                    "workspace": owner_principal.workspace,
                },
                "external_account_id": "synthetic-second-browser-account",
                "authorized_at": "2026-01-01T00:00:00Z",
                "method": "synthetic browser fixture",
                "credential_ref": "synthetic-fixture-only",
            },
            label="Synthetic second history source",
            principal=owner_principal,
        )
        synthetic_second_source_id = second_synthetic["source_id"]
        with engine.RequestHandlerClass.service.store.transaction() as db:
            for index, state in enumerate(("completed", "partial", "failed")):
                record_refresh_run(
                    db,
                    source_id,
                    started_at=1_700_000_000 + index * 120,
                    finished_at=1_700_000_030 + index * 120,
                    state=state,
                    revision=f"fixture-rev-{index + 1}" if state != "failed" else None,
                    metrics={
                        "new_chunks": 3 if state == "completed" else 1,
                        "reused_chunks": 12,
                        "skipped_items": 2 if state == "partial" else 0,
                        "provider_token": "must never be returned",
                    },
                    failure=(
                        {
                            "code": "provider_unavailable",
                            "stage": "fetch",
                            "reason": "temporary_unavailable",
                            "detail": "must never be returned",
                        }
                        if state == "failed"
                        else None
                    ),
                )
            record_refresh_run(
                db,
                synthetic_second_source_id,
                started_at=1_700_001_000,
                finished_at=1_700_001_030,
                state="completed",
                revision="second-source-rev-1",
                metrics={"new_chunks": 7, "reused_chunks": 4},
            )
    engine.RequestHandlerClass.service.dispatch(
        "candidate_propose_batch",
        {
            "content": "The release owner said the rollback plan is checked before final approval.",
            "source": "browser-acceptance:turn-1",
            "facts": ["The rollback plan is checked before final approval."],
        },
        principal=owner_principal,
    )
    owner = Backend(f"http://127.0.0.1:{engine.server_port}", owner_token)
    reader = Backend(f"http://127.0.0.1:{engine.server_port}", reader_token)
    viewer = Viewer(
        0,
        reader,
        root / "viewer-code",
        admin_backend=owner,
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
                "engine_owner_agent": "knowledge-owner",
                "engine_read_agent": "knowledge-reader",
                "synthetic_refresh_source_id": synthetic_refresh_source_id,
                "synthetic_refresh_second_source_id": synthetic_second_source_id if os.environ.get("PALIMPSEST_REFRESH_HISTORY_FIXTURE") == "1" else None,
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
        temp.cleanup()


if __name__ == "__main__":
    main()
