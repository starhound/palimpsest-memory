"""Lexical document refresh derives each admitted path once per snapshot."""
from collections import Counter
import subprocess
import unittest
from unittest.mock import patch

from palimpsest import coding_search
from palimpsest.service import Service
from tests import test_code_resolution_work as fixtures


class CodingPathTermsTests(unittest.TestCase):
    setUp = fixtures.ResolutionWorkTests.setUp

    def test_public_refresh_derives_each_file_path_once_with_equal_postings(self):
        rel = "sharedCamelPath.py"
        path = self.root / rel
        path.write_text("\n".join(f"def unique_{i}():\n    return {i}" for i in range(40)))
        subprocess.run(["git", "-C", str(self.root), "add", "."], check=True)
        service = Service(self.store)
        service.dispatch("code_refresh", {"repository": str(self.root)})
        def snapshot():
            with self.store.read_connection() as db:
                docs = [tuple(r) for r in db.execute(
                    "SELECT symbol_id,repository_id,names,path_terms,body_terms,identifiers "
                    "FROM code_context_documents ORDER BY symbol_id")]
                postings = [tuple(r) for r in db.execute(
                    "SELECT * FROM code_context_postings ORDER BY repository_id,symbol_id,term,field")]
                return docs, postings
        before = snapshot()
        self.assertTrue(any('shared' in row[3] and 'camel' in row[3] for row in before[0]))
        path.write_text(path.read_text() + "\n")
        calls = Counter()
        original = coding_search.terms
        def observed(text):
            calls[text] += 1
            return original(text)
        with patch.object(coding_search, "terms", side_effect=observed):
            service.dispatch("code_refresh", {"repository": str(self.root)})
        self.assertEqual(snapshot(), before)
        self.assertEqual(calls[rel], 1, "immutable path tokenized per symbol instead of per file")
        # A later admitted snapshot must derive the path again, not borrow a cache.
        path.write_text(path.read_text() + "\n")
        with patch.object(coding_search, "terms", side_effect=observed):
            service.dispatch("code_refresh", {"repository": str(self.root)})
        self.assertEqual(calls[rel], 2)
        self.assertEqual(snapshot(), before)
