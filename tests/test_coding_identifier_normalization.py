"""Public coding recall normalizes repeated identifier spellings once per call."""
from collections import Counter
import subprocess
import unittest
from unittest.mock import patch

from palimpsest import coding, coding_search
from palimpsest.service import Service
from tests import test_code_resolution_work as fixtures


class CodingIdentifierNormalizationTests(unittest.TestCase):
    setUp = fixtures.ResolutionWorkTests.setUp

    def test_public_repeated_identifiers_preserve_complete_context(self):
        path = self.root / "orchard.py"
        path.write_text("\n".join(
            f"def orchard_harvest_{i}():\n    return 'orchard harvest'"
            for i in range(20)))
        subprocess.run(["git", "-C", str(self.root), "add", "."], check=True)
        service = Service(self.store)
        service.dispatch("code_refresh", {"repository": str(self.root)})
        original = coding_search.identifiers
        substitute = coding_search.re.sub
        for query in ("orchard_harvest_0 " * 120,
                      "ORCHARD_HARVEST_1 " * 80 + "THE the Straße",
                      "orchard_harvest_2 Orchard_Harvest_2 orchard_harvest_2"):
            calls = Counter()

            def counted(pattern, replacement, text, *args, **kwargs):
                if pattern == r"[^a-z0-9]":
                    calls[text] += 1
                return substitute(pattern, replacement, text, *args, **kwargs)

            def observed(text):
                if text == query:
                    with patch.object(coding_search.re, "sub", counted):
                        return original(text)
                return original(text)

            with patch.object(coding.time, "perf_counter", return_value=0.0):
                arguments = {"repository": str(self.root), "task": query, "max_bytes": 30000}
                expected = service.dispatch("code_task_context", arguments)
                self.assertEqual(expected["retrieval_status"], "supported")
                self.assertTrue(expected["evidence"])
                self.assertTrue(all(row["file_path"] == path.name for row in expected["evidence"]))
                with patch.object(coding_search, "identifiers", observed):
                    actual = service.dispatch("code_task_context", arguments)
                self.assertEqual(actual, expected)
                spellings = set(coding_search.re.findall(r"[A-Za-z_][A-Za-z_0-9]*", query))
                admitted = [s for s in spellings if s.casefold() not in coding_search.STOP]
                self.assertEqual(sum(calls.values()), len(admitted),
                                 "normalize each exact identifier spelling once, not each occurrence")
                calls.clear()
                with patch.object(coding_search, "identifiers", observed):
                    self.assertEqual(service.dispatch("code_task_context", arguments), expected)
                self.assertEqual(sum(calls.values()), len(admitted), "new request derives its own identifiers")
        for text in ("the THE def self", "HTTPServer http_server HTTPServer", "Straße naïve x_1 X_1"):
            reference = {substitute(r"[^a-z0-9]", "", token.casefold())
                         for token in coding_search.re.findall(r"[A-Za-z_][A-Za-z_0-9]*", text)
                         if token.casefold() not in coding_search.STOP}
            self.assertEqual(coding_search.identifiers(text), reference)
        negative = service.dispatch("code_task_context", {
            "repository": str(self.root), "task": "glacier penguin " * 80, "max_bytes": 30000})
        self.assertFalse(negative["evidence"])
