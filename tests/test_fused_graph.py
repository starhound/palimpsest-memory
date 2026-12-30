"""Native end-to-end development probes for directed two-hop evidence.

All fixtures are synthetic and explicit; these are development regressions, not
held-out evaluation data. Each positive is paired with a plausible distractor
and a query whose unsupported endpoint must abstain.
"""

import tempfile
import unittest
from pathlib import Path

from palimpsest.cognition import Native
from palimpsest.domains.cognition.cog_token import OnnxMiniLMEncoder, default_model_dir
from palimpsest.fused_relations import retrieve_two_hop
from palimpsest.security import CredentialRegistry
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified


# (query, first hop, second hop, matching distractor, unsupported query)
CASES = (
    (
        "Where does the coordinator of the Alder project work?",
        "Tessa coordinates the Alder project.",
        "Tessa works in Lisbon.",
        "Tessa coordinates the Bracken project budget.",
        "What is Tessa's office phone number?",
    ),
    (
        "Who maintains the library used by Orion?",
        "Orion uses the Northstar library.",
        "Kaito maintains Northstar.",
        "Orion uses the Northstar console for deployment.",
        "Who authored the Northstar library?",
    ),
    (
        "Where does the pilot lead for Cedar work?",
        "Mara leads the Cedar pilot.",
        "Mara works in Delft.",
        "Mara leads the Birch pilot schedule.",
        "What is Mara's age?",
    ),
    (
        "Who repairs the pump assigned to the Vale station?",
        "Vale station assigned pump PX-17 to the night shift.",
        "Ivo repairs pump PX-17.",
        "Vale station assigned pump PX-18 to the night shift.",
        "Who purchased pump PX-17?",
    ),
    (
        "Where does the analyst reviewing the Lumen report live?",
        "Noor reviews the Lumen report.",
        "Noor lives in Oslo.",
        "Noor reviews the Mica report each Friday.",
        "What is Noor's salary?",
    ),
    (
        "Who inspects the generator supplied to the Marlin site?",
        "Marlin site supplies generator G-42 to Solace.",
        "Bea inspects generator G-42.",
        "Marlin site received generator G-43 from Solace.",
        "Who manufactured generator G-42?",
    ),
    (
        "Which team supports the database used by the Beacon service?",
        "Beacon service uses the Quartz database.",
        "Platform team supports Quartz.",
        "Beacon service uses the Onyx database for reports.",
        "What was the purchase date of the Quartz database?",
    ),
    (
        "Where does the manager of the Rowan exhibit work?",
        "Eli manages the Rowan exhibit.",
        "Eli works in Kyoto.",
        "Eli manages the Willow exhibit lighting.",
        "What did Eli eat yesterday?",
    ),
    (
        "Who delivers the material requested by the Summit lab?",
        "Summit lab requested material batch R-8.",
        "Aster Supply delivers material batch R-8.",
        "Summit lab requested material batch R-9.",
        "What color is batch R-8?",
    ),
    (
        "Which office houses the reviewer of the Delta filing?",
        "Pia reviews the Delta filing.",
        "West office houses Pia.",
        "Pia reviews the Echo filing before approval.",
        "What is Pia's email address?",
    ),
    (
        "Who calibrates the sensor installed at the Kestrel site?",
        "Kestrel site installed sensor SN-204.",
        "Jun calibrates sensor SN-204.",
        "Kestrel site installed sensor SN-205.",
        "What is the sensor's purchase price?",
    ),
    (
        "Where does the engineer managing the Iris migration work?",
        "Oren manages the Iris migration.",
        "Oren works in Tallinn.",
        "Oren manages the Nova migration timeline.",
        "What is Oren's phone number?",
    ),
)


class DirectedEvidenceBoundsTests(unittest.TestCase):
    def test_shared_name_alone_does_not_establish_a_role_or_a_location(self):
        for first, last in (
            ("Tessa reviews the Alder project.", "Tessa works in Lisbon."),
            (
                "Tessa coordinates the Alder project.",
                "Tessa works remotely each morning.",
            ),
            (
                "Tessa coordinates the Alder project.",
                "Tessa works on the Lisbon project.",
            ),
        ):
            rows = [
                dict(
                    id=str(i),
                    content=value,
                    candidate_sources=["dense"],
                    lane_status={"dense": "available"},
                )
                for i, value in enumerate((first, last))
            ]
            with self.subTest(first=first, last=last):
                self.assertEqual(
                    retrieve_two_hop(
                        "Where does the coordinator of the Alder project work?", rows
                    ),
                    [],
                )

    def test_graph_refuses_more_than_512_assertions(self):
        bridge_names = " ".join(f"N{i}" for i in range(33))
        content = ". ".join(f"Alder project manages {bridge_names}" for _ in range(16))
        row = {
            "id": "bounded",
            "content": content,
            "candidate_sources": ["lexical"],
            "lane_status": {"lexical": "available"},
        }
        self.assertEqual(retrieve_two_hop("Who manages the Alder project?", [row]), [])


@unittest.skipUnless(
    (Path(default_model_dir()) / "model.onnx").is_file(),
    "pinned offline semantic model is not installed",
)
class NativeDirectedGraphTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.encoder = OnnxMiniLMEncoder(default_model_dir())
        cls.encoder.encode(["synthetic native directed graph readiness"])

    def run_native(self, query, records):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "graph.db", "synthetic", "desk")
            actor = CredentialRegistry(store).provision("synthetic", "test", "desk")
            source = Native(store, actor["token"])
            source._fused_dense_encoder = self.encoder
            source._fused_dense_encoder_key = (
                str(Path(default_model_dir()).resolve()),
                self.encoder.name,
            )
            ids = [remember_verified(store, text, "user")["id"] for text in records]
            return ids, source.fused_candidates(query, abstain=True)

    def test_missing_or_private_endpoint_never_promotes_an_intermediate(self):
        for question, first, second, _, _ in CASES[:2]:
            with self.subTest(question=question), tempfile.TemporaryDirectory() as tmp:
                store = Store(Path(tmp) / "partial.db", "synthetic", "desk")
                actor = CredentialRegistry(store).provision("synthetic", "test", "desk")
                source = Native(store, actor["token"])
                source._fused_dense_encoder = self.encoder
                source._fused_dense_encoder_key = (
                    str(Path(default_model_dir()).resolve()),
                    self.encoder.name,
                )
                remember_verified(store, first, "user")
                before = source.fused_candidates(question, abstain=True)
                remember_verified(
                    store,
                    second,
                    "user",
                    visibility="private",
                    owner_agent="someone-else",
                    owner_deployment="desk",
                )
                self.assertEqual(
                    source.fused_candidates(question, abstain=True), before
                )
                self.assertEqual(before, {"status": "abstained", "results": []})

    def test_twelve_synthesis_pairs_return_both_directed_witnesses_and_reject_controls(
        self,
    ):
        self.assertGreaterEqual(len(CASES), 12)
        for query, first, second, distractor, unsupported in CASES:
            with self.subTest(query=query):
                ids, result = self.run_native(query, [first, second, distractor])
                self.assertEqual(result.get("status"), "supported")
                self.assertEqual(
                    {r["id"] for r in result.get("results", [])},
                    set(ids[:2]),
                    [
                        (r.get("id"), r.get("content"))
                        for r in result.get("results", [])
                    ],
                )
                self.assertEqual(len(result["results"]), 2)
                self.assertEqual([r["id"] for r in result["results"]], ids[:2])
                _, negative = self.run_native(unsupported, [first, second, distractor])
                self.assertEqual(negative, {"status": "abstained", "results": []})


if __name__ == "__main__":
    unittest.main()
