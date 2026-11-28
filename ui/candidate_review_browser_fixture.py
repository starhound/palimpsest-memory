"""Disposable owner/viewer identities for the exact-source review browser test."""
from __future__ import annotations

import json
import sys
import tempfile
import threading
from pathlib import Path

from adapters.global_http import serve
from adapters.local_ui import Backend, Viewer


def main() -> None:
    temp = tempfile.TemporaryDirectory(prefix="palimpsest-review-inbox-")
    root = Path(temp.name)
    workspace = "review-fixture"
    agent = "review-owner"
    deployment = "browser-acceptance"
    viewer_token = "disposable-review-viewer-token"
    admin_token = "disposable-review-admin-token"
    engine = serve(
        root / "engine.sqlite3", "127.0.0.1", 0, admin_token,
        agent=agent, deployment=deployment, workspace=workspace,
    )
    engine_thread = threading.Thread(target=engine.serve_forever, daemon=True)
    engine_thread.start()
    engine.RequestHandlerClass.service.security.provision(
        "review-reader", deployment, workspace, "agent", token=viewer_token,
    )
    service = engine.RequestHandlerClass.service
    owner_principal = service.security.authenticate(admin_token)
    receipt = service.store.ingest_turn(
        conversation_id="review-workflow",
        session_id="browser-session",
        turn_id="preference-1",
        content="Remember that I prefer mint tea.",
        principal=owner_principal,
    )
    viewer_backend = Backend(
        f"http://127.0.0.1:{engine.server_port}", viewer_token,
    )
    admin_backend = Backend(
        f"http://127.0.0.1:{engine.server_port}", admin_token,
    )
    viewer = Viewer(
        0, viewer_backend, root / "viewer-code",
        admin_backend=admin_backend,
        admin_code_file=root / "admin-code",
    )
    viewer_thread = threading.Thread(target=viewer.serve_forever, daemon=True)
    viewer_thread.start()
    print(json.dumps({
        "url": f"http://127.0.0.1:{viewer.server_port}",
        "viewer_code_file": str(root / "viewer-code"),
        "admin_code_file": str(root / "admin-code"),
        "candidate_id": receipt["candidate_id"],
        "statement": "I prefer mint tea",
    }), flush=True)
    try:
        sys.stdin.readline()
    finally:
        viewer.shutdown()
        viewer.server_close()
        engine.shutdown()
        engine.server_close()
        viewer_thread.join(timeout=3)
        engine_thread.join(timeout=3)
        temp.cleanup()


if __name__ == "__main__":
    main()
