"""Event timestamps alone cannot establish a completed action on that day."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import UUID

from palimpsest.security import CredentialRegistry

from palimpsest.cognition import Native
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified


class CalendarActionTests(unittest.TestCase):
    def setUp(self):
        home = self.enterContext(tempfile.TemporaryDirectory())
        self.store = Store(Path(home) / "events.db", "demo", "desk")
        reader = CredentialRegistry(self.store).provision("reader", "test", "desk")
        self.source = Native(self.store, reader["token"])

    def event(self, content, day="2025-05-08"):
        return remember_verified(
            self.store, content, "user", t_valid=day + "T12:00:00Z"
        )["id"]

    def ask(self, query, limit=5):
        return self.source.fused_candidates(
            query, lanes=("temporal",), limit=limit, abstain=True
        )

    def test_conflicting_action_dates_do_not_override_metadata_or_fill_budget(self):
        self.event("The orange shift began on 2025-05-07.")
        self.event("The green shift started on May 7, 2025.")
        self.event("The violet shift started yesterday.")
        self.event("The yellow shift started before 2025-05-08.")
        self.event("The grey shift began at noon.", day="2025-05-07")
        query = "What began on 2025-05-08?"
        self.assertEqual(self.ask(query), {"status": "abstained", "results": []})
        current = self.event("The blue shift started on May 8, 2025.")
        for question in (
            query,
            "What started on May 8, 2025?",
            "What started on May  8, 2025?",
        ):
            with self.subTest(question=question):
                self.assertEqual(
                    [r["id"] for r in self.ask(question, 1)["results"]], [current]
                )

    def test_speculation_is_not_a_completed_event(self):
        self.event("The survey might have ended at dusk.")
        self.event("The census would have finished at noon.")
        self.event("The evening watch never ended.")
        self.event("Has the morning watch finished?")
        query = "What ended on 2025-05-08?"
        self.assertEqual(self.ask(query), {"status": "abstained", "results": []})
        ident = self.event("The winter season finished at noon.")
        self.assertEqual([r["id"] for r in self.ask(query)["results"]], [ident])

    def test_timestamp_cannot_hide_a_conflicting_day(self):
        self.event("The delivery started at 2025-05-07T12:00:00Z.")
        self.event("The audit began at 2025-05-09T03:00:00+01:00.")
        self.event("The inspection began at 2025-05-08T00:30:00+02:00.")
        self.event("The launch started before 2025-05-08T13:00:00Z.")
        self.event("The reception started at 2025-05-08T25:00:00Z.")
        self.event("The concert began at 2025-05-07T12:00:00Zinvalid.")
        query = "What started on 2025-05-08?"
        self.assertEqual(self.ask(query), {"status": "abstained", "results": []})
        ident = self.event("The pickup began at 2025-05-08T13:00:00Z.")
        offset = self.event("The check began at 2025-05-09T00:30:00+02:00.")
        self.assertCountEqual(
            [r["id"] for r in self.ask(query)["results"]], [ident, offset]
        )

    def test_contracted_and_qualified_hypotheses_are_not_events(self):
        self.event("The meeting could've ended at noon.")
        self.event("The review might\u2019ve finished at dawn.")
        self.event("The drill may already have ended.")
        query = "What finished on 2025-05-08?"
        self.assertEqual(self.ask(query), {"status": "abstained", "results": []})
        ident = self.event("The drill had already ended.")
        self.assertEqual([r["id"] for r in self.ask(query)["results"]], [ident])

    def test_uncertain_reports_and_expectations_do_not_establish_a_start(self):
        query = "What started on 2025-05-08?"
        for claim in (
            "The survey probably started at noon.",
            "The watch apparently began at dawn.",
            "The race was expected to have started.",
            "The review was supposed to have started.",
            "The shift almost started at noon.",
            "The inspection is believed to have started.",
        ):
            with self.subTest(claim=claim):
                ident = self.event(claim)
                try:
                    self.assertEqual(
                        self.ask(query), {"status": "abstained", "results": []}
                    )
                finally:
                    self.store.forget(ident)
        confirmed = self.event("The watch started earlier than expected.")
        self.assertEqual([r["id"] for r in self.ask(query)["results"]], [confirmed])

    def test_action_filter_precedes_the_temporal_lane_cap(self):
        with patch("palimpsest.store.uuid") as generator:
            generator.uuid4.side_effect = (UUID(int=i) for i in range(1, 10000))
            ids = {
                self.event(f"Shift {i} probably started at noon.") for i in range(64)
            }
            witness = self.event("The evening shift began at dusk.")
        self.assertEqual(len(ids), 64)
        self.assertGreater(witness, max(ids))
        result = self.ask("What started on 2025-05-08?", 1)
        self.assertEqual([r["id"] for r in result["results"]], [witness])
        self.store.forget(witness)
        self.assertEqual(
            self.ask("What started on 2025-05-08?", 1),
            {"status": "abstained", "results": []},
        )

    def test_plain_calendar_lookup_still_uses_event_metadata(self):
        ident = self.event("The log describes a race that began on 2025-05-01.")
        self.assertEqual(
            [r["id"] for r in self.ask("What happened on 2025-05-08?")["results"]],
            [ident],
        )
