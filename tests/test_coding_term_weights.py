"""Public coding recall reuses exact term weights only within one request."""
from collections import Counter
import subprocess
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from palimpsest import coding, coding_search
from palimpsest.service import Service
from tests import test_code_resolution_work as fixtures


class CodingTermWeightsTests(unittest.TestCase):
    setUp = fixtures.ResolutionWorkTests.setUp

    def test_public_context_derives_each_term_weight_once_with_equal_output(self):
        path = self.root / "orchard.py"
        path.write_text("\n".join(
            f"def orchard_harvest_{i}():\n    return 'orchard harvest'"
            for i in range(80)))
        subprocess.run(["git", "-C", str(self.root), "add", "."], check=True)
        service = Service(self.store)
        service.dispatch("code_refresh", {"repository": str(self.root)})
        arguments = {"repository": str(self.root), "task": "orchard harvest", "max_bytes": 30000}
        calls = Counter()
        real_log = coding_search.math.log

        def observed(value):
            calls[value] += 1
            return real_log(value)

        with patch.object(coding.time, "perf_counter", return_value=0.0):
            expected = service.dispatch("code_task_context", arguments)
            self.assertEqual(expected["retrieval_status"], "supported")
            self.assertGreater(len(expected["evidence"]), 1)
            self.assertTrue(all(row["file_path"] == "orchard.py" for row in expected["evidence"]))
            with patch.object(coding_search, "math", SimpleNamespace(log=observed)):
                actual = service.dispatch("code_task_context", arguments)
            self.assertEqual(actual, expected)
            self.assertGreater(sum(calls.values()), 0, "positive scoring path must run")
            self.assertLessEqual(sum(calls.values()), 2, "identical term weights recomputed per candidate/field")
            first = calls.copy()
            calls.clear()
            with patch.object(coding_search, "math", SimpleNamespace(log=observed)):
                repeated = service.dispatch("code_task_context", arguments)
            self.assertEqual(repeated, expected)
            self.assertEqual(calls, first, "a new request must derive its own weights")
            # Corpus changes alter document frequencies; do not borrow old weights.
            (self.root / "unrelated.py").write_text("def unrelated():\n    return 1\n")
            subprocess.run(["git", "-C", str(self.root), "add", "."], check=True)
            service.dispatch("code_refresh", {"repository": str(self.root)})
            calls.clear()
            with patch.object(coding_search, "math", SimpleNamespace(log=observed)):
                refreshed = service.dispatch("code_task_context", arguments)
            self.assertEqual(refreshed["retrieval_status"], "supported")
            self.assertNotEqual(refreshed["evidence"][0]["score"], expected["evidence"][0]["score"])
            self.assertLessEqual(sum(calls.values()), 2)
            self.assertNotEqual(calls, first)
