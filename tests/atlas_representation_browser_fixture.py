"""Small disposable real-engine fixture for the atlas BSC browser path."""
import json
import hashlib
import os
import tempfile
import threading
from pathlib import Path
from unittest.mock import patch

from adapters.global_http import APIHandler, ThreadingHTTPServer
from adapters.local_ui import Backend, Viewer
from palimpsest import holographic
from palimpsest.service import Service
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified


def main():
    env = {"PALIMPSEST_ACTIVITY_STREAM": "1", **{k: os.environ[k] for k in ("LD_LIBRARY_PATH",) if k in os.environ}}
    with tempfile.TemporaryDirectory(prefix="palimpsest-atlas-bsc-") as tmp, patch.dict(os.environ, env, clear=True):
        store = Store(Path(tmp) / "atlas.sqlite3", namespace="fixture", workspace="atlas-bsc")
        service = Service(store, require_principal=True)
        token = "synthetic-atlas-bsc-browser"
        service.security.provision("atlas-reader", "browser", "atlas-bsc", "read-write", token=token)
        admin_token = "synthetic-atlas-bsc-fixture-admin"
        service.security.provision("atlas-fixture-admin", "fixture", "atlas-bsc", "admin", token=admin_token)
        texts = [
            "The blue cedar release checklist names owner Casey.",
            "The blue cedar release checklist names owner Casey.",
            "Blue cedar release checklist names owner Casey and date Friday.",
            "The orange telescope calibration log records lens temperature.",
            "A recipe for lentil soup uses cumin and lemon.",
            "Quarterly budget approval requires finance review.",
            "The server backup is verified before deployment.",
            "A garden journal records tomatoes after spring rain.",
        ]
        rows = [remember_verified(store, text, "atlas-bsc-fixture", entities=[f"fixture-item-{i}"]) for i, text in enumerate(texts)]
        foreign = store.remember("Private atlas fixture must never be represented.", "atlas-bsc-fixture", visibility="private", owner_agent="other", owner_deployment="other")
        counts = {"memory_representations": 0, "search_hybrid": 0, "search": 0}
        original_dispatch = service.dispatch
        def counted_dispatch(operation, *args, **kwargs):
            if operation in counts:
                counts[operation] += 1
            return original_dispatch(operation, *args, **kwargs)
        service.dispatch = counted_dispatch
        handler = type("AtlasBscFixtureAPI", (APIHandler,), {"service": service, "security": service.security})
        engine = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        viewer = Viewer(0, Backend(f"http://127.0.0.1:{engine.server_port}", token), Path(tmp) / "viewer-code")
        # A refreshed projection can precede the stream's second inventory change:
        # the correction and the new member are separate commits. A pulse that
        # shares a resync frame is deliberately discarded by the revalidating UI.
        stable_poll = threading.Event()
        poll = viewer.backend.collection_activity

        def observe_poll(body):
            frame = poll(body)
            if body.get("action") == "poll" and frame.get("kind") == "heartbeat" and not frame.get("inventory_resync"):
                stable_poll.set()
            return frame

        viewer.backend.collection_activity = observe_poll
        threads = []
        try:
            for server in (engine, viewer):
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                threads.append(thread)
            expected = {
                row["id"]: {
                    "vector_sha256": hashlib.sha256(
                        format(holographic.encode_text(row["content"]), "02048x").encode("ascii")
                    ).hexdigest(),
                }
                for row in rows
            }
            print(json.dumps({"origin": f"http://127.0.0.1:{viewer.server_port}", "code": viewer.code,
                              "expected": expected, "foreign_id": foreign["id"]}), flush=True)
            import sys
            for line in sys.stdin:
                command = line.strip()
                if command == "stop":
                    break
                if command == "stats":
                    print(json.dumps({"stats": counts}), flush=True)
                elif command == "mutate":
                    principal = service.security.authenticate(token)
                    result = service.dispatch("correct", {"id": rows[0]["id"], "content": "The blue cedar release checklist now names owner Casey and time Monday.", "source": "atlas-bsc-fixture-correction"}, principal=principal)
                    membership_addition = remember_verified(
                        store,
                        "A new atlas member documents the violet comet maintenance window.",
                        "atlas-bsc-fixture-membership-change",
                        entities=["fixture-membership-addition"],
                    )
                    active = service.dispatch("list_facts", {}, principal=principal)
                    print(json.dumps({"mutated": True, "new_id": result["id"], "new_id_active": any(row.get("id")==result["id"] for row in active.get("results",[])), "membership_added_id": membership_addition["id"], "membership_added_active": any(row.get("id")==membership_addition["id"] for row in active.get("results",[]))}), flush=True)
                elif command == "await-stable-poll":
                    stable_poll.clear()
                    print(json.dumps({"stable": stable_poll.wait(timeout=10)}), flush=True)
                elif command == "pulse":
                    principal = service.security.authenticate(token)
                    result = service.dispatch(
                        "search",
                        {"query": "blue cedar release checklist"},
                        principal=principal,
                    )
                    rows_returned = result.get("results", [])
                    assert any(isinstance(row.get("citation"), dict) for row in rows_returned), "fixture query must return cited evidence"
                    print(json.dumps({"ok": True, "query": "blue cedar release checklist", "results": len(rows_returned)}), flush=True)
                elif command == "revoke":
                    principal = service.security.authenticate(token)
                    admin = service.security.authenticate(admin_token)
                    service.security.revoke(principal.credential_id, actor=admin)
                    print(json.dumps({"revoked": True}), flush=True)
        finally:
            for server in (viewer, engine):
                server.shutdown()
                server.server_close()
            for thread in threads:
                thread.join(3)


if __name__ == "__main__":
    main()
