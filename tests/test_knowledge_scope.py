"""Source sharing and reviewed-memory visibility are separate explicit choices."""

import base64
import tempfile
import unittest
from pathlib import Path

from palimpsest.service import Service
from palimpsest.store import Store


class KnowledgeScopeTests(unittest.TestCase):
    def test_workspace_memory_requires_current_source_access(self):
        with tempfile.TemporaryDirectory() as folder:
            service = Service(
                Store(Path(folder) / "memory.db", namespace="test", workspace="team")
            )
            for agent, role in [("owner", "admin"), ("agent", "agent")]:
                service.security.provision(
                    agent, "test", "team", role, token="synthetic-" + agent
                )
            owner = service.security.authenticate("synthetic-owner")
            reader = service.security.authenticate("synthetic-agent")
            source = service.dispatch(
                "source_register",
                {"label": "Shared policy", "acl": [{"workspace": "team"}]},
                owner,
            )
            service.dispatch(
                "source_upload",
                {
                    "source_id": source["source_id"],
                    "expected_generation": 0,
                    "filename": "policy.txt",
                    "mime_type": "text/plain",
                    "content_b64": base64.b64encode(
                        b"Workspacecalibration happens every thirty days."
                    ).decode(),
                },
                owner,
            )
            hit = service.dispatch(
                "source_search", {"query": "Workspacecalibration"}, reader
            )["results"][0]

            def approve(visibility=None):
                proposal = service.dispatch(
                    "source_memory_propose",
                    {
                        "statement": "Workspacecalibration happens every thirty days.",
                        "evidence": [{"chunk_id": hit["chunk_id"]}],
                    },
                    owner,
                )
                args = {
                    "proposal_id": proposal["proposal_id"],
                    "decision": "approve",
                    "evidence_hash": proposal["evidence_hash"],
                }
                if visibility is not None:
                    args["visibility"] = visibility
                return service.dispatch("source_memory_review", args, owner)

            private = approve()
            self.assertEqual(private["visibility"], "private")
            self.assertEqual(
                service.dispatch(
                    "search_hybrid", {"query": "Workspacecalibration"}, reader
                )["results"],
                [],
            )
            shared = approve("workspace")
            found = service.dispatch(
                "search_hybrid", {"query": "Workspacecalibration"}, reader
            )["results"]
            self.assertEqual([row["id"] for row in found], [shared["memory_id"]])
            service.dispatch(
                "source_acl_update",
                {"source_id": source["source_id"], "acl": []},
                owner,
            )
            self.assertEqual(
                service.dispatch(
                    "source_search", {"query": "Workspacecalibration"}, reader
                )["results"],
                [],
            )
            self.assertEqual(
                service.dispatch(
                    "search_hybrid", {"query": "Workspacecalibration"}, reader
                )["results"],
                [],
            )
            self.assertTrue(
                service.dispatch(
                    "search_hybrid", {"query": "Workspacecalibration"}, owner
                )["results"]
            )


if __name__ == "__main__":
    unittest.main()
