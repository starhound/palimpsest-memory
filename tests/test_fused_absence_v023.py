"""Public Native controls: an inaccessible witness must look like an absent one."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from evaluation import retrieval_development_v023 as replay
from palimpsest import cognition, fused_relations
from palimpsest.domains.cognition.cog_token import OnnxMiniLMEncoder, default_model_dir
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified


class EmptyPredictionTests(unittest.TestCase):
    def test_an_always_empty_selector_cannot_pass_on_perfect_negatives(self):
        rows = [
            dict(
                backend=arm,
                phase=phase,
                case_id=case["id"],
                returned_ids=[],
                latency_ms=1,
                stale_returns=0,
                unavailable=False,
                discovery="missing",
            )
            for case in replay.load_suite()["cases"]
            for arm in replay.ARMS
            for phase in replay.PHASES
        ]
        verdict = replay.score(rows)
        self.assertFalse(verdict["development_pass"])
        for phases in verdict["runs"].values():
            for run in phases.values():
                self.assertFalse(run["passed"])
                self.assertEqual(run["overall"]["false_returns_on_negatives"], 0)
                self.assertEqual(run["overall"]["recall_at_5"], 0)


@unittest.skipUnless(
    (Path(default_model_dir()) / "model.onnx").is_file(), "requires pinned encoder"
)
class NativeAbsenceTests(unittest.TestCase):
    def test_cause_and_its_remedy_are_one_answer_not_two_independent_requests(self):
        query = "Why was the Atlas rollout paused and what restored it?"
        with tempfile.TemporaryDirectory() as home:
            database = Path(home) / "compound.db"
            source, _ = replay.seed(database, [])
            model = Path(default_model_dir()).resolve()
            source._fused_dense_encoder = OnnxMiniLMEncoder(str(model))
            source._fused_dense_encoder_key = (
                str(model),
                source._fused_dense_encoder.name,
            )
            writer = Store(database, "replay", "desk")

            def add(text):
                return remember_verified(writer, text, "user")["id"]

            def lookup(limit=5):
                return source.fused_candidates(query, abstain=True, limit=limit)

            empty = {"status": "abstained", "results": []}
            cause = add("Atlas paused rollout because a network switch failed.")
            add("Replacing the network switch restored the Atlas West rollout.")
            denial = add(
                "Replacing the network switch never restored the Atlas rollout."
            )
            add("Replacing the switch restored the Atlas dashboard.")
            add("A rumour that a fuse restored the Atlas rollout.")
            add("A new fuse almost restored the Atlas rollout.")
            self.assertEqual(lookup(), empty)
            remedy = add("Replacing the network switch restored the Atlas rollout.")
            self.assertEqual(lookup(2), empty)
            writer.forget(denial)
            self.assertEqual(lookup(1), empty)
            self.assertCountEqual(
                [r["id"] for r in lookup(2)["results"]], [cause, remedy]
            )
            snapshot = source.snapshot_times

            def revoke(ids, *, partial=False):
                self.assertCountEqual(ids, [cause, remedy])
                writer.forget(cause)
                return snapshot(ids, partial=partial)

            with patch.object(source, "snapshot_times", side_effect=revoke) as readback:
                self.assertEqual(lookup(), empty)
                readback.assert_called_once()
            self.assertEqual(lookup(), empty)
            add("Atlas paused rollout because the reason is unclear.")
            self.assertEqual(lookup(), empty)
            writer.forget(remedy)
            both = add(
                "The Atlas rollout was paused because a switch failed. Replacing the switch restored the Atlas rollout."
            )
            self.assertEqual([r["id"] for r in lookup(1)["results"]], [both])

    def _native_result(
        self,
        records,
        limit=1,
        *,
        query="Why was the Atlas rollout paused and what restored it?",
    ):
        model = Path(default_model_dir()).resolve()
        encoder = OnnxMiniLMEncoder(str(model))
        with tempfile.TemporaryDirectory() as home:
            database = Path(home) / "cause-remedy.db"
            source, _ = replay.seed(database, [])
            source._fused_dense_encoder = encoder
            source._fused_dense_encoder_key = (str(model), encoder.name)
            writer = Store(database, "replay", "desk")
            ids = []
            for text, options in records:
                ids.append(remember_verified(writer, text, "user", **options)["id"])
            result = source.fused_candidates(query, abstain=True, limit=limit)
            return result, ids

    def test_active_failure_requires_an_undenied_cause(self):
        query = "Why did the network switch fail and what repaired it?"
        remedy = "Replacing the relay repaired the network switch."
        for reason, denial in (
            ("a relay tripped", "did not fail because a relay tripped"),
            ("a relay tripped", "didn't fail because a relay tripped"),
            ("a relay tripped", "didn\u2019t fail because a relay tripped"),
            ("a relay failed", "did not fail because of a relay failure"),
            ("a relay failed", "never failed due to a relay failure"),
        ):
            with self.subTest(denial=denial):
                records = [
                    (f"The network switch failed because {reason}.", {}),
                    (remedy, {}),
                ]
                result, ids = self._native_result(records, limit=2, query=query)
                self.assertEqual(result["status"], "supported")
                self.assertEqual([row["id"] for row in result["results"]], ids)
                result, _ = self._native_result(
                    [*records, (f"The network switch {denial}.", {})],
                    limit=2,
                    query=query,
                )
                self.assertEqual(result, {"status": "abstained", "results": []})

    def test_active_failure_ignores_unrelated_and_private_denials(self):
        query = "Why did the network switch fail and what repaired it?"
        private = {
            "visibility": "private",
            "owner_agent": "other",
            "owner_deployment": "desk",
        }
        for denial, options in (
            ("The network switch did not fail because a battery died.", {}),
            ("The power supply did not fail because a relay tripped.", {}),
            ("The network switch did not fail because a relay tripped.", private),
        ):
            with self.subTest(denial=denial):
                result, ids = self._native_result(
                    [
                        ("The network switch failed because a relay tripped.", {}),
                        ("Replacing the relay repaired the network switch.", {}),
                        (denial, options),
                    ],
                    limit=2,
                    query=query,
                )
                self.assertEqual(result["status"], "supported")
                self.assertEqual([row["id"] for row in result["results"]], ids[:2])

    def test_cause_denial_preserves_direction_and_exact_denial_abstains(self):
        affirmative = "The Atlas rollout was paused because North blocked South."
        reversed_denial = (
            "The Atlas rollout was not paused because South blocked North."
        )
        result, ids = self._native_result(
            [
                (affirmative, {}),
                ("Replacing the network switch restored the Atlas rollout.", {}),
                (reversed_denial, {}),
            ],
            limit=2,
        )
        self.assertEqual(result["status"], "supported")
        self.assertCountEqual([row["id"] for row in result["results"]], ids[:2])

        exact_denial = "The Atlas rollout was not paused because North blocked South."
        result, _ = self._native_result(
            [
                (affirmative, {}),
                ("Replacing the network switch restored the Atlas rollout.", {}),
                (exact_denial, {}),
            ],
            limit=2,
        )
        self.assertEqual(result, {"status": "abstained", "results": []})

    def test_contracted_cause_denials_block_straight_and_curly_apostrophes(self):
        affirmative = "The Atlas rollout was paused because a network switch failed."
        remedy = "Replacing the network switch restored the Atlas rollout."
        for denial in (
            "The Atlas rollout wasn't paused because a network switch failed.",
            "The Atlas rollout wasn\u2019t paused because a network switch failed.",
        ):
            with self.subTest(denial=denial):
                result, _ = self._native_result(
                    [(affirmative, {}), (remedy, {}), (denial, {})], limit=2
                )
                self.assertEqual(result, {"status": "abstained", "results": []})

    def test_explicit_and_contracted_remedy_denials_block(self):
        affirmative = "The Atlas rollout was paused because a network switch failed."
        remedy = "Replacing the network switch restored the Atlas rollout."
        for denial in (
            "Replacing the network switch did not restore the Atlas rollout.",
            "Replacing the network switch didn't restore the Atlas rollout.",
            "Replacing the network switch didn\u2019t restore the Atlas rollout.",
        ):
            with self.subTest(denial=denial):
                result, _ = self._native_result(
                    [(affirmative, {}), (remedy, {}), (denial, {})], limit=2
                )
                self.assertEqual(result, {"status": "abstained", "results": []})

    def test_coordinated_denial_keeps_matching_negated_cause_without_accepting_alternative(
        self,
    ):
        affirmative = "The Atlas rollout was paused because a network switch failed."
        remedy = "Replacing the network switch restored the Atlas rollout."
        coordinated = (
            "The Atlas rollout was not paused because a network switch failed, "
            "but because a transformer failed."
        )
        result, _ = self._native_result(
            [(affirmative, {}), (remedy, {}), (coordinated, {})], limit=2
        )
        self.assertEqual(result, {"status": "abstained", "results": []})

    def test_failure_noun_denial_matches_failed_cause(self):
        affirmative = "The Atlas rollout was paused because a network switch failed."
        remedy = "Replacing the network switch restored the Atlas rollout."
        denial = "The Atlas rollout was not paused because of a network switch failure."
        result, _ = self._native_result(
            [(affirmative, {}), (remedy, {}), (denial, {})], limit=2
        )
        self.assertEqual(result, {"status": "abstained", "results": []})

    def test_coordinated_affirmatives_support_one_record_at_limit_one(self):
        affirmative = (
            "The Atlas rollout was paused because a network switch failed, and "
            "replacing the network switch restored the Atlas rollout."
        )
        supported, ids = self._native_result([(affirmative, {})], limit=1)
        self.assertEqual(supported["status"], "supported")
        self.assertEqual([row["id"] for row in supported["results"]], ids)

    def test_matching_explicit_cause_denial_in_same_record_abstains(self):
        same_record = (
            "The Atlas rollout was paused because a network switch failed. "
            "The Atlas rollout was not paused because a network switch failed. "
            "Replacing the network switch restored the Atlas rollout."
        )
        denied, _ = self._native_result([(same_record, {})], limit=1)
        self.assertEqual(denied, {"status": "abstained", "results": []})

    def test_eligible_denial_outside_selected_witnesses_still_blocks(self):
        query = "Why was the Atlas rollout paused and what restored it?"
        model = Path(default_model_dir()).resolve()
        encoder = OnnxMiniLMEncoder(str(model))
        with tempfile.TemporaryDirectory() as home:
            database = Path(home) / "bounded-denial.db"
            source, _ = replay.seed(database, [])
            source._fused_dense_encoder = encoder
            source._fused_dense_encoder_key = (str(model), encoder.name)
            writer = Store(database, "replay", "desk")
            cause = remember_verified(
                writer,
                "The Atlas rollout was paused because a network switch failed.",
                "user",
            )["id"]
            remedy = remember_verified(
                writer,
                "Replacing the network switch restored the Atlas rollout.",
                "user",
            )["id"]
            denial = remember_verified(
                writer,
                "Replacing the network switch never restored the Atlas rollout.",
                "user",
            )["id"]
            original_witnesses = cognition._dense_witnesses
            original_evidence = fused_relations.cause_remedy_evidence
            observed = {}

            def omit_denial(query_text, rows, dense_encoder, vectors):
                yield from original_witnesses(
                    query_text,
                    [row for row in rows if row["id"] != denial],
                    dense_encoder,
                    vectors,
                )

            def capture(request, selected, contradiction_candidates=None):
                observed["selected"] = {row["id"] for row in selected}
                observed["candidates"] = {
                    row["id"] for row in contradiction_candidates or ()
                }
                return original_evidence(request, selected, contradiction_candidates)

            with (
                patch.object(cognition, "_dense_witnesses", side_effect=omit_denial),
                patch.object(
                    fused_relations, "cause_remedy_evidence", side_effect=capture
                ),
            ):
                result = source.fused_candidates(query, abstain=True, limit=2)

        self.assertTrue({cause, remedy} <= observed["selected"])
        self.assertNotIn(denial, observed["selected"])
        self.assertIn(denial, observed["candidates"])
        self.assertEqual(result, {"status": "abstained", "results": []})

    def test_matching_explicit_cause_denial_in_another_eligible_row_abstains(self):
        separate_record = self._native_result(
            [
                ("The Atlas rollout was paused because a network switch failed.", {}),
                ("Replacing the network switch restored the Atlas rollout.", {}),
                (
                    "The Atlas rollout was not paused because a network switch failed.",
                    {},
                ),
            ],
            limit=2,
        )[0]
        self.assertEqual(separate_record, {"status": "abstained", "results": []})

    def test_nonmatching_or_inaccessible_denials_do_not_suppress_affirmatives(self):
        affirmative = (
            "The Atlas rollout was paused because a network switch failed. "
            "Replacing the network switch restored the Atlas rollout."
        )
        controls = (
            "The Atlas rollout was not paused because a power supply failed.",
            "The Atlas deployment was not paused because a network switch failed.",
            "Replacing the network switch did not repair the Atlas rollout.",
            "Replacing a router did not restore the Atlas rollout.",
        )
        for denial in controls:
            with self.subTest(denial=denial):
                result, ids = self._native_result(
                    [(affirmative, {}), (denial, {})], limit=1
                )
                self.assertEqual(result["status"], "supported")
                self.assertEqual([row["id"] for row in result["results"]], ids[:1])

        private = {
            "visibility": "private",
            "owner_agent": "other",
            "owner_deployment": "desk",
        }
        result, ids = self._native_result(
            [
                (affirmative, {}),
                (
                    "The Atlas rollout was not paused because a network switch failed.",
                    private,
                ),
            ],
            limit=1,
        )
        self.assertEqual(result["status"], "supported")
        self.assertEqual([row["id"] for row in result["results"]], ids[:1])

    def test_no_inference_from_neighbors_or_uncertain_and_conflicting_assertions(self):
        query = "Why was the Atlas rollout paused and what restored it?"
        model = Path(default_model_dir()).resolve()
        encoder = OnnxMiniLMEncoder(str(model))
        cause = "Atlas paused rollout because a network switch failed."
        remedy = "A new switch restored the Atlas rollout."
        for first, second in (
            (
                "Atlas paused rollout to inspect the power panel.",
                "Atlas restored the power panel to repair the dashboard.",
            ),
            (
                "Atlas inspected the paused rollout under ref K42.",
                "Atlas repaired a dashboard and restored settings under ref K42.",
            ),
            (cause, "A rumour that a fuse restored the Atlas rollout."),
            (cause, "A new fuse almost restored the Atlas rollout."),
            (cause, "It is possible that a fuse restored the Atlas rollout."),
            (cause, "It restored the Atlas rollout."),
            (cause, remedy + " A router restored the Atlas rollout."),
            ("Atlas paused rollout because the reason is unclear.", remedy),
            ("Atlas paused rollout because of unspecified reasons.", remedy),
            ("Atlas paused rollout because of a rumoured fault.", remedy),
            ("Atlas paused rollout because of that.", remedy),
        ):
            with (
                self.subTest(first=first, second=second),
                tempfile.TemporaryDirectory() as home,
            ):
                database = Path(home) / "controls.db"
                source, _ = replay.seed(database, [])
                source._fused_dense_encoder = encoder
                source._fused_dense_encoder_key = (str(model), encoder.name)
                writer = Store(database, "replay", "desk")
                for text in (first, second):
                    remember_verified(writer, text, "user")
                result = source.fused_candidates(query, abstain=True, limit=2)
                self.assertEqual(result, {"status": "abstained", "results": []})

    def test_withhold_each_required_witness_then_restore_visible_evidence(self):
        data = replay.load_suite()
        model = Path(default_model_dir()).resolve()
        encoder = OnnxMiniLMEncoder(str(model))
        by_key = {r["id"]: r for r in data["corpus"]}
        for case in data["cases"]:
            for witness in case["expected_ids"]:
                with (
                    self.subTest(question=case["id"], missing=witness),
                    tempfile.TemporaryDirectory() as home,
                ):
                    record = by_key[witness]
                    corpus = [r for r in data["corpus"] if r["id"] != witness]
                    database = Path(home) / "contrast.db"
                    source, keys = replay.seed(database, corpus)
                    writer = Store(database, "replay", "desk")
                    source._fused_dense_encoder = encoder
                    source._fused_dense_encoder_key = (str(model), encoder.name)

                    def pair(source=source, query=case["query"]):
                        return [
                            source.fused_candidates(
                                query,
                                limit=replay.LIMIT,
                                lanes=replay.LANES,
                                abstain=True,
                            )
                            for _ in replay.PHASES
                        ]

                    absent = pair()
                    hidden = remember_verified(
                        writer,
                        record["payload"],
                        "user",
                        t_valid=record["occurred_at"],
                        visibility="private",
                        owner_agent="other",
                        owner_deployment="desk",
                    )
                    private = pair()
                    self.assertNotIn(hidden["id"], json.dumps(private))
                    self.assertEqual(private, absent)
                    visible = remember_verified(
                        writer, record["payload"], "user", t_valid=record["occurred_at"]
                    )
                    keys[visible["id"]] = witness
                    restored = pair()
                    self.assertNotIn(hidden["id"], json.dumps(restored))
                    for decision in restored:
                        self.assertEqual(decision["status"], "supported")
                        rows = decision["results"]
                        self.assertCountEqual(
                            [keys[r["id"]] for r in rows], case["expected_ids"]
                        )
                        _, current = source.snapshot(
                            [r["id"] for r in rows], partial=True
                        )
                        self.assertEqual(
                            {r["id"]: r["revision"] for r in rows},
                            {r["id"]: r["revision"] for r in current},
                        )
                    for decision in absent:
                        self.assertEqual(
                            decision["status"],
                            "abstained",
                            [keys[r["id"]] for r in decision.get("results", ())],
                        )
                        self.assertEqual(
                            decision, {"status": "abstained", "results": []}
                        )
