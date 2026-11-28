"""Issue 298: citations stay hash- and revision-grounded across Git moves."""

import importlib.util
import json
import unittest

from evaluation.code_rename_citation_accuracy import run_benchmark


@unittest.skipUnless(importlib.util.find_spec("mcp"), "optional MCP extra")
class CodeRenameCitationAccuracyTests(unittest.TestCase):
    def test_git_move_and_refactor_have_fresh_citations_or_withheld_stale_evidence(
        self,
    ):
        import asyncio

        report = asyncio.run(run_benchmark())
        self.assertEqual(
            report["benchmark_version"], "code-rename-citation-accuracy-v1"
        )
        self.assertEqual(report["dataset_version"], "code-rename-citation-history-v1")
        self.assertEqual(len(report["history_revisions"]), 3)
        self.assertEqual(
            report["summary"],
            {
                "fresh_surface_citations": 9,
                "fresh_correct_citations": 9,
                "file_correct": 9,
                "line_range_correct": 9,
                "symbol_correct": 9,
                "content_hash_correct": 9,
                "revision_correct": 9,
                "stale_surface_responses": 6,
                "stale_evidence_withheld": 6,
                "fresh_missing_recall": 0,
                "factual_correctness_claim": False,
            },
        )
        self.assertEqual(report["surfaces"], ["cli", "http", "mcp"])
        for snapshot in report["snapshots"]:
            scores = list(snapshot["surfaces"].values())
            self.assertEqual(len(scores), 3)
            if snapshot["state"] == "fresh":
                self.assertTrue(all(score["correct_citation"] for score in scores))
            else:
                self.assertTrue(
                    all(
                        score["freshness_revision_stale"]
                        and score["returned_evidence_count"] == 0
                        for score in scores
                    )
                )
