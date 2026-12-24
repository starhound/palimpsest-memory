"""Synthetic repository brain-map study fixture for the public snapshot.

The frozen study protocol indexes six pinned source files from a private
ancestry revision that is not shipped in the public source snapshot. This
fixture is the *equivalent synthetic fixture* for that optional historical
dependency: it indexes the same six allowlisted paths from the current working
tree and serves the identical read-only source/document graph shape. It creates
no memory rows, proposals, connector authorizations, or external requests, so
the browser coverage of the repository brain-map renderer is preserved without
requiring the private revision.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from unittest.mock import patch

from adapters.global_http import APIHandler, ThreadingHTTPServer
from adapters.local_ui import Backend, Viewer
from palimpsest.service import Service
from palimpsest.store import Store

ROOT = Path(__file__).resolve().parents[1]
TASKS_PATH = ROOT / "evaluation/repository_brainmap_tasks_v1.json"
TASK_CORPUS_PATH = ROOT / "evaluation/repository_tasks.json"
SOURCE_GROUPS = {
    "Replay contracts": {
        "evaluation/replay_harness.py",
        "evaluation/test_replay_harness.py",
    },
    "Memory evidence budgets": {
        "palimpsest/improvements.py",
        "tests/test_p1_memory_semantics.py",
    },
    "Remote client contracts": {
        "palimpsest/client.py",
        "tests/test_global_server.py",
    },
}


def _git(*args: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(ROOT), *args], stderr=subprocess.PIPE, text=True
    ).strip()


def _source_body(path: str) -> bytes:
    """Read the allowlisted fixture path from the shipped working tree.

    The synthetic fixture deliberately never reads a pinned historical revision;
    it uses the current snapshot so the browser coverage remains available when
    the optional private ancestry is absent.
    """
    # The frozen study uses stable document IDs. Only the public fixture's
    # source locations changed; never rewrite the historical study or labels.
    physical_path = {
        "palimpsest/client.py": "palimpsest/domains/operations/client.py",
        "palimpsest/improvements.py": "palimpsest/domains/knowledge/improvements.py",
    }.get(path, path)
    return (ROOT / physical_path).read_bytes()


def _seed_service(database: Path, token: str):
    store = Store(database, namespace="repo-brainmap-study", workspace="fixture")
    service = Service(store, require_principal=True)
    service.security.provision(
        "study-owner", "disposable-study", "fixture", "read-write", token=token
    )
    owner = service.security.authenticate(token)
    selected = {path for paths in SOURCE_GROUPS.values() for path in paths}
    revision = _git("rev-parse", "HEAD")
    docs = {path: _source_body(path) for path in sorted(selected)}
    for label, paths in SOURCE_GROUPS.items():
        source = service.knowledge.dispatch(
            "source_register", {"provider": "local", "label": label}, principal=owner
        )
        items = []
        for path in sorted(paths):
            content = docs[path]
            items.append(
                {
                    "external_id": path,
                    "path": path,
                    "title": path.rsplit("/", 1)[-1],
                    "mime": "text/plain",
                    "revision": hashlib.sha256(content).hexdigest(),
                    "content": content,
                }
            )
        service.knowledge.dispatch(
            "source_sync",
            {
                "source_id": source["source_id"],
                "expected_generation": source["generation"],
                "items": items,
            },
            principal=owner,
        )
    with store._connection() as db:
        memory_count = db.execute("SELECT count(*) FROM memories").fetchone()[0]
    if memory_count:
        raise RuntimeError("study fixture must not create memory records")
    graph = service.knowledge.dispatch("source_graph", {}, principal=owner)
    if graph["source_count"] != len(SOURCE_GROUPS) or graph["node_count"] != 9:
        raise RuntimeError("unexpected source graph fixture shape")
    return service, store, owner, revision, graph


def seed_service(database: Path, token: str):
    with patch.dict(
        os.environ,
        {
            "PALIMPSEST_EMBEDDING_ENABLED": "0",
            "PALIMPSEST_LANGFUSE_ENABLED": "0",
            "LANGFUSE_ENABLED": "0",
        },
    ):
        return _seed_service(database, token)


def _write_fixture_manifest(output: Path, revision: str, graph: dict) -> None:
    tasks = json.loads(TASKS_PATH.read_text())
    source_corpus = json.loads(TASK_CORPUS_PATH.read_text())
    documents = []
    for source in graph["nodes"]:
        if source["type"] != "document":
            continue
        body = _source_body(source["path"])
        documents.append(
            {
                "path": source["path"],
                "title": source["label"],
                "revision": source["revision"],
                "content_sha256": hashlib.sha256(body).hexdigest(),
                "content_utf8": body.decode("utf-8"),
            }
        )
    nodes = [{key: node[key] for key in ("id", "type", "label", "path", "revision") if key in node}
             for node in graph["nodes"]]
    edges = [{"source": edge["source"], "target": edge["target"], "type": edge["type"]}
             for edge in graph["edges"]]
    value = {
        "schema_version": "repository-brainmap-fixture-v1",
        "source_revision": revision,
        "fixture_kind": "synthetic-public-snapshot",
        "task_set_sha256": hashlib.sha256(TASKS_PATH.read_bytes()).hexdigest(),
        "historical_repair_corpus_sha256": hashlib.sha256(TASK_CORPUS_PATH.read_bytes()).hexdigest(),
        "historical_task_ids": [case["id"] for case in source_corpus["cases"]],
        "graph": {"nodes": nodes, "edges": edges},
        "documents": documents,
        "fixture_limits": {
            "source_count": graph["source_count"],
            "document_count": sum(node["type"] == "document" for node in graph["nodes"]),
            "memory_records": 0,
            "proposals": 0,
            "external_requests": 0,
            "provider_auth": 0,
        },
        "tasks": tasks["cases"],
    }
    output.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")


def serve_fixture() -> None:
    with tempfile.TemporaryDirectory(prefix="palimpsest-repo-brainmap-") as temporary:
        root = Path(temporary)
        token = "disposable-repo-brainmap-token"
        environment = {
            key: os.environ[key]
            for key in ("PATH", "LD_LIBRARY_PATH", "PYTHONHOME")
            if key in os.environ
        }
        environment.update(
            {
                "PALIMPSEST_EMBEDDING_ENABLED": "0",
                "PALIMPSEST_LANGFUSE_ENABLED": "0",
                "LANGFUSE_ENABLED": "0",
                "PALIMPSEST_ACTIVITY_STREAM": "0",
            }
        )
        with patch.dict(os.environ, environment, clear=True):
            service, _store, _owner, revision, graph = seed_service(
                root / "fixture.sqlite3", token
            )
            fixture_path = root / "fixture.json"
            _write_fixture_manifest(fixture_path, revision, graph)
            engine = ThreadingHTTPServer(
                ("127.0.0.1", 0),
                type(
                    "RepositoryBrainMapAPI",
                    (APIHandler,),
                    {"service": service, "security": service.security},
                ),
            )
            viewer = Viewer(
                0,
                Backend(f"http://127.0.0.1:{engine.server_port}", token),
                root / "viewer-code",
            )
            threads = []
            try:
                for server in (engine, viewer):
                    thread = threading.Thread(target=server.serve_forever, daemon=True)
                    thread.start()
                    threads.append(thread)
                print(
                    json.dumps(
                        {
                            "origin": f"http://127.0.0.1:{viewer.server_port}",
                            "code": viewer.code,
                            "fixture_manifest": str(fixture_path),
                            "source_revision": revision,
                            "fixture_kind": "synthetic-public-snapshot",
                        }
                    ),
                    flush=True,
                )
                sys.stdin.readline()
            finally:
                for server in (viewer, engine):
                    server.shutdown()
                    server.server_close()
                for thread in threads:
                    thread.join(timeout=3)
                if any(thread.is_alive() for thread in threads):
                    raise RuntimeError("fixture server thread did not stop")


if __name__ == "__main__":
    serve_fixture()
