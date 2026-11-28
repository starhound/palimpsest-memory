"""A checksummed cache pair is not proof of the requested literal binding."""

import hashlib
import tempfile
import threading
import unittest
from pathlib import Path

from adapters.global_http import serve
from palimpsest.client import RemoteClient
from palimpsest.identity import Identity
from palimpsest.service import Service
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified


class BindingConsistencyTests(unittest.TestCase):
    def exercise(self, sequence):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "memory.db"
            store = Store(path)
            Service(store)
            contents = (
                ("Cedar | step:1 | Review backup", "Cedar | step:2 | Review backup")
                if sequence
                else ("Cedar | owner | Review backup", "Birch | owner | Review backup")
            )
            facts = [remember_verified(store, text, "fixture") for text in contents]
            store.bsc_rebuild([fact["id"] for fact in facts])
            server = serve(
                path,
                "127.0.0.1",
                0,
                "synthetic-binding-token",
                agent="reader",
                deployment="fixture",
                workspace="global",
            )
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                client = RemoteClient(
                    f"http://127.0.0.1:{server.server_port}",
                    "synthetic-binding-token",
                    Identity("reader", "fixture", "global"),
                )

                def recall():
                    return (
                        client.bsc_sequence_recall("Cedar")
                        if sequence
                        else client.bsc_association_recall("Cedar", "owner")
                    )

                reference = recall()
                self.assertTrue(reference["results"])
                table = "native_bsq_projection" if sequence else "native_bsa_projection"
                with store.transaction() as db:
                    donor = db.execute(
                        f"SELECT binding,value_vector,payload_sha256 FROM {table} WHERE fact_id=?",
                        (facts[1]["id"],),
                    ).fetchone()
                    self.assertEqual(
                        hashlib.sha256(donor[0] + donor[1]).hexdigest(), donor[2]
                    )
                    db.execute(
                        f"UPDATE {table} SET binding=?,value_vector=?,payload_sha256=? WHERE fact_id=?",
                        (*tuple(donor), facts[0]["id"]),
                    )
                before = path.read_bytes()
                packet = recall()
                self.assertEqual(packet, reference)
                self.assertEqual(
                    path.read_bytes(), before, "reads must not repair persisted data"
                )
                # A fresh read-only Store follows the same fallback and scope fences.
                fresh = Store(path, read_only=True, initialize=False)
                direct = (
                    fresh.bsc_sequence_recall("Cedar")
                    if sequence
                    else fresh.bsc_association_recall("Cedar", "owner")
                )
                self.assertEqual(
                    [r["bsc_value_similarity"] for r in direct["results"]],
                    [1.0] * len(direct["results"]),
                )
                self.assertEqual(
                    {r["citation"]["fact_id"] for r in packet["results"]},
                    {r["id"] for r in reference["results"]},
                )
                store.forget(facts[0]["id"])
                self.assertNotIn(facts[0]["id"], {r["id"] for r in recall()["results"]})
            finally:
                server.shutdown()
                server.server_close()
                thread.join(5)
            self.assertFalse(thread.is_alive())

    def test_authenticated_association_foreign_role_pair_falls_back(self):
        self.exercise(False)

    def test_authenticated_sequence_wrong_position_pair_falls_back(self):
        self.exercise(True)

    def test_inconsistent_cache_cannot_certify_failed_source_encoding(self):
        from unittest.mock import patch

        from palimpsest import bsc_association, bsc_sequence

        for sequence, module in ((False, bsc_association), (True, bsc_sequence)):
            with (
                self.subTest(sequence=sequence),
                tempfile.TemporaryDirectory() as directory,
            ):
                store = Store(Path(directory) / "memory.db")
                Service(store)
                fact = remember_verified(
                    store,
                    "Cedar | step:1 | Review" if sequence else "Cedar | owner | Review",
                    "fixture",
                )
                store.bsc_rebuild([fact["id"]])
                table = "native_bsq_projection" if sequence else "native_bsa_projection"
                with store.transaction() as db:
                    row = db.execute(
                        f"SELECT binding,value_vector FROM {table}"
                    ).fetchone()
                    # A one-bit binding defect with a recomputed storage checksum.
                    broken = (int.from_bytes(row[0], "big") ^ 1).to_bytes(
                        len(row[0]), "big"
                    )
                    db.execute(
                        f"UPDATE {table} SET binding=?,payload_sha256=?",
                        (broken, hashlib.sha256(broken + row[1]).hexdigest()),
                    )
                original = module._atom

                def refused(role, value, original=original):
                    if role == "value":
                        raise RuntimeError("synthetic source encoding refusal")
                    return original(role, value)

                with patch.object(module, "_atom", side_effect=refused):
                    with self.assertRaisesRegex(
                        RuntimeError, "synthetic source encoding refusal"
                    ):
                        if sequence:
                            store.bsc_sequence_recall("Cedar")
                        else:
                            store.bsc_association_recall("Cedar", "owner")
                packet = (
                    store.bsc_sequence_recall("Cedar")
                    if sequence
                    else store.bsc_association_recall("Cedar", "owner")
                )
                self.assertEqual(packet["results"][0]["bsc_value_similarity"], 1.0)
