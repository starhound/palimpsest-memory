"""Repeated actions reuse derivation, never evidence authority."""

import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from adapters.global_http import serve
from palimpsest import bsc_sequence
from palimpsest.client import RemoteClient
from palimpsest.identity import Identity
from palimpsest.service import Service
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified


class SequenceValueReuseTests(unittest.TestCase):
    def test_authenticated_repeated_actions_encode_each_value_once(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "memory.db"
            store = Store(path)
            Service(store)
            facts = [
                remember_verified(
                    store, f"Cedar | step:{position} | {value}", "fixture"
                )
                for position, value in (
                    (1, "Review backup"),
                    (3, "Review backup"),
                    (3, "Review restore"),
                )
            ]
            server = serve(
                path,
                "127.0.0.1",
                0,
                "synthetic-sequence-token",
                agent="reader",
                deployment="fixture",
                workspace="global",
            )
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                client = RemoteClient(
                    f"http://127.0.0.1:{server.server_port}",
                    "synthetic-sequence-token",
                    Identity("reader", "fixture", "global"),
                )
                reference = client.bsc_sequence_recall("Cedar", limit=1)
                before = path.read_bytes()
                with patch.object(
                    bsc_sequence, "_atom", wraps=bsc_sequence._atom
                ) as atom:
                    packet = client.bsc_sequence_recall("Cedar", limit=1)
                self.assertEqual(packet, reference)
                self.assertEqual(packet["observed_result_count"], 3)
                self.assertEqual(packet["observed_positions"], [1, 3])
                self.assertEqual(packet["missing_interior_positions"], [2])
                self.assertEqual(packet["ambiguous_positions"], [3])
                self.assertEqual(
                    packet["results"][0]["citation"]["fact_id"], facts[0]["id"]
                )
                self.assertEqual(
                    sum(c.args[0] == "value" for c in atom.call_args_list), 2
                )
                self.assertEqual(
                    sum(c.args[0] == "episode" for c in atom.call_args_list), 1
                )
                self.assertEqual(path.read_bytes(), before)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(5)
            self.assertFalse(thread.is_alive())

    def test_mixed_projections_restart_and_request_local_case_sensitive_values(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "memory.db"
            store = Store(path)
            Service(store)
            facts = [
                remember_verified(store, f"Cedar | step:{p} | {v}", "fixture")
                for p, v in (
                    (1, "Review backup"),
                    (2, "Review backup"),
                    (3, "review backup"),
                )
            ]
            reference = store.bsc_sequence_recall("Cedar")
            for selected, expected in (([facts[0]], 2), (facts, 0)):
                store.bsc_rebuild([r["id"] for r in selected])
                for _ in range(2):
                    with patch.object(
                        bsc_sequence, "_atom", wraps=bsc_sequence._atom
                    ) as atom:
                        packet = store.bsc_sequence_recall("Cedar")
                    self.assertEqual(packet, reference)
                    self.assertEqual(
                        sum(c.args[0] == "value" for c in atom.call_args_list), expected
                    )
                    self.assertEqual(
                        sum(c.args[0] == "episode" for c in atom.call_args_list), 1
                    )
            before = path.read_bytes()
            fresh = Store(path, read_only=True, initialize=False)
            self.assertEqual(fresh.bsc_sequence_recall("Cedar"), reference)
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(
                Store(path, namespace="foreign", initialize=False).bsc_sequence_recall(
                    "Cedar"
                )["results"],
                [],
            )

    def test_late_forget_cannot_reuse_an_obsolete_source(self):
        from palimpsest import holographic

        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / "memory.db")
            Service(store)
            facts = [
                remember_verified(store, f"Cedar | step:{p} | Review backup", "fixture")
                for p in (1, 2)
            ]
            self.assertEqual(
                store.bsc_sequence_recall("Cedar")["observed_positions"], [1, 2]
            )
            original = holographic.unpermute
            changed = False

            def forget_once(*args):
                nonlocal changed
                if not changed:
                    changed = True
                    store.forget(facts[0]["id"])
                return original(*args)

            with patch.object(holographic, "unpermute", side_effect=forget_once):
                packet = store.bsc_sequence_recall("Cedar")
            self.assertTrue(changed)
            self.assertEqual([r["id"] for r in packet["results"]], [facts[1]["id"]])
            self.assertEqual(packet["observed_positions"], [2])

    def test_failed_value_encoding_is_not_cached_across_requests(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / "memory.db")
            Service(store)
            for p in (1, 2):
                remember_verified(store, f"Cedar | step:{p} | Review backup", "fixture")
            original = bsc_sequence._atom

            def fail(role, value):
                if role == "value":
                    raise RuntimeError("synthetic atom refusal")
                return original(role, value)

            with patch.object(bsc_sequence, "_atom", side_effect=fail):
                with self.assertRaisesRegex(RuntimeError, "synthetic atom refusal"):
                    store.bsc_sequence_recall("Cedar")
            with patch.object(bsc_sequence, "_atom", wraps=original) as atom:
                packet = store.bsc_sequence_recall("Cedar")
            self.assertEqual(packet["observed_result_count"], 2)
            self.assertEqual(sum(c.args[0] == "value" for c in atom.call_args_list), 1)
