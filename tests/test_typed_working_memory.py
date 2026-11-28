import tempfile
import unittest
from pathlib import Path

from palimpsest.store import Store
from palimpsest.service import Service
from tests.retention_fixtures import remember_verified

class TypedPreferenceWorkingMemoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "memory.sqlite3", namespace="n", workspace="w")
        self.service = Service(self.store)

    def tearDown(self):
        self.tmp.cleanup()

    def test_typed_preference_lifecycle_is_explicit(self):
        pref = remember_verified(self.store, "prefers concise reports", "user", memory_type="preference", preference_state="active")
        self.assertEqual(pref["memory_type"], "preference")
        self.assertEqual(pref["preference_state"], "active")
        updated = self.store.update_preference(pref["id"], "superseded")
        self.assertEqual(updated["preference_state"], "superseded")
        self.assertEqual(self.store.search("concise reports"), [])
        replacement = remember_verified(self.store, "prefers detailed reports", "user", memory_type="preference")
        self.assertEqual(replacement["preference_state"], "active")
        self.assertEqual(self.store.search("detailed reports")[0]["id"], replacement["id"])

    def test_working_memory_is_bounded_and_session_local(self):
        for i in range(3):
            self.service.dispatch("working_memory_add", {"session_id": "s1", "content": f"turn {i}", "limit": 2})
        got = self.service.dispatch("working_memory_get", {"session_id": "s1"})
        self.assertEqual([r["content"] for r in got["results"]], ["turn 1", "turn 2"])
        self.assertEqual(self.service.dispatch("working_memory_get", {"session_id": "s2"})["results"], [])
        self.service.dispatch("working_memory_clear", {"session_id": "s1"})
        self.assertEqual(self.service.dispatch("working_memory_get", {"session_id": "s1"})["results"], [])

if __name__ == "__main__":
    unittest.main()
