"""Synthetic v0.23 regressions for three-record fused evidence chains."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from palimpsest.security import CredentialRegistry

from palimpsest import cognition, fused_relations
from palimpsest.domains.cognition.cog_token import OnnxMiniLMEncoder, default_model_dir
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified


def row(ident, content, *, revision=1, sources=("lexical",)):
    return {
        "id": ident,
        "revision": revision,
        "content": content,
        "candidate_sources": list(sources),
        "lane_status": {
            "lexical": "available",
            "dense": "available",
            "entity": "disabled",
        },
        "lexical_match_score": 0.7,
    }


class ThreeHopEvidenceTests(unittest.TestCase):
    query = "Which team stores the file required by the service managed by the Atlas program?"

    def supported_chain(self):
        return [
            row("program", "Atlas program manages Service Orion.", revision=4),
            row("service", "Service Orion requires data file Nimbus.", revision=7),
            row("file", "Platform team stores data file Nimbus.", revision=2),
        ]

    def resolve(self, query, fused, active=("lexical", "dense")):
        resolver = getattr(fused_relations, "three_hop_evidence", None)
        self.assertTrue(callable(resolver), "three_hop_evidence must be provided")
        return resolver(query, fused, set(active))

    def test_resolves_only_a_complete_unambiguous_chain_and_preserves_rows(self):
        expected = self.supported_chain()
        fused = [
            row("unrelated", "Platform team stores data file Aurora."),
            expected[2],
            row("distractor", "Beacon program manages Service Vega."),
            expected[0],
            expected[1],
        ]

        result = self.resolve(self.query, fused)

        self.assertEqual(
            [item["id"] for item in result], ["program", "service", "file"]
        )
        self.assertEqual([item["revision"] for item in result], [4, 7, 2])
        self.assertEqual(result, expected)
        self.assertIs(result[0], expected[0])
        self.assertEqual(result[0]["lexical_match_score"], 0.7)

    def test_generalizes_across_other_relation_and_entity_terms(self):
        query = (
            "Which group supplies the material required by the device "
            "maintained by the Coast unit?"
        )
        fused = [
            row("maintainer", "Coast unit maintains device Sensor Vale."),
            row(
                "requirement",
                "Device Sensor Vale requires filter cartridge Cedar material.",
            ),
            row("supplier", "Workshop group supplies filter cartridge Cedar material."),
        ]

        result = self.resolve(query, fused)

        self.assertEqual(
            [item["id"] for item in result], ["maintainer", "requirement", "supplier"]
        )

    def test_partial_chain_and_conflicting_subject_abstain(self):
        complete = self.supported_chain()
        self.assertEqual(self.resolve(self.query, [complete[0], complete[2]]), [])

        wrong_subject = [
            row("program", "Beacon program manages Service Orion."),
            *complete[1:],
        ]
        self.assertEqual(self.resolve(self.query, wrong_subject), [])

    def test_shared_endpoint_with_multiple_middle_witnesses_is_ambiguous(self):
        first, middle, last = self.supported_chain()
        duplicate_middle = row(
            "alternate-service",
            "Service Orion requires data file Nimbus.",
            revision=3,
        )

        self.assertEqual(
            self.resolve(self.query, [first, middle, duplicate_middle, last]), []
        )

    def test_matching_denials_of_any_edge_withhold_the_entire_chain(self):
        rows = self.supported_chain()
        for denied in (
            "Atlas program does not manage Service Orion.",
            "Service Orion doesn't require data file Nimbus.",
            "Service Orion no longer requires data file Nimbus.",
            "Platform team never stores data file Nimbus.",
            "Service Orion does not require data file Nimbus and operates remotely.",
            "Service Orion works remotely but does not require data file Nimbus.",
            "Service Orion works remotely but it does not require data file Nimbus.",
            "Platform team operates remotely but it never stores data file Nimbus.",
        ):
            with self.subTest(denied=denied):
                denial = row("denial", denied)
                self.assertEqual(self.resolve(self.query, [denial, *rows]), [])
                self.assertEqual(self.resolve(self.query, [*rows, denial]), [])
                denial["eligible"] = False
                self.assertEqual(self.resolve(self.query, [*rows, denial]), rows)
        for other in (
            "Beacon program does not manage Service Orion.",
            "Service Orion does not require data file Cedar.",
            "Platform team never stores data file Cedar.",
        ):
            self.assertEqual(
                self.resolve(self.query, [*rows, row("other", other)]), rows
            )

    def test_rumors_are_not_directed_assertions(self):
        rows = self.supported_chain()
        for prefix in ("Rumored", "Hypothetical", "Unproven"):
            bad = row("report", f"{prefix} Platform team stores data file Nimbus.")
            self.assertEqual(self.resolve(self.query, [*rows[:2], bad]), [])

    def test_negative_relation_and_ineligible_witness_do_not_complete_chain(self):
        first, middle, last = self.supported_chain()
        negative = row(
            "service",
            "Service Orion does not require data file Nimbus.",
            revision=7,
        )
        hidden = row(
            "service",
            middle["content"],
            revision=middle["revision"],
        )
        hidden["eligible"] = False

        self.assertEqual(self.resolve(self.query, [first, negative, last]), [])
        self.assertEqual(self.resolve(self.query, [first, hidden, last]), [])

    def test_link_direction_and_full_subject_are_mandatory(self):
        for position, wrong in (
            (0, "Service Orion manages Atlas program."),
            (1, "Data file Nimbus requires Service Orion."),
            (2, "Data file Nimbus stores Platform team."),
            (0, "North Atlas program manages Service Orion."),
            (1, "Service Orion requires data file Nimbus or data file Altair."),
            (1, "Service Orion requires archived data file Nimbus."),
            (1, "Service Orion would require data file Nimbus."),
            (1, "Service Orion allegedly requires data file Nimbus."),
        ):
            with self.subTest(wrong=wrong):
                chain = self.supported_chain()
                chain[position]["content"] = wrong
                self.assertEqual(self.resolve(self.query, chain), [])

    def test_unrelated_multi_predicate_question_does_not_claim_this_route(self):
        self.assertIsNone(
            self.resolve(
                "Who stores, maintains and manages these files?", self.supported_chain()
            )
        )

    def test_deadline_applies_to_chain_work_and_duplicates_do_not_form_cycles(self):
        rows = self.supported_chain()
        self.assertEqual(self.resolve(self.query, [*rows, dict(rows[1])]), rows)
        self.assertEqual(self.resolve(self.query, rows * 44), [])
        same_id = dict(rows[2], id=rows[0]["id"])
        self.assertEqual(self.resolve(self.query, [*rows[:2], same_id]), [])
        with self.assertRaises(TimeoutError):
            fused_relations.three_hop_evidence(
                self.query,
                rows,
                {"lexical"},
                check_time=unittest.mock.Mock(side_effect=TimeoutError),
            )

    def test_tristate_distinguishes_out_of_domain_from_unsupported(self):
        rows = self.supported_chain()
        self.assertIsNone(
            self.resolve("Which team stores the file required by the service?", rows)
        )
        self.assertEqual(
            self.resolve(
                "Which team stores the file required by the service managed by Atlas?",
                rows[:2],
            ),
            [],
        )
        self.assertIsNone(self.resolve(self.query, rows, active=("temporal",)))


@unittest.skipUnless(
    (Path(default_model_dir()) / "model.onnx").is_file(),
    "requires the pinned offline encoder",
)
class NativeChainTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.encoder = OnnxMiniLMEncoder(default_model_dir())

    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.store = Store(Path(root.name) / "chains.db", "demo", "desk")
        reader = CredentialRegistry(self.store).provision("reader", "test", "desk")
        self.source = cognition.Native(self.store, reader["token"])
        self.source._fused_dense_encoder = self.encoder
        self.source._fused_dense_encoder_key = (
            str(Path(default_model_dir()).resolve()),
            self.encoder.name,
        )

    def remember(self, text):
        return remember_verified(self.store, text, "user")["id"]

    def lookup(self, query, limit=5):
        return self.source.fused_candidates(query, abstain=True, limit=limit)

    def test_schedule_chain_requires_exact_links_and_the_current_revision(self):
        query = "When does the counter for Delta returns open?"
        self.remember("The dispatcher routed Delta West returns to Depot Two.")
        self.remember("The south counter opens at 07:15.")
        first = self.remember("The dispatcher routed Delta returns to Depot Two.")
        last = self.remember("The west counter opens at 08:30.")
        abstain = {"status": "abstained", "results": []}
        self.assertEqual(self.lookup(query), abstain)
        middle = self.remember("Depot Two processes returns at the west counter.")
        ids = [first, middle, last]
        hit = self.lookup(query, limit=3)
        self.assertEqual([r["id"] for r in hit["results"]], ids)
        self.assertTrue(all(r["candidate_sources"] for r in hit["results"]))
        self.assertEqual(self.lookup(query, limit=2), abstain)
        self.assertEqual(self.lookup(query.replace("Delta", "Other")), abstain)
        self.assertEqual(self.lookup(query.replace("open", "close")), abstain)
        original = self.source.snapshot_times
        changed = []

        def correct(selected, *, partial=False):
            if not changed:
                self.assertEqual(selected, ids)
                changed.append(
                    self.store.correct(
                        middle,
                        "Depot Two processes returns at the south counter.",
                        "user",
                    )["id"]
                )
            return original(selected, partial=partial)

        with patch.object(self.source, "snapshot_times", side_effect=correct) as check:
            updated = self.lookup(query)
            self.assertEqual(check.call_count, 2)
        self.assertEqual([r["id"] for r in updated["results"][:2]], [first, changed[0]])
        self.assertEqual(
            updated["results"][2]["content"], "The south counter opens at 07:15."
        )
        self.assertEqual(self.lookup(query), updated)
        self.store.forget(changed[0])
        self.assertEqual(self.lookup(query), abstain)

    def test_qualified_service_point_is_not_a_suffix_match(self):
        first = self.remember("Dispatch assigned Glacier shipments to Hub East.")
        rear = self.remember("Hub East handles freight at the rear main entrance.")
        late = self.remember("The rear main entrance closes at 18:30.")
        named = "When does the main entrance for Glacier shipments close?"
        generic = "When does the entrance for Glacier shipments close?"
        abstain = {"status": "abstained", "results": []}
        self.assertEqual(self.lookup(named), abstain)
        self.assertEqual(
            [r["id"] for r in self.lookup(generic)["results"]], [first, rear, late]
        )
        main = self.remember("Hub East handles freight at the main entrance.")
        early = self.remember("The main entrance closes at 16:30.")
        self.assertEqual(
            [r["id"] for r in self.lookup(named)["results"]], [first, main, early]
        )
        self.assertEqual(self.lookup(generic), abstain)
        self.store.forget(main)
        self.assertEqual(self.lookup(named), abstain)

    def test_schedule_with_direct_answer_still_uses_the_single_record_route(self):
        query = "When does the counter for Delta returns open?"
        current = self.remember("The counter for Delta returns opens at noon.")
        self.assertEqual([r["id"] for r in self.lookup(query, 1)["results"]], [current])

    def test_reported_assignment_is_not_a_fact_or_a_valid_bridge(self):
        query = "When does the counter for Delta returns open?"
        self.remember("The report says dispatch assigned Delta returns to Depot Two.")
        self.remember("Depot Two processes returns at the west counter.")
        self.remember("The west counter opens at 08:30.")
        self.assertEqual(self.lookup(query), {"status": "abstained", "results": []})

    def test_assignment_cannot_borrow_the_wrong_destination_activity_or_time(self):
        query = "When does the entrance for Glacier shipments close?"
        self.remember("Dispatch assigned Glacier shipments to Hub East.")
        self.remember("Hub West accepts cargo at the main entrance.")
        self.remember("Hub East accepts passengers at the main entrance.")
        self.remember("Hub East might accept freight at the main entrance.")
        self.remember("The main entrance closes at the supervisor's discretion.")
        self.remember("The main entrance closes at 18:30 if needed.")
        self.remember("The main entrance opens at noon.")
        last = self.remember("The main entrance closes at dusk.")
        abstain = {"status": "abstained", "results": []}
        self.assertEqual(self.lookup(query), abstain)
        middle = self.remember("Hub East receives freight at the main entrance.")
        self.assertEqual(
            [r["id"] for r in self.lookup(query)["results"]][1:], [middle, last]
        )
        self.remember("The main entrance closes at 16:00.")
        self.assertEqual(self.lookup(query), abstain)

    def test_nested_chain_requires_all_three_validated_rows(self):
        query = ThreeHopEvidenceTests.query
        ids = [
            self.remember(r["content"])
            for r in ThreeHopEvidenceTests().supported_chain()
        ]
        self.remember("Beacon program manages Service Vega.")
        hit = self.lookup(query)
        self.assertEqual([r["id"] for r in hit["results"]], ids)
        current = {r["id"]: r["revision"] for r in self.source.snapshot_times(ids)[1]}
        self.assertEqual(
            [r["revision"] for r in hit["results"]], [current[i] for i in ids]
        )
        for limit in (1, 2):
            self.assertEqual(
                self.lookup(query, limit), {"status": "abstained", "results": []}
            )
        original = self.source.snapshot_times

        def withdraw(selected, *, partial=False):
            self.assertEqual(selected, ids)
            self.store.forget(ids[1])
            return original(selected, partial=partial)

        with patch.object(self.source, "snapshot_times", side_effect=withdraw) as check:
            self.assertEqual(self.lookup(query), {"status": "abstained", "results": []})
            check.assert_called_once()
        self.assertEqual(self.lookup(query), {"status": "abstained", "results": []})


if __name__ == "__main__":
    unittest.main()
