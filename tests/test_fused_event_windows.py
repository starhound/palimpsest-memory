import tempfile
import unittest
from pathlib import Path

from palimpsest.cognition import Native
from palimpsest.security import CredentialRegistry
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified


class EventWindowTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        store = Store(Path(temp.name) / "events.db", "demo", "desk")
        actor = CredentialRegistry(store).provision("reader", "test", "desk")
        self.source = Native(store, actor["token"])
        self.ids = {}
        for day in (10, 14, 16, 18, 23):
            self.ids[day] = remember_verified(
                store,
                f"Harbor inspection log {day}: staff inspected a winch. Next review 2024-01-18.",
                "user",
                t_valid=f"2024-01-{day}T12:00:00Z",
            )["id"]
        remember_verified(
            store, "Hill inspection log.", "user", t_valid="2024-01-17T12:00:00Z"
        )
        remember_verified(
            store,
            "Harbor inspection restricted.",
            "user",
            t_valid="2024-01-17T12:00:00Z",
            visibility="private",
            owner_agent="other",
            owner_deployment="desk",
        )

    def test_window_membership_and_direction_before_limit(self):
        for query, days in (
            ("Which Harbor inspection occurred immediately before 2024-01-18?", [16]),
            ("Which Harbor inspection occurred after January 14, 2024?", [16, 18, 23]),
            ("What was the most recent Harbor inspection as of 2024-01-16?", [16]),
            (
                "List Harbor inspection events between 2024-01-14 and 2024-01-18.",
                [14, 16, 18],
            ),
            ("List Harbor inspection events between 2024-01-18 and 2024-01-14.", []),
            ("What Harbor inspection occurred before 2024-01-10?", []),
            ("Which Harbor inspection occurred after 2024-02-30?", []),
        ):
            with self.subTest(query=query):
                result = self.source.fused_candidates(
                    query, lanes=("lexical", "temporal"), abstain=True
                )
                self.assertEqual(result["status"], "supported" if days else "abstained")
                self.assertEqual(
                    [r["id"] for r in result["results"]], [self.ids[d] for d in days]
                )
                for row in result["results"]:
                    self.assertIn("temporal", row["candidate_sources"])

    def test_event_description_projection_preserves_subject_and_action(self):
        for query in (
            "Identify the action at Harbor dated 2024-01-14.",
            "For Harbor on 2024-01-14, what inspection task was completed?",
            "Read the Harbor entry dated 2024-01-14: what was logged?",
            "Which item was inspected at Harbor on 2024-01-14?",
        ):
            with self.subTest(query=query):
                result = self.source.fused_candidates(
                    query, lanes=("lexical", "temporal"), abstain=True
                )
                self.assertEqual([r["id"] for r in result["results"]], [self.ids[14]])
        for query in (
            "Which item was certified at Harbor on 2024-01-14?",
            "Identify the action at Hill dated 2024-01-14.",
            "Which instrument was calibrated at Harbor on 2024-01-14?",
            "What was moved at Harbor on 2024-01-14?",
            "Which component was replaced at Harbor on 2024-01-14?",
        ):
            with self.subTest(query=query):
                result = self.source.fused_candidates(
                    query, lanes=("lexical", "temporal"), abstain=True
                )
                self.assertEqual(result, {"status": "abstained", "results": []})

    def test_disabled_temporal_cannot_use_prose_dates(self):
        result = self.source.fused_candidates(
            "Which Harbor inspection occurred after 2024-01-14?",
            lanes=("lexical",),
            abstain=True,
        )
        self.assertEqual(result, {"status": "abstained", "results": []})
