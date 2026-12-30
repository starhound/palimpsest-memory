"""Synthetic Native regressions for affirmative actor/action/object support."""

import tempfile
import unittest
from pathlib import Path

from palimpsest.cognition import Native
from palimpsest.domains.cognition.cog_token import OnnxMiniLMEncoder, default_model_dir
from palimpsest.fused_structured import structured_candidates
from palimpsest.security import CredentialRegistry
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified


@unittest.skipUnless(
    (Path(default_model_dir()) / "model.onnx").is_file(), "offline model unavailable"
)
class FusedActorRoleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.encoder = OnnxMiniLMEncoder(default_model_dir())
        cls.encoder.encode(["synthetic actor role test readiness"])

    def run_native(self, query, contents):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "actors.db", "synthetic", "desk")
            actor = CredentialRegistry(store).provision("synthetic", "test", "desk")
            native = Native(store, actor["token"])
            native._fused_dense_encoder = self.encoder
            native._fused_dense_encoder_key = (
                str(Path(default_model_dir()).resolve()),
                self.encoder.name,
            )
            ids = [remember_verified(store, text, "user")["id"] for text in contents]
            result = native.fused_candidates(query, abstain=True)
            return ids, result

    def test_actor_composes_only_the_affirmative_agent_action_object(self):
        query = "Who maintains the station pump?"
        rows = [
            {"id": "nella", "content": "Nella Voss keeps the station pump running."},
            {"id": "oren", "content": "Oren Pike repairs the station pump."},
            {
                "id": "tavi",
                "content": "Tavi Ren does not keep the station pump running.",
            },
            {"id": "mira", "content": "Mira Sol is a beekeeper."},
        ]
        candidates = structured_candidates(query, rows, {"dense"}) or []
        self.assertEqual([row["id"] for row in candidates], ["nella"])

    def test_actor_is_bound_to_affirmative_action_and_object(self):
        query = "Who maintains the station pump?"
        contents = [
            "Nella Voss keeps the station pump running.",
            "Oren Pike repairs the station pump.",
            "Tavi Ren does not keep the station pump running.",
        ]
        ids, result = self.run_native(query, contents)
        self.assertEqual(result.get("status"), "supported")
        self.assertEqual([row["id"] for row in result["results"]], [ids[0]])

    def test_missing_action_or_object_role_abstains(self):
        _, result = self.run_native(
            "Who maintains the station pump?",
            [
                "Nella Voss keeps the station pump in a cupboard.",
                "Mira never maintained the station pump.",
                "Eli repaired a hose near the station pump.",
            ],
        )
        self.assertEqual(result, {"status": "abstained", "results": []})

    def test_maintenance_does_not_promote_a_related_object(self):
        query = "Who maintains the station pump?"
        related = [
            "Dana Green maintains the station pump manual.",
            "Casey King maintains the station pump's records.",
            "Rosa Brown maintains the station pump-inventory database.",
        ]
        _, missing = self.run_native(query, related)
        self.assertEqual(missing, {"status": "abstained", "results": []})
        ids, result = self.run_native(
            query, related + ["Leah Miles maintains the station pump every week."]
        )
        self.assertEqual([row["id"] for row in result["results"]], [ids[-1]])

    def test_feature_owner_paraphrase(self):
        ids, result = self.run_native(
            "Which person is responsible for keeping the hall timepiece working?",
            [
                "Dana Green, a mechanic, keeps the hall clock running.",
                "Ian Birch keeps the hall clock in storage.",
                "Lou Mace keeps the hall lights running.",
            ],
        )
        self.assertEqual([row["id"] for row in result["results"]], [ids[0]])
