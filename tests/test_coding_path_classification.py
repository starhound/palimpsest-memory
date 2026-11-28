"""Public coding recall classifies each candidate path once per request."""
from collections import Counter
import subprocess
import unittest
from unittest.mock import patch

from palimpsest import coding, coding_search
from palimpsest.service import Service
from tests import test_code_resolution_work as fixtures


class CodingPathClassificationTests(unittest.TestCase):
    setUp = fixtures.ResolutionWorkTests.setUp

    def test_public_context_reuses_path_classification_without_changing_ranking(self):
        paths = ("orchard.py", "tests/test_orchard.py", "test_orchard.py", "contest/orchard.py")
        for name in paths:
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("\n".join(
                f"def harvest_{i}():\n    return 'orchard harvest'" for i in range(20)))
        subprocess.run(["git", "-C", str(self.root), "add", "."], check=True)
        service = Service(self.store)
        service.dispatch("code_refresh", {"repository": str(self.root)})
        search = coding_search.re.search
        pattern = r"(^|/)(test[^/]*|tests?)(/|\.|$)"
        calls = Counter()

        def counted(expression, text, *args, **kwargs):
            if expression == pattern:
                calls[text] += 1
            return search(expression, text, *args, **kwargs)

        for query in ("orchard harvest", "harvest_0", "ORCHARD harvest_1"):
            arguments = {"repository": str(self.root), "task": query, "max_bytes": 30000}
            with patch.object(coding.time, "perf_counter", return_value=0.0):
                expected = service.dispatch("code_task_context", arguments)
                self.assertEqual(expected["retrieval_status"], "supported")
                self.assertTrue(expected["evidence"])
                with patch.object(coding_search.re, "search", counted):
                    actual = service.dispatch("code_task_context", arguments)
                self.assertEqual(actual, expected)
                self.assertTrue(set(calls) >= set(paths))
                self.assertTrue(all(n == 1 for n in calls.values()),
                                f"classify each candidate file once, not per symbol: {calls}")
                calls.clear()
                with patch.object(coding_search.re, "search", counted):
                    self.assertEqual(service.dispatch("code_task_context", arguments), expected)
                self.assertTrue(calls, "new request must derive its own classification")
                self.assertTrue(all(n == 1 for n in calls.values()))
                calls.clear()
        with self.store.unit_of_work() as db:
            rid = db.execute("SELECT id FROM code_repositories").fetchone()[0]
        # Positive/negative path controls and exact-identifier exception retain scores.
        ordinary = coding_search.candidates(self.index, rid, "orchard harvest", maximum=1000)
        self.assertTrue(any(r["path"] == "contest/orchard.py" for r in ordinary))
        self.assertFalse(any(r["path"] in paths[1:3] for r in ordinary))
        exact = coding_search.candidates(self.index, rid, "harvest_0", maximum=1000)
        selected = [r for r in exact if r["name"] == "harvest_0"]
        self.assertEqual({r["path"] for r in selected}, set(paths))
        self.assertEqual(len({r["score"] for r in selected}), 1)
        negative = service.dispatch("code_task_context", {
            "repository": str(self.root), "task": "glacier penguin", "max_bytes": 30000})
        self.assertFalse(negative["evidence"])
