import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from palimpsest.security import CredentialRegistry

from palimpsest.cognition import Native
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified


class FusedRetrievalPrivacyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(Path(self.temp.name) / "store.db", "demo", "desk")
        self.registry = CredentialRegistry(self.store)
        actor = self.registry.provision("one", "test", "desk")
        self.source = Native(self.store, actor["token"])

    def remember(self, content, **kwargs):
        row = self.store.remember(content, "user", **kwargs)
        self.store.provenance_repair(row["id"], source_ref="synthetic-test")
        return row["id"]

    def test_lookup_wrappers_keep_literal_event_and_requested_field(self):
        target = self.remember("ZX-412: the boiler was inspected.", t_valid="2024-01-08T12:00:00Z")
        self.remember("ZX-4120: cost on 2024-01-08 was $90.", t_valid="2024-01-09T12:00:00Z")
        for query in (
            "What does the note for ZX-412 say?",
            "Pull up the details for ZX-412.",
            "Which note was saved on January 8, 2024?",
            "Show me the notes from 2024-01-08.",
            "Retrieve the notes for ZX-412.",
            "What entry was saved on 2024-01-08?",
            "List the records from January 8, 2024.",
        ):
            with self.subTest(query=query):
                result = self.source.fused_candidates(query, lanes=("lexical", "temporal"), abstain=True)
                self.assertEqual(result["status"], "supported")
                self.assertEqual([r["id"] for r in result["results"]], [target])
        for query in (
            "What does the note for ZX-412 say about cost?",
            "Pull up the details for ZX-4121.",
            "Which maintenance note was saved on January 8, 2024?",
            "Show me the cost notes from 2024-01-08.",
            "Who saved the note on 2024-01-08?",
        ):
            with self.subTest(query=query):
                result = self.source.fused_candidates(query, lanes=("lexical", "temporal"), abstain=True)
                self.assertEqual(result, {"status": "abstained", "results": []})

    def test_serial_number_requires_a_value_not_a_denial(self):
        self.require_dense_model()
        for text in (
            "Canoe inventory lists blue paddles but no serial number for a missing paddle.",
            "Equipment AC-271 has serial number unknown.",
            "Equipment AC-271 has no serial number recorded.",
        ):
            self.remember(text)
        for query in ("What was the serial number of the missing blue canoe paddle?",
                      "What is the serial number of equipment AC-271?"):
            with self.subTest(query=query):
                self.assertEqual(self.source.fused_candidates(query, abstain=True),
                                 {"status": "abstained", "results": []})
        target = self.remember("Equipment AC-271 has serial number: B-928.")
        result = self.source.fused_candidates("What is the serial number of equipment AC-271?", abstain=True)
        self.assertEqual([r["id"] for r in result["results"]], [target])

    def test_ablations_exclude_disabled_lanes(self):
        remember_verified(self.store, "Juniper release plan", "user")
        result = self.source.fused_candidates("Juniper", lanes=("lexical",))
        self.assertEqual(result[0]["candidate_sources"], ["lexical"])
        self.assertNotIn("bsc_similarity", result[0])
        with self.assertRaises(ValueError):
            self.source.fused_candidates("Juniper", lanes=("unknown",))

    def test_nonaffirmative_authority_returns_unavailable(self):
        unauthenticated = Native(self.store, "not-a-real-token")
        self.assertEqual(
            unauthenticated.fused_candidates("Juniper"),
            {"status": "unavailable"},
        )

    def test_available_pinned_encoder_adds_real_dense_lane(self):
        from palimpsest.domains.cognition.cog_token import (
            OnnxMiniLMEncoder,
            default_model_dir,
        )

        if not (Path(default_model_dir()) / "model.onnx").is_file():
            self.skipTest("optional pinned encoder not installed")
        OnnxMiniLMEncoder(default_model_dir()).encode(["semantic evidence probe"])
        positive = remember_verified(
            self.store,
            "Juniper retirement plan predicts lower costs in the following year",
            "user",
        )

        result = self.source.fused_candidates(
            "Juniper future savings projection", limit=5
        )

        candidate = next(row for row in result if row["id"] == positive["id"])
        self.assertIn("dense", candidate["candidate_sources"])
        self.assertIn("dense_similarity", candidate)

    def test_opt_in_abstention_filters_weak_tail_not_supported_candidate(self):
        self.require_dense_model()
        positive = remember_verified(
            self.store,
            "Juniper retirement plan predicts lower costs in the following year",
            "user",
        )
        remember_verified(self.store, "Juniper quarterly weather report for coastal storms", "user")
        with patch("palimpsest.cognition.FUSED_DENSE_ABSTAIN_THRESHOLD", 0.45):
            decision = self.source.fused_candidates(
                "Juniper future savings projection", limit=5, abstain=True
            )
        self.assertEqual(decision["status"], "supported")
        self.assertIn(positive["id"], {row["id"] for row in decision["results"]})
        self.assertTrue(all(row.get("dense_similarity", -1) >= 0.45 for row in decision["results"]))

    def test_literal_lookup_revalidates_the_matching_revision(self):
        saved = remember_verified(self.store, "Tracking ticket ZV-9152 cleared customs.", "user")
        remember_verified(self.store, "Tracking ticket ZV-9153 cleared customs.", "user")
        query = "ZV-9152"
        kwargs = {"abstain": True, "lanes": ("lexical",), "limit": 1}
        positive = self.source.fused_candidates(query, **kwargs)
        self.assertEqual(positive["status"], "supported")
        self.assertEqual([r["id"] for r in positive["results"]], [saved["id"]])
        original = self.source.snapshot_times

        def revoke(ids, *, partial=False):
            with self.store.transaction() as db:
                db.execute("UPDATE memories SET status='inactive' WHERE id=?", (saved["id"],))
            return original(ids, partial=partial)

        with patch.object(self.source, "snapshot_times", side_effect=revoke) as check:
            result = self.source.fused_candidates(query, **kwargs)
        check.assert_called_once()
        self.assertEqual(result, {"status": "abstained", "results": []})

    def test_dated_subject_needs_matching_event_not_a_date_in_prose(self):
        target = remember_verified(self.store, "Silverpine opened its depot.", "user",
                                   t_valid="2024-04-21T12:00:00Z")
        remember_verified(self.store, "Silverpine announced a vote for 2024-04-21.", "user",
                          t_valid="2024-04-20T12:00:00Z")
        remember_verified(self.store, "Sandbank closed the library.", "user",
                          t_valid="2024-04-21T12:00:00Z")
        result = self.source.fused_candidates("What happened to Silverpine on 2024-04-21?",
                                              lanes=("lexical", "temporal"), abstain=True)
        self.assertEqual(result["status"], "supported")
        self.assertEqual([r["id"] for r in result["results"]], [target["id"]])

    def test_rejected_shortlist_is_refilled_before_result_limit(self):
        self.require_dense_model()
        for color in ("blue", "red", "green", "gold", "purple", "yellow", "grey"):
            remember_verified(self.store, f"Northwind warehouse alarm in the {color} wing.", "user")
        query = "Northwind warehouse alarm"
        first = self.source.fused_candidates(query, limit=5)
        self.assertEqual(len(first), 5)
        vetoed = {row["id"] for row in first}
        # Isolate shortlist pagination from the semantic policy under test elsewhere.
        with patch("palimpsest.cognition._topic_only_hits", return_value=vetoed):
            result = self.source.fused_candidates(query, limit=1, abstain=True)
        self.assertEqual(result["status"], "supported")
        self.assertEqual(len(result["results"]), 1)
        self.assertNotIn(result["results"][0]["id"], vetoed)

    def test_shared_topic_does_not_supply_a_missing_attribute(self):
        self.require_dense_model()
        installation = remember_verified(
            self.store, "The Northwind warehouse alarm was installed in May.", "user"
        )
        query = "What is the Northwind warehouse alarm code?"
        raw = self.source.fused_candidates(query)
        self.assertEqual(raw[0]["id"], installation["id"])
        self.assertGreater(raw[0]["dense_similarity"], 0.45)
        self.assertEqual(self.source.fused_candidates(query, abstain=True),
                         {"status": "abstained", "results": []})
        code = remember_verified(self.store, "Northwind warehouse alarm code: 8315.", "user")
        supported = self.source.fused_candidates(query, abstain=True)
        self.assertEqual([r["id"] for r in supported["results"]], [code["id"]])

    def test_explicit_constraints_survive_high_similarity(self):
        self.require_dense_model()
        for text in ("Swift courier handled parcel PT-481.",
                     "The current Harbor backup location is Dublin."):
            remember_verified(self.store, text, "user")
        for question in ("Which courier handled parcel PT-482?",
                         "What was the previous Harbor backup location?"):
            with self.subTest(question=question):
                self.assertEqual(self.source.fused_candidates(question, abstain=True),
                                 {"status": "abstained", "results": []})
        for fact, question in (
            ("Swift courier handled parcel PT-482.", "What happened to parcel PT-482?"),
            ("The previous Harbor backup location was Oslo.",
             "What was the previous Harbor backup location?"),
        ):
            saved = remember_verified(self.store, fact, "user")
            decision = self.source.fused_candidates(question, abstain=True)
            self.assertEqual([row["id"] for row in decision["results"]], [saved["id"]])

    def test_calendar_action_requires_both_event_time_and_action(self):
        day = "2024-08-16T12:00:00Z"
        opening = remember_verified(self.store, "The river watch began at dawn.", "user", t_valid=day)
        remember_verified(self.store, "The annual audit ended at noon.", "user", t_valid=day)
        remember_verified(self.store, "A new shift began at dusk.", "user",
                          t_valid="2024-08-17T12:00:00Z")
        remember_verified(self.store, "The evening shift never started.", "user", t_valid=day)
        result = self.source.fused_candidates(
            "What started on 2024-08-16?", lanes=("temporal",), abstain=True
        )
        self.assertEqual(result["status"], "supported")
        self.assertEqual([r["id"] for r in result["results"]], [opening["id"]])
        absent = self.source.fused_candidates(
            "What ended on 2024-08-17?", lanes=("temporal",), abstain=True
        )
        self.assertEqual(absent, {"status": "abstained", "results": []})

    def test_opt_in_abstention_rejects_all_weak_candidates(self):
        self.require_dense_model()
        remember_verified(self.store, "Juniper retirement plan predicts lower costs", "user")
        with patch("palimpsest.cognition.FUSED_DENSE_ABSTAIN_THRESHOLD", 0.99):
            decision = self.source.fused_candidates(
                "Juniper future savings projection", abstain=True
            )
        self.assertEqual(decision["status"], "abstained")
        self.assertEqual(decision["results"], [])

    def require_dense_model(self):
        from palimpsest.domains.cognition.cog_token import default_model_dir

        if not (Path(default_model_dir()) / "model.onnx").is_file():
            self.skipTest("optional pinned encoder not installed")

    def test_missing_model_is_unavailable_not_abstained(self):
        from palimpsest.domains.cognition import cog_token
        remember_verified(self.store, "Juniper evidence", "user")
        with patch.object(cog_token, "default_model_dir", return_value=str(Path(self.temp.name) / "missing")):
            decision = self.source.fused_candidates("Juniper evidence", abstain=True)
        self.assertEqual(decision, {"status": "unavailable"})

    def test_missing_local_model_reports_dense_lane_unavailable(self):
        from palimpsest.domains.cognition import cog_token

        positive = remember_verified(self.store, "Juniper local evidence", "user")
        with patch.object(
            cog_token,
            "default_model_dir",
            return_value=str(Path(self.temp.name) / "missing"),
        ):
            result = self.source.fused_candidates("Juniper evidence", limit=5)

        candidate = next(row for row in result if row["id"] == positive["id"])
        self.assertNotIn("dense", candidate["candidate_sources"])
        self.assertEqual(candidate["lane_status"]["dense"], "unavailable")

    def test_explicit_query_date_matches_scoped_temporal_evidence(self):
        positive = remember_verified(
            self.store,
            "Juniper budget approved",
            "user",
            t_valid="2026-12-20T10:00:00Z",
        )

        result = self.source.fused_candidates("Juniper on 2026-12-20", limit=5)

        candidate = next(row for row in result if row["id"] == positive["id"])
        self.assertIn("temporal", candidate["candidate_sources"])
        self.assertEqual(candidate["temporal_evidence"], "2026-12-20")

    def test_calendar_lookup_uses_exact_event_day_not_text_similarity(self):
        event = remember_verified(self.store, "Maple census", "user", t_valid="2023-08-17T08:00:00Z")
        remember_verified(self.store, "Events on 2023-08-17", "user", t_valid="2023-08-16T05:00:00Z")
        for query in ("Events on 2023-08-17", "2023-08-17", "What occurred on 2023-08-17?"):
            result = self.source.fused_candidates(query, lanes=("temporal", "lexical"), limit=1, abstain=True)
            self.assertEqual(result["status"], "supported")
            self.assertEqual([r["id"] for r in result["results"]], [event["id"]])
        missing = self.source.fused_candidates("Events on 2023-08-18", lanes=("temporal",), abstain=True)
        self.assertEqual(missing, {"status": "abstained", "results": []})
        specific = self.source.fused_candidates("Flight delays on 2023-08-17", lanes=("temporal",), abstain=True)
        self.assertEqual(specific, {"status": "unavailable"})

    def test_entities_are_matched_only_after_native_eligibility(self):
        positive = remember_verified(self.store, "Quarterly status update", "user")
        with self.store.transaction() as db:
            db.execute(
                "INSERT INTO memory_entities(memory_id,entity_name) VALUES(?,?)",
                (positive["id"], "Juniper"),
            )
        rows = self.source.fused_candidates("Juniper", limit=5)
        match = next(row for row in rows if row["id"] == positive["id"])
        self.assertIn("entity", match["candidate_sources"])
        self.assertEqual(match["entity_match_score"], 1.0)

    def test_scoped_pool_receives_real_bsc_scores(self):
        positive = remember_verified(self.store, "Juniper vectorized evidence", "user")
        rows = self.source.fused_candidates("Juniper vectorized", limit=5)
        selected = next(row for row in rows if row["id"] == positive["id"])
        self.assertEqual(selected["native_hms_status"], "scored")
        self.assertIn("bsc_similarity", selected)
        self.assertEqual(selected["bsc_dimensions"], 8192)

    def test_revoked_top_candidate_is_refilled_from_fresh_eligible_pool(self):
        top = remember_verified(self.store, "Juniper alpha beta first", "user")
        fallback = remember_verified(self.store, "Juniper alpha second", "user")
        original = self.source.snapshot_times
        changed = False

        def revoke_before_first_recheck(ids, *, partial=False):
            nonlocal changed
            if not changed:
                changed = True
                with self.store.transaction() as db:
                    db.execute(
                        "UPDATE memories SET status='inactive' WHERE id=?", (top["id"],)
                    )
            return original(ids, partial=partial)

        self.source.snapshot_times = revoke_before_first_recheck
        result = self.source.fused_candidates("Juniper alpha beta", limit=1)
        self.assertEqual([row["id"] for row in result], [fallback["id"]])

    def test_conflicted_and_superseded_records_never_enter_any_lane(self):
        positive = remember_verified(self.store, "Juniper current account", "user")
        conflicted = remember_verified(self.store, "Juniper disputed account", "user")
        superseded = remember_verified(self.store, "Juniper superseded account", "user")
        with self.store.transaction() as db:
            db.execute(
                "UPDATE memories SET conflict_status='unresolved' WHERE id=?",
                (conflicted["id"],),
            )
            db.execute(
                "UPDATE memories SET stale_status='superseded' WHERE id=?",
                (superseded["id"],),
            )

        result = self.source.fused_candidates("Juniper account", limit=5)

        self.assertIn(positive["id"], {row["id"] for row in result})
        self.assertNotIn(conflicted["id"], {row["id"] for row in result})
        self.assertNotIn(superseded["id"], {row["id"] for row in result})

    def test_hidden_records_do_not_change_whole_fused_response(self):
        visible = remember_verified(self.store, "Juniper private-only evidence", "user")
        self.assertIsNotNone(visible)
        self.assertTrue(visible["id"])
        visible_only = self.source.fused_candidates("Juniper", limit=1)
        self.assertTrue(visible_only, "paired privacy test requires a visible positive")
        self.assertEqual(visible_only[0]["id"], visible["id"])

        hidden = remember_verified(
            self.store,
            "Juniper private-only evidence with rank displacement",
            "user",
            visibility="private",
            owner_agent="another-agent",
            owner_deployment="test",
        )
        hidden_id = hidden["id"]
        with_hidden = self.source.fused_candidates("Juniper", limit=1)

        self.assertEqual(with_hidden, visible_only)
        self.assertNotIn(hidden_id, json.dumps(with_hidden))


if __name__ == "__main__":
    unittest.main()
