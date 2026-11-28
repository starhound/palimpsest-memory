"""Necessary admission preserves configuration substring semantics."""

import unittest
from unittest.mock import patch

from tests import test_code_resolution_work as fixtures


class ConfigurationDotAdmissionTests(unittest.TestCase):
    setUp = fixtures.ResolutionWorkTests.setUp

    def test_dot_free_configuration_skips_symbol_literal_probes(self):
        text = '{"bare": "leaf duplicate First", "unicode": "café"}'
        (self.root / "config.json").write_text(text)
        probes = []

        class ObservedText(str):
            def __contains__(self, literal):
                probes.append(literal)
                return super().__contains__(literal)

        with patch.object(
            self.index,
            "_safe_text",
            side_effect=lambda data: ObservedText(data.decode()),
        ):
            result = self.index.index_repository(str(self.root))
        self.assertGreater(result["files_indexed"], 0)
        with self.store.read_connection() as db:
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM code_edges WHERE kind='configuration'"
                ).fetchone()[0],
                0,
            )
        self.assertEqual(
            [literal for literal in probes if literal != "."],
            [],
            "dot-free configuration cannot admit any symbol literal",
        )

    def test_complete_edges_match_original_literal_policy(self):
        cases = (
            "",
            "leaf First duplicate café",
            ".",
            "prefix.leafSuffix",
            "First.leaf",
            "prefix.First.leafSuffix",
            "app.leaf other.duplicate",
            "café.leaf\nnot.Second",
            "leaf\\u002eleaf",
        )
        with self.store.unit_of_work() as db:
            rid = db.execute("SELECT id FROM code_repositories").fetchone()[0]
            symbols = db.execute(
                "SELECT id,name,qualified_name FROM code_symbols WHERE repository_id=?",
                (rid,),
            ).fetchall()
            by_name = {}
            for row in symbols:
                by_name.setdefault(row["name"], []).append(row)
                by_name.setdefault(row["qualified_name"], []).append(row)
            for text in cases:
                with self.subTest(text=text):
                    expected = []
                    for q, candidates in by_name.items():
                        # Compare literal optimization only for unambiguous keys.
                        # Distinct definitions now deliberately abstain.
                        if len({row["id"] for row in candidates}) != 1:
                            continue
                        if "." not in q and not any(
                            "." + row["name"] in text for row in candidates
                        ):
                            continue
                        if q not in text and not any(
                            "." + row["name"] in text for row in candidates
                        ):
                            continue
                        expected.append(
                            (
                                candidates[0]["name"],
                                candidates[0]["id"],
                                "resolved",
                                1.0,
                                1,
                            )
                        )
                    with patch.object(self.index, "_safe_text", return_value=text):
                        self.index._resolve_edges(db, rid)
                    actual = [
                        tuple(row)
                        for row in db.execute(
                            "SELECT target_name,resolved_symbol_id,resolution,precision,line FROM code_edges WHERE kind='configuration' ORDER BY id"
                        )
                    ]
                    self.assertEqual(actual, expected)
