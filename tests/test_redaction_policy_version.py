"""Redaction policy versioning: new captures carry the current version, historical
receipts replay verbatim under the version that produced them. Synthetic data only."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import palimpsest.source_turns as source_turns
from palimpsest.identity import Identity
from palimpsest.redaction import HISTORICAL_POLICY_VERSIONS, POLICY_VERSION, redact
from palimpsest.service import Service
from palimpsest.store import Store

PREVIOUS = "capture-redaction-v1"


class RedactionPolicyVersionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "synthetic.db"
        self.owner = Identity("owner", "deploy", "w")

    def service(self):
        return Service(Store(self.path, namespace="n", workspace="w"))

    def capture(self, svc, turn, text, request_id=None):
        args = dict(conversation_id="c", session_id="s", turn_id=turn, content=text)
        if request_id:
            args["request_id"] = request_id
        return svc.dispatch("ingest_turn", args, principal=self.owner)

    def test_version_constants_are_explicit(self):
        # Semantics changed in ca2da4c (syntactic IP validation, operator vs
        # address): the version must not stay pinned to the original policy.
        self.assertEqual(POLICY_VERSION, "capture-redaction-v2")
        self.assertEqual(HISTORICAL_POLICY_VERSIONS, (PREVIOUS,))
        self.assertNotIn(POLICY_VERSION, HISTORICAL_POLICY_VERSIONS)
        self.assertEqual(source_turns.POLICY_VERSION, POLICY_VERSION)

    def test_new_receipts_and_explanations_carry_current_version(self):
        svc = self.service()
        receipt = self.capture(svc, "t1", "remember that I prefer tea.")
        self.assertEqual(receipt["evidence"]["redaction_policy"], POLICY_VERSION)
        self.assertEqual(receipt["candidate"]["explanation"]["redaction_policy_version"], POLICY_VERSION)
        explained = svc.dispatch("candidate_explain", {"id": receipt["candidate_id"]}, principal=self.owner)
        self.assertEqual(explained["explanation"]["redaction_policy_version"], POLICY_VERSION)
        rejected = self.capture(svc, "t2", "password=synthetic-pass-v2")
        self.assertEqual(rejected["status"], "rejected_secret")
        self.assertEqual(rejected["evidence"]["redaction_policy"], POLICY_VERSION)

    def test_historical_v1_receipts_replay_verbatim_after_version_bump(self):
        # Simulate evidence captured by the previous policy, then replay it with
        # the current module (and after a restart). The stored receipt is the
        # replay; it is never rewritten to the new version and never conflicts.
        with patch.object(source_turns, "POLICY_VERSION", PREVIOUS):
            svc = self.service()
            old_candidate = self.capture(svc, "t1", "remember that I prefer tea.", request_id="r1")
            old_secret = self.capture(svc, "t2", "password=synthetic-pass-v1", request_id="r2")
        self.assertEqual(old_candidate["evidence"]["redaction_policy"], PREVIOUS)
        self.assertEqual(old_candidate["candidate"]["explanation"]["redaction_policy_version"], PREVIOUS)
        self.assertEqual(old_secret["evidence"]["redaction_policy"], PREVIOUS)
        self.assertEqual(source_turns.POLICY_VERSION, POLICY_VERSION)

        svc = self.service()
        for request_id in (None, "r1", "r1"):
            self.assertEqual(self.capture(svc, "t1", "remember that I prefer tea.", request_id=request_id), old_candidate)
        for request_id in (None, "r2"):
            self.assertEqual(self.capture(svc, "t2", "password=synthetic-pass-v1", request_id=request_id), old_secret)
        explained = svc.dispatch("candidate_explain", {"id": old_candidate["candidate_id"]}, principal=self.owner)
        self.assertEqual(explained["explanation"]["redaction_policy_version"], PREVIOUS)

        with svc.store._connection() as db:
            stored = {row["source_turn_id"]: json.loads(row["receipt_json"])
                      for row in db.execute("SELECT source_turn_id, receipt_json FROM source_turn_receipts")}
        self.assertEqual(stored[old_candidate["source_turn_id"]], old_candidate)
        self.assertEqual(stored[old_secret["source_turn_id"]], old_secret)
        self.assertNotIn(POLICY_VERSION, json.dumps(stored))

        fresh = self.capture(svc, "t3", "remember that I prefer coffee.")
        self.assertEqual(fresh["evidence"]["redaction_policy"], POLICY_VERSION)
        self.assertEqual(fresh["candidate"]["explanation"]["redaction_policy_version"], POLICY_VERSION)

    def test_policy_version_is_not_part_of_receipt_identity(self):
        # Reclassified-under-v2 text does not change the replay of a v1 receipt:
        # identity is the scope/turn tuple plus content commitment, not the
        # policy version, so a bump cannot manufacture identity conflicts.
        text = "the `::` operator is handy"  # released by v2; quarantined by v1
        with patch.object(source_turns, "POLICY_VERSION", PREVIOUS), \
                patch.object(source_turns, "redact_secrets", lambda t: ("[REDACTED_SECRET]", True)):
            old = self.capture(self.service(), "t1", text, request_id="r1")
        self.assertEqual(old["status"], "rejected_secret")
        self.assertEqual(old["evidence"]["redaction_policy"], PREVIOUS)
        self.assertEqual(redact(text), (text, False))
        svc = self.service()
        self.assertEqual(self.capture(svc, "t1", text), old)
        self.assertEqual(self.capture(svc, "t1", text, request_id="r1"), old)
        with svc.store._connection() as db:
            row = db.execute("SELECT status, redaction, redacted_content FROM source_turns").fetchone()
        self.assertEqual((row["status"], row["redaction"], row["redacted_content"]),
                         ("rejected_secret", "secret_detected", "[REDACTED_SECRET]"))


if __name__ == "__main__":
    unittest.main()
