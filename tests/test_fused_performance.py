import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from palimpsest.cognition import Native
from palimpsest.security import CredentialRegistry
from palimpsest.store import Store


class FusedCandidatesPerformanceTests(unittest.TestCase):
    def test_collect_batches_snapshot_rows_for_varied_length_corpus(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "store.db", "perf", "desk")
            token = CredentialRegistry(store).provision("owner", "test", "desk")["token"]
            expected = set()
            for index in range(48):
                filler = " ".join(f"detail{index}_{word}" for word in range(1 + index % 19))
                row = store.remember(
                    f"Juniper synthetic record {index} varied corpus {filler}", "user"
                )
                store.provenance_repair(row["id"], source_ref="synthetic-performance")
                expected.add(row["id"])
            native = Native(store, token)
            original = native._snapshot_rows
            calls = []

            def counted(db, backend, actor, ids, **kwargs):
                if kwargs.get("partial"):
                    calls.append(tuple(ids))
                return original(db, backend, actor, ids, **kwargs)

            with patch.object(native, "_snapshot_rows", side_effect=counted):
                results = native.fused_candidates("Juniper synthetic record", lanes=("lexical",))

            self.assertEqual(set(calls[0]), expected)
            self.assertTrue(all(len(batch) <= 128 for batch in calls))
            self.assertGreaterEqual(len(calls), 1)
            self.assertEqual(len(results), 5)

    def test_eligible_pool_above_cap_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "store.db", "perf", "desk")
            token = CredentialRegistry(store).provision("owner", "test", "desk")["token"]
            for index in range(129):
                row = store.remember(
                    f"Juniper capped synthetic record {index}", "user"
                )
                store.provenance_repair(row["id"], source_ref="synthetic-performance")
            native = Native(store, token)

            self.assertEqual(
                native.fused_candidates("Juniper capped synthetic", lanes=("lexical",)),
                {"status": "unavailable"},
            )

    def test_snapshot_time_budget_still_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "store.db", "perf", "desk")
            token = CredentialRegistry(store).provision("owner", "test", "desk")["token"]
            row = store.remember("Juniper deadline synthetic record", "user")
            store.provenance_repair(row["id"], source_ref="synthetic-performance")
            native = Native(store, token)

            with patch("palimpsest.cognition.monotonic", side_effect=(0.0, 1.0)):
                result = native.fused_candidates(
                    "Juniper deadline synthetic", lanes=("lexical",)
                )

            self.assertEqual(result, {"status": "unavailable"})


if __name__ == "__main__":
    unittest.main()
