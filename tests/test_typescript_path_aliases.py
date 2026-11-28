"""Confined TypeScript path alias resolution from indexed config evidence."""

import hashlib
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from palimpsest.service import Service
from palimpsest.store import Store


class TypeScriptPathAliasTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.db = self.root / "memory.sqlite3"
        self.service = Service(Store(self.db, namespace="ts-alias", workspace="test"))

    def write(self, rel, text):
        path = self.repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def commit(self, message="fixture"):
        subprocess.run(["git", "-C", str(self.repo), "add", "."], check=True)
        subprocess.run(
            [
                "git", "-C", str(self.repo), "-c", "user.name=Fixture",
                "-c", "user.email=fixture@example.invalid", "commit", "-qm", message,
            ],
            check=True,
        )

    def initialize(self, *, config=None, extra=None):
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        self.write(
            "tsconfig.json",
            config or '{"compilerOptions":{"baseUrl":".","paths":{"@lib/*":["src/lib/*"]}}}',
        )
        self.write("src/main.ts", 'import {Thing} from "@lib/thing";\nexport {Thing};\n')
        self.write("src/lib/thing.ts", "export class Thing {}\n")
        for rel, text in (extra or {}).items():
            self.write(rel, text)
        self.commit()
        self.service.dispatch("code_index_repository", {"path": str(self.repo)})

    def _alias_edge(self):
        with self.service.store.read_connection() as db:
            row = db.execute(
                """SELECT e.resolution,e.resolved_symbol_id,f.hash,f.path,
                          t.kind target_kind,tf.path target_path
                   FROM code_edges e JOIN code_files f ON f.id=e.file_id
                   LEFT JOIN code_symbols t ON t.id=e.resolved_symbol_id
                   LEFT JOIN code_files tf ON tf.id=t.file_id
                   WHERE f.path='src/main.ts' AND e.target_name='@lib/thing'
                   ORDER BY e.line LIMIT 1"""
            ).fetchone()
            return dict(row) if row else None

    def test_resolves_unique_indexed_alias_and_persists_both_fingerprints(self):
        self.initialize()
        edge = self._alias_edge()
        self.assertEqual(edge["resolution"], "resolved")
        self.assertEqual(edge["target_kind"], "module")
        self.assertEqual(edge["target_path"], "src/lib/thing.ts")
        self.assertEqual(edge["hash"], hashlib.sha256((self.repo / "src/main.ts").read_bytes()).hexdigest())
        status = self.service.code_index.status(str(self.repo))
        receipt = status["typescript_path_aliases"]
        self.assertEqual(receipt["status"], "complete")
        self.assertEqual(receipt["resolver_version"], "typescript-path-aliases-v1")
        config = next(item for item in receipt["configs"] if item["path"] == "tsconfig.json")
        self.assertEqual(config["content_hash"], hashlib.sha256((self.repo / "tsconfig.json").read_bytes()).hexdigest())
        self.assertEqual(len(receipt["fingerprint"]), 64)

    def test_confined_relative_extends_inherits_alias_rules(self):
        self.initialize(
            config='{"extends":"./tsconfig.base.json"}',
            extra={
                "tsconfig.base.json": (
                    '{"compilerOptions":{"baseUrl":".","paths":'
                    '{"@lib/*":["src/lib/*"]}}}'
                )
            },
        )
        self.assertEqual(self._alias_edge()["target_path"], "src/lib/thing.ts")
        receipt = self.service.code_index.status(str(self.repo))["typescript_path_aliases"]
        self.assertEqual(receipt["status"], "complete")
        self.assertEqual(
            {item["path"] for item in receipt["configs"]},
            {"tsconfig.json", "tsconfig.base.json"},
        )

    def test_ambiguous_targets_remain_unresolved(self):
        self.initialize(
            config='{"compilerOptions":{"baseUrl":".","paths":{"@lib/*":["src/one/*","src/two/*"]}}}',
            extra={"src/one/thing.ts": "export class One {}\n",
                   "src/two/thing.ts": "export class Two {}\n"},
        )
        edge = self._alias_edge()
        self.assertEqual(edge["resolution"], "unresolved")
        self.assertIsNone(edge["resolved_symbol_id"])

    def test_unmatched_path_alias_does_not_fall_back_to_basename(self):
        self.initialize(
            config='{"compilerOptions":{"baseUrl":".","paths":{"@other/*":["src/lib/*"]}}}'
        )
        edge = self._alias_edge()
        self.assertEqual(edge["resolution"], "unresolved")
        self.assertIsNone(edge["resolved_symbol_id"])

    def test_extends_escape_is_refused_without_reading_outside_repository(self):
        outside = self.root / "outside.json"
        outside.write_text(
            '{"compilerOptions":{"baseUrl":".","paths":{"@lib/*":["src/lib/*"]}}}',
            encoding="utf-8",
        )
        self.initialize(config='{"extends":"../outside.json"}')
        original = self.service.code_index._read_source
        reads = []

        def observed(root, rel, **kwargs):
            reads.append((root, rel))
            return original(root, rel, **kwargs)

        with patch.object(self.service.code_index, "_read_source", side_effect=observed):
            result = self.service.dispatch("code_refresh", {"repository": str(self.repo)})
        self.assertEqual(result["revision"], self.service.code_index.status(str(self.repo))["repository"]["revision"])
        self.assertTrue(all(not Path(rel).is_absolute() and ".." not in Path(rel).parts for _, rel in reads))
        edge = self._alias_edge()
        self.assertEqual(edge["resolution"], "unresolved")
        receipt = self.service.code_index.status(str(self.repo))["typescript_path_aliases"]
        self.assertIn("extends_escape", receipt["errors"])

    def test_changed_tsconfig_invalidates_alias_resolution_and_receipt(self):
        self.initialize(extra={"src/other/thing.ts": "export class OtherThing {}\n"})
        first_edge = self._alias_edge()
        first_receipt = self.service.code_index.status(str(self.repo))["typescript_path_aliases"]
        self.assertEqual(first_edge["target_path"], "src/lib/thing.ts")
        self.write(
            "tsconfig.json",
            '{"compilerOptions":{"baseUrl":".","paths":{"@lib/*":["src/other/*"]}}}',
        )
        self.service.dispatch("code_refresh", {"repository": str(self.repo)})
        second_edge = self._alias_edge()
        second_receipt = self.service.code_index.status(str(self.repo))["typescript_path_aliases"]
        self.assertEqual(second_edge["target_path"], "src/other/thing.ts")
        self.assertNotEqual(first_receipt["fingerprint"], second_receipt["fingerprint"])
        self.assertNotEqual(
            first_receipt["configs"][0]["content_hash"],
            second_receipt["configs"][0]["content_hash"],
        )


if __name__ == "__main__":
    unittest.main()
