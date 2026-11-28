"""Public Python BSC recall clients; disposable reviewed evidence only."""

import tempfile
import unittest
from pathlib import Path

from palimpsest.client import LocalClient
from palimpsest.identity import Identity
from palimpsest.service import Service
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified


class BscClientTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "memory.db"
        self.store = Store(self.path)
        self.service = Service(self.store)
        self.identity = Identity("reader", "fixture", "global")
        self.owner = remember_verified(self.store, "Cedar | owner | Mira", "fixture")
        self.step = remember_verified(
            self.store, "Cedar | step:0 | Review evidence", "fixture"
        )

    def test_local_and_remote_bsc_projection_operations(self):
        local_client = LocalClient(self.service, self.identity)
        assoc = local_client.bsc_put_association("Cedar", "owner", "Mira", request_id="req-assoc-1")
        self.assertIn("id", assoc)
        self.assertEqual(assoc["status"], "active")

        query_assoc = local_client.bsc_query_association("Cedar", "owner", candidates=["Mira", "Other"])
        self.assertTrue(len(query_assoc) > 0)
        self.assertEqual(query_assoc[0][0], "Mira")

        seq = local_client.bsc_put_sequence(["step1", "step2"], request_id="req-seq-1")
        self.assertIn("id", seq)
        self.assertEqual(seq["status"], "active")

        query_seq = local_client.bsc_query_sequence(["step1", "step2"])
        self.assertTrue(len(query_seq) > 0)

        inval = local_client.bsc_invalidate_projection(projection_id=assoc["id"], request_id="req-inv-1")
        self.assertEqual(inval["invalidated_count"], 1)

        rec = local_client.bsc_recover_projections(projection_id=assoc["id"], request_id="req-rec-1")
        self.assertEqual(rec["recovered_count"], 1)

        purge = local_client.bsc_purge_expired(request_id="req-purge-1")
        self.assertIn("purged_count", purge)

        rebuild = local_client.bsc_rebuild_projections(request_id="req-reb-1")
        self.assertIn("rebuilt_count", rebuild)

        reader = self.http_reader()
        remote_assoc = reader.bsc_put_association("Cedar", "lead", "Casey", request_id="req-assoc-2")
        self.assertIn("id", remote_assoc)

        remote_query = reader.bsc_query_association("Cedar", "lead", candidates=["Casey", "Other"])
        self.assertTrue(len(remote_query) > 0)
        self.assertEqual(remote_query[0][0], "Casey")

        remote_seq = reader.bsc_put_sequence(["run1", "run2"], request_id="req-seq-2")
        self.assertIn("id", remote_seq)

        remote_seq_query = reader.bsc_query_sequence(["run1", "run2"])
        self.assertTrue(len(remote_seq_query) > 0)

        remote_inval = reader.bsc_invalidate_projection(projection_id=remote_assoc["id"], request_id="req-inv-2")
        self.assertEqual(remote_inval["invalidated_count"], 1)

        remote_rec = reader.bsc_recover_projections(projection_id=remote_assoc["id"], request_id="req-rec-2")
        self.assertEqual(remote_rec["recovered_count"], 1)

        remote_purge = reader.bsc_purge_expired(request_id="req-purge-2")
        self.assertIn("purged_count", remote_purge)

        remote_rebuild = reader.bsc_rebuild_projections(request_id="req-reb-2")
        self.assertIn("rebuilt_count", remote_rebuild)

    def test_local_public_recall_preserves_complete_service_envelopes(self):
        client = LocalClient(self.service, self.identity)
        association = client.bsc_association_recall(
            "Cedar", "owner", limit=2, prefetch=True
        )
        self.assertEqual(
            association,
            self.service.dispatch(
                "bsc_association_recall",
                {"subject": "Cedar", "relation": "owner", "limit": 2, "prefetch": True},
                principal=self.identity,
            ),
        )
        self.assertEqual(
            association["results"][0]["citation"]["fact_id"], self.owner["id"]
        )
        self.assertFalse(association["exhaustive"])
        sequence = client.bsc_sequence_recall("Cedar", limit=2, prefetch=True)
        self.assertEqual(
            sequence,
            self.service.dispatch(
                "bsc_sequence_recall",
                {"episode": "Cedar", "limit": 2, "prefetch": True},
                principal=self.identity,
            ),
        )
        self.assertEqual(sequence["results"][0]["citation"]["fact_id"], self.step["id"])
        self.assertFalse(sequence["complete_sequence"])

    def http_reader(self):
        import threading

        from adapters.global_http import serve
        from palimpsest.client import RemoteClient

        server = serve(
            self.path,
            "127.0.0.1",
            0,
            "synthetic-bsc-client-token",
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
            "reader", "fixture", "global", "read-write"
        )
        return RemoteClient(
            f"http://127.0.0.1:{server.server_port}", credential["token"], self.identity
        )

    def test_remote_public_recall_preserves_canonical_authenticated_envelopes(self):
        reader = self.http_reader()
        association = reader.bsc_association_recall(
            "Cedar", "owner", limit=2, prefetch=True
        )
        self.assertEqual(
            association,
            reader._request(
                "bsc_association_recall",
                {
                    "subject": "Cedar",
                    "relation": "owner",
                    "limit": 2,
                    "prefetch": True,
                },
            ),
        )
        self.assertEqual(association["results"][0]["id"], self.owner["id"])
        sequence = reader.bsc_sequence_recall("Cedar", limit=2, prefetch=True)
        self.assertEqual(
            sequence,
            reader._request(
                "bsc_sequence_recall",
                {
                    "episode": "Cedar",
                    "limit": 2,
                    "prefetch": True,
                },
            ),
        )
        self.assertEqual(sequence["results"][0]["id"], self.step["id"])

    def test_local_offline_and_fresh_reader_preserve_policy_and_outbox(self):
        from palimpsest.client import OfflineClient
        from palimpsest.identity import Policy

        for content, kwargs in (
            (
                "Cedar | owner | Hidden",
                {
                    "visibility": "private",
                    "owner_agent": "other",
                    "owner_deployment": "other",
                },
            ),
            (
                "Cedar | step:3 | Hidden",
                {
                    "visibility": "private",
                    "owner_agent": "other",
                    "owner_deployment": "other",
                },
            ),
            ("Cedar | owner | Operational", {"category": "operational"}),
            ("Cedar | step:4 | Operational", {"category": "operational"}),
        ):
            remember_verified(self.store, content, "fixture", **kwargs)
        self.store.remember("Cedar | owner | Legacy", "fixture")
        self.store.remember("Cedar | step:5 | Legacy", "fixture")
        self.store.bsc_rebuild([self.owner["id"], self.step["id"]])
        outbox = self.path.with_name("outbox.jsonl")
        outbox.write_text("unchanged outbox sentinel\n")
        before = self.path.read_bytes()
        fresh = Service(Store(self.path, read_only=True, initialize=False))
        clients = (
            LocalClient(fresh, self.identity),
            OfflineClient(fresh, self.identity, Policy(), outbox),
        )
        for client in clients:
            self.assertEqual(
                [
                    r["id"]
                    for r in client.bsc_association_recall(
                        "Cedar", "owner", prefetch=True
                    )["results"]
                ],
                [self.owner["id"]],
            )
            self.assertEqual(
                [
                    r["id"]
                    for r in client.bsc_sequence_recall("Cedar", prefetch=True)[
                        "results"
                    ]
                ],
                [self.step["id"]],
            )
        self.assertEqual(outbox.read_text(), "unchanged outbox sentinel\n")
        self.assertEqual(self.path.read_bytes(), before)

    def test_local_invalid_arguments_reach_authoritative_refusal(self):
        client = LocalClient(self.service, self.identity)
        for limit in (0, 33, True, "2"):
            with self.subTest(limit=limit):
                with self.assertRaises(ValueError):
                    client.bsc_association_recall("Cedar", "owner", limit=limit)
                with self.assertRaises(ValueError):
                    client.bsc_sequence_recall("Cedar", limit=limit)
        with self.assertRaises(ValueError):
            client.bsc_sequence_recall(" Cedar")
        with self.assertRaises(ValueError):
            client.bsc_association_recall("Cedar", "owner|other")
        with self.assertRaises(ValueError):
            client.bsc_sequence_recall("Cedar", prefetch="false")
        with self.assertRaises(TypeError):
            client.bsc_sequence_recall("Cedar", workspace="foreign")

    def test_remote_refuses_invalid_credentials_forged_scope_and_invalid_input(self):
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
        ):
            for call in (
                lambda client=client: client.bsc_association_recall("Cedar", "owner"),
                lambda client=client: client.bsc_sequence_recall("Cedar"),
            ):
                with self.assertRaises(HTTPError) as refused:
                    call()
                self.assertEqual(refused.exception.code, status)
                refused.exception.close()
        for call in (
            lambda: reader.bsc_association_recall("Cedar", "owner", limit=33),
            lambda: reader.bsc_sequence_recall("Cedar", prefetch="false"),
        ):
            with self.assertRaises(HTTPError) as refused:
                call()
            self.assertEqual(refused.exception.code, 400)
            refused.exception.close()

    def test_remote_fresh_client_preserves_ambiguity_and_forget_suppression(self):
        from palimpsest.client import RemoteClient

        alternative = remember_verified(
            self.store, "Cedar | step:0 | Keep alternative", "fixture"
        )
        reader = self.http_reader()
        result = reader.bsc_sequence_recall("Cedar", limit=1)
        self.assertEqual(result["ambiguous_positions"], [0])
        self.assertFalse(result["complete_sequence"])
        self.assertEqual(len(result["results"]), 1)
        self.assertEqual(
            reader.bsc_association_recall("Cedar", "owner")["results"][0]["id"],
            self.owner["id"],
        )
        self.store.forget(self.owner["id"])
        self.store.forget(self.step["id"])
        self.store.forget(alternative["id"])
        fresh = RemoteClient(reader.endpoint, reader.token, self.identity)
        self.assertEqual(fresh.bsc_association_recall("Cedar", "owner")["results"], [])
        self.assertEqual(fresh.bsc_sequence_recall("Cedar")["results"], [])

    def test_remote_transport_failure_is_not_retried_or_converted_to_empty_success(
        self,
    ):
        from unittest.mock import patch
        from urllib.error import URLError

        from palimpsest.client import RemoteClient

        reader = RemoteClient("http://127.0.0.1:1", "synthetic", self.identity)
        for call in (
            lambda: reader.bsc_association_recall("Cedar", "owner"),
            lambda: reader.bsc_sequence_recall("Cedar"),
        ):
            failure = URLError("synthetic transport failure")
            with patch("urllib.request.urlopen", side_effect=failure) as transport:
                with self.assertRaises(URLError) as refused:
                    call()
            self.assertIs(refused.exception, failure)
            self.assertEqual(transport.call_count, 1)

    def test_executable_public_client_workflow_has_truthful_boundary_metadata(self):
        import json
        import subprocess
        import sys

        result = subprocess.run(
            [sys.executable, "-m", "scripts.benchmark_bsc_clients"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["version"], "bsc-client-workflow-v1")
        self.assertEqual(report["reviewed_synthetic_records"], 3)
        self.assertEqual(
            report["clients_exercised"],
            ["LocalClient", "OfflineClient", "RemoteClient"],
        )
        self.assertEqual(report["canonical_response_equalities"], 6)
        self.assertEqual(report["fresh_remote_after_forget_rows"], 0)
        self.assertTrue(report["outbox_unchanged"])
        self.assertFalse(report["model_task_gain_measured"])
        self.assertFalse(report["production_activation"])
