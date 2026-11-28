"""Request-local value encoding reuse must preserve source-authoritative packets."""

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


class AssociationValueReuseTests(unittest.TestCase):
    def test_authenticated_duplicate_sources_encode_each_value_once(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "memory.db"
            store = Store(path)
            Service(store)
            facts = [
                remember_verified(store, "Cedar | next action | " + value, "fixture")
                for value in ("Review backup", "Review backup", "Review restore")
            ]
            server = serve(
                path,
                "127.0.0.1",
                0,
                "synthetic-reuse-token",
                agent="reader",
                deployment="fixture",
                workspace="global",
            )
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                client = RemoteClient(
                    f"http://127.0.0.1:{server.server_port}",
                    "synthetic-reuse-token",
                    Identity("reader", "fixture", "global"),
                )
                reference = client.bsc_association_recall("Cedar", "next action")
                before = Path(path).read_bytes()
                with patch.object(
                    bsc_association, "_atom", wraps=bsc_association._atom
                ) as atom:
                    packet = client.bsc_association_recall("Cedar", "next action")
                self.assertEqual(packet, reference)
                self.assertEqual(
                    {r["id"] for r in packet["results"]}, {r["id"] for r in facts}
                )
                self.assertEqual(packet["observed_result_count"], 3)
                self.assertEqual(packet["observed_value_count"], 2)
                self.assertEqual(packet["value_ambiguity"], "observed_multiple")
                for row in packet["results"]:
                    self.assertEqual(row["citation"]["fact_id"], row["id"])
                    self.assertEqual(row["bsc_value_similarity"], 1.0)
                calls = [
                    call.args for call in atom.call_args_list if call.args[0] == "value"
                ]
                self.assertEqual(len(calls), 2, calls)
                self.assertEqual(
                    {value for _, value in calls}, {"Review backup", "Review restore"}
                )
                self.assertEqual(Path(path).read_bytes(), before)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(5)
            self.assertFalse(thread.is_alive())

    def test_mixed_projections_and_new_requests_do_not_share_cached_authority(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "memory.db"
            store = Store(path)
            Service(store)
            facts = [
                remember_verified(store, "Cedar | next action | " + value, "fixture")
                for value in (
                    "Review backup",
                    "Review backup",
                    "Review backup",
                    "Review restore",
                )
            ]
            reference = store.bsc_association_recall("Cedar", "next action")
            for cached, expected in (([facts[0]], 2), (facts, 0), ([], 2)):
                if cached:
                    store.bsc_rebuild([r["id"] for r in cached])
                else:
                    # A real source mutation invalidates the rebuilt rows.
                    for row in facts:
                        Service(store).research.set_retention(
                            row["id"], "2099-01-01T00:00:00Z"
                        )
                    reference = store.bsc_association_recall("Cedar", "next action")
                for _ in range(2):
                    with patch.object(
                        bsc_association, "_atom", wraps=bsc_association._atom
                    ) as atom:
                        packet = store.bsc_association_recall("Cedar", "next action")
                    self.assertEqual(packet, reference)
                    self.assertEqual(
                        sum(c.args[0] == "value" for c in atom.call_args_list), expected
                    )
            before = path.read_bytes()
            fresh = Store(path, read_only=True, initialize=False)
            self.assertEqual(
                fresh.bsc_association_recall("Cedar", "next action"), reference
            )
            self.assertEqual(path.read_bytes(), before)

    def test_case_sensitive_values_remain_distinct_and_late_forget_readmits(self):
        from palimpsest import holographic

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "memory.db"
            store = Store(path)
            Service(store)
            facts = [
                remember_verified(store, "Cedar | next action | " + value, "fixture")
                for value in ("Review backup", "Review backup", "review backup")
            ]
            before = store.bsc_association_recall("Cedar", "next action")
            self.assertEqual(before["observed_value_count"], 2)
            original = holographic.similarity
            changed = False

            def forget_once(*args):
                nonlocal changed
                if not changed:
                    changed = True
                    store.forget(facts[0]["id"])
                return original(*args)

            with patch.object(holographic, "similarity", side_effect=forget_once):
                after = store.bsc_association_recall("Cedar", "next action")
            self.assertTrue(changed)
            self.assertEqual(
                {r["id"] for r in after["results"]}, {r["id"] for r in facts[1:]}
            )
            self.assertEqual(after["observed_result_count"], 2)
            self.assertEqual(after["observed_value_count"], 2)
            foreign = Store(path, namespace="foreign", initialize=False)
            self.assertEqual(
                foreign.bsc_association_recall("Cedar", "next action")["results"], []
            )

    def test_failed_encoding_is_not_retained_for_a_later_request(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / "memory.db")
            Service(store)
            for _ in range(2):
                remember_verified(
                    store, "Cedar | next action | Review backup", "fixture"
                )
            original = bsc_association._atom

            def refuse_value(role, value):
                if role == "value":
                    raise RuntimeError("synthetic atom refusal")
                return original(role, value)

            with patch.object(bsc_association, "_atom", side_effect=refuse_value):
                with self.assertRaisesRegex(RuntimeError, "synthetic atom refusal"):
                    store.bsc_association_recall("Cedar", "next action")
            with patch.object(bsc_association, "_atom", wraps=original) as atom:
                recovered = store.bsc_association_recall("Cedar", "next action")
            self.assertEqual(recovered["observed_result_count"], 2)
            self.assertEqual(sum(c.args[0] == "value" for c in atom.call_args_list), 1)
