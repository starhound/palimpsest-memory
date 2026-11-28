"""Bounded necessary-prefix admission preserves exact configuration evidence."""

import unittest
from unittest.mock import patch

from tests import test_code_resolution_work as fixtures


class ConfigurationPrefixReuseTests(unittest.TestCase):
    setUp = fixtures.ResolutionWorkTests.setUp

    def test_public_index_skips_absent_dotted_literal_scans(self):
        (self.root / "config.json").write_text('{"version": "0.13.14", "value": "café"}')
        probes = []

        class ObservedText(str):
            def __contains__(self, literal):
                probes.append(literal)
                return super().__contains__(literal)

        with patch.object(
            self.index, "_safe_text",
            side_effect=lambda data: ObservedText(data.decode()),
        ):
            result = self.index.index_repository(str(self.root))
        self.assertGreater(result["files_indexed"], 0)
        with self.store.read_connection() as db:
            self.assertEqual(db.execute(
                "SELECT count(*) FROM code_edges WHERE kind='configuration'"
            ).fetchone()[0], 0)
        self.assertEqual(
            [literal for literal in probes if "." in literal and len(literal) >= 4],
            [],
            "an absent four-character dotted prefix cannot admit a literal",
        )

    def test_saturated_prefix_inventory_stops_and_keeps_exact_fallback(self):
        import re

        text = "".join("." + chr(0x400 + i) + "xy" for i in range(5000)) + ".leaf"
        real_finditer = re.finditer
        visits = []

        def counted(pattern, value, *args, **kwargs):
            for match in real_finditer(pattern, value, *args, **kwargs):
                visits.append(match.start())
                yield match

        with self.store.unit_of_work() as db:
            rid = db.execute("SELECT id FROM code_repositories").fetchone()[0]
            with patch.object(self.index, "_safe_text", return_value=text), patch(
                "palimpsest.code_index.re.finditer", side_effect=counted
            ):
                self.index._resolve_edges(db, rid)
            names = [row[0] for row in db.execute(
                "SELECT target_name FROM code_edges WHERE kind='configuration' ORDER BY id"
            )]
        self.assertEqual(names, ["leaf"] * 2)
        self.assertEqual(len(visits), 4097, "saturated inventory must stop allocating")

    def test_complete_edges_equal_original_policy_for_overlap_unicode_short_and_newline(self):
        with (self.root / "app.py").open("a") as stream:
            stream.write("\ndef x():\n    return 1\ndef café():\n    return 2\n")
        self.index.index_repository(str(self.root))
        cases = (
            "", "leaf First duplicate café", ".", "prefix.leafSuffix",
            "First.leaf", "prefix.First.leafSuffix", "app.leaf other.duplicate",
            "café.leaf\nnot.Second", "leaf\\u002eleaf", "..leaf",
            "...leaf", ".x", "end.x\n", ".café", "x.First.leaf",
            ".l\neaf .leaf", ".lea .duplicateSuffix", ".leaf .leaf",
            "".join("." + chr(0x400 + i) + "xy" for i in range(5000)) + ".leaf",
        )
        with self.store.unit_of_work() as db:
            rid = db.execute("SELECT id FROM code_repositories").fetchone()[0]
            by_name = {}
            for row in db.execute(
                "SELECT id,name,qualified_name FROM code_symbols WHERE repository_id=?", (rid,)
            ):
                by_name.setdefault(row["name"], []).append(row)
                by_name.setdefault(row["qualified_name"], []).append(row)
            for text in cases:
                with self.subTest(text_bytes=len(text.encode())):
                    expected = []
                    for q, candidates in by_name.items():
                        # Compare literal optimization only for unambiguous keys.
                        # Distinct definitions now deliberately abstain.
                        if len({row["id"] for row in candidates}) != 1:
                            continue
                        if "." not in q and not any("." + r["name"] in text for r in candidates):
                            continue
                        if q not in text and not any("." + r["name"] in text for r in candidates):
                            continue
                        expected.append((candidates[0]["name"], candidates[0]["id"], "resolved", 1.0, 1))
                    with patch.object(self.index, "_safe_text", return_value=text):
                        self.index._resolve_edges(db, rid)
                    actual = [tuple(row) for row in db.execute(
                        "SELECT target_name,resolved_symbol_id,resolution,precision,line "
                        "FROM code_edges WHERE kind='configuration' ORDER BY id"
                    )]
                    self.assertEqual(actual, expected)
