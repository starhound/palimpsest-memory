"""Literal role selection narrows derived work, never source authorization."""

import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from adapters.global_http import serve
from palimpsest import bsc_association_projection
from palimpsest.client import RemoteClient
from palimpsest.identity import Identity
from palimpsest.service import Service
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified


class AssociationSelectionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "memory.db"
        self.store = Store(self.path)
        self.service = Service(self.store)
        self.facts = [
            remember_verified(self.store, content, "fixture")
            for content in (
                "Cedar | owner | Mira",
                "Cedar | reviewer | Mira",
                "Cedar | owner | Tess",
                "cedar | owner | Other case",
                "Cedar | owner | Invalid | field",
            )
        ]
        self.store.bsc_rebuild([row["id"] for row in self.facts])

    def test_http_decodes_only_exact_valid_literal_roles(self):
        expected = self.service.dispatch(
            "bsc_association_recall",
            {"subject": "Cedar", "relation": "owner", "limit": 1},
        )
        server = serve(
            self.path,
            "127.0.0.1",
            0,
            "synthetic-association-selection-token",
            agent="reviewer",
            deployment="fixture",
            workspace="global",
        )
        before = self.path.read_bytes()
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        supplied, decoded = [], []
        original = bsc_association_projection.lookup

        def observe(store, candidates):
            supplied.extend(row["id"] for row in candidates)
            result = original(store, candidates)
            decoded.extend(result)
            return result

        try:
            client = RemoteClient(
                f"http://127.0.0.1:{server.server_port}",
                "synthetic-association-selection-token",
                Identity("reviewer", "fixture", "global"),
            )
            with patch.object(
                bsc_association_projection, "lookup", side_effect=observe
            ):
                packet = client.bsc_association_recall("Cedar", "owner", limit=1)
            self.assertEqual(packet, expected)
            self.assertEqual(packet["observed_value_count"], 2)
            self.assertEqual(packet["observed_result_count"], 2)
            self.assertEqual(packet["omitted_result_count"], 1)
            self.assertEqual(packet["value_ambiguity"], "observed_multiple")
            self.assertIn(
                packet["results"][0]["citation"]["fact_id"],
                [self.facts[i]["id"] for i in (0, 2)],
            )
            wanted = {self.facts[i]["id"] for i in (0, 2)}
            self.assertEqual(
                set(supplied),
                wanted,
                "nonmatching literal roles entered projection lookup",
            )
            self.assertEqual(set(decoded), wanted)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(self.path.read_bytes(), before)

    def test_empty_wrong_case_and_wrong_relation_skip_lookup(self):
        for subject, relation in (
            ("Missing", "owner"),
            ("CEDAR", "owner"),
            ("Cedar", "OWNER"),
        ):
            with self.subTest(subject=subject, relation=relation):
                with patch.object(
                    bsc_association_projection,
                    "lookup",
                    wraps=bsc_association_projection.lookup,
                ) as lookup:
                    packet = self.store.bsc_association_recall(subject, relation)
                self.assertEqual(packet["results"], [])
                self.assertEqual(packet["observed_result_count"], 0)
                self.assertEqual(packet["observed_value_count"], 0)
                lookup.assert_not_called()

    def test_read_only_selection_precedes_limit_and_invalidated_cache_falls_back(self):
        expected = self.store.bsc_association_recall("Cedar", "owner", limit=1)
        before = self.path.read_bytes()
        fresh = Store(self.path, read_only=True, initialize=False)
        seen = []
        original = bsc_association_projection.lookup

        def observe(store, candidates):
            seen.extend(row["id"] for row in candidates)
            return original(store, candidates)

        with patch.object(bsc_association_projection, "lookup", side_effect=observe):
            packet = fresh.bsc_association_recall("Cedar", "owner", limit=1)
        self.assertEqual(packet, expected)
        self.assertEqual(set(seen), {self.facts[i]["id"] for i in (0, 2)})
        self.assertEqual(packet["value_ambiguity"], "observed_multiple")
        self.assertEqual(packet["omitted_result_count"], 1)
        self.assertEqual(self.path.read_bytes(), before)
        # Real trigger invalidation of an unchanged eligible source must still
        # fall back to deterministic encoding, never read-time cache repair.
        with self.store.transaction() as db:
            db.execute(
                "UPDATE memories SET content=content WHERE id=?", (self.facts[0]["id"],)
            )
        with self.store.read_connection() as db:
            self.assertIsNone(
                db.execute(
                    "SELECT fact_id FROM native_bsa_projection WHERE fact_id=?",
                    (self.facts[0]["id"],),
                ).fetchone()
            )
        after_invalidation = self.path.read_bytes()
        self.assertEqual(
            fresh.bsc_association_recall("Cedar", "owner", limit=1),
            expected,
        )
        self.assertEqual(self.path.read_bytes(), after_invalidation)
