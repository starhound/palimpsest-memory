"""Public coding recall need not retain decoded tokens outside its query."""
import subprocess
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import weakref

from palimpsest import coding, coding_search
from palimpsest.service import Service
from tests import test_code_resolution_work as fixtures


class CodingTokenRetentionTests(unittest.TestCase):
    setUp = fixtures.ResolutionWorkTests.setUp

    def test_public_context_releases_unmatched_decoded_tokens_during_ranking(self):
        path = self.root / "orchard.py"
        source = "\n".join(
            f"def harvest_{i}():\n    return 'orchard fruit branch basket harvest apple_{i}'"
            for i in range(40))
        path.write_text(source)
        subprocess.run(["git", "-C", str(self.root), "add", "."], check=True)
        service = Service(self.store)
        service.dispatch("code_refresh", {"repository": str(self.root)})
        loads = coding_search.json.loads

        class ObservedToken(str):
            pass

        def exercise(query):
            wanted = coding_search.terms(query) | coding_search.identifiers(query)
            arguments = {"repository": str(self.root), "task": query, "max_bytes": 30000}
            with patch.object(coding.time, "perf_counter", return_value=0.0):
                expected = service.dispatch("code_task_context", arguments)
                self.assertEqual(expected["retrieval_status"], "supported")
                self.assertTrue(expected["evidence"])
                for _ in range(2):
                    refs = []
                    retained = []
                    decoded = []

                    def observed(value, *args, **kwargs):
                        retained.append(sum(ref() is not None for ref in refs))
                        result = loads(value, *args, **kwargs)
                        if isinstance(result, list):
                            result = [ObservedToken(token) for token in result]
                            refs.extend(weakref.ref(token) for token in result if token not in wanted)
                            decoded.append(len(result))
                        return result

                    with patch.object(coding_search, "json", SimpleNamespace(loads=observed)):
                        actual = service.dispatch("code_task_context", arguments)
                    self.assertEqual(actual, expected)
                    self.assertGreater(sum(decoded), 100)
                    self.assertGreater(len(refs), 100)
                    self.assertFalse(any(ref() is not None for ref in refs))
                    self.assertEqual(max(retained), 0,
                                     "retain only query matches, not decoded unrelated tokens")

        exercise("orchard harvest")
        exercise("harvest_17")
        path.write_text(source.replace("harvest", "gather"))
        service.dispatch("code_refresh", {"repository": str(self.root)})
        exercise("orchard gather")
        negative = service.dispatch("code_task_context", {
            "repository": str(self.root), "task": "glacier penguin", "max_bytes": 30000})
        self.assertFalse(negative["evidence"])
