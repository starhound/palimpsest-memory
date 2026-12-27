"""Release regression: durable memory and working-set continuity after reopen."""
import tempfile
import unittest
from pathlib import Path

from palimpsest import cognition as cognition
from palimpsest import cognition_lifecycle as lifecycle
from palimpsest.security import CredentialRegistry
from palimpsest.store import Store


class ReleaseCognitionContinuityTests(unittest.TestCase):
    def test_memory_and_exact_working_set_survive_fresh_runtime_reopen(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source_path = root / "memory.sqlite3"
            state_path = root / "working-sets.sqlite3"
            store = Store(source_path, "release-fixture", "workspace-a")
            first = store.remember("Synthetic copper orchid maintenance note.", "user")
            store.provenance_repair(first["id"], source_ref="release-continuity-fixture")
            token = CredentialRegistry(store).provision("release-test", "test", "workspace-a")["token"]
            state = lifecycle.State(lifecycle.open_private_db(state_path))
            engine = lifecycle.Engine(cognition.Native(store, token), lifecycle.SQLiteWorkingSets(state), state)
            bound = engine.bind("release-set", [first["id"]], confirm=True, request_id="bind-release-set")
            self.assertEqual(bound["status"], "bound")
            state.close()
            del engine, state, store

            reopened_store = Store(source_path, "release-fixture", "workspace-a")
            reopened_state = lifecycle.State(lifecycle.open_private_db(state_path))
            reopened_engine = lifecycle.Engine(
                cognition.Native(reopened_store, token),
                lifecycle.SQLiteWorkingSets(reopened_state), reopened_state,
            )
            self.addCleanup(reopened_state.close)
            self.assertEqual(reopened_store.inspect(first["id"])["content"],
                             "Synthetic copper orchid maintenance note.")
            output = reopened_engine.output("release-set")
            self.assertEqual(output["status"], "ok")
            self.assertEqual([item["id"] for item in output["items"]], [first["id"]])
            self.assertEqual(output["items"][0]["content"], "Synthetic copper orchid maintenance note.")
            self.assertEqual(reopened_engine.bind("release-set", [first["id"]], confirm=True,
                                                   request_id="bind-release-set"), bound)


if __name__ == "__main__":
    unittest.main()
