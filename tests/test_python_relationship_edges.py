"""Python decorator and inheritance edges remain static, cited evidence."""

import subprocess
import tempfile
import unittest
from pathlib import Path

from palimpsest.service import Service
from palimpsest.store import Store


class PythonRelationshipEdgesTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        (self.repo / "base.py").write_text(
            "class Base:\n    pass\n\ndef decorate(value):\n    return value\n",
            encoding="utf-8",
        )
        (self.repo / "models.py").write_text(
            "from base import Base as Alias\n"
            "from base import decorate as decorate_alias\n"
            "@decorate_alias\n"
            "class Outer:\n"
            "    class Child(Alias):\n"
            "        pass\n"
            "@choose_decorator()\n"
            "class Dynamic(missing_base()):\n"
            "    pass\n"
            "class Meta(metaclass=make_meta()):\n"
            "    pass\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "-C", str(self.repo), "add", "."], check=True)
        subprocess.run(
            [
                "git", "-C", str(self.repo), "-c", "user.name=Fixture",
                "-c", "user.email=fixture@example.invalid", "commit", "-qm", "fixture",
            ],
            check=True,
        )
        self.service = Service(
            Store(self.root / "memory.sqlite3", namespace="python-rel", workspace="test")
        )
        self.service.dispatch("code_index_repository", {"path": str(self.repo)})
        with self.service.store.read_connection() as db:
            rid = db.execute(
                "SELECT id FROM code_repositories WHERE path=?", (str(self.repo),)
            ).fetchone()[0]
            self.symbols = {
                row["qualified_name"]: row["id"]
                for row in db.execute(
                    "SELECT qualified_name,id FROM code_symbols WHERE repository_id=?",
                    (rid,),
                )
            }

    def outgoing(self, qualified_name, kind):
        return self.service.dispatch(
            "code_outgoing_dependencies",
            {
                "repository": str(self.repo),
                "symbol_id": self.symbols[qualified_name],
                "kinds": [kind],
                "depth": 1,
            },
        )

    def test_aliased_bases_decorators_nested_classes_and_dynamic_relations(self):
        base = self.outgoing("Outer.Child", "base")
        self.assertEqual(len(base["results"]), 1)
        self.assertEqual(base["results"][0]["kind"], "base")
        self.assertEqual(base["results"][0]["source"]["qualified_name"], "Outer.Child")
        self.assertEqual(base["results"][0]["source"]["kind"], "class")
        self.assertEqual(base["results"][0]["target"], "Base")
        self.assertEqual(base["results"][0]["target_kind"], "class")
        self.assertTrue(base["results"][0]["citation"]["content_hash"])

        decorator = self.outgoing("Outer", "decorator")
        self.assertEqual(len(decorator["results"]), 1)
        self.assertEqual(decorator["results"][0]["target"], "decorate")
        self.assertEqual(decorator["results"][0]["target_kind"], "function")

        dynamic_decorator = self.outgoing("Dynamic", "decorator")
        self.assertEqual(dynamic_decorator["results"], [])
        self.assertTrue(
            any(item["kind"] == "decorator_unresolved"
                for item in dynamic_decorator["unresolved_refs"])
        )
        dynamic_base = self.outgoing("Dynamic", "base")
        self.assertTrue(
            any(item["kind"] == "base_unresolved"
                for item in dynamic_base["unresolved_refs"])
        )
        metaclass = self.outgoing("Meta", "base")
        self.assertTrue(
            any(item["kind"] == "metaclass"
                for item in metaclass["unresolved_refs"])
        )
        self.assertIn("runtime behavior", " ".join(base["limitations"]))

    def test_stale_target_file_is_withheld_from_relationship_evidence(self):
        (self.repo / "base.py").write_text(
            "class ChangedBase:\n    pass\n\ndef decorate(value):\n    return value\n",
            encoding="utf-8",
        )
        result = self.outgoing("Outer.Child", "base")
        self.assertEqual(result["results"], [])
        self.assertEqual(result["stale_withheld"], 1)
        self.assertTrue(result["partial"])
        self.assertIn("stale_sources", result["partial_reasons"])


if __name__ == "__main__":
    unittest.main()
