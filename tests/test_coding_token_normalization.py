"""Set-valued lexical tokens normalize repeated spellings once per call."""
import re
import subprocess
import unittest
from unittest.mock import patch

from palimpsest import coding_search
from palimpsest.service import Service
from tests import test_code_resolution_work as fixtures


class CodingTokenNormalizationTests(unittest.TestCase):
    setUp = fixtures.ResolutionWorkTests.setUp

    def test_public_refresh_normalizes_each_distinct_spelling_once(self):
        path = self.root / "repeated.py"
        path.write_text("def HTTPServer_getValue():\n" + "    repeatedValue = HTTPServer_getValue\n" * 40)
        subprocess.run(["git", "-C", str(self.root), "add", "."], check=True)
        service = Service(self.store)
        service.dispatch("code_refresh", {"repository": str(self.root)})
        def documents():
            with self.store.read_connection() as db:
                return [tuple(row) for row in db.execute(
                    "SELECT symbol_id,repository_id,names,path_terms,body_terms,identifiers "
                    "FROM code_context_documents ORDER BY symbol_id")]
        before = documents()
        self.assertTrue(any('httpserver' in row[4] and 'repeatedvalue' in row[4] for row in before))
        path.write_text(path.read_text() + "\n")
        real_terms, real_sub = coding_search.terms, re.sub
        counts = {"actual": 0, "allowed": 0}
        def observed_terms(text):
            counts["allowed"] += 2 * len(set(re.findall(r"[A-Za-z_][A-Za-z_0-9]*", text)))
            return real_terms(text)
        def observed_sub(pattern, replacement, text, *args, **kwargs):
            if pattern in (r"([a-z0-9])([A-Z])", r"([A-Z])([A-Z][a-z])"):
                counts["actual"] += 1
            return real_sub(pattern, replacement, text, *args, **kwargs)
        with patch.object(coding_search, "terms", side_effect=observed_terms), patch.object(coding_search.re, "sub", side_effect=observed_sub):
            service.dispatch("code_refresh", {"repository": str(self.root)})
        self.assertEqual(documents(), before)
        self.assertGreater(counts["allowed"], 0)
        self.assertLessEqual(counts["actual"], counts["allowed"], "repeated tokens normalized per occurrence")

    def test_original_lexical_policy_preserves_case_sensitive_splits_and_stop_words(self):
        def original(text):
            out = set()
            for token in re.findall(r"[A-Za-z_][A-Za-z_0-9]*", text):
                out.add(token.casefold())
                split = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", token)
                split = re.sub(r"([A-Z])([A-Z][a-z])", r"\1 \2", split)
                out.update(t.casefold() for t in re.split(r"[_\s]+", split) if t)
            return out - coding_search.STOP
        cases = ["", "HTTPServer HTTPServer httpserver", "fooBar foobar FOOBar", "__x2_Y __x2_Y", "the The CLASS def self return", "αβ 😀 camelCase éHTTPServer", "x\nX x\tx", "notReady readyNot NOT_ready"]
        for text in cases:
            with self.subTest(text=text):
                self.assertEqual(coding_search.terms(text), original(text))
