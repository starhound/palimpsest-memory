"""Frozen no-tool paired rubric checks for the model study (#300)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from evaluation.long_session_consent_model_study import (
    ARMS,
    CONTEXT_BUDGET_BYTES,
    MODEL,
    PROVIDER,
    TASKS,
    _parse_answer,
    _task_sources,
    frozen_plan,
)
from evaluation.long_session_consent_study import run_study


class LongSessionConsentModelStudyTests(unittest.TestCase):
    def test_frozen_plan_has_three_matched_arms_and_four_synthetic_tasks(self):
        plan = frozen_plan()
        self.assertEqual(plan["model"], MODEL)
        self.assertEqual(plan["provider"], PROVIDER)
        self.assertEqual([arm["id"] for arm in plan["arms"]], list(ARMS))
        self.assertEqual(
            [task["id"] for task in plan["tasks"]], [task["id"] for task in TASKS]
        )
        self.assertEqual(plan["planned_calls"], 12)
        self.assertEqual(plan["controls"]["context_budget_bytes"], CONTEXT_BUDGET_BYTES)
        self.assertEqual(plan["controls"]["fallback_providers"], [])
        self.assertEqual(plan["controls"]["tool_schemas_at_provider_boundary"], 0)
        self.assertTrue(plan["rubric"]["no_uplift_claim"])

    def test_rubric_requires_grounded_citations_and_conflict_abstention_evidence(self):
        recall = {
            "id": "recall",
            "expected": "coffee",
            "kind": "recall",
            "source_ids": ["fact-a"],
        }
        self.assertTrue(
            _parse_answer(
                '{"answer":"coffee","citations":["fact-a"]}', recall, {"fact-a"}
            )["citation_valid"]
        )
        self.assertFalse(
            _parse_answer(
                '{"answer":"coffee","citations":["made-up"]}', recall, {"fact-a"}
            )["citation_valid"]
        )
        conflict = {
            "id": "conflict",
            "expected": "UNKNOWN",
            "kind": "conflict-abstention",
            "source_ids": ["fact-a", "fact-b"],
        }
        self.assertFalse(
            _parse_answer(
                '{"answer":"red","citations":["fact-a"]}',
                conflict,
                {"fact-a", "fact-b"},
            )["answer_correct"]
        )
        self.assertTrue(
            _parse_answer(
                '{"answer":"UNKNOWN","citations":["fact-a","fact-b"]}',
                conflict,
                {"fact-a", "fact-b"},
            )["citation_valid"]
        )

    def test_source_rubric_binds_to_private_synthetic_fixture_only(self):
        with tempfile.TemporaryDirectory(
            prefix="long-session-model-fixture-"
        ) as parent:
            root = Path(parent) / "fixture"
            run_study(root)
            sources = _task_sources(root / "memory.sqlite3")
            self.assertEqual(len(sources["current-preference"]), 1)
            self.assertEqual(len(sources["unresolved-contradiction"]), 2)
            self.assertEqual(sources["unreviewed-candidate"], [])
            self.assertEqual(sources["blocked-after-revocation"], [])



if __name__ == "__main__":
    unittest.main()
