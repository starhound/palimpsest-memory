"""Public coding recall reuses admitted symbol metadata only within a request."""
from collections import Counter
import subprocess
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from palimpsest import coding, coding_search
from palimpsest.service import Service
from tests import test_code_resolution_work as fixtures


class CodingNameDecodeTests(unittest.TestCase):
    setUp = fixtures.ResolutionWorkTests.setUp

    def test_public_context_decodes_identical_name_metadata_once_per_request(self):
        path = self.root / "orchard.py"
        source = "\n".join(
            f"class Orchard_{i}:\n    def harvest(self):\n        return 'orchard harvest'"
            for i in range(30))
        path.write_text(source)
        subprocess.run(["git", "-C", str(self.root), "add", "."], check=True)
        service = Service(self.store)
        service.dispatch("code_refresh", {"repository": str(self.root)})
        loads = coding_search.json.loads

        def exercise(query, name):
            with self.store.unit_of_work() as db:
                rows = db.execute(
                    "SELECT d.names,d.identifiers FROM code_context_documents d JOIN code_symbols s "
                    "ON s.id=d.symbol_id JOIN code_files f ON f.id=s.file_id "
                    "WHERE f.path='orchard.py' AND s.name=?", (name,)).fetchall()
            pairs = Counter((r[0], r[1]) for r in rows)
            target, repeats = pairs.most_common(1)[0]
            self.assertEqual(repeats, 30)
            self.assertIn(name, loads(target[0]))
            calls = Counter()

            def counted(value, *args, **kwargs):
                if value in target:
                    calls[value] += 1
                return loads(value, *args, **kwargs)

            arguments = {"repository": str(self.root), "task": query, "max_bytes": 30000}
            with patch.object(coding.time, "perf_counter", return_value=0.0):
                expected = service.dispatch("code_task_context", arguments)
                self.assertEqual(expected["retrieval_status"], "supported")
                self.assertTrue(expected["evidence"])
                for _ in range(2):
                    calls.clear()
                    with patch.object(coding_search, "json", SimpleNamespace(loads=counted)):
                        actual = service.dispatch("code_task_context", arguments)
                    self.assertEqual(actual, expected)
                    # Names and normalized identifiers may have identical JSON bytes;
                    # each of the two independently typed fields is decoded once.
                    self.assertEqual(sum(calls.values()), 2,
                                     "decode each identical name field once, not per symbol")
            return target

        original = exercise("orchard harvest", "harvest")
        exercise("harvest", "harvest")
        path.write_text(source.replace("harvest", "gather"))
        service.dispatch("code_refresh", {"repository": str(self.root)})
        changed = exercise("orchard gather", "gather")
        self.assertNotEqual(changed, original)
        negative = service.dispatch("code_task_context", {
            "repository": str(self.root), "task": "glacier penguin", "max_bytes": 30000})
        self.assertFalse(negative["evidence"])
