"""Reviewed project candidate rejection is owner-bound and single-transition."""

import concurrent.futures
import hashlib
import tempfile
import threading
import unittest
from pathlib import Path

from contracts.operations import IdempotencyConflict
from palimpsest.identity import Identity
from palimpsest.service import Service
from palimpsest.store import Store


class CandidateRejectionReviewTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(
            Path(self.temp.name) / "review.sqlite3", namespace="ns", workspace="ws"
        )
        self.service = Service(self.store)
        self.owner = Identity("reviewer", "deploy", "ws")
        self.other = Identity("other", "deploy", "ws")
        self.foreign_workspace = Identity("reviewer", "deploy", "another-workspace")
        proposed = self.service.dispatch(
            "candidate_propose_batch",
            {
                "content": "Release review conversation",
                "source": "conversation-1",
                "facts": [
                    "Keep release notes until approval",
                    "Do not publish draft notes",
                    "Use the approved repository mirror for release builds",
                ],
            },
            principal=self.owner,
        )
        self.candidate_id = proposed["candidates"][0]["id"]
        self.sibling_id = proposed["candidates"][1]["id"]
        self.unrelated_candidate_id = proposed["candidates"][2]["id"]

    def tearDown(self):
        self.temp.cleanup()

    def receipt_snapshot(self):
        with self.store._connection() as db:
            receipts = [
                tuple(row)
                for row in db.execute(
                    "SELECT * FROM source_turn_receipts ORDER BY source_turn_id"
                )
            ]
            turns = [
                tuple(row)
                for row in db.execute("SELECT * FROM source_turns ORDER BY id")
            ]
            return receipts, turns

    def test_rejection_reason_is_owner_bound_stable_and_preserves_receipt(self):
        unrelated_candidate = self.store.candidate_inspect(self.unrelated_candidate_id)
        approved = self.service.dispatch(
            "candidate_review_approve",
            {
                "id": self.unrelated_candidate_id,
                "confirmed_content_sha256": hashlib.sha256(
                    unrelated_candidate["content"].encode()
                ).hexdigest(),
            },
            principal=self.owner,
        )
        unrelated_facts = self.store.list_facts()
        self.assertEqual(len(unrelated_facts), 1)
        before = self.receipt_snapshot()
        with self.assertRaisesRegex(ValueError, "cannot be empty"):
            self.service.dispatch(
                "candidate_reject",
                {
                    "id": self.candidate_id,
                    "error": "   ",
                },
                principal=self.owner,
            )
        with self.assertRaises(PermissionError):
            self.service.dispatch(
                "candidate_reject",
                {
                    "id": self.candidate_id,
                    "error": "not relevant",
                },
                principal=self.other,
            )
        with self.assertRaises((KeyError, PermissionError)):
            self.service.dispatch(
                "candidate_reject",
                {
                    "id": self.candidate_id,
                    "error": "wrong workspace",
                },
                principal=self.foreign_workspace,
            )
        self.assertEqual(
            self.store.candidate_inspect(self.candidate_id)["status"], "pending"
        )

        result = self.service.dispatch(
            "candidate_reject",
            {
                "id": self.candidate_id,
                "error": "Outside this project scope",
                "request_id": "reject-1",
            },
            principal=self.owner,
        )
        self.assertEqual(
            (result["status"], result["error"]),
            ("rejected", "Outside this project scope"),
        )
        replay = self.service.dispatch(
            "candidate_reject",
            {
                "id": self.candidate_id,
                "error": "Outside this project scope",
                "request_id": "reject-1",
            },
            principal=self.owner,
        )
        self.assertEqual(replay, result)
        self.assertEqual(
            self.service.dispatch(
                "candidate_reject",
                {
                    "id": self.candidate_id,
                    "error": "Outside this project scope",
                    "request_id": "reject-2",
                },
                principal=self.owner,
            )["error"],
            "Outside this project scope",
        )
        with self.assertRaises(IdempotencyConflict):
            self.service.dispatch(
                "candidate_reject",
                {
                    "id": self.candidate_id,
                    "error": "A different explanation",
                },
                principal=self.owner,
            )
        self.assertEqual(
            self.store.candidate_inspect(self.candidate_id)["error"],
            "Outside this project scope",
        )
        self.assertEqual(
            self.receipt_snapshot(),
            before,
            "review records a decision without rewriting captured source evidence",
        )
        self.assertEqual(
            self.store.list_facts(),
            unrelated_facts,
            "rejection does not delete unrelated facts or promote itself",
        )
        self.assertEqual(
            self.store.candidate_inspect(self.sibling_id)["status"], "pending"
        )
        self.assertEqual(approved["status"], "approved")

    def test_concurrent_reasons_have_one_atomic_pending_transition(self):
        barrier = threading.Barrier(3)

        def reject(reason):
            barrier.wait()
            return self.service.dispatch(
                "candidate_reject",
                {
                    "id": self.candidate_id,
                    "error": reason,
                },
                principal=self.owner,
            )

        reasons = ("First reviewer decision", "Second reviewer decision")
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(reject, reason) for reason in reasons]
            barrier.wait()
            outcomes = []
            for future in futures:
                try:
                    outcomes.append(future.result())
                except IdempotencyConflict as error:
                    outcomes.append(error)

        successes = [outcome for outcome in outcomes if isinstance(outcome, dict)]
        conflicts = [
            outcome for outcome in outcomes if isinstance(outcome, IdempotencyConflict)
        ]
        self.assertEqual(len(successes), 1)
        self.assertEqual(len(conflicts), 1)
        saved = self.store.candidate_inspect(self.candidate_id)
        self.assertEqual(saved["status"], "rejected")
        self.assertEqual(saved["error"], successes[0]["error"])

    def test_terminal_approval_cannot_be_rejected(self):
        candidate = self.store.candidate_inspect(self.candidate_id)
        self.service.dispatch(
            "candidate_review_approve",
            {
                "id": self.candidate_id,
                "confirmed_content_sha256": hashlib.sha256(
                    candidate["content"].encode()
                ).hexdigest(),
            },
            principal=self.owner,
        )
        with self.assertRaisesRegex(ValueError, "only pending candidates"):
            self.service.dispatch(
                "candidate_reject",
                {
                    "id": self.candidate_id,
                    "error": "Too late",
                },
                principal=self.owner,
            )
        self.assertEqual(
            self.store.candidate_inspect(self.candidate_id)["status"], "approved"
        )


if __name__ == "__main__":
    unittest.main()
