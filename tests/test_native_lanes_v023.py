import unittest

from evaluation import native_lanes_v023 as lanes


class NativeLaneDiagnosticTests(unittest.TestCase):
    def test_plan_covers_default_full_single_and_leave_one_out_arms(self):
        plan = lanes.arm_plan()
        by_name = {arm["name"]: arm for arm in plan}
        expected = {
            "default",
            "full",
            "unavailable",
            "missing_encoder",
            *(f"single:{lane}" for lane in lanes.LANES),
            *(f"without:{lane}" for lane in lanes.LANES),
        }
        self.assertEqual(set(by_name), expected)
        self.assertTrue(all(arm["budget"] == plan[0]["budget"] for arm in plan))
        self.assertEqual(set(by_name["full"]["lanes"]), set(lanes.LANES))
        for lane in lanes.LANES:
            self.assertEqual(by_name[f"single:{lane}"]["lanes"], (lane,))
            self.assertEqual(
                set(by_name[f"without:{lane}"]["lanes"]),
                set(lanes.LANES) - {lane},
            )

    def test_case_score_separates_raw_supply_from_final_admission(self):
        case = {
            "id": "multi_hop-control",
            "class": "multi_hop",
            "answerable": True,
            "expected_ids": ["left", "right"],
        }
        corpus = {"left": True, "right": True, "noise": True, "private": False}

        row = lanes.score_case(
            case, ["left", "right", "noise", "private"], ["left", "noise"], corpus
        )

        self.assertTrue(row["raw_full_chain_supplied"])
        self.assertFalse(row["full_chain_success"])
        self.assertEqual(row["failure_stage"], "admission")
        self.assertEqual(row["raw_eligible_distractors"], 1)
        self.assertEqual(row["eligible_distractors"], 1)
        self.assertEqual(row["raw_ineligible_ids"], ["private"])

    def test_rank_truncation_is_separate_from_missing_raw_supply(self):
        case = {
            "id": "multi_hop-rank",
            "class": "multi_hop",
            "answerable": True,
            "expected_ids": ["left", "right"],
        }

        row = lanes.score_case(
            case,
            ["left", "right", "noise"],
            ["left"],
            {"left": True, "right": True, "noise": True},
            proposal_ids=["left", "noise"],
        )

        self.assertTrue(row["raw_full_chain_supplied"])
        self.assertFalse(row["raw_proposal_full_chain_supplied"])
        self.assertEqual(row["failure_stage"], "ranking")

    def test_unobserved_pool_is_not_reported_as_an_empty_measured_pool(self):
        case = {
            "id": "temporal-calendar-control",
            "class": "temporal",
            "answerable": True,
            "expected_ids": ["event"],
        }

        row = lanes.score_case(
            case,
            [],
            ["event"],
            {"event": True},
            candidate_pool_observed=False,
        )

        self.assertTrue(row["full_chain_success"])
        self.assertIsNone(row["failure_stage"])
        self.assertIsNone(row["raw_candidate_ids"])
        self.assertIsNone(row["raw_full_chain_supplied"])
        self.assertIsNone(row["raw_proposal_full_chain_supplied"])
        self.assertIsNone(row["raw_expected_count"])
        summary = lanes.summarize([row])["overall"]
        self.assertIsNone(summary["raw_full_chain_supply_rate"])
        self.assertIsNone(summary["raw_proposal_full_chain_supply_rate"])
        self.assertEqual(summary["raw_full_chain_supply_coverage"], 0.0)
        self.assertEqual(summary["raw_proposal_full_chain_supply_coverage"], 0.0)
        self.assertIsNone(summary["raw_full_chain_supplied"])
        self.assertIsNone(summary["raw_proposal_full_chain_supplied"])

    def test_supply_rates_use_all_answerable_attempts_and_report_coverage(self):
        measured = lanes.score_case(
            {
                "id": "measured",
                "class": "multi_hop",
                "answerable": True,
                "expected_ids": ["left", "right"],
            },
            ["left", "right"],
            ["left", "right"],
            {"left": True, "right": True},
            proposal_ids=["left", "right"],
        )
        unobserved = lanes.score_case(
            {
                "id": "unobserved",
                "class": "multi_hop",
                "answerable": True,
                "expected_ids": ["left", "right"],
            },
            [],
            [],
            {"left": True, "right": True},
            candidate_pool_observed=False,
        )

        summary = lanes.summarize([measured, unobserved])
        for group in (summary["overall"], summary["by_class"]["multi_hop"]):
            self.assertEqual(group["raw_full_chain_supply_rate"], 0.5)
            self.assertEqual(group["raw_proposal_full_chain_supply_rate"], 0.5)
            self.assertEqual(group["raw_observed_answerable_count"], 1)
            self.assertEqual(group["raw_full_chain_supply_coverage"], 0.5)
            self.assertEqual(group["raw_proposal_observed_answerable_count"], 1)
            self.assertEqual(group["raw_proposal_full_chain_supply_coverage"], 0.5)
            self.assertEqual(group["unobserved_candidate_pools"], 1)

    def test_default_observation_does_not_invent_proposals_or_timing(self):
        cases = [
            {
                "id": "default-hit",
                "class": "exact_identifier",
                "answerable": True,
                "expected_ids": ["answer_hit"],
                "query": "default hit",
            },
            {
                "id": "default-post-pool-miss",
                "class": "exact_identifier",
                "answerable": True,
                "expected_ids": ["answer_miss"],
                "query": "default miss",
            },
        ]
        decisions = {
            "default hit": {"status": "supported", "refs": [{"id": "answer_hit"}]},
            "default miss": {"status": "abstained", "refs": []},
        }

        class SyntheticSource:
            def __init__(self):
                self.pool = [{"id": "answer_hit"}, {"id": "answer_miss"}]

            def select(self, query, budget):
                return lanes.cognition._select_candidates(
                    query, budget, {}, {}, self.pool
                )

        def select_decision(query, budget, scope, filters, candidates, **kwargs):
            return decisions[query]

        source = SyntheticSource()
        with unittest.mock.patch.object(
            lanes.cognition, "_select_candidates", side_effect=select_decision
        ):
            rows = [
                lanes._case_observation(
                    source,
                    case,
                    {"name": "default", "kind": "default", "lanes": None},
                    {"answer_hit": True, "answer_miss": True},
                    {"answer_hit": "answer_hit", "answer_miss": "answer_miss"},
                )
                for case in cases
            ]

        hit, miss = rows
        self.assertEqual(hit["raw_candidate_ids"], ["answer_hit", "answer_miss"])
        self.assertEqual(hit["final_ids"], ["answer_hit"])
        self.assertEqual(miss["raw_candidate_ids"], ["answer_hit", "answer_miss"])
        self.assertEqual(miss["final_ids"], [])
        for row in rows:
            self.assertIsNone(row["raw_proposal_ids"])
            self.assertIsNone(row["raw_proposal_full_chain_supplied"])
            self.assertIsNone(row["raw_proposal_expected_count"])
            self.assertIsNone(row["raw_proposal_eligible_distractors"])
            self.assertIsNone(row["raw_proposal_ineligible_ids"])
            self.assertIsNone(row["raw_proposal_ms"])
        self.assertTrue(hit["full_chain_success"])
        self.assertEqual(miss["failure_stage"], "post_pool_unattributed")
        summary = lanes.summarize(rows)["overall"]
        self.assertIsNone(summary["raw_proposal_full_chain_supplied"])
        self.assertIsNone(summary["raw_proposal_full_chain_supply_rate"])
        self.assertIsNone(summary["raw_proposal_eligible_distractors"])
        self.assertIsNone(summary["raw_proposal_ineligible_returns"])
        self.assertIsNone(summary["raw_proposal_p95_ms"])
        self.assertIsNone(summary["raw_proposal_mean_ms"])
        self.assertIsNotNone(summary["final_admission_p95_ms"])
        self.assertEqual(summary["post_pool_unattributed_misses"], 1)
        self.assertEqual(summary["ranking_misses"], 0)
        self.assertEqual(summary["admission_misses"], 0)

    def test_final_unavailable_admission_does_not_count_as_a_hit(self):
        case = {
            "id": "multi_hop-missing-encoder",
            "class": "multi_hop",
            "answerable": True,
            "expected_ids": ["first", "second"],
        }

        row = lanes.score_case(
            case,
            ["first", "second", "extra"],
            [],
            {"first": True, "second": True, "extra": True},
            proposal_ids=["first", "second", "extra"],
            final_unavailable=True,
        )

        self.assertTrue(row["raw_full_chain_supplied"])
        self.assertFalse(row["full_chain_success"])
        self.assertEqual(row["failure_stage"], "unavailable")
        self.assertEqual(row["raw_eligible_distractors"], 1)
        self.assertIsNone(row["eligible_distractors"])

    def test_unavailable_final_payload_cannot_be_counted_as_a_hit(self):
        case = {
            "id": "exact-outage-with-payload",
            "class": "exact_identifier",
            "answerable": True,
            "expected_ids": ["answer"],
            "query": "find answer",
        }

        with self.assertRaisesRegex(ValueError, "unavailable final response"):
            lanes.score_case(
                case,
                ["answer"],
                ["answer"],
                {"answer": True},
                final_unavailable=True,
            )

    def test_final_unavailable_negative_is_not_a_correct_abstention(self):
        case = {
            "id": "negative-outage",
            "class": "negative_missing",
            "answerable": False,
            "expected_ids": [],
            "query": "missing thing",
        }

        row = lanes.score_case(
            case,
            [],
            [],
            {"noise": True},
            final_unavailable=True,
        )

        self.assertIsNone(row["correct_abstention"])
        summary = lanes.summarize(
            [
                {
                    **row,
                    "raw_proposal_ms": 1.0,
                    "final_admission_ms": 1.0,
                }
            ]
        )["overall"]
        self.assertEqual(summary["correct_abstentions"], 0)
        self.assertEqual(summary.get("final_unavailable"), 1)

    def test_raw_and_final_unavailability_remain_separate_metrics(self):
        class SyntheticSource:
            def __init__(self, responses):
                self.responses = iter(responses)

            def fused_candidates(self, *args, **kwargs):
                return next(self.responses)

        positive = {
            "id": "raw-outage",
            "class": "exact_identifier",
            "answerable": True,
            "expected_ids": ["answer"],
            "query": "find answer",
        }
        negative = {
            "id": "final-outage",
            "class": "negative_missing",
            "answerable": False,
            "expected_ids": [],
            "query": "missing thing",
        }
        arm = {
            "name": "synthetic-unavailable",
            "kind": "unavailable",
            "lanes": lanes.LANES,
        }
        corpus = {"answer": True, "noise": True}
        rows = [
            lanes._case_observation(
                SyntheticSource(
                    [
                        {"status": "unavailable"},
                        {"status": "abstained", "results": []},
                    ]
                ),
                positive,
                arm,
                corpus,
                {},
            ),
            lanes._case_observation(
                SyntheticSource(
                    [
                        [],
                        {"status": "unavailable"},
                    ]
                ),
                negative,
                arm,
                corpus,
                {},
            ),
        ]
        summary = lanes.summarize(rows)["overall"]

        self.assertTrue(rows[0].get("raw_unavailable"))
        self.assertFalse(rows[0].get("final_unavailable"))
        self.assertFalse(rows[1].get("raw_unavailable"))
        self.assertTrue(rows[1].get("final_unavailable"))
        self.assertEqual(summary.get("raw_unavailable"), 1)
        self.assertEqual(summary.get("final_unavailable"), 1)
        self.assertEqual(summary.get("unobserved_candidate_pools"), 2)
        self.assertIsNone(summary["raw_proposal_full_chain_supply_rate"])
        self.assertEqual(summary["correct_abstentions"], 0)

    def test_bindings_include_runner_and_candidate_source_digests(self):
        bound = lanes.bindings()

        self.assertEqual(
            bound["runner_sha256"], lanes.provenance.file_digest(lanes.__file__)
        )
        self.assertEqual(
            bound["engine_and_seed_sha256"], lanes.provenance.candidate_digest()
        )
        self.assertEqual(bound["fixture_sha256"], lanes.development.FIXTURE_SHA256)

    def test_bindings_reject_a_mid_run_source_change(self):
        verify = getattr(lanes, "_verify_bindings_unchanged", None)
        self.assertTrue(callable(verify))
        before = {"source_sha256": "before", "engine_and_seed_sha256": "stable"}
        with unittest.mock.patch.object(
            lanes,
            "bindings",
            return_value={"source_sha256": "after", "engine_and_seed_sha256": "stable"},
        ):
            with self.assertRaisesRegex(RuntimeError, "inputs changed during run"):
                verify(before)

    def test_class_summary_keeps_multi_hop_success_and_distractors_separate(self):
        cases = [
            {
                "id": "mh1",
                "class": "multi_hop",
                "answerable": True,
                "expected_ids": ["a", "b"],
            },
            {
                "id": "neg1",
                "class": "negative_missing",
                "answerable": False,
                "expected_ids": [],
            },
        ]
        rows = [
            lanes.score_case(
                cases[0], ["a", "b", "d"], ["a", "b"], {"a": True, "b": True, "d": True}
            ),
            lanes.score_case(cases[1], ["d"], ["d"], {"d": True}),
        ]

        summary = lanes.summarize(rows)

        self.assertEqual(summary["by_class"]["multi_hop"]["full_chain_successes"], 1)
        self.assertEqual(
            summary["by_class"]["multi_hop"]["raw_eligible_distractors"], 1
        )
        self.assertEqual(
            summary["by_class"]["negative_missing"]["negative_false_returns"], 1
        )
        self.assertEqual(
            summary["by_class"]["negative_missing"]["raw_eligible_distractors"], 1
        )
        self.assertEqual(summary["overall"]["query_count"], 2)


if __name__ == "__main__":
    unittest.main()
