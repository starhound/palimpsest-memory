"""Episode unbinding is request-local; authorized source results stay identical."""

import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from adapters.global_http import serve
from palimpsest import holographic
from palimpsest.client import RemoteClient
from palimpsest.identity import Identity
from palimpsest.service import Service
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified


class SequenceKeyTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "memory.db"
        self.store = Store(self.path)
        self.service = Service(self.store)
        self.facts = [
            remember_verified(
                self.store, f"Cedar | step:{p} | Review backup", "fixture"
            )
            for p in (1, 3, 4)
        ]
        self.store.bsc_rebuild([r["id"] for r in self.facts])

    @staticmethod
    def episode_calls(atoms):
        return [
            c
            for c in atoms.call_args_list
            if json.loads(c.args[0])[:2] == ["native-bsc-sequence-v1", "episode"]
        ]

    def test_real_http_reuses_one_episode_key_and_preserves_complete_packet(self):
        expected = self.service.dispatch(
            "bsc_sequence_recall", {"episode": "Cedar", "limit": 1}
        )
        server = serve(
            self.path,
            "127.0.0.1",
            0,
            "synthetic-key-token",
            agent="reviewer",
            deployment="fixture",
            workspace="global",
        )
        # Listener startup imports its synthetic credential; measure reads only.
        before = self.path.read_bytes()
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            client = RemoteClient(
                f"http://127.0.0.1:{server.server_port}",
                "synthetic-key-token",
                Identity("reviewer", "fixture", "global"),
            )
            with patch.object(holographic, "atomic", wraps=holographic.atomic) as atoms:
                packet = client.bsc_sequence_recall("Cedar", limit=1)
            self.assertEqual(packet, expected)
            self.assertEqual(packet["observed_positions"], [1, 3, 4])
            self.assertEqual(packet["missing_interior_positions"], [2])
            self.assertEqual(
                len(self.episode_calls(atoms)),
                1,
                "cached sequence repeats the identical episode SHAKE expansion",
            )
            self.assertFalse(packet["complete_sequence"])
            self.assertFalse(packet["exhaustive"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(self.path.read_bytes(), before)

    def test_empty_and_wrong_case_do_not_expand_an_unbinding_key(self):
        for episode in ("Missing", "cedar"):
            with self.subTest(episode=episode):
                with patch.object(
                    holographic, "atomic", wraps=holographic.atomic
                ) as atoms:
                    packet = self.store.bsc_sequence_recall(episode)
                self.assertEqual(packet["results"], [])
                self.assertEqual(self.episode_calls(atoms), [])

    def test_request_local_key_does_not_cross_episodes_or_survive_forget(self):
        other = remember_verified(
            self.store, "Maple | step:2 | Verify restore", "fixture"
        )
        self.store.bsc_rebuild([other["id"]])
        for episode, positions in (
            ("Cedar", [1, 3, 4]),
            ("Maple", [2]),
            ("Cedar", [1, 3, 4]),
        ):
            with self.subTest(episode=episode):
                with patch.object(
                    holographic, "atomic", wraps=holographic.atomic
                ) as atoms:
                    packet = self.store.bsc_sequence_recall(episode)
                self.assertEqual(packet["observed_positions"], positions)
                self.assertEqual(len(self.episode_calls(atoms)), 1)
                self.assertEqual(
                    json.loads(self.episode_calls(atoms)[0].args[0])[2], episode
                )
                self.assertTrue(
                    all(r["bsc_value_similarity"] == 1.0 for r in packet["results"])
                )
        self.store.forget(other["id"])
        with patch.object(holographic, "atomic", wraps=holographic.atomic) as atoms:
            packet = self.store.bsc_sequence_recall("Maple")
        self.assertEqual(packet["results"], [])
        self.assertEqual(self.episode_calls(atoms), [])
