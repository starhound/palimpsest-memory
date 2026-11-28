"""Disposable real engine/viewer for exact active lifecycle navigation."""

import json
import os
import tempfile
import threading
from pathlib import Path
from unittest.mock import patch

from adapters.global_http import APIHandler, ThreadingHTTPServer
from adapters.local_ui import Backend, Viewer
from palimpsest.service import Service
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified


def main():
    runtime = {
        key: os.environ[key] for key in ("LD_LIBRARY_PATH",) if key in os.environ
    }
    with (
        tempfile.TemporaryDirectory() as temp,
        patch.dict(os.environ, runtime, clear=True),
    ):
        store = Store(
            Path(temp) / "lifecycle.sqlite3", namespace="fixture", workspace="fixture"
        )
        service = Service(store, require_principal=True)
        service.security.provision(
            "alice", "browser", "fixture", "agent", token="synthetic-reader"
        )
        verified = remember_verified(
            store, "Reviewed current lifecycle record.", "fixture"
        )
        legacy = store.remember("Legacy active lifecycle record.", "fixture")
        store.remember(
            "Another active lifecycle record.", "fixture", category="project"
        )
        historical = store.remember("Historical lifecycle record.", "fixture")
        with store._connection() as database:
            database.execute(
                "UPDATE memories SET stale_status='unverifiable',conflict_status='unresolved' WHERE id=?",
                (legacy["id"],),
            )
            database.execute(
                "UPDATE memories SET status='superseded' WHERE id=?",
                (historical["id"],),
            )
        handler = type(
            "LifecycleFixtureAPI",
            (APIHandler,),
            {"service": service, "security": service.security},
        )
        engine = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        viewer = Viewer(
            0,
            Backend("http://127.0.0.1:" + str(engine.server_port), "synthetic-reader"),
            Path(temp) / "viewer-code",
        )
        threads = []
        for server in (engine, viewer):
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            threads.append(thread)
        try:
            print(
                json.dumps(
                    {
                        "origin": "http://127.0.0.1:" + str(viewer.server_port),
                        "viewer_code": viewer.code,
                        "verified_id": verified["id"],
                        "legacy_id": legacy["id"],
                        "historical_id": historical["id"],
                    }
                ),
                flush=True,
            )
            try:
                input()
            except EOFError:
                pass
        finally:
            for server, thread in zip((viewer, engine), reversed(threads), strict=True):
                server.shutdown()
                server.server_close()
                thread.join(5)
                if thread.is_alive():
                    raise RuntimeError("Lifecycle fixture thread did not stop")


if __name__ == "__main__":
    main()
