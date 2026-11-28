"""Public coding context decodes identical path tokens once per request."""
from collections import Counter
import subprocess
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from palimpsest import coding, coding_search
from palimpsest.service import Service
from tests import test_code_resolution_work as fixtures


class CodingPathDecodeTests(unittest.TestCase):
    setUp = fixtures.ResolutionWorkTests.setUp

    def test_public_context_decodes_path_once_with_equal_output_and_fresh_requests(self):
        path = self.root / "orchardHarvest.py"
        path.write_text("\n".join(
            f"def unique_{i}():\n    return 'orchard harvest'" for i in range(80)))
        subprocess.run(["git", "-C", str(self.root), "add", "."], check=True)
        service = Service(self.store)
        service.dispatch("code_refresh", {"repository": str(self.root)})
        arguments = {"repository": str(self.root), "task": "orchard harvest", "max_bytes": 30000}
        original = coding_search.json.loads
        wanted = coding_search.json.dumps(sorted(coding_search.terms(path.name)))
        calls = Counter()

        def observed(value, *args, **kwargs):
            if value == wanted:
                calls[value] += 1
            return original(value, *args, **kwargs)

        with patch.object(coding.time, "perf_counter", return_value=0.0):
            expected = service.dispatch("code_task_context", arguments)
            self.assertEqual(expected["retrieval_status"], "supported")
            self.assertGreater(len(expected["evidence"]), 1)
            self.assertTrue(all(r["file_path"] == path.name for r in expected["evidence"]))
            proxy = SimpleNamespace(loads=observed)
            with patch.object(coding_search, "json", proxy):
                actual = service.dispatch("code_task_context", arguments)
            self.assertEqual(actual, expected)
            self.assertEqual(calls[wanted], 1, "identical path tokens decoded per candidate")
            calls.clear()
            with patch.object(coding_search, "json", proxy):
                repeated = service.dispatch("code_task_context", arguments)
            self.assertEqual(repeated, expected)
            self.assertEqual(calls[wanted], 1, "new request must decode its admitted snapshot")
            # Rename and refresh through the actual public lifecycle. The old
            # path must disappear and the new request decode current metadata.
            renamed = path.with_name("harvestOrchardFresh.py")
            path.rename(renamed)
            subprocess.run(["git", "-C", str(self.root), "add", "-A"], check=True)
            service.dispatch("code_refresh", {"repository": str(self.root)})
            wanted = coding_search.json.dumps(sorted(coding_search.terms(renamed.name)))
            refreshed_expected = service.dispatch("code_task_context", arguments)
            calls.clear()
            with patch.object(coding_search, "json", proxy):
                refreshed = service.dispatch("code_task_context", arguments)
            self.assertEqual(refreshed, refreshed_expected)
            self.assertEqual(refreshed["retrieval_status"], "supported")
            self.assertTrue(refreshed["evidence"])
            self.assertTrue(all(r["file_path"] == renamed.name for r in refreshed["evidence"]))
            self.assertEqual(calls[wanted], 1)
