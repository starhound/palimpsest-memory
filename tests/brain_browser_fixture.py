"""Disposable authenticated graph UI acceptance with explicit test controls."""

import json
import os
import tempfile
import threading
from pathlib import Path
from unittest.mock import patch

from adapters.global_http import APIHandler, ThreadingHTTPServer
from adapters.local_ui import Backend, Viewer
from palimpsest.graph_activity import GraphActivitySubscriptions
from palimpsest.service import Service
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified


def runtime_environment():
    # setup-python's shared interpreter needs its loader path. Keep no ambient
    # credentials/config: only this runtime prerequisite and explicit test flag.
    return {"PALIMPSEST_ACTIVITY_STREAM":"1", **{k:os.environ[k] for k in ("LD_LIBRARY_PATH",) if k in os.environ}}


def main():
    with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, runtime_environment(), clear=True):
        store = Store(
            Path(temp) / "graph.sqlite3", namespace="fixture", workspace="fixture"
        )
        service = Service(store, require_principal=True)
        service.security.provision(
            "alice", "browser", "fixture", "read-write", token="synthetic-agent"
        )
        row = remember_verified(
            store, "Cobalt atlas reviewed project.", "fixture", entities=["Cobalt"]
        )
        remember_verified(
            store,
            "Cobalt hidden private payload.",
            "fixture",
            visibility="private",
            owner_agent="bob",
            owner_deployment="browser",
        )
        legacy = store.remember("Amber unreviewed project.", "fixture")
        handler = type(
            "GraphFixtureAPI",
            (APIHandler,),
            {"service": service, "security": service.security},
        )
        engine = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        engine.graph_activity = GraphActivitySubscriptions(service)
        viewer = Viewer(
            0,
            Backend("http://127.0.0.1:" + str(engine.server_port), "synthetic-agent"),
            Path(temp) / "code",
        )
        servers = [engine, viewer]
        threads = []
        for server in servers:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            threads.append(thread)
        from palimpsest.collection_stream import CollectionStreams
        original_stream_execute = CollectionStreams.execute
        def fixture_stream_execute(self, *args, **kwargs):
            try:
                return original_stream_execute(self, *args, **kwargs)
            except Exception as exc:
                import sys
                print("STREAM_FIXTURE_FAILURE " + type(exc).__name__ + ": " + str(exc)[:200], file=sys.stderr, flush=True)
                raise
        CollectionStreams.execute = fixture_stream_execute
        try:
            print(
                json.dumps(
                    {
                        "origin": "http://127.0.0.1:" + str(viewer.server_port),
                        "code": viewer.code,
                        "memory_id": row["id"],
                        "legacy_id": legacy["id"],
                    }
                ),
                flush=True,
            )
            import sys

            for line in sys.stdin:
                command = line.strip()
                if command == "stop":
                    break
                if command == "forget":
                    principal = service.security.authenticate("synthetic-agent")
                    service.dispatch("forget", {"id": row["id"]}, principal=principal)
                elif command == "stale":
                    principal = service.security.authenticate("synthetic-agent")
                    service.dispatch(
                        "stale_revalidate",
                        {
                            "id": row["id"],
                            "source_ref": "fixture",
                            "source_hash": "0" * 64,
                        },
                        principal=principal,
                    )
                elif command == "cross-search":
                    import subprocess
                    code = "from palimpsest.store import Store;from palimpsest.service import Service;import sys;s=Service(Store(sys.argv[1],namespace='fixture',workspace='fixture'),require_principal=True);p=s.security.authenticate('synthetic-agent');assert s.dispatch('search_hybrid',{'query':'Cobalt'},principal=p)['results']"
                    subprocess.run([sys.executable, "-c", code, str(store._path)], check=True, capture_output=True, timeout=15)
                elif command == "overview-extra":
                    remember_verified(store, "Juniper independent reviewed record.", "fixture", entities=["Juniper"])
                elif command == "overview-add":
                    new = remember_verified(store, "Cobalt newly linked reviewed record.", "fixture", entities=["Cobalt"])
                    print(json.dumps({"ok": True, "memory_id": new["id"]}), flush=True)
                    continue
                elif command == "dense":
                    remember_verified(
                        store,
                        "Cobalt bounded neighborhood fixture.",
                        "fixture",
                        entities=["Cobalt"] + [f"Cobalt group {i}" for i in range(24)],
                    )
                elif command == "code":
                    print(json.dumps({"code": viewer.code}), flush=True)
                    continue
                elif command == "revoke":
                    with viewer.lock:
                        viewer.sessions.clear()
                else:
                    raise ValueError("unknown fixture command")
                print(json.dumps({"ok": True, "command": command}), flush=True)
        finally:
            for server, thread in reversed(list(zip(servers, threads, strict=True))):
                server.shutdown()
                server.server_close()
                thread.join(5)
                if thread.is_alive():
                    raise RuntimeError("fixture thread did not exit")


if __name__ == "__main__":
    main()
