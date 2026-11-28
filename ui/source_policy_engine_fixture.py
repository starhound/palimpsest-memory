"""Disposable local-Git source, real engine, and local viewer for policy UI tests."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

from adapters.global_http import serve
from adapters.local_ui import Backend, Viewer


def _snapshot(service, source_id, fetch_calls):
    store = service.store
    with store._connection() as db:
        source = db.execute(
            "SELECT generation FROM knowledge_sources WHERE id=?", (source_id,)
        ).fetchone()
        documents = db.execute(
            "SELECT path FROM knowledge_documents WHERE source_id=? AND state='active' ORDER BY path",
            (source_id,),
        ).fetchall()
        revisions = db.execute(
            "SELECT count(*) FROM knowledge_revisions r JOIN knowledge_documents d ON d.id=r.document_id WHERE d.source_id=?",
            (source_id,),
        ).fetchone()[0]
    return {
        "generation": int(source[0]) if source else None,
        "active_documents": len(documents),
        "active_paths": [str(row[0]) for row in documents],
        "revision_rows": int(revisions),
        "audit_rows": len(store.audit_list(limit=1000)),
        "provider_fetch_calls": fetch_calls[0],
    }


def main() -> None:
    root_obj = tempfile.TemporaryDirectory(prefix="palimpsest-policy-engine-")
    root = Path(root_obj.name)
    repo = root / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "fixture@example.test"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Policy fixture"], check=True)
    (repo / "public.md").write_text("Public local fixture document.\n", encoding="utf-8")
    (repo / "private").mkdir()
    (repo / "private" / "guide.md").write_text("Private local fixture document.\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "initial fixture"], check=True)

    config = root / "accounts.json"
    config.write_text(
        json.dumps(
            {
                "accounts": [
                    {
                        "account_id": "fixture-local-account",
                        "provider": "local_git",
                        "owner_key": "team\x1fpolicy-fixture\x1fbrowser",
                        "external_account_id": "policy-repository",
                        "repository_alias": "policy-repository",
                        "selections": [
                            {"selection_id": "main", "kind": "repository", "label": "Local policy fixture", "ref": "HEAD"}
                        ],
                    }
                ],
                "repositories": {"policy-repository": str(repo)},
            }
        ),
        encoding="utf-8",
    )
    config.chmod(0o600)
    os.environ["PALIMPSEST_SOURCE_ACCOUNTS_CONFIG"] = str(config)
    os.environ["PALIMPSEST_NAMESPACE"] = "policy-browser-fixture"

    token = "disposable-policy-owner-token"
    engine = serve(
        root / "engine.sqlite3", "127.0.0.1", 0, token,
        agent="policy-fixture", deployment="browser", workspace="team",
    )
    service = engine.RequestHandlerClass.service
    principal = service.security.authenticate(token)
    account_service = service.knowledge._account_service()
    attached = service.dispatch(
        "source_attach", {"account_id": "fixture-local-account", "selection_id": "main"}, principal
    )
    source_id = attached["source_id"]
    refreshed = service.dispatch(
        "source_refresh",
        {"source_id": source_id, "expected_generation": attached["generation"]},
        principal,
    )

    # Count any later connector reads. A policy review/save must never refresh.
    fetch_calls = [0]
    original_fetch = account_service.catalog.fetch

    def counted_fetch(*args, **kwargs):
        fetch_calls[0] += 1
        return original_fetch(*args, **kwargs)

    account_service.catalog.fetch = counted_fetch

    engine_thread = threading.Thread(target=engine.serve_forever, daemon=True)
    engine_thread.start()
    endpoint = f"http://127.0.0.1:{engine.server_port}"
    backend = Backend(endpoint, token)
    code_file = root / "viewer-code"
    admin_code_file = root / "admin-code"
    viewer = Viewer(0, backend, code_file, admin_backend=backend, admin_code_file=admin_code_file)
    viewer_thread = threading.Thread(target=viewer.serve_forever, daemon=True)
    viewer_thread.start()

    reader = service.security.provision(
        "policy-reader", "browser", "team", role="read-write", token="disposable-policy-reader-token"
    )
    print(
        json.dumps(
            {
                "url": f"http://127.0.0.1:{viewer.server_port}",
                "viewer_code_file": str(code_file),
                "admin_code_file": str(admin_code_file),
                "source_id": source_id,
                "initial_generation": refreshed["generation"],
                "repo_commit": subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip(),
            }
        ),
        flush=True,
    )
    try:
        for line in sys.stdin:
            try:
                command = json.loads(line)
                if command.get("command") == "snapshot":
                    response = {"type": "snapshot", "label": command.get("label"), **_snapshot(service, source_id, fetch_calls)}
                elif command.get("command") == "unauthorized_apply":
                    try:
                        service.dispatch(
                            "source_policy_apply",
                            command["args"],
                            service.security.authenticate(reader["token"]),
                        )
                        response = {"type": "unauthorized", "refused": False}
                    except Exception as exc:  # exact refusal class is an engine implementation detail
                        response = {"type": "unauthorized", "refused": True, "reason": type(exc).__name__}
                else:
                    response = {"error": "unsupported fixture command"}
            except Exception as exc:
                response = {"error": type(exc).__name__, "message": str(exc)[:200]}
            print(json.dumps(response), flush=True)
    finally:
        viewer.shutdown()
        viewer.server_close()
        engine.shutdown()
        engine.server_close()
        root_obj.cleanup()


if __name__ == "__main__":
    main()
