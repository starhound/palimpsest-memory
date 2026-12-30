"""Fresh synthetic paraphrase and unsupported-detail fused recall checks."""

import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from palimpsest.cognition import Native
from palimpsest.domains.cognition.cog_token import OnnxMiniLMEncoder, default_model_dir
from palimpsest.security import CredentialRegistry
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified


# Frozen, fresh development cases: each pair has one supported paraphrase and
# a same-topic unsupported-detail contrast. Never use these as blind evidence.
CASES = (
    (
        "dev22-owner-paraphrase",
        "Who was in charge of the Alder clinic freezer?",
        "Responsibility for the Alder clinic freezer belonged to Dr. Nia Patel.",
        "What was the Alder clinic freezer's serial number?",
        "Dr. Nia Patel was responsible for the Alder clinic freezer inspection.",
    ),
    (
        "dev22-cause-paraphrase",
        "What led to the Harbor gateway outage?",
        "The Harbor gateway outage resulted from an expired signing certificate.",
        "Which signing algorithm did the Harbor gateway use?",
        "The Harbor gateway outage resulted from an expired signing certificate.",
    ),
    (
        "dev22-fix-paraphrase",
        "How was the Juniper pump issue resolved?",
        "Replacing the inlet valve restored the Juniper pump to normal operation.",
        "How many hours did the Juniper pump repair take?",
        "Replacing the inlet valve restored the Juniper pump to normal operation.",
    ),
    (
        "dev22-causal-paraphrase",
        "What set off the Harbor incident?",
        "The Harbor gateway outage resulted from an expired signing certificate.",
        "Which signing algorithm did the Harbor gateway use?",
        "The Harbor gateway outage resulted from an expired signing certificate.",
    ),
)
CASES_SHA256 = "d46cb35c497ae9ac803df515ad294b9943e135ad53c5089acd7384c3a5521aae"


@unittest.skipUnless(
    (Path(default_model_dir()) / "model.onnx").is_file(),
    "pinned offline semantic model is not installed",
)
class FusedGeneralizationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        model_dir = Path(default_model_dir())
        cls.encoder = OnnxMiniLMEncoder(model_dir)
        cls.encoder.encode(["frozen synthetic fused generalization readiness"])

    def run_case(self, positive_query, evidence, negative_query, distractor):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "generalization.db", "synthetic", "desk")
            actor = CredentialRegistry(store).provision("synthetic", "test", "desk")
            source = Native(store, actor["token"])
            source._fused_dense_encoder = self.encoder
            source._fused_dense_encoder_key = (
                str(Path(default_model_dir()).resolve()), self.encoder.name
            )
            supported_id = remember_verified(store, evidence, "user")["id"]
            distractor_id = remember_verified(store, distractor, "user")["id"]
            positive = source.fused_candidates(positive_query, abstain=True)
            negative = source.fused_candidates(negative_query, abstain=True)
            return supported_id, distractor_id, positive, negative

    def run_single_query(self, query, content):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "causal-guard.db", "synthetic", "desk")
            actor = CredentialRegistry(store).provision("synthetic", "test", "desk")
            source = Native(store, actor["token"])
            source._fused_dense_encoder = self.encoder
            source._fused_dense_encoder_key = (
                str(Path(default_model_dir()).resolve()), self.encoder.name
            )
            record_id = remember_verified(store, content, "user")["id"]
            result = source.fused_candidates(query, abstain=True)
            return record_id, result

    def test_incident_does_not_imply_an_outage(self):
        expected, result = self.run_single_query(
            "What set off the Harbor incident?",
            "The Harbor fire incident resulted from a defective switch.",
        )
        self.assertEqual([row["id"] for row in result["results"]], [expected])

    def test_causal_paraphrase_rejects_wrong_event_and_negated_cause(self):
        query = "What set off the Harbor incident?"
        positive = "The Harbor gateway outage resulted from an expired signing certificate."
        wrong_event = (
            "The Harbor clinic renovation was delayed because the permit was late."
        )
        negated_cause = (
            "The Harbor gateway outage did not result from an expired certificate; "
            "it followed a planned restart."
        )
        expected, supported = self.run_single_query(query, positive)
        self.assertEqual(supported.get("status"), "supported")
        self.assertIn(expected, {row["id"] for row in supported["results"]})
        for case_id, evidence in (
            ("wrong-event", wrong_event),
            ("negated-cause", negated_cause),
            ("contraction", negated_cause.replace("did not", "didn't")),
        ):
            with self.subTest(case_id=case_id):
                _, negative = self.run_single_query(query, evidence)
                self.assertEqual(negative, {"status": "abstained", "results": []})

    def test_frozen_paraphrases_recall_supported_evidence_without_detail_hallucination(self):
        self.assertEqual(
            hashlib.sha256(
                json.dumps(CASES, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest(),
            CASES_SHA256,
        )
        hits = 0
        false_returns = 0
        for case_id, pos_q, evidence, neg_q, distractor in CASES:
            with self.subTest(case_id=case_id):
                expected, distractor_id, positive, negative = self.run_case(
                    pos_q, evidence, neg_q, distractor
                )
                hits += int(
                    positive.get("status") == "supported"
                    and expected in {row["id"] for row in positive.get("results", [])}
                )
                false_returns += int(bool(negative.get("results")))
                self.assertEqual(positive.get("status"), "supported")
                self.assertIn(expected, {row["id"] for row in positive["results"]})
                self.assertEqual(negative, {"status": "abstained", "results": []})
                self.assertNotEqual(expected, distractor_id)
        self.assertEqual(hits, len(CASES))
        self.assertEqual(false_returns, 0)


if __name__ == "__main__":
    unittest.main()
