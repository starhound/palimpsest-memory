"""Focused invariants for the optional public Native chain diagnostic."""

import hashlib
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from evaluation import native_chain_cost_v023 as cost


class NativeChainCostDiagnosticTests(unittest.TestCase):
    def test_coverage_rejects_missing_and_duplicated_cases(self):
        expected = ["multi_hop-1", "multi_hop-2"]

        with self.assertRaisesRegex(
            ValueError, "incomplete or duplicate case coverage"
        ):
            cost.validate_case_coverage(expected, [{"case_id": "multi_hop-1"}])

        with self.assertRaisesRegex(
            ValueError, "incomplete or duplicate case coverage"
        ):
            cost.validate_case_coverage(
                expected,
                [
                    {"case_id": "multi_hop-1"},
                    {"case_id": "multi_hop-1"},
                ],
            )

    def test_complete_chain_requires_the_exact_evidence_order(self):
        expected = ["cause", "remedy", "result"]

        self.assertTrue(cost.is_exact_chain(expected, expected))
        self.assertFalse(cost.is_exact_chain(expected, ["remedy", "cause", "result"]))
        self.assertFalse(cost.is_exact_chain(expected, ["cause", "remedy", "remedy"]))

    def test_reversed_set_is_relevant_and_complete_but_not_ordered(self):
        case = {"id": "public", "query": "why", "expected_ids": ["a", "b"]}
        result = {
            "status": "supported",
            "results": [
                {"id": i, "revision": "r", "candidate_sources": ["lexical"]}
                for i in ("B", "A")
            ],
        }
        with (
            patch.object(
                cost.development, "seed", return_value=(object(), {"A": "a", "B": "b"})
            ),
            patch.object(cost, "_invoke", return_value=result),
        ):
            row = cost._measure_case(Path("."), case, [], "complete_set")
        self.assertTrue(row["first_relevant_match"])
        self.assertTrue(row["complete_set_match"])
        self.assertFalse(row["complete_order_match"])

    def test_withdrawal_requires_the_witness_in_the_readback(self):
        class WrongRead:
            def snapshot_times(self, ids):
                return None

            def fused_candidates(self, *args, **kwargs):
                self.snapshot_times(["other"])
                return {"status": "abstained", "results": []}

        with (
            patch.object(
                cost.development, "seed", return_value=(WrongRead(), {"wanted": "a"})
            ),
            patch.object(cost.store, "Store") as writer,
        ):
            control = cost._withdrawal_control(
                Path("."), {"id": "control", "query": "why"}, [], "a"
            )
        writer.return_value.forget.assert_not_called()
        self.assertFalse(control["triggered"])
        self.assertFalse(control["withheld"])

    def test_runtime_root_cannot_be_an_ancestor_of_the_checkout(self):
        with self.assertRaisesRegex(RuntimeError, "root mismatch"):
            cost.bindings(cost.PROJECT_ROOT.parent)

    def test_empty_or_overfull_support_and_missing_witness_are_not_observations(self):
        witness = {"id": "a", "revision": "v1", "candidate_sources": ["lexical"]}
        for records in (
            [],
            [witness] * 6,
            [dict(witness, revision=None)],
            [dict(witness, candidate_sources=[])],
        ):
            with self.subTest(records=records), self.assertRaises(RuntimeError):
                cost._normalize(
                    {"status": "supported", "results": records},
                    "complete_set",
                    {"a": "a"},
                )

    def test_cold_and_warm_decisions_must_match(self):
        decision = {"status": "supported", "labels": ["cause", "remedy"]}
        cost.require_same_decision(decision, dict(decision))

        with self.assertRaisesRegex(RuntimeError, "cold/warm decisions changed"):
            cost.require_same_decision(decision, {"status": "abstained", "labels": []})

    def test_broken_or_withdrawn_chain_is_only_withheld_when_empty(self):
        self.assertTrue(cost.is_withheld({"status": "abstained", "results": []}))
        self.assertFalse(cost.is_withheld({"status": "unavailable"}))
        self.assertFalse(
            cost.is_withheld(
                {"status": "supported", "results": [{"id": "synthetic-id"}]}
            )
        )

    def test_cli_keeps_measurements_when_a_control_raises(self):
        cases = [
            case
            for case in cost.development.load_suite()["cases"]
            if case["class"] == "multi_hop"
        ]
        broken = [
            {"case_id": case["id"], "missing_label": label, "withheld": True}
            for case in cases
            for label in case["expected_ids"]
        ]
        withdrawals = [
            {
                "case_id": case["id"],
                "withdrawn_label": case["expected_ids"][len(case["expected_ids"]) // 2],
                "triggered": True,
                "withheld": True,
            }
            for case in cases
        ]
        for failed in ("broken_chains", "withdrawals"):
            expected = {
                "broken_chains": broken.copy(),
                "withdrawals": withdrawals.copy(),
            }
            injected = {key: rows.copy() for key, rows in expected.items()}
            injected[failed][0] = RuntimeError("private control error")
            expected[failed][0] = dict(
                expected[failed][0], withheld=False, error="control_unavailable"
            )
            if failed == "withdrawals":
                expected[failed][0]["triggered"] = False
            output = io.StringIO()
            with (
                self.subTest(failed=failed),
                patch.object(cost, "model_bindings", return_value={}),
                patch.object(cost.development, "seed", return_value=(None, {})),
                patch.object(
                    cost,
                    "_invoke",
                    return_value={"refs": [], "results": [], "status": "abstained"},
                ),
                patch.object(
                    cost, "_broken_chain_control", side_effect=injected["broken_chains"]
                ),
                patch.object(
                    cost, "_withdrawal_control", side_effect=injected["withdrawals"]
                ),
                redirect_stdout(output),
            ):
                self.assertEqual(cost.main([]), 2)
                self.assertNotIn("private control error", output.getvalue())
                report = json.loads(output.getvalue())
                self.assertCountEqual(
                    [(row["case_id"], row["route"]) for row in report["rows"]],
                    [(case["id"], route) for case in cases for route in cost.ROUTES],
                )
                self.assertEqual(report["aggregate"], cost.summarize(report["rows"]))
                controls = report["safety_controls"]
                for key, rows in expected.items():
                    self.assertEqual(controls[key], rows)
                self.assertEqual(controls["broken_chain_cases"], len(broken))
                self.assertEqual(
                    controls["mid_query_withdrawal_cases"], len(withdrawals)
                )
                self.assertEqual(
                    controls["broken_chain_withheld"],
                    len(broken) - (failed == "broken_chains"),
                )
                confirmed = len(withdrawals) - (failed == "withdrawals")
                self.assertEqual(controls["mid_query_withdrawal_triggered"], confirmed)
                self.assertEqual(controls["mid_query_withdrawal_withheld"], confirmed)

    def test_summary_reports_case_record_counts_and_query_costs(self):
        rows = [
            {
                "route": "first_relevant",
                "expected_record_count": 2,
                "returned_record_count": 1,
                "first_relevant_match": True,
                "complete_set_match": False,
                "complete_order_match": False,
                "cold_ms": 4.0,
                "warm_ms": 2.0,
            },
            {
                "route": "complete_set",
                "expected_record_count": 2,
                "returned_record_count": 2,
                "first_relevant_match": True,
                "complete_set_match": True,
                "complete_order_match": True,
                "cold_ms": 10.0,
                "warm_ms": 8.0,
            },
        ]

        summary = cost.summarize(rows)

        self.assertEqual(summary["first_relevant"]["query_count"], 1)
        self.assertEqual(summary["first_relevant"]["expected_record_count"], 2)
        self.assertEqual(summary["first_relevant"]["returned_record_count"], 1)
        self.assertEqual(summary["first_relevant"]["cold_ms_mean"], 4.0)
        self.assertEqual(summary["complete_set"]["warm_ms_mean"], 8.0)
        self.assertEqual(summary["complete_set"]["complete_set_matches"], 1)
        self.assertEqual(summary["complete_set"]["complete_order_matches"], 1)

    def test_bindings_hash_actual_imported_files_without_serializing_paths(self):
        bindings = cost.bindings()

        self.assertEqual(
            set(bindings["runtime_imports_sha256"]),
            {"cognition", "fused_relations", "fused_structured", "store", "cog_token"},
        )
        self.assertEqual(len(bindings["runner_sha256"]), 64)
        self.assertEqual(len(bindings["fixture_sha256"]), 64)
        self.assertEqual(len(bindings["runtime_tree_sha256"]), 64)
        self.assertGreater(bindings["runtime_tree_file_count"], 0)
        self.assertTrue(
            all(
                len(value) == 64
                for value in bindings["runtime_imports_sha256"].values()
            )
        )
        self.assertEqual(
            set(bindings),
            {
                "runtime_import_origin",
                "runtime_imports_sha256",
                "runtime_tree_sha256",
                "runtime_tree_file_count",
                "support_imports_sha256",
                "runner_sha256",
                "fixture_sha256",
            },
        )
        self.assertEqual(bindings["runtime_import_origin"], "checkout")

    def test_model_inputs_must_match_the_imported_encoder_pins(self):
        with tempfile.TemporaryDirectory() as directory:
            model = Path(directory) / "model.onnx"
            tokenizer = Path(directory) / "tokenizer.json"
            model.write_bytes(b"synthetic pinned model")
            tokenizer.write_bytes(b"synthetic pinned tokenizer")
            model_hash = hashlib.sha256(model.read_bytes()).hexdigest()
            tokenizer_hash = hashlib.sha256(tokenizer.read_bytes()).hexdigest()
            with (
                patch.object(
                    cost.cog_token, "default_model_dir", return_value=directory
                ),
                patch.object(cost.cog_token, "MINILM_MODEL_SHA256", model_hash),
                patch.object(cost.cog_token, "MINILM_TOKENIZER_SHA256", tokenizer_hash),
            ):
                self.assertEqual(
                    cost.model_bindings(),
                    {"model.onnx": model_hash, "tokenizer.json": tokenizer_hash},
                )
            with (
                patch.object(
                    cost.cog_token, "default_model_dir", return_value=directory
                ),
                patch.object(cost.cog_token, "MINILM_MODEL_SHA256", "0" * 64),
                patch.object(cost.cog_token, "MINILM_TOKENIZER_SHA256", tokenizer_hash),
                self.assertRaisesRegex(
                    RuntimeError, "differ from imported encoder pins"
                ),
            ):
                cost.model_bindings()


if __name__ == "__main__":
    unittest.main()
