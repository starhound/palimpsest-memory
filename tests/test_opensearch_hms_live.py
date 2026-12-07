"""Live contract tests for typed BSC records in disposable OpenSearch."""
import os
import unittest
import uuid

from palimpsest.native_search_backends import NativeOpenSearchVectorStore
from palimpsest.opensearch_authority import OpenSearchAuthority
from palimpsest.opensearch_hms import OpenSearchBSC
from tests.test_opensearch_authority import Embeddings

PORT = os.environ.get("PALIMPSEST_TEST_OPENSEARCH_PORT")


@unittest.skipUnless(PORT, "requires disposable loopback OpenSearch")
class OpenSearchBscLiveTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(PORT.isascii() and PORT.isdecimal())
        self.index = "palimpsest-bsc-contract-" + uuid.uuid4().hex
        self.backend = NativeOpenSearchVectorStore(
            f"http://127.0.0.1:{int(PORT)}", self.index, 2
        )
        root = self.backend._request("GET", "/", root=True)
        self.assertEqual(root["cluster_name"], "palimpsest-authority-contract-test")
        self.assertEqual(root["version"]["number"], "3.9.0")
        template = "/_index_template/" + self.index
        self.backend._request("PUT", template, {
            "index_patterns": [self.index, self.index + '-bsc'],
            "template": {"settings": {"number_of_replicas": 0}},
        }, root=True)
        self.addCleanup(self.backend._request, "DELETE", template, root=True, allow_not_found=True)
        self.addCleanup(self.backend._request, "DELETE", "", allow_not_found=True)
        self.authority = OpenSearchAuthority(
            self.backend, Embeddings(), "bsc-contract", "synthetic"
        )
        self.authority.initialize()
        self.bsc = OpenSearchBSC(self.authority)
        self.addCleanup(self.bsc.backend._request, "DELETE", "", allow_not_found=True)

    def test_typed_association_write_and_scope_gated_recall(self):
        row = self.authority.remember("Cedar | owner | Mira", "synthetic")
        indexed = self.bsc.write(row["id"])
        projection = self.bsc.backend._request('GET', '/_doc/' + indexed['id'])['_source']
        self.assertFalse({'subject', 'relation', 'value', 'episode', 'position'} & projection.keys())
        recalled = self.bsc.recall_association("Cedar", "owner")
        self.assertEqual([r["value"] for r in recalled["results"]], ["Mira"])
        self.assertEqual(recalled["results"][0]["bsc_value_similarity"], 1.0)
        foreign_index = "palimpsest-bsc-foreign-" + uuid.uuid4().hex
        foreign_backend = NativeOpenSearchVectorStore(
            f"http://127.0.0.1:{int(PORT)}", foreign_index, 2
        )
        template = "/_index_template/" + foreign_index
        foreign_backend._request("PUT", template, {
            "index_patterns": [foreign_index, foreign_index + '-bsc'],
            "template": {"settings": {"number_of_replicas": 0}},
        }, root=True)
        self.addCleanup(foreign_backend._request, "DELETE", template, root=True, allow_not_found=True)
        self.addCleanup(foreign_backend._request, "DELETE", "", allow_not_found=True)
        foreign = OpenSearchAuthority(foreign_backend, Embeddings(), "foreign", "synthetic")
        foreign.initialize()
        foreign_bsc = OpenSearchBSC(foreign)
        self.addCleanup(foreign_bsc.backend._request, "DELETE", "", allow_not_found=True)
        self.assertEqual(foreign_bsc.recall_association("Cedar", "owner")["results"], [])
        self.assertEqual(foreign_bsc.backend._request('GET', '', allow_not_found=True)['status'], 404)

    def test_typed_sequence_write_and_recall(self):
        row = self.authority.remember("Cedar | step:2 | board the train", "synthetic")
        association = self.bsc.recall_association("Cedar", "step:2")
        self.assertEqual([(r["id"], r["value"]) for r in association["results"]],
                         [(row["id"], "board the train")])
        self.assertEqual(self.bsc.write(row["id"])["kind"], "sequence")
        self.assertEqual(self.bsc.recall_association("Cedar", "step:2"), association)
        packet = self.bsc.recall_sequence("Cedar")
        self.assertEqual([(r["position"], r["value"]) for r in packet["results"]],
                         [(2, "board the train")])

    def test_unstructured_or_forgotten_sources_are_denied_for_typed_write(self):
        plain = self.authority.remember("An unstructured synthetic note.", "synthetic")
        with self.assertRaisesRegex(ValueError, "not an explicit BSC"):
            self.bsc.write(plain["id"])
        structured = self.authority.remember("Cedar | owner | Mira", "synthetic")
        self.authority.forget(structured["id"], 1)
        with self.assertRaisesRegex(ValueError, "memory not available"):
            self.bsc.write(structured["id"])

    def test_obsolete_and_forgotten_supporting_revisions_never_resurface(self):
        row = self.authority.remember("Cedar | owner | Mira", "synthetic")
        self.bsc.write(row["id"])
        self.authority.correct(row["id"], "Cedar | owner | Noor", "synthetic", 1)
        # The old record cannot authorize the new revision; only the admitted
        # current literal can supply the missing exact projection in memory.
        results = self.bsc.recall_association("Cedar", "owner")["results"]
        self.assertEqual([(r["revision"], r["value"]) for r in results], [(2, "Noor")])
        key = self.bsc._key(row["id"], 2)
        self.assertIs(self.bsc.backend._request("GET", "/_doc/" + key, allow_not_found=True)["found"], False)
        self.bsc.write(row["id"])
        self.assertEqual([r["value"] for r in self.bsc.recall_association("Cedar", "owner")["results"]], ["Noor"])
        self.authority.forget(row["id"], 2)
        self.assertEqual(self.bsc.recall_association("Cedar", "owner")["results"], [])
