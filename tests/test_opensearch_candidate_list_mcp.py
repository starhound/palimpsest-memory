"""Candidate queue contract over the authenticated MCP app and disposable OpenSearch."""
import json
import os
import unittest
from unittest.mock import patch
from uuid import uuid4

from starlette.testclient import TestClient

from adapters.opensearch_authority_mcp import AuthorityCredentials, create_authority_app
from palimpsest.native_search_backends import NativeOpenSearchVectorStore
from palimpsest.opensearch_aggregate import OpenSearchAggregate
from palimpsest.opensearch_authority import OpenSearchAuthority
from palimpsest.opensearch_candidates import OpenSearchCandidateService
from tests.test_opensearch_authority import Embeddings

PORT = os.environ.get("PALIMPSEST_TEST_OPENSEARCH_PORT")
READER = "synthetic-candidate-list-reader-token"
WRITER = "synthetic-candidate-list-writer-token"


@unittest.skipUnless(PORT, "requires disposable loopback OpenSearch")
class CandidateListMCPTests(unittest.TestCase):
    def new_backend(self):
        self.assertEqual(PORT, "19273")
        index = "palimpsest-candidate-list-contract-" + uuid4().hex
        backend = NativeOpenSearchVectorStore("http://127.0.0.1:19273", index, 2)
        root = backend._request("GET", "/", root=True)
        self.assertEqual(root["cluster_name"], "palimpsest-authority-contract-test")
        self.assertEqual(root["version"]["distribution"], "opensearch")
        template = "/_index_template/" + index
        self.addCleanup(self.delete_and_verify, backend, template, root=True)
        self.assertIs(backend._request("PUT", template, {
            "index_patterns": [index], "template": {"settings": {"number_of_replicas": 0}},
        }, root=True)["acknowledged"], True)
        templates = backend._request("GET", template, root=True)["index_templates"]
        self.assertEqual([entry["name"] for entry in templates], [index])
        self.addCleanup(self.delete_and_verify, backend, "")
        return backend

    def delete_and_verify(self, backend, path, *, root=False):
        backend._request("DELETE", path, root=root, allow_not_found=True)
        result = backend._request("GET", path, root=root, allow_not_found=True)
        self.assertEqual(result["status"], 404)

    def setUp(self):
        self.enterContext(patch("sqlite3.connect", side_effect=AssertionError("SQLite forbidden")))
        self.aggregate = OpenSearchAggregate(self.new_backend(), "synthetic", "queue")
        self.aggregate.initialize()
        authority = OpenSearchAuthority(self.new_backend(), Embeddings(), "synthetic", "queue")
        authority.initialize()
        app = create_authority_app(authority, AuthorityCredentials(READER, WRITER, authority.workspace),
                                   candidate_service=OpenSearchCandidateService(self.aggregate))
        self.client = self.enterContext(TestClient(app, base_url="http://127.0.0.1:15301",
                                                   client=("127.0.0.1", 12345)))

    def rpc(self, method, params, token: str | None = WRITER):
        headers = {"Accept": "application/json, text/event-stream"}
        if token is not None:
            headers["Authorization"] = "Bearer " + token
        return self.client.post("/mcp", headers=headers,
                                json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})

    def call(self, name, args, *, token=WRITER, error=False):
        response = self.rpc("tools/call", {"name": name, "arguments": args}, token)
        self.assertEqual(response.status_code, 200)
        result = response.json()["result"]
        self.assertEqual(result.get("isError", False), error, result)
        if error:
            return result["content"][0]["text"]
        return result["structuredContent"] if "structuredContent" in result else json.loads(result["content"][0]["text"])

    def capture(self):
        return self.call("candidate_capture", {"turn_id": "synthetic-turn-id", "content": "Synthetic source text",
                        "facts": ["Synthetic amber", "Synthetic birch", "Synthetic cedar"],
                        "request_id": "synthetic-capture"})["candidates"]

    def test_writer_lists_scoped_metadata_and_filters_review_states(self):
        inventory = self.rpc("tools/list", {}).json()["result"]["tools"]
        self.assertIn("candidate_list", {tool["name"] for tool in inventory})
        args = {"name": "candidate_list", "arguments": {}}
        self.assertEqual(self.rpc("tools/call", args, token=None).status_code, 401)
        self.assertIn("write credential required", self.call("candidate_list", {}, token=READER, error=True))
        self.assertEqual(self.call("candidate_list", {})["candidates"], [])
        pending, approved, rejected = self.capture()
        approved = self.call("candidate_approve", {"candidate_id": approved["id"], "request_id": "approve",
                             "confirmed_content_sha256": approved["confirmation_sha256"]})
        rejected = self.call("candidate_reject", {"candidate_id": rejected["id"], "request_id": "reject"})
        expected = {"pending": pending, "approved": approved, "rejected": rejected}

        # Place a synthetic foreign-workspace candidate in the same concrete index.
        backend = self.aggregate.backend
        scoped_doc = self.aggregate._read(pending["id"])
        assert scoped_doc is not None
        doc = scoped_doc["_source"]
        foreign = OpenSearchAggregate(backend, self.aggregate.namespace, "foreign-workspace")
        foreign_id = foreign._doc_id(doc["resource_id"])
        response = backend._request("PUT", f"/_create/{foreign_id}?refresh=wait_for",
                                    {**doc, **foreign.scope})
        self.assertEqual(response["result"], "created")
        foreign_doc = foreign._read(pending["id"])
        assert foreign_doc is not None
        self.assertEqual(foreign_doc["_source"]["workspace"], "foreign-workspace")

        summaries = {state: {key: row[key] for key in ("id", "status", "revision", "confirmation_sha256")}
                     for state, row in expected.items()}
        self.assertEqual(self.call("candidate_list", {}), {"candidates": [pending], "next_after": None})
        for state, summary in summaries.items():
            with self.subTest(state=state):
                self.assertEqual(self.call("candidate_list", {"state": state})["candidates"], [summary])
        page = self.call("candidate_list", {"state": "all"})
        self.assertEqual(page, {"candidates": sorted(summaries.values(), key=lambda row: row["id"]),
                                "next_after": None})
        inspected = self.call("candidate_inspect", {"candidate_id": pending["id"]})
        self.assertEqual(inspected["content"], "Synthetic amber")

    def test_limit_and_scan_bound_with_continuation(self):
        captured = sorted(self.capture(), key=lambda row: row["id"])
        for bad in ({"limit": 0}, {"limit": 51}, {"limit": True}, {"limit": "1"},
                    {"state": "reviewed"}, {"after": "not-a-candidate-id"}, {"include_content": True}):
            with self.subTest(bad=bad):
                self.call("candidate_list", bad, error=True)
        first = self.call("candidate_list", {"limit": 1})
        self.assertEqual(first["candidates"], captured[:1])
        self.assertEqual(first["next_after"], captured[0]["id"])
        second = self.call("candidate_list", {"after": first["next_after"]})
        self.assertEqual(second["candidates"], captured[1:])
        self.assertIsNone(second["next_after"])

        self.call("candidate_reject", {"candidate_id": captured[0]["id"], "request_id": "reject-first"})
        with patch("palimpsest.opensearch_candidates._LIST_SCAN_LIMIT", 1):
            empty = self.call("candidate_list", {})
            self.assertEqual(empty["candidates"], [])
            self.assertEqual(empty["next_after"], captured[0]["id"])
            next_page = self.call("candidate_list", {"after": empty["next_after"]})
            self.assertEqual(next_page["candidates"], captured[1:2])

    def test_search_hit_requires_scoped_readback(self):
        first = min(self.capture(), key=lambda row: row["id"])
        backend = self.aggregate.backend
        real_request = backend._request
        doc_path = "/_doc/" + self.aggregate._doc_id(first["id"])

        def foreign_readback(method, path, *args, **kwargs):
            result = real_request(method, path, *args, **kwargs)
            if method == "GET" and path == doc_path:
                result["_source"]["workspace"] = "foreign-workspace"
            return result

        with patch.object(backend, "_request", side_effect=foreign_readback) as request:
            self.call("candidate_list", {}, error=True)
        self.assertTrue(any(call.args[:2] == ("GET", doc_path) for call in request.call_args_list))
