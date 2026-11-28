"""Position selection bounds derived-cache work without granting source authority."""

import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from adapters.global_http import serve
from palimpsest import bsc_sequence_projection
from palimpsest.client import RemoteClient
from palimpsest.identity import Identity
from palimpsest.service import Service
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified


class SequenceSelectionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "memory.db"
        self.store = Store(self.path)
        self.service = Service(self.store)
        self.facts = [
            remember_verified(self.store, f"Cedar | step:{p} | Review {p}", "fixture")
            for p in (1, 3, 5)
        ]
        self.store.bsc_rebuild([row["id"] for row in self.facts])

    def test_http_decodes_only_selected_literal_projection(self):
        expected = self.service.dispatch(
            "bsc_sequence_recall", {"episode": "Cedar", "from_position": 5}
        )
        server = serve(
            self.path,
            "127.0.0.1",
            0,
            "synthetic-selection-token",
            agent="reviewer",
            deployment="fixture",
            workspace="global",
        )
        before = self.path.read_bytes()
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        decoded = []
        original = bsc_sequence_projection.lookup

        def observe(store, candidates):
            result = original(store, candidates)
            decoded.extend(result)
            return result

        try:
            client = RemoteClient(
                f"http://127.0.0.1:{server.server_port}",
                "synthetic-selection-token",
                Identity("reviewer", "fixture", "global"),
            )
            with patch.object(bsc_sequence_projection, "lookup", side_effect=observe):
                packet = client.bsc_sequence_recall("Cedar", from_position=5)
            self.assertEqual(packet, expected)
            self.assertEqual(packet["observed_positions"], [5])
            self.assertEqual(
                packet["results"][0]["citation"]["fact_id"], self.facts[2]["id"]
            )
            self.assertEqual(
                decoded,
                [self.facts[2]["id"]],
                "excluded prefix projections were decoded before literal selection",
            )
        finally:
            server.shutdown()
            server.server_close()
            thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(self.path.read_bytes(), before)

    def test_empty_wrong_case_and_past_end_never_open_projection_lookup(self):
        for episode, start in (("Missing", 0), ("cedar", 0), ("Cedar", 6)):
            with self.subTest(episode=episode, start=start):
                with patch.object(
                    bsc_sequence_projection,
                    "lookup",
                    wraps=bsc_sequence_projection.lookup,
                ) as lookup:
                    packet = self.store.bsc_sequence_recall(
                        episode, from_position=start
                    )
                self.assertEqual(packet["results"], [])
                self.assertEqual(packet["observed_result_count"], 0)
                lookup.assert_not_called()

    def test_selection_precedes_cache_not_display_and_fallback_is_equal(self):
        expected = self.store.bsc_sequence_recall("Cedar", from_position=3, limit=1)
        candidates_seen = []
        original = bsc_sequence_projection.lookup

        def observe(store, candidates):
            candidates_seen.extend(row["id"] for row in candidates)
            return original(store, candidates)

        before = self.path.read_bytes()
        fresh = Store(self.path, read_only=True, initialize=False)
        with patch.object(bsc_sequence_projection, "lookup", side_effect=observe):
            packet = fresh.bsc_sequence_recall("Cedar", from_position=3, limit=1)
        self.assertEqual(packet, expected)
        self.assertEqual(set(candidates_seen), {row["id"] for row in self.facts[1:]})
        self.assertEqual(packet["observed_positions"], [3, 5])
        self.assertEqual(packet["omitted_result_count"], 1)
        self.assertEqual(self.path.read_bytes(), before)
        # A real content update invalidates its projection transactionally.
        # Updating to the same text retains this eligible fact's evidence hash.
        with self.store.transaction() as db:
            db.execute(
                "UPDATE memories SET content=content WHERE id=?", (self.facts[1]["id"],)
            )
        with self.store.read_connection() as db:
            self.assertIsNone(
                db.execute(
                    "SELECT fact_id FROM native_bsq_projection WHERE fact_id=?",
                    (self.facts[1]["id"],),
                ).fetchone()
            )
        self.assertEqual(
            self.store.bsc_sequence_recall("Cedar", from_position=3, limit=1), expected
        )

    def test_literal_selection_omits_malformed_and_other_episode_candidates(self):
        other = [
            remember_verified(self.store, content, "fixture")
            for content in (
                "Cedar | step:03 | Malformed",
                "Cedar | owner | Review step",
                "cedar | step:5 | Other episode",
            )
        ]
        self.store.bsc_rebuild([row["id"] for row in other])
        seen = []
        original = bsc_sequence_projection.lookup

        def observe(store, candidates):
            seen.extend(row["id"] for row in candidates)
            return original(store, candidates)

        with patch.object(bsc_sequence_projection, "lookup", side_effect=observe):
            packet = self.store.bsc_sequence_recall("Cedar", from_position=5)
        self.assertEqual(seen, [self.facts[2]["id"]])
        self.assertEqual([row["id"] for row in packet["results"]], seen)
