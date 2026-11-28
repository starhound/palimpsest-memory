"""Source-only publications resync graph inventory without fabricating activity."""

import base64
import tempfile
import unittest
from pathlib import Path

from palimpsest.collection_stream import CollectionStreams
from palimpsest.service import Service
from palimpsest.store import Store


class SourceCollectionStreamTests(unittest.TestCase):
    def test_source_revision_changes_only_its_authorized_graph_fingerprint(self):
        with tempfile.TemporaryDirectory() as folder:
            service = Service(
                Store(Path(folder) / "memory.db", namespace="test", workspace="team")
            )
            service.security.provision(
                "owner", "test", "team", "read-write", token="synthetic-owner"
            )
            service.security.provision(
                "other", "test", "team", "agent", token="synthetic-other"
            )
            owner = service.security.authenticate("synthetic-owner")
            other = service.security.authenticate("synthetic-other")
            source = service.dispatch(
                "source_register", {"label": "Private source"}, owner
            )
            streams = CollectionStreams(service)
            before = streams._whole_graph(owner)
            outsider = streams._whole_graph(other)
            result = service.dispatch(
                "source_upload",
                {
                    "source_id": source["source_id"],
                    "expected_generation": 0,
                    "filename": "policy.txt",
                    "mime_type": "text/plain",
                    "content_b64": base64.b64encode(
                        b"The source contains a newly published document."
                    ).decode(),
                },
                owner,
            )
            self.assertEqual(result["generation"], 1)
            after = streams._whole_graph(owner)
            self.assertNotEqual(before["fingerprint"], after["fingerprint"])
            self.assertEqual(before["inventory_nodes"], after["inventory_nodes"])
            self.assertEqual(before["nodes"], after["nodes"])
            self.assertEqual(
                outsider["fingerprint"], streams._whole_graph(other)["fingerprint"]
            )
            self.assertEqual(service.dispatch("source_list", {}, other)["sources"], [])


if __name__ == "__main__":
    unittest.main()
