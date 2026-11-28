"""Bounded, indexed-snapshot incoming call traversal regression tests."""

import subprocess
import tempfile
import unittest
from pathlib import Path

from contracts.operations import REGISTRY, argument_schema
from palimpsest.service import Service
from palimpsest.store import Store


class IncomingCallsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        (self.repo / "target.py").write_text(
            "def target():\n    alpha()\n\ndef same_name():\n    return 1\n"
        )
        (self.repo / "alpha.py").write_text(
            "def alpha():\n    target()\n\ndef same_name():\n    return 2\n"
        )
        (self.repo / "caller.py").write_text("def caller():\n    alpha()\n")
        subprocess.run(["git", "-C", str(self.repo), "add", "."], check=True)
        subprocess.run(
            [
                "git",
                "-C",
                str(self.repo),
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.org",
                "commit",
                "-qm",
                "initial",
            ],
            check=True,
        )
        self.service = Service(
            Store(self.root / "index.db", namespace="n", workspace="w")
        )
        self.service.dispatch("code_index_repository", {"path": str(self.repo)})
        with self.service.store._connection() as db:
            self.target_id = db.execute(
                "SELECT id FROM code_symbols WHERE repository_id=(SELECT id FROM code_repositories WHERE path=?) AND qualified_name='target' AND kind='function'",
                (str(self.repo),),
            ).fetchone()[0]
            self.alpha_id = db.execute(
                "SELECT id FROM code_symbols WHERE repository_id=(SELECT id FROM code_repositories WHERE path=?) AND qualified_name='alpha' AND kind='function'",
                (str(self.repo),),
            ).fetchone()[0]
            self.same_ids = [
                row[0]
                for row in db.execute(
                    "SELECT id FROM code_symbols WHERE repository_id=(SELECT id FROM code_repositories WHERE path=?) AND name='same_name' ORDER BY id",
                    (str(self.repo),),
                )
            ]
        # Pin fixture edges to exact symbols so traversal tests the recorded
        # resolved-edge contract, including disambiguation of duplicate names.
        with self.service.store.transaction() as db:
            repo_id = db.execute(
                "SELECT id FROM code_repositories WHERE path=?", (str(self.repo),)
            ).fetchone()[0]
            db.execute(
                "UPDATE code_edges SET kind='call',resolution='resolved',resolved_symbol_id=? WHERE repository_id=? AND target_name='target' AND file_id=(SELECT id FROM code_files WHERE repository_id=? AND path='alpha.py')",
                (self.target_id, repo_id, repo_id),
            )
            db.execute(
                "UPDATE code_edges SET source_symbol_id=? WHERE repository_id=? AND target_name='target' AND file_id=(SELECT id FROM code_files WHERE repository_id=? AND path='alpha.py')",
                (self.alpha_id, repo_id, repo_id),
            )
            db.execute(
                "UPDATE code_edges SET kind='call',resolution='resolved',resolved_symbol_id=? WHERE repository_id=? AND target_name='alpha' AND file_id=(SELECT id FROM code_files WHERE repository_id=? AND path='target.py')",
                (self.alpha_id, repo_id, repo_id),
            )
            db.execute(
                "UPDATE code_edges SET source_symbol_id=? WHERE repository_id=? AND target_name='alpha' AND file_id=(SELECT id FROM code_files WHERE repository_id=? AND path='target.py')",
                (self.target_id, repo_id, repo_id),
            )
            db.execute(
                "UPDATE code_edges SET kind='call',resolution='resolved',resolved_symbol_id=? WHERE repository_id=? AND target_name='alpha' AND file_id=(SELECT id FROM code_files WHERE repository_id=? AND path='caller.py')",
                (self.alpha_id, repo_id, repo_id),
            )
            caller_id = db.execute(
                "SELECT id FROM code_symbols WHERE repository_id=? AND qualified_name='caller' AND kind='function'",
                (repo_id,),
            ).fetchone()[0]
            db.execute(
                "UPDATE code_edges SET source_symbol_id=? WHERE repository_id=? AND target_name='alpha' AND file_id=(SELECT id FROM code_files WHERE repository_id=? AND path='caller.py')",
                (caller_id, repo_id, repo_id),
            )

    def call(self, **args):
        return self.service.dispatch(
            "code_incoming_calls",
            {"repository": str(self.repo), "symbol_id": self.target_id, **args},
        )

    def test_cycle_is_bounded_and_citations_are_hash_checked(self):
        result = self.call(depth=5)
        self.assertEqual(result["version"], "code-incoming-calls-v1")
        self.assertEqual(result["target"]["symbol_id"], self.target_id)
        self.assertEqual([edge["depth"] for edge in result["results"]], [1, 2, 2])
        self.assertEqual(
            {edge["caller"] for edge in result["results"]},
            {"alpha", "caller", "target"},
        )
        self.assertTrue(
            all(edge["citation"]["content_hash"] for edge in result["results"])
        )
        self.assertFalse(result["partial"])

    def test_pages_are_deterministic_and_snapshot_bound(self):
        complete = self.call(depth=3, limit=1)
        self.assertIsNotNone(complete["next_offset"])
        second = self.call(
            depth=3,
            limit=1,
            offset=complete["next_offset"],
            snapshot=complete["snapshot_id"],
        )
        self.assertNotEqual(complete["results"][0], second["results"][0])
        (self.repo / "caller.py").write_text(
            "def caller():\n    alpha()\n    return 1\n"
        )
        self.service.dispatch("code_refresh", {"repository": str(self.repo)})
        with self.assertRaisesRegex(ValueError, "snapshot changed"):
            self.call(
                depth=3,
                offset=second["next_offset"] or 0,
                snapshot=complete["snapshot_id"],
            )

    def test_same_name_ids_are_scoped_and_unresolved_refs_are_separate(self):
        self.assertEqual(len(self.same_ids), 2)
        foreign_id = self.same_ids[0]
        with self.service.store.transaction() as db:
            repo_id = db.execute(
                "SELECT id FROM code_repositories WHERE path=?", (str(self.repo),)
            ).fetchone()[0]
            caller_file = db.execute(
                "SELECT id FROM code_files WHERE repository_id=? AND path='caller.py'",
                (repo_id,),
            ).fetchone()[0]
            db.execute(
                "INSERT INTO code_edges(repository_id,source_symbol_id,target_name,kind,file_id,line,resolution,precision) VALUES(?,?,?,?,?,?,?,?)",
                (
                    repo_id,
                    None,
                    "same_name",
                    "unresolved",
                    caller_file,
                    1,
                    "unresolved",
                    0.0,
                ),
            )
        result = self.call(depth=1)
        self.assertEqual(result["target"]["symbol_id"], self.target_id)
        self.assertTrue(result["unresolved_refs"])
        self.assertNotIn(
            "same_name", [edge["target_name"] for edge in result["results"]]
        )
        other = self.root / "other"
        other.mkdir()
        subprocess.run(["git", "init", "-q", str(other)], check=True)
        (other / "other.py").write_text("def other():\n    return None\n")
        subprocess.run(["git", "-C", str(other), "add", "."], check=True)
        subprocess.run(
            [
                "git",
                "-C",
                str(other),
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.org",
                "commit",
                "-qm",
                "other",
            ],
            check=True,
        )
        self.service.dispatch("code_index_repository", {"path": str(other)})
        with self.assertRaisesRegex(ValueError, "selected repository"):
            self.service.dispatch(
                "code_incoming_calls",
                {"repository": str(other), "symbol_id": foreign_id},
            )

    def test_duplicate_names_follow_the_exact_resolved_symbol_id(self):
        first_id, second_id = self.same_ids
        with self.service.store.transaction() as db:
            repo_id = db.execute(
                "SELECT id FROM code_repositories WHERE path=?", (str(self.repo),)
            ).fetchone()[0]
            alpha_file = db.execute(
                "SELECT id FROM code_files WHERE repository_id=? AND path='alpha.py'",
                (repo_id,),
            ).fetchone()[0]
            target_file = db.execute(
                "SELECT id FROM code_files WHERE repository_id=? AND path='target.py'",
                (repo_id,),
            ).fetchone()[0]
            db.executemany(
                "INSERT INTO code_edges(repository_id,source_symbol_id,target_name,kind,file_id,line,resolved_symbol_id,resolution,precision) VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    (
                        repo_id,
                        self.alpha_id,
                        "same_name",
                        "call",
                        alpha_file,
                        20,
                        first_id,
                        "resolved",
                        1.0,
                    ),
                    (
                        repo_id,
                        self.target_id,
                        "same_name",
                        "call",
                        target_file,
                        20,
                        second_id,
                        "resolved",
                        1.0,
                    ),
                ),
            )
        first = self.service.dispatch(
            "code_incoming_calls",
            {"repository": str(self.repo), "symbol_id": first_id, "depth": 1},
        )
        second = self.service.dispatch(
            "code_incoming_calls",
            {"repository": str(self.repo), "symbol_id": second_id, "depth": 1},
        )
        self.assertEqual(first["target"]["symbol_id"], first_id)
        self.assertEqual(second["target"]["symbol_id"], second_id)
        self.assertEqual(
            [row["citation"]["file_path"] for row in first["results"]], ["alpha.py"]
        )
        self.assertEqual(
            [row["citation"]["file_path"] for row in second["results"]], ["target.py"]
        )

    def test_stale_source_citations_are_withheld(self):
        (self.repo / "alpha.py").write_text("def alpha():\n    return 'changed'\n")
        result = self.call(depth=2)
        self.assertGreater(result["stale_withheld"], 0)
        self.assertFalse(
            any(
                edge["citation"]["file_path"] == "alpha.py"
                for edge in result["results"]
            )
        )

    def test_contract_is_explicit_and_bounds_arguments(self):
        self.assertEqual(
            REGISTRY["code_incoming_calls"].args,
            frozenset(
                {
                    "repository",
                    "symbol_id",
                    "snapshot",
                    "depth",
                    "limit",
                    "offset",
                    "max_bytes",
                }
            ),
        )
        self.assertEqual(argument_schema("code_incoming_calls", "depth")["maximum"], 5)
        with self.assertRaises(ValueError):
            self.call(depth=True)
        with self.assertRaises(ValueError):
            self.call(max_bytes=1000)
        with self.assertRaisesRegex(ValueError, "snapshot is required"):
            self.call(offset=1)
        bounded = self.call(depth=1, max_bytes=2000)
        self.assertLessEqual(len(__import__("json").dumps(bounded).encode()), 2000)

    def test_foreign_workspace_cannot_traverse_registered_repository(self):
        other = Service(
            Store(self.root / "index.db", namespace="n", workspace="foreign")
        )
        with self.assertRaisesRegex(ValueError, "explicitly indexed"):
            other.dispatch(
                "code_incoming_calls",
                {"repository": str(self.repo), "symbol_id": self.target_id},
            )

    def test_byte_budget_refuses_a_page_that_cannot_advance(self):
        with self.service.store.transaction() as db:
            db.execute(
                "UPDATE code_symbols SET qualified_name=? WHERE id=?",
                ("long_caller_" + "x" * 2500, self.alpha_id),
            )
        with self.assertRaisesRegex(ValueError, "one call edge exceeds max_bytes"):
            self.call(depth=1, limit=1, max_bytes=2000)
        result = self.call(depth=1, limit=1, max_bytes=8000)
        self.assertEqual(len(result["results"]), 1)
        self.assertEqual(result["results"][0]["caller_symbol_id"], self.alpha_id)

    def test_fan_in_cap_reports_partial_without_guessing_completion(self):
        with self.service.store.transaction() as db:
            repo_id = db.execute(
                "SELECT id FROM code_repositories WHERE path=?", (str(self.repo),)
            ).fetchone()[0]
            file_id = db.execute(
                "SELECT id FROM code_files WHERE repository_id=? AND path='caller.py'",
                (repo_id,),
            ).fetchone()[0]
            db.executemany(
                "INSERT INTO code_edges(repository_id,source_symbol_id,target_name,kind,file_id,line,resolved_symbol_id,resolution,precision) VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    (
                        repo_id,
                        None,
                        "target",
                        "call",
                        file_id,
                        line,
                        self.target_id,
                        "resolved",
                        1.0,
                    )
                    for line in range(100, 160)
                ),
            )
        result = self.call(depth=1, limit=30)
        self.assertTrue(result["partial"])
        self.assertTrue(result["truncated"])
        self.assertIn("fan_in_limit", result["partial_reasons"])
        self.assertEqual(len(result["results"]), 30)


if __name__ == "__main__":
    unittest.main()
