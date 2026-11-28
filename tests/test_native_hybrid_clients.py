"""Native hybrid evidence envelopes through actual public Python clients."""

import tempfile
import unittest
from pathlib import Path

from palimpsest.client import LocalClient
from palimpsest.identity import Identity
from palimpsest.service import Service
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified


class NativeHybridClientTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "memory.db"
        self.store = Store(self.path)
        self.service = Service(self.store)
        self.identity = Identity("reader", "fixture", "global")
        self.fact = remember_verified(
            self.store, "Cedar review requires a backup", "fixture"
        )

    def test_local_full_envelope_preserves_canonical_evidence_without_writes(self):
        self.store.bsc_rebuild([self.fact["id"]])
        fresh = Service(Store(self.path, read_only=True, initialize=False))
        client = LocalClient(fresh, self.identity)
        before = self.path.read_bytes()
        actual = client.search_hybrid("Cedar review", limit=2, prefetch=True)
        expected = fresh.dispatch(
            "search_hybrid",
            {"query": "Cedar review", "limit": 2, "prefetch": True, "as_of": None},
            principal=self.identity,
        )
        self.assertEqual(actual, expected)
        self.assertEqual(actual["results"][0]["citation"]["fact_id"], self.fact["id"])
        self.assertEqual(actual["results"][0]["native_hms_version"], "native-hms-v1")
        self.assertEqual(
            client.search_hybrid("unrelated ocean")["retrieval_status"],
            "insufficient_evidence",
        )
        self.assertEqual(self.path.read_bytes(), before)

    def http_reader(self):
        import threading

        from adapters.global_http import serve
        from palimpsest.client import RemoteClient

        server = serve(
            self.path,
            "127.0.0.1",
            0,
            "synthetic-hybrid-client-token",
            agent="writer",
            deployment="fixture",
            workspace="global",
        )
        thread = threading.Thread(target=server.serve_forever)
        thread.start()

        def cleanup():
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
            self.assertFalse(thread.is_alive())

        self.addCleanup(cleanup)
        credential = server.RequestHandlerClass.security.provision(
            "reader", "fixture", "global", "agent"
        )
        return RemoteClient(
            f"http://127.0.0.1:{server.server_port}", credential["token"], self.identity
        )

    def test_remote_full_envelope_preserves_authenticated_history_and_prefetch(self):
        from datetime import datetime, timezone

        remember_verified(
            self.store,
            "Cedar review operational note",
            "fixture",
            category="operational",
        )
        remember_verified(
            self.store,
            "Cedar review private note",
            "fixture",
            visibility="private",
            owner_agent="other",
            owner_deployment="other",
        )
        self.store.remember("Cedar review legacy note", "fixture")
        reader = self.http_reader()
        instant = datetime.now(timezone.utc).isoformat()
        actual = reader.search_hybrid(
            "Cedar review", limit=2, prefetch=True, as_of=instant
        )
        expected = reader._request(
            "search_hybrid",
            {"query": "Cedar review", "limit": 2, "prefetch": True, "as_of": instant},
        )
        self.assertEqual(actual, expected)
        self.assertEqual(actual["as_of"], instant)
        self.assertEqual([r["id"] for r in actual["results"]], [self.fact["id"]])
        self.assertEqual(actual["results"][0]["citation"]["fact_id"], self.fact["id"])
        self.assertEqual(actual["results"][0]["native_hms_version"], "native-hms-v1")
        self.assertEqual(reader.search_hybrid("unrelated ocean")["results"], [])

    def test_scoped_prefetch_offline_reads_preserve_legacy_search_and_outbox(self):
        from palimpsest.client import OfflineClient
        from palimpsest.identity import Policy

        for content, kwargs in (
            (
                "Cedar review private note",
                {
                    "visibility": "private",
                    "owner_agent": "other",
                    "owner_deployment": "other",
                },
            ),
            ("Cedar review operational note", {"category": "operational"}),
        ):
            remember_verified(self.store, content, "fixture", **kwargs)
        self.store.remember("Cedar review legacy note", "fixture")
        outbox = self.path.with_name("outbox.jsonl")
        outbox.write_text("unchanged outbox sentinel\n")
        fresh = Service(Store(self.path, read_only=True, initialize=False))
        before = self.path.read_bytes()
        clients = (
            LocalClient(fresh, self.identity),
            OfflineClient(fresh, self.identity, Policy(), outbox),
        )
        for client in clients:
            envelope = client.search_hybrid("Cedar review", prefetch=True)
            self.assertEqual([r["id"] for r in envelope["results"]], [self.fact["id"]])
            self.assertIsInstance(client.search("Cedar review"), list)
            self.assertEqual(
                client.search_hybrid("unrelated ocean")["retrieval_status"],
                "insufficient_evidence",
            )
            with self.assertRaises(TypeError):
                client.search_hybrid("Cedar review", workspace="foreign")
            with self.assertRaises(ValueError):
                client.search_hybrid("Cedar review", as_of="invalid")
        self.assertEqual(outbox.read_text(), "unchanged outbox sentinel\n")
        self.assertEqual(self.path.read_bytes(), before)

    def test_remote_refuses_credentials_forged_scope_and_invalid_arguments(self):
        from urllib.error import HTTPError

        from palimpsest.client import RemoteClient

        reader = self.http_reader()
        for client, status in (
            (RemoteClient(reader.endpoint, "invalid-synthetic", self.identity), 401),
            (
                RemoteClient(
                    reader.endpoint,
                    reader.token,
                    Identity("other", "fixture", "global"),
                ),
                403,
            ),
            (
                RemoteClient(
                    reader.endpoint,
                    reader.token,
                    Identity("reader", "fixture", "foreign"),
                ),
                403,
            ),
        ):
            with self.assertRaises(HTTPError) as refused:
                client.search_hybrid("Cedar review")
            self.assertEqual(refused.exception.code, status)
            refused.exception.close()
        with self.assertRaises(HTTPError) as refused:
            reader.search_hybrid("Cedar review", as_of="invalid")
        self.assertEqual(refused.exception.code, 400)
        refused.exception.close()
        self.assertIsInstance(reader.search("Cedar review"), list)

    def test_remote_transport_failure_is_not_retried_or_empty_success(self):
        from unittest.mock import patch
        from urllib.error import URLError

        from palimpsest.client import RemoteClient

        reader = RemoteClient("http://127.0.0.1:1", "synthetic", self.identity)
        failure = URLError("synthetic transport failure")
        with patch("urllib.request.urlopen", side_effect=failure) as transport:
            with self.assertRaises(URLError) as refused:
                reader.search_hybrid("Cedar review")
        self.assertIs(refused.exception, failure)
        self.assertEqual(transport.call_count, 1)

    def cli(self, operation, *arguments):
        import json
        import os
        import subprocess
        import sys

        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "palimpsest.cli",
                "--db",
                str(self.path),
                operation,
                *arguments,
            ],
            capture_output=True,
            text=True,
            timeout=15,
            env=dict(os.environ, PYTHONPATH="."),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_reviewed_capture_fresh_client_task_correction_and_forget(self):
        from palimpsest.client import RemoteClient

        content = "Cedar release | requirement | verified backup."
        capture = self.cli(
            "ingest-turn",
            "conversation",
            "session-A",
            "turn-1",
            "Remember that " + content,
            "--request-id",
            "capture-1",
        )
        ident = capture["candidate_id"]
        pending = self.cli("candidate-inspect", ident)
        self.assertEqual(pending["status"], "pending")
        self.assertEqual(pending["content"], content)
        reader = self.http_reader()
        self.assertEqual(reader.search_hybrid("Cedar release")["results"], [])
        approved = self.cli("candidate-approve", ident, "--request-id", "review-1")
        ident = approved["memory_id"]
        fresh = RemoteClient(reader.endpoint, reader.token, self.identity)
        result = fresh.search_hybrid("Cedar release", prefetch=True)
        row = result["results"][0]
        self.assertEqual(row["content"], content)
        self.assertEqual(row["citation"]["fact_id"], ident)
        self.assertEqual(row["native_hms_status"], "scored")
        # This bounded task chooses the explicitly reviewed requirement, not a model judgment.
        self.assertEqual(row["content"].split(" | ")[2], "verified backup.")
        replacement = "Cedar release | requirement | reviewed restore."
        self.cli(
            "correct",
            ident,
            replacement,
            "--source",
            "explicit-local-review",
            "--request-id",
            "correction-1",
        )
        current = RemoteClient(
            reader.endpoint, reader.token, self.identity
        ).search_hybrid("Cedar release")
        self.assertEqual([r["content"] for r in current["results"]], [replacement])
        self.assertNotEqual(current["results"][0]["id"], ident)
        self.cli("forget", current["results"][0]["id"], "--request-id", "forget-1")
        final = RemoteClient(
            reader.endpoint, reader.token, self.identity
        ).search_hybrid("Cedar release")
        self.assertEqual(final["results"], [])
        self.assertEqual(final["retrieval_status"], "insufficient_evidence")
