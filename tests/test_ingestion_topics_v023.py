"""Opt-in, non-authoritative ingestion topic proposals."""

import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from palimpsest.service import Service

from contracts.operations import ContractError
from palimpsest.domains.cognition.ingestion_topics import (
    derive_ingestion_topics,
    rebuild_ingestion_topic_proposals,
    revalidate_ingestion_proposal,
)
from palimpsest.store import Store


class IngestionTopicProposalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(Path(self.temp.name) / "topics.sqlite3", "synthetic", "desk")

    def test_opt_in_proposal_uses_real_remember_result_and_stays_pending(self):
        accepted = self.store.remember(
            "Project: Cedar Atlas. Dispatch telemetry clusters around satellite "
            "routing, antenna alignment, and uplink recovery.",
            "synthetic:accepted-record",
        )

        self.assertIsNone(derive_ingestion_topics(self.store, accepted))
        proposal = derive_ingestion_topics(self.store, accepted, enabled=True)

        self.assertEqual(proposal.source, "synthetic:accepted-record")
        self.assertEqual((proposal.record_id, proposal.revision), (accepted["id"], 1))
        self.assertEqual(proposal.project, "Cedar Atlas")
        self.assertTrue(proposal.topics)
        self.assertEqual(proposal.status, "pending")
        self.assertFalse(proposal.recallable)
        self.assertNotIn("content", proposal.as_dict())
        self.assertIn("lexical-only", proposal.uncertainty)

    def test_literal_opt_in_and_exact_store_scope_are_required(self):
        accepted = self.store.remember(
            "Project: Delta Harbor. Orbital telemetry tracks relay drift, "
            "beacon recovery, and uplink timing.",
            "synthetic:scope-control",
        )
        self.assertIsNone(derive_ingestion_topics(self.store, accepted, enabled=1))

        other_scope = Store(
            Path(self.temp.name) / "topics.sqlite3", "synthetic", "other"
        )
        self.assertIsNone(derive_ingestion_topics(other_scope, accepted, enabled=True))

        proposal = derive_ingestion_topics(self.store, accepted, enabled=True)
        self.assertEqual(
            (proposal.namespace, proposal.workspace), ("synthetic", "desk")
        )

    def test_relationships_are_only_explicit_co_mentions(self):
        accepted = self.store.remember(
            "Mira Sol reviewed Kepler Grove's launch telemetry and recovery notes.",
            "synthetic:relationship-control",
        )
        proposal = derive_ingestion_topics(self.store, accepted, enabled=True)

        self.assertTrue(proposal.relationships)
        self.assertTrue(
            all(item.relation == "co-mentioned" for item in proposal.relationships)
        )
        self.assertTrue(
            all(
                "does-not-establish" in item.uncertainty
                for item in proposal.relationships
            )
        )

    def test_no_supported_hints_returns_explicit_abstention(self):
        accepted = self.store.remember("hello there", "synthetic:abstention-control")

        proposal = derive_ingestion_topics(self.store, accepted, enabled=True)

        self.assertEqual(proposal.status, "abstained")
        self.assertEqual(
            proposal.abstention_reason, "insufficient_independent_lexical_evidence"
        )
        self.assertFalse(proposal.recallable)

    def test_revalidation_rejects_corrected_and_forgotten_records(self):
        accepted = self.store.remember(
            "Project: Harbor Relay. Antenna telemetry tracks routing, alignment, and recovery.",
            "synthetic:lifecycle-control",
        )
        proposal = derive_ingestion_topics(self.store, accepted, enabled=True)
        self.assertTrue(revalidate_ingestion_proposal(self.store, proposal))

        self.store.provenance_repair(accepted["id"], user_confirmed=True)
        corrected = self.store.correct(
            accepted["id"],
            "Project: Harbor Relay. Updated telemetry tracks routing and recovery.",
            "synthetic:correction",
        )
        self.assertFalse(revalidate_ingestion_proposal(self.store, proposal))
        corrected_proposal = derive_ingestion_topics(
            self.store, corrected, enabled=True
        )
        self.assertEqual(corrected_proposal.revision, 2)
        self.assertTrue(revalidate_ingestion_proposal(self.store, corrected_proposal))

        second = self.store.remember(
            "Project: Ridge Beacon. Channel telemetry tracks relay timing and recovery.",
            "synthetic:forget-control",
        )
        forgotten_proposal = derive_ingestion_topics(self.store, second, enabled=True)
        self.store.forget(second["id"])
        self.assertFalse(revalidate_ingestion_proposal(self.store, forgotten_proposal))

    def test_preexisting_read_snapshot_cannot_revalidate_ingestion(self):
        row = self.store.remember(
            "Project: Amber Pier. Cable repairs scheduled.", "user"
        )
        hint = derive_ingestion_topics(self.store, row, enabled=True)
        self.assertTrue(revalidate_ingestion_proposal(self.store, hint))
        with self.store.read_session():
            self.assertFalse(revalidate_ingestion_proposal(self.store, hint))
            self.assertIsNone(derive_ingestion_topics(self.store, row, enabled=True))
        self.assertTrue(revalidate_ingestion_proposal(self.store, hint))

    def test_forgotten_during_inference_cannot_escape_a_stale_snapshot(self):
        from palimpsest.domains.cognition import ingestion_topics as hints

        row = self.store.remember(
            "Project: Amber Pier. Cable repairs scheduled.", "user"
        )
        hint = derive_ingestion_topics(self.store, row, enabled=True)
        self.assertTrue(revalidate_ingestion_proposal(self.store, hint))
        original = hints._topics

        def forget_during_inference(*args):
            self.store.forget(row["id"])
            return original(*args)

        with patch.object(hints, "_topics", side_effect=forget_during_inference):
            self.assertFalse(revalidate_ingestion_proposal(self.store, hint))
        self.assertFalse(revalidate_ingestion_proposal(self.store, hint))

    def test_incomplete_identity_and_private_owner_fail_closed(self):
        accepted = self.store.remember(
            "Project: Fine Harbor. Marine radio repair schedule.",
            "user",
            visibility="private",
            owner_agent="first",
            owner_deployment="desk",
        )
        for payload in (accepted, {"id": accepted["id"], "source": "user"}):
            self.assertIsNone(
                derive_ingestion_topics(self.store, payload, enabled=True)
            )
        other = self.store.remember("Project: Low Hill. River flood forecast.", "user")
        for change in (
            {"namespace": "elsewhere"},
            {"content": "unrelated"},
            {"status": "pending"},
        ):
            self.assertIsNone(
                derive_ingestion_topics(self.store, {**other, **change}, enabled=True)
            )

    def test_ambiguous_project_and_abstention_emit_no_hint_values(self):
        for content in (
            "Project: Rose Cove.\nProject: Moon Reach.\nTidal gauge diagnostics failed.",
            "Project: Rose Cove. Project: Moon Reach. Tidal gauge diagnostics failed.",
            "hello there",
        ):
            row = self.store.remember(content, "user")
            proposal = derive_ingestion_topics(self.store, row, enabled=True)
            self.assertEqual(proposal.status, "abstained")
            self.assertEqual(
                (proposal.project, proposal.topics, proposal.relationships),
                (None, (), ()),
            )
            self.assertFalse(revalidate_ingestion_proposal(self.store, proposal))

    def test_conflicting_or_partial_project_labels_suppress_all_hints(self):
        for labels in (
            "Project: Cedar; Project: Maple.",
            "Project: Cedar. Project: Maple / Pine.",
            "Project: Cedar or Maple.",
            "Project: Cedar and Maple.",
            "Project: Cedar, Maple.",
            "Project: Cedar. Project:",
        ):
            with self.subTest(labels=labels):
                row = self.store.remember("Antenna routing failed. " + labels, "user")
                proposal = derive_ingestion_topics(self.store, row, enabled=True)
                self.assertEqual(proposal.status, "abstained")
                self.assertEqual(proposal.abstention_reason, "ambiguous_project")
                self.assertEqual(
                    (proposal.project, proposal.topics, proposal.relationships),
                    (None, (), ()),
                )
                self.assertFalse(revalidate_ingestion_proposal(self.store, proposal))

    def test_inline_second_label_blocks_derivation_and_rebuild(self):
        for second in ("Project-Maple", "project-maple", "Project-wide", "project - maple", "Project \u2013 Maple", "Project \u2014 Maple"):
            with self.subTest(second=second):
                row = self.store.remember(f"Project: Cedar. Compare {second}. Antenna routing.", "user")
                proposal = derive_ingestion_topics(self.store, row, enabled=True)
                self.assertEqual(proposal.abstention_reason, "ambiguous_project")
                self.assertEqual(rebuild_ingestion_topic_proposals(self.store, [row["id"]], enabled=True), ())

    def test_sentence_initial_adjective_is_not_a_project_name(self):
        for prefix, expected in (("", None), ("Project: Birch. ", "Birch")):
            row = self.store.remember(prefix + "Project-specific antenna routing. Beacon alignment.", "user")
            proposal = derive_ingestion_topics(self.store, row, enabled=True)
            self.assertEqual(proposal.project, expected)
            self.assertEqual(proposal.status, "pending")

    def test_adjective_prose_does_not_depend_on_capitalization(self):
        for index, adjective in enumerate(("Project-Specific", "PROJECT-RELATED", "Project-wide", "Project-Wide")):
            with self.subTest(adjective=adjective):
                row = self.store.remember(
                    f"Project: Birch. {adjective} antenna routing. Beacon alignment {index}.", "user"
                )
                proposal = derive_ingestion_topics(self.store, row, enabled=True)
                self.assertEqual(proposal.project, "Birch")

    def test_numbered_and_compact_project_labels_remain_supported(self):
        for label, name in (("Project: Relay 9", "Relay 9"), ("Project-Delta", "Delta"), ("Project-Wide", "Wide"), ("Project-wide", "wide")):
            with self.subTest(label=label):
                row = self.store.remember(label + ". Antenna routing failed.", "user")
                proposal = derive_ingestion_topics(self.store, row, enabled=True)
                self.assertEqual(proposal.project, name)
                self.assertTrue(revalidate_ingestion_proposal(self.store, proposal))

    def test_hyphenated_prose_does_not_count_as_an_extra_declaration(self):
        row = self.store.remember(
            "Project: Birch. Monitor project-specific telemetry routing.", "user"
        )
        proposal = derive_ingestion_topics(self.store, row, enabled=True)
        self.assertEqual(proposal.project, "Birch")

    def test_revalidation_recomputes_proposal_not_only_record_id(self):
        accepted = self.store.remember(
            "Project: Lake Grove. Marine relay repaired.", "user"
        )
        proposal = derive_ingestion_topics(self.store, accepted, enabled=True)
        self.assertTrue(revalidate_ingestion_proposal(self.store, proposal))
        for change in (
            {"recallable": True},
            {"revision": True},
            {"project": "Different"},
            {"topics": ("fabricated",)},
            {"relationships": ("unknown",)},
        ):
            self.assertFalse(
                revalidate_ingestion_proposal(self.store, replace(proposal, **change))
            )

    def test_private_ingestion_separate_from_dispatch_and_denied_after_revocation(self):
        service = Service(self.store, require_principal=True)

        def provision(name):
            grant = service.security.provision(name, "test", "desk", "admin")
            return service.security.authenticate(grant["token"], workspace="desk")

        owner, other = provision("first"), provision("second")
        args = {
            "content": "Project: Bluff Ridge. Cable inspection and repair.",
            "source": "user",
            "visibility": "private",
            "request_id": "private-ingest",
        }
        with patch.object(
            self.store, "search", side_effect=AssertionError("premature search")
        ):
            result, proposal = service.dispatch_with_ingestion_topics(
                "remember", args, principal=owner
            )
        self.assertNotIn("topics", result)
        self.assertEqual(
            (proposal.project, proposal.record_id, proposal.revision),
            ("Bluff Ridge", result["id"], 1),
        )
        self.assertFalse(proposal.recallable)
        self.assertTrue(
            revalidate_ingestion_proposal(self.store, proposal, principal=owner)
        )
        self.assertFalse(
            revalidate_ingestion_proposal(self.store, proposal, principal=other)
        )
        self.assertFalse(revalidate_ingestion_proposal(self.store, proposal))
        self.assertIsNone(
            derive_ingestion_topics(self.store, result, enabled=True, principal=other)
        )
        self.assertEqual(service.dispatch("remember", args, principal=owner), result)
        service.security.revoke(owner.credential_id, actor=other)
        self.assertFalse(
            revalidate_ingestion_proposal(self.store, proposal, principal=owner)
        )
        self.assertIsNone(
            derive_ingestion_topics(self.store, result, enabled=True, principal=owner)
        )
        self.assertEqual(len(self.store.list_facts()), 1)

    def test_optional_failure_does_not_fail_or_duplicate_a_committed_write(self):
        service = Service(self.store)
        args = {
            "content": "Project: Lake Trail. New route inspection.",
            "source": "user",
            "request_id": "write-survives",
        }
        with patch(
            "palimpsest.domains.cognition.ingestion_topics.derive_ingestion_topics",
            side_effect=RuntimeError("unavailable"),
        ):
            accepted, hint = service.dispatch_with_ingestion_topics("remember", args)
        self.assertIsNone(hint)
        self.assertEqual(service.dispatch("remember", args), accepted)
        self.assertEqual(len(self.store.list_facts()), 1)
        with self.assertRaises(ContractError):
            service.dispatch_with_ingestion_topics("forget", {"id": accepted["id"]})
        self.assertEqual(self.store.inspect(accepted["id"])["status"], "active")

    def test_uncommitted_write_and_sensitive_or_oversize_inputs_produce_no_hints(self):
        service = Service(self.store)
        with self.store.transaction():
            _, proposal = service.dispatch_with_ingestion_topics(
                "remember",
                {
                    "content": "Project: Bay Dock. Partial inspection notes.",
                    "source": "user",
                },
            )
            self.assertIsNone(proposal)
        for text in (
            "Contact the Juniper operations team at sample@example.invalid.",
            "Project: Long Valley. " + "word " * 4000,
        ):
            accepted, proposal = service.dispatch_with_ingestion_topics(
                "remember", {"content": text, "source": "user"}
            )
            self.assertTrue(accepted["id"])
            self.assertIsNone(proposal)

    def test_supplied_entity_substrings_are_not_relationship_evidence(self):
        accepted = self.store.remember(
            "Marsden inspected the Lunarix telemetry log.",
            "user",
            entities=["Mars", "Luna"],
        )
        proposal = derive_ingestion_topics(self.store, accepted, enabled=True)
        self.assertEqual(proposal.relationships, ())

    def test_legacy_utc_and_offset_instants_follow_store_validity(self):
        cases = (
            ("2020-01-01", True),
            ("2020-01-01 00:00:00", True),
            ("2020-01-01T01:00:00+0100", True),
            ("2020-01-01T00:00:00.000001Z", False),
            ("2020-01-02", False),
        )
        with patch(
            "palimpsest.domains.cognition.ingestion_topics._now",
            return_value=datetime(2020, 1, 1, tzinfo=timezone.utc),
        ):
            for index, (stamp, valid) in enumerate(cases):
                with self.subTest(stamp=stamp):
                    row = self.store.remember(
                        f"Project: Cedar Atlas. Telemetry tracks relay routing and recovery {index}.",
                        "user",
                        t_valid=stamp,
                    )
                    proposal = derive_ingestion_topics(self.store, row, enabled=True)
                    self.assertIs(proposal is not None, valid)
                    if valid:
                        self.assertEqual(proposal.project, "Cedar Atlas")
                        self.assertTrue(
                            revalidate_ingestion_proposal(self.store, proposal)
                        )

    def test_legacy_expiration_is_exclusive_and_invalid_times_fail_closed(self):
        row = self.store.remember(
            "Project: Amber Dock. Relay transport and recovery.",
            "user",
            t_valid="2019-12-31T00:00:00Z",
        )
        with patch(
            "palimpsest.domains.cognition.ingestion_topics._now",
            return_value=datetime(2020, 1, 1, tzinfo=timezone.utc),
        ):
            original = derive_ingestion_topics(self.store, row, enabled=True)
            self.assertIsNotNone(original)
            for stamp, valid in (
                ("2020-01-02", True),
                ("2020-01-01", False),
                ("not-a-date", False),
                ("0001-01-01T00:00:00+10:00", False),
            ):
                with self.subTest(stamp=stamp):
                    with self.store._connection(write=True) as db:
                        db.execute(
                            "INSERT OR REPLACE INTO retention(fact_id, expires_at, policy) VALUES(?, ?, ?)",
                            (row["id"], stamp, "test"),
                        )
                    self.assertIs(
                        revalidate_ingestion_proposal(self.store, original), valid
                    )

    def test_revalidation_rejects_expiry_and_preference_revocation(self):
        accepted = self.store.remember(
            "Project: Valley Link. Receiver telemetry tracks path timing and alignment.",
            "synthetic:expiry-control",
            t_valid="2020-01-01T00:00:00Z",
        )
        proposal = derive_ingestion_topics(self.store, accepted, enabled=True)
        with self.store._connection(write=True) as db:
            db.execute(
                "INSERT INTO retention(fact_id, expires_at, policy) VALUES(?, ?, ?)",
                (accepted["id"], "2030-01-01T00:00:00Z", "synthetic-test"),
            )
        for year, valid in ((2029, True), (2030, False), (2031, False)):
            with patch(
                "palimpsest.domains.cognition.ingestion_topics._now",
                return_value=datetime(year, 1, 1, tzinfo=timezone.utc),
            ):
                self.assertIs(
                    revalidate_ingestion_proposal(self.store, proposal), valid
                )

        preference = self.store.remember(
            "Project: Valley Link. Receiver telemetry tracks path timing and alignment.",
            "synthetic:revocation-control",
            memory_type="preference",
        )
        revoked_proposal = derive_ingestion_topics(self.store, preference, enabled=True)
        self.store.update_preference(preference["id"], "revoked")
        self.assertFalse(revalidate_ingestion_proposal(self.store, revoked_proposal))


if __name__ == "__main__":
    unittest.main()
