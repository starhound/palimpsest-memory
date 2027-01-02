"""Replayable public development checks for ingestion-topic proposals."""

import unittest
from pathlib import Path
from unittest.mock import patch

from evaluation.ingestion_topics_v023 import (
    FIXTURE_SHA256,
    load_fixture,
    run_benchmark,
)
from palimpsest.domains.operations.service import Service
from palimpsest.store import Store


class IngestionTopicsBenchmarkTests(unittest.TestCase):
    def test_fixture_is_digest_bound_and_ids_are_exact(self):
        fixture = load_fixture()

        self.assertEqual(fixture.sha256, FIXTURE_SHA256)
        self.assertEqual(
            fixture.case_ids,
            (
                "cedar-telemetry-supported",
                "harbor-cross-project-comention",
                "ambiguous-two-projects",
                "near-name-luna-lunarix",
                "unsupported-short-control",
                "projectless-topic-control",
                "unsupported-no-project-control",
            ),
        )

    def test_replay_does_not_require_a_private_git_tree_or_git_executable(self):
        with patch.dict("os.environ", {"PATH": ""}):
            result = run_benchmark()
        self.assertIn(
            "palimpsest/domains/cognition/ingestion_topics.py",
            result["source"]["sha256"],
        )
        self.assertIn("derive_ingestion_topics", result["source"]["runtime_imports"])

    def test_missing_proposal_cannot_be_scored_as_an_abstention(self):
        dispatch = Service.dispatch_with_ingestion_topics

        def lose_proposal(service, *args, **kwargs):
            result, _ = dispatch(service, *args, **kwargs)
            return result, None

        with patch.object(Service, "dispatch_with_ingestion_topics", lose_proposal):
            with self.assertRaisesRegex(ValueError, "missing or invalid proposal"):
                run_benchmark()

    def test_replayed_or_swapped_proposal_does_not_receive_credit(self):
        dispatch = Service.dispatch_with_ingestion_topics
        captured = []

        def same_proposal(service, *args, **kwargs):
            result, proposal = dispatch(service, *args, **kwargs)
            captured.append(proposal)
            return result, captured[0]

        with patch.object(Service, "dispatch_with_ingestion_topics", same_proposal):
            with self.assertRaisesRegex(ValueError, "missing or invalid proposal"):
                run_benchmark()

    def test_an_accidental_recall_during_dispatch_invalidates_the_measurement(self):
        dispatch = Service.dispatch_with_ingestion_topics

        def lookup(service, *args, **kwargs):
            service.store.search("test")
            return dispatch(service, *args, **kwargs)

        with patch.object(Service, "dispatch_with_ingestion_topics", lookup):
            with self.assertRaisesRegex(ValueError, "recall"):
                run_benchmark()

    def test_mismatched_abstention_or_wrong_scope_is_not_an_answer(self):
        from dataclasses import replace

        dispatch = Service.dispatch_with_ingestion_topics
        for change in (
            {"workspace": "another-workspace"},
            {"abstention_reason": "forged"},
        ):

            def invalid(service, *args, change=change, **kwargs):
                accepted, proposal = dispatch(service, *args, **kwargs)
                if proposal.status == "abstained":
                    proposal = replace(proposal, **change)
                return accepted, proposal

            with (
                self.subTest(change=change),
                patch.object(Service, "dispatch_with_ingestion_topics", invalid),
            ):
                with self.assertRaisesRegex(ValueError, "missing or invalid proposal"):
                    run_benchmark()

    def test_actual_opt_in_dispatch_runs_once_per_case_before_recall(self):
        original = Service.dispatch_with_ingestion_topics
        dispatched = []

        def observe_dispatch(service, operation, args, principal=None):
            dispatched.append(operation)
            return original(service, operation, args, principal=principal)

        with (
            patch.object(Service, "dispatch_with_ingestion_topics", observe_dispatch),
            patch.object(Store, "search", side_effect=AssertionError("recall ran")),
            patch.object(
                Store,
                "search_hybrid",
                side_effect=AssertionError("hybrid recall ran"),
            ),
        ):
            report = run_benchmark()

        fixture = load_fixture()
        self.assertEqual(dispatched, ["remember"] * len(fixture.case_ids))
        self.assertEqual(report["execution"]["dispatch_calls"], len(fixture.case_ids))
        self.assertEqual(report["execution"]["recall_queries"], 0)
        self.assertEqual(
            report["counts"]["case_id_counts"], {ident: 1 for ident in fixture.case_ids}
        )
        self.assertEqual(len(report["per_record_cost_ms"]), len(fixture.case_ids))
        source_root = Path(__file__).resolve().parents[1]
        self.assertEqual(
            report["source"]["runtime_imports"]["Service"],
            str(source_root / "palimpsest/domains/operations/service.py"),
        )
        self.assertEqual(
            report["source"]["runtime_imports"]["Store"],
            str(source_root / "palimpsest/store.py"),
        )

    def test_metrics_separate_co_mentions_from_verified_relations_and_tag_baselines(
        self,
    ):
        report = run_benchmark()

        self.assertEqual(report["candidate"]["verified_relation_count"], 0)
        self.assertGreater(report["candidate"]["co_mention_count"], 0)
        self.assertIn("cross_project_comentions", report["candidate"])
        self.assertIn("project_misattributions", report["candidate"])
        self.assertEqual(
            report["baselines"]["synthetic_oracle_supplied_tags"]["kind"],
            "evaluation-only oracle; not a real tag API",
        )
        self.assertEqual(report["counts"]["case_count"], len(report["cases_by_id"]))
        self.assertEqual(report["candidate"]["topics"]["tp"], 19)
        self.assertEqual(report["candidate"]["topics"]["fp"], 1)
        self.assertEqual(report["candidate"]["topics"]["fn"], 0)
        self.assertEqual(report["candidate"]["projects"]["tp"], 3)
        self.assertEqual(report["candidate"]["projects"]["misattributions"], 0)
        self.assertEqual(report["candidate"]["cross_project_comentions"], 1)
        self.assertEqual(
            report["candidate"]["decision"]["supported_case_coverage"], 1.0
        )
        self.assertEqual(report["candidate"]["decision"]["abstention_precision"], 1.0)
        self.assertEqual(
            report["cases_by_id"]["near-name-luna-lunarix"]["predicted_topics"][-1],
            "lunarix",
        )


if __name__ == "__main__":
    unittest.main()
