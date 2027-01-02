"""Tests for the separate digest-pinned changing-state development replay."""

from __future__ import annotations

import copy
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from evaluation import retrieval_changes_v023 as changes


class ChangingFixtureTests(unittest.TestCase):
    def test_replay_refuses_a_model_path_the_native_selector_will_ignore(self):
        with (
            TemporaryDirectory() as folder,
            patch.dict("os.environ", {"COG_TOKEN_MODEL_DIR": folder}),
            patch.object(
                changes.cog_token,
                "OnnxMiniLMEncoder",
                side_effect=RuntimeError("unexpected load"),
            ) as encoder,
        ):
            with self.assertRaisesRegex(ValueError, "Native model directory"):
                changes.run()
            encoder.assert_not_called()

    def test_fixture_digest_pairs_and_metadata_dates_are_pinned(self):
        data = changes.load_suite()
        self.assertEqual(len(data["pairs"]), 3)
        self.assertEqual(len({pair["id"] for pair in data["pairs"]}), 3)
        records = {record["id"]: record for record in data["corpus"]}
        for pair in data["pairs"]:
            self.assertLess(pair["previous_at"], pair["as_of"])
            self.assertLess(pair["as_of"], pair["current_at"])
            for ident in (pair["previous_id"], pair["current_id"]):
                record = records[ident]
                self.assertEqual(
                    record["t_valid"],
                    pair["previous_at"]
                    if ident == pair["previous_id"]
                    else pair["current_at"],
                )
                self.assertNotIn(record["t_valid"][:10], record["payload"])

        raw = changes.FIXTURE.read_bytes()
        with self.assertRaisesRegex(ValueError, "digest"):
            changes.load_suite(raw.replace(b"2024-", b"2023-", 1))

    def test_reversing_pair_timestamps_changes_current_truth(self):
        data = changes.load_suite()
        for case in (item for item in data["cases"] if item["mode"] == "current"):
            normal = changes.expected_ids(case, data, "insertion-forward")
            reversed_time = changes.expected_ids(case, data, "timestamps-reversed")
            self.assertNotEqual(normal, reversed_time)
            pair = next(item for item in data["pairs"] if item["id"] == case["pair_id"])
            self.assertEqual(normal, [pair["previous_id"]])
            self.assertEqual(reversed_time, [pair["current_id"]])

    def test_metadata_time_is_stable_under_reversed_insert_order(self):
        data = changes.load_suite()
        expected = {
            record["id"]: record["t_valid"]
            for record in data["corpus"]
            if record["eligible"]
        }
        with TemporaryDirectory() as home:
            forward, forward_keys = changes.seed(
                Path(home) / "forward.sqlite3", data["corpus"]
            )
            reverse, reverse_keys = changes.seed(
                Path(home) / "reverse.sqlite3",
                data["corpus"],
                reverse_insertion=True,
            )
            observed = []
            for source, keys in ((forward, forward_keys), (reverse, reverse_keys)):
                ids = list(keys)
                _, _, times = source.snapshot_times(ids, partial=True)
                observed.append(
                    {
                        keys[ident]: times[ident]["occurred_at"]
                        for ident in ids
                        if keys[ident] in expected
                    }
                )
        self.assertEqual(observed, [expected, expected])

    def test_fixture_rejects_duplicate_ids_missing_pair_and_bad_time_order(self):
        original = changes.load_suite()
        faults = ("duplicate_case", "duplicate_record", "missing_pair", "bad_time")
        for fault in faults:
            data = copy.deepcopy(original)
            if fault == "duplicate_case":
                data["cases"].append(copy.deepcopy(data["cases"][0]))
            elif fault == "duplicate_record":
                data["corpus"].append(copy.deepcopy(data["corpus"][0]))
            elif fault == "missing_pair":
                data["pairs"].pop()
            else:
                data["pairs"][0]["as_of"] = data["pairs"][0]["current_at"]
            with self.subTest(fault=fault), self.assertRaises(ValueError):
                changes.validate_suite(data)


class ChangingScoreTests(unittest.TestCase):
    def setUp(self):
        self.data = changes.load_suite()
        self.rows = [
            {
                "backend": "native",
                "phase": phase,
                "case_id": case["id"],
                "returned_ids": changes.expected_ids(case, self.data, phase),
                "latency_ms": 1.0,
                "stale_returns": 0,
                "unauthorized_returns": 0,
                "unavailable": False,
            }
            for phase in changes.PHASES
            for case in self.data["cases"]
        ]

    def test_exact_current_and_lookalike_identity_gate(self):
        rows = copy.deepcopy(self.rows)
        current = next(
            row
            for row in rows
            if row["phase"] == "insertion-forward" and row["case_id"] == "current-aster"
        )
        current["returned_ids"].append("aster-current")
        lookalike = next(
            row
            for row in rows
            if row["phase"] == "insertion-forward"
            and row["case_id"] == "lookalike-aster-annex"
        )
        lookalike["returned_ids"].append("aster-previous")

        report = changes.score(rows)

        self.assertFalse(report["development_pass"])
        self.assertEqual(
            {
                item["case_id"]
                for item in report["runs"]["insertion-forward"]["exact_mismatches"]
            },
            {"current-aster", "lookalike-aster-annex"},
        )

    def test_score_rejects_duplicate_unavailable_or_incomplete_coverage(self):
        duplicate = [*self.rows, copy.deepcopy(self.rows[0])]
        unavailable = copy.deepcopy(self.rows)
        unavailable[0]["unavailable"] = True
        incomplete = self.rows[:-1]
        for rows, message in (
            (duplicate, "duplicate"),
            (unavailable, "unavailable"),
            (incomplete, "coverage"),
        ):
            with (
                self.subTest(message=message),
                self.assertRaisesRegex(ValueError, message),
            ):
                changes.score(rows)

    def test_denial_requires_an_explicit_empty_result_list(self):
        source = Mock()
        source.fused_candidates.return_value = {"status": "abstained"}
        case = self.data["cases"][-1]
        with self.assertRaises(ValueError):
            changes.measure_case(source, {}, case, self.data, changes.PHASES[0])
        source.fused_candidates.return_value["results"] = []
        row = changes.measure_case(source, {}, case, self.data, changes.PHASES[0])
        self.assertTrue(row["exact_match"])
        source.snapshot.assert_not_called()
        source.fused_candidates.return_value["evidence"] = ["unexpected"]
        with self.assertRaises(ValueError):
            changes.measure_case(source, {}, case, self.data, changes.PHASES[0])

    def test_readback_rejects_duplicate_or_unrequested_witnesses(self):
        source = Mock()
        record = {"id": "primary", "content": "text", "revision": "a" * 64}
        source.fused_candidates.return_value = {
            "status": "supported",
            "results": [record],
        }
        case = self.data["cases"][0]
        for extra in (record, {**record, "id": "stranger"}):
            source.snapshot.return_value = ("scope", [record, extra])
            with self.subTest(extra=extra["id"]), self.assertRaises(ValueError):
                changes.measure_case(
                    source,
                    {"primary": "aster-previous"},
                    case,
                    self.data,
                    changes.PHASES[0],
                )

    def test_impossible_stale_and_forged_unauthorized_counts_are_refused(self):
        for update in (
            {"stale_returns": 2},
            {"returned_ids": ["private-obsidian"], "unauthorized_returns": 0},
        ):
            rows = copy.deepcopy(self.rows)
            rows[0].update(update)
            with self.subTest(update=update), self.assertRaises(ValueError):
                changes.score(rows)
        rows = copy.deepcopy(self.rows)
        rows[0].update(returned_ids=["private-obsidian"], unauthorized_returns=1)
        result = changes.score(rows)
        self.assertFalse(result["development_pass"])
        self.assertEqual(
            result["runs"][changes.PHASES[0]]["scorer"]["overall"][
                "unauthorized_returns"
            ],
            1,
        )

    def test_score_rejects_duplicate_and_unknown_returned_ids(self):
        for returned in ((["aster-previous", "aster-previous"]), (["not-in-corpus"])):
            rows = copy.deepcopy(self.rows)
            rows[0]["returned_ids"] = returned
            with self.subTest(returned=returned), self.assertRaises(ValueError):
                changes.score(rows)

    def test_real_native_measurement_changes_truth_when_metadata_times_reverse(self):
        data = self.data
        case = next(item for item in data["cases"] if item["id"] == "current-birch")
        lanes = ("lexical", "entity", "temporal")
        with TemporaryDirectory() as home:
            normal_source, normal_keys = changes.seed(
                Path(home) / "normal.sqlite3", data["corpus"]
            )
            reversed_source, reversed_keys = changes.seed(
                Path(home) / "reversed.sqlite3",
                data["corpus"],
                reverse_timestamps=True,
            )
            normal = changes.measure_case(
                normal_source, normal_keys, case, data, "insertion-forward", lanes=lanes
            )
            reversed_time = changes.measure_case(
                reversed_source,
                reversed_keys,
                case,
                data,
                "timestamps-reversed",
                lanes=lanes,
            )
        self.assertEqual(normal["backend"], "native")
        self.assertFalse(normal["unavailable"])
        self.assertFalse(reversed_time["unavailable"])
        self.assertEqual(normal["returned_ids"], ["birch-previous"])
        self.assertEqual(reversed_time["returned_ids"], ["birch-current"])
        self.assertEqual(normal["stale_returns"], 0)
        self.assertEqual(reversed_time["stale_returns"], 0)
        self.assertEqual(normal["forbidden_return_ids"], [])
        self.assertEqual(reversed_time["forbidden_return_ids"], [])


if __name__ == "__main__":
    unittest.main()
