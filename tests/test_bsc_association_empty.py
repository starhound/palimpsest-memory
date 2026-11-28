"""No admitted literal source means no BSC encoding work; real HTTP boundary."""

import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from adapters.global_http import serve
from palimpsest import bsc_association
from palimpsest.client import RemoteClient
from palimpsest.identity import Identity
from palimpsest.service import Service
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified


class EmptyAssociationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "memory.db"
        self.store = Store(self.path)
        Service(self.store)
        self.server = serve(
            self.path,
            "127.0.0.1",
            0,
            "synthetic-empty-token",
            agent="reader",
            deployment="fixture",
            workspace="global",
        )
        self.thread = threading.Thread(target=self.server.serve_forever)
        self.thread.start()
        self.addCleanup(self.stop_server)
        self.client = RemoteClient(
            f"http://127.0.0.1:{self.server.server_port}",
            "synthetic-empty-token",
            Identity("reader", "fixture", "global"),
        )

    def stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(5)
        self.assertFalse(self.thread.is_alive())

    def assert_empty(self):
        with patch.object(
            bsc_association, "_atom", wraps=bsc_association._atom
        ) as atom:
            packet = self.client.bsc_association_recall("Cedar", "owner")
        self.assertEqual(packet["retrieval_status"], "insufficient_evidence")
        self.assertEqual(packet["abstention_reason"], "no_eligible_literal_association")
        self.assertEqual(packet["results"], [])
        self.assertEqual(packet["observed_result_count"], 0)
        self.assertEqual(packet["observed_value_count"], 0)
        self.assertEqual(packet["omitted_result_count"], 0)
        self.assertEqual(
            atom.call_count, 0, "empty admission must not encode role atoms"
        )
        return packet

    def test_authenticated_no_candidates_do_not_encode_roles(self):
        self.assert_empty()

    def test_lexical_candidates_with_wrong_literal_roles_do_not_encode(self):
        for text in (
            "Cedar owner review notes",
            "Cedar | reviewer | owner",
            "cedar | owner | Mira",
        ):
            remember_verified(self.store, text, "fixture")
        self.assertTrue(self.store.search("Cedar owner", resolve=False))
        before = self.path.read_bytes()
        self.assert_empty()
        self.assertEqual(self.path.read_bytes(), before)

    def test_private_legacy_and_forgotten_sources_do_not_create_signal(self):
        self.store.remember("Cedar | owner | Legacy", "fixture")
        remember_verified(
            self.store,
            "Cedar | owner | Private",
            "fixture",
            visibility="private",
            owner_agent="other",
            owner_deployment="other",
        )
        self.assert_empty()
        fact = remember_verified(self.store, "Cedar | owner | Mira", "fixture")
        packet = self.client.bsc_association_recall("Cedar", "owner")
        self.assertEqual([row["id"] for row in packet["results"]], [fact["id"]])
        self.assertEqual(packet["results"][0]["citation"]["fact_id"], fact["id"])
        self.store.bsc_rebuild([fact["id"]])
        self.assertEqual(self.client.bsc_association_recall("Cedar", "owner"), packet)
        self.store.forget(fact["id"])
        self.assert_empty()
        fresh = Store(self.path, read_only=True, initialize=False)
        with patch.object(
            bsc_association, "_atom", side_effect=AssertionError("unexpected encoding")
        ):
            self.assertEqual(
                fresh.bsc_association_recall("Cedar", "owner")["results"], []
            )

    def test_empty_result_survives_unavailable_encoder_but_positive_does_not_lie(self):
        with patch.object(
            bsc_association,
            "_atom",
            side_effect=RuntimeError("synthetic encoder failure"),
        ):
            self.assertEqual(
                self.client.bsc_association_recall("Cedar", "owner")["results"], []
            )
        fact = remember_verified(self.store, "Cedar | owner | Mira", "fixture")
        with patch.object(
            bsc_association,
            "_atom",
            side_effect=RuntimeError("synthetic encoder failure"),
        ):
            with self.assertRaisesRegex(RuntimeError, "synthetic encoder failure"):
                self.store.bsc_association_recall("Cedar", "owner")
        self.assertEqual(
            self.client.bsc_association_recall("Cedar", "owner")["results"][0]["id"],
            fact["id"],
        )
