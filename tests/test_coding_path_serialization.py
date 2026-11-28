"""Public refresh serializes immutable lexical path fields once per snapshot."""
from collections import Counter
import subprocess
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from palimpsest import coding_search
from palimpsest.service import Service
from tests import test_code_resolution_work as fixtures


class CodingPathSerializationTests(unittest.TestCase):
    setUp = fixtures.ResolutionWorkTests.setUp

    def test_public_refresh_serializes_path_once_with_equal_documents_and_postings(self):
        rel = "sharedCamelPath.py"
        path = self.root / rel
        path.write_text("\n".join(f"def unique_{i}():\n    return {i}" for i in range(40)))
        subprocess.run(["git", "-C", str(self.root), "add", "."], check=True)
        service = Service(self.store)
        service.dispatch("code_refresh", {"repository": str(self.root)})
        wanted = sorted(coding_search.terms(rel))
        calls = Counter()
        original = coding_search.json.dumps

        def observed(value, *args, **kwargs):
            if value == wanted:
                calls["path"] += 1
            return original(value, *args, **kwargs)

        def snapshot():
            with self.store.read_connection() as db:
                docs = [tuple(r) for r in db.execute(
                    "SELECT * FROM code_context_documents ORDER BY symbol_id")]
                postings = [tuple(r) for r in db.execute(
                    "SELECT * FROM code_context_postings ORDER BY repository_id,symbol_id,term,field")]
                return docs, postings

        before = snapshot()
        self.assertTrue(any(r[4] == original(wanted) for r in before[0]))
        # Rebuild only derived lexical documents. Identical source -> exact
        # fingerprint/document/posting equality, not a weakened partial comparison.
        with self.store.unit_of_work() as db:
            db.execute("DELETE FROM code_context_documents")
        with patch.object(coding_search, "json", SimpleNamespace(dumps=observed)):
            service.dispatch("code_refresh", {"repository": str(self.root)})
        self.assertEqual(snapshot(), before)
        self.assertEqual(calls["path"], 1, "immutable path serialized once per symbol instead of file")
        # A subsequent changed source snapshot must serialize afresh.
        path.write_text(path.read_text() + "\n")
        with patch.object(coding_search, "json", SimpleNamespace(dumps=observed)):
            service.dispatch("code_refresh", {"repository": str(self.root)})
        changed = snapshot()
        self.assertEqual(calls["path"], 2)
        self.assertEqual(changed[1], before[1])
        self.assertEqual([r[:2] + r[3:] for r in changed[0]], [r[:2] + r[3:] for r in before[0]])
        self.assertNotEqual(changed[0], before[0], "changed source hash must still change fingerprint")
        # An unchanged next refresh does not rewrite/serialize old rows.
        with patch.object(coding_search, "json", SimpleNamespace(dumps=observed)):
            service.dispatch("code_refresh", {"repository": str(self.root)})
        self.assertEqual(calls["path"], 2)
        self.assertEqual(snapshot(), changed)
