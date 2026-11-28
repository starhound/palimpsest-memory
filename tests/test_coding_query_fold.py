"""Public coding recall folds the full query once per candidate snapshot."""
from collections import Counter
import subprocess
import unittest
from unittest.mock import patch

from palimpsest import coding, coding_search
from palimpsest.service import Service
from tests import test_code_resolution_work as fixtures


class CodingQueryFoldTests(unittest.TestCase):
    setUp = fixtures.ResolutionWorkTests.setUp

    def test_public_context_folds_query_once_with_equal_output_and_fresh_queries(self):
        path = self.root / "orchard.py"
        path.write_text("\n".join(
            f"def orchard_harvest_{i}():\n    return 'orchard harvest'"
            for i in range(80)))
        subprocess.run(["git", "-C", str(self.root), "add", "."], check=True)
        service = Service(self.store)
        service.dispatch("code_refresh", {"repository": str(self.root)})
        original = coding_search.candidates
        calls = Counter()

        class ObservedTask(str):
            def casefold(self):
                calls[str(self)] += 1
                return super().casefold()

        def observed(index, rid, task, maximum=300):
            return original(index, rid, ObservedTask(task), maximum=maximum)

        with patch.object(coding.time, "perf_counter", return_value=0.0):
            for query in ("orchard harvest",
                          "ORCHARD_HARVEST_0 orchard harvest Straße", "ORCHARD_HARVEST_79 orchard harvest Straße"):
                arguments = {"repository": str(self.root), "task": query, "max_bytes": 30000}
                expected = service.dispatch("code_task_context", arguments)
                self.assertEqual(expected["retrieval_status"], "supported")
                self.assertTrue(expected["evidence"])
                self.assertTrue(all(r["file_path"] == path.name for r in expected["evidence"]))
                calls.clear()
                with patch.object(coding_search, "candidates", observed):
                    actual = service.dispatch("code_task_context", arguments)
                self.assertEqual(actual, expected)
                if query.startswith("ORCHARD_HARVEST_"):
                    self.assertIn("qualified_symbol", actual["evidence"][0]["reasons"])
                else:
                    self.assertTrue(all("qualified_symbol" not in r["reasons"]
                                        for r in actual["evidence"]))
                self.assertEqual(calls[query], 1, "full query folded once per candidate")
                calls.clear()
                with patch.object(coding_search, "candidates", observed):
                    repeated = service.dispatch("code_task_context", arguments)
                self.assertEqual(repeated, expected)
                self.assertEqual(calls[query], 1, "a new request must fold its own query")
            # Preserve unrelated-query refusal rather than ranking invented support.
            negative = service.dispatch("code_task_context", {
                "repository": str(self.root), "task": "glacier penguin", "max_bytes": 30000})
            self.assertFalse(negative["evidence"])
