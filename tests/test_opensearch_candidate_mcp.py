import asyncio
import json
import unittest
from unittest.mock import patch

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from starlette.testclient import TestClient

from adapters.opensearch_authority_mcp import AuthorityCredentials, create_authority_app
from adapters.opensearch_candidate_mcp import register_candidate_tools
from palimpsest.opensearch_aggregate import OpenSearchAggregate
from palimpsest.opensearch_authority import OpenSearchAuthority
from palimpsest.opensearch_candidates import OpenSearchCandidateService
from tests.test_opensearch_aggregate import Fixture
from tests.test_opensearch_authority import Embeddings, OpenSearchFixture


class CandidateToolTests(unittest.TestCase):
    def setUp(self):
        backend = Fixture()
        self.aggregate = OpenSearchAggregate(backend, "synthetic", "candidate-mcp-test")
        self.aggregate.initialize()
        self.service = OpenSearchCandidateService(self.aggregate)
        authority_backend = OpenSearchFixture()
        self.authority = OpenSearchAuthority(authority_backend, Embeddings(), "synthetic", "candidate-mcp-test")
        self.authority.initialize()
        self.server = FastMCP("candidate-tools")
        self.calls = []

        async def invoke(method, *args, write=False, operation=None):
            self.calls.append((write, operation))
            if not write:
                raise AssertionError("candidate tools require write credentials")
            return method(*args)

        self.invoke = invoke

    def test_explicit_opt_in_registers_only_review_tools(self):
        self.assertEqual(register_candidate_tools(self.server, None, invoke=self.invoke), ())
        self.assertEqual(asyncio.run(self.server.list_tools()), [])

        names = register_candidate_tools(self.server, self.service, aggregate_store=self.aggregate,
                                         authority_store=self.authority, invoke=self.invoke, actor="reviewer")
        self.assertEqual(set(names), {"candidate_capture", "candidate_inspect", "candidate_approve", "candidate_recover", "candidate_reject", "capture_consent_inspect", "capture_consent_history", "capture_consent_set"})
        tools = {tool.name: tool for tool in asyncio.run(self.server.list_tools())}
        self.assertTrue(all(tool.annotations.readOnlyHint is False for tool in tools.values()))
        self.assertIn("facts", tools["candidate_capture"].inputSchema["properties"])

    def test_registered_authority_http_denies_reader_and_allows_opt_in_writer(self):
        source = OpenSearchAuthority(OpenSearchFixture(), Embeddings(), 'synthetic', 'candidate-mcp-test')
        source.initialize()
        app = create_authority_app(source, AuthorityCredentials('r' * 32, 'w' * 32, source.workspace),
                                   candidate_service=self.service)
        with patch('sqlite3.connect', side_effect=AssertionError('no SQLite')), TestClient(
                app, base_url='http://127.0.0.1:15301', client=('127.0.0.1', 12345)) as client:
            def call(token, name, arguments):
                response = client.post('/mcp', headers={'Accept': 'application/json, text/event-stream',
                                       'Authorization': 'Bearer ' + token * 32}, json={'jsonrpc': '2.0', 'id': 1,
                                       'method': 'tools/call', 'params': {'name': name, 'arguments': arguments}})
                result = response.json()['result']
                if not result.get('isError') and 'structuredContent' not in result:
                    result['structuredContent'] = json.loads(result['content'][0]['text'])
                return result

            payload = {'turn_id': 'turn', 'content': 'Original source', 'facts': ['A proposal', 'Rejected proposal'], 'request_id': 'capture'}
            self.assertTrue(call('r', 'candidate_capture', payload)['isError'])
            captured_result = call('w', 'candidate_capture', payload)['structuredContent']
            captured, rejected = captured_result['candidates']
            self.assertNotIn('content', captured)
            self.assertTrue(call('r', 'candidate_inspect', {'candidate_id': captured['id']})['isError'])
            inspected = call('w', 'candidate_inspect', {'candidate_id': captured['id']})['structuredContent']
            self.assertEqual(inspected['content'], 'A proposal')
            approved = call('w', 'candidate_approve', {'candidate_id': captured['id'],
                            'confirmed_content_sha256': captured['confirmation_sha256'], 'request_id': 'approve'})
            self.assertEqual(approved['structuredContent']['status'], 'approved')
            rejected_result = call('w', 'candidate_reject', {'candidate_id': rejected['id'], 'request_id': 'reject'})
            self.assertEqual(rejected_result['structuredContent']['status'], 'rejected')
            recalled = call('w', 'memory_search_hybrid', {'query': 'A proposal', 'limit': 5})
            self.assertIn('A proposal', [row['content'] for row in recalled['structuredContent']['results']])
            absent = call('w', 'memory_search_hybrid', {'query': 'Rejected proposal', 'limit': 5})
            self.assertNotIn('Rejected proposal', [row['content'] for row in absent['structuredContent']['results']])

    def test_consent_controls_are_authenticated_and_versioned(self):
        register_candidate_tools(self.server, self.service, aggregate_store=self.aggregate,
                                 authority_store=self.authority, invoke=self.invoke, actor="reviewer")
        tools = {tool.name for tool in asyncio.run(self.server.list_tools())}
        self.assertTrue({"capture_consent_inspect", "capture_consent_set", "capture_consent_history"} <= tools)
        async def run():
            initial = await self.server.call_tool("capture_consent_inspect", {})
            changed = await self.server.call_tool("capture_consent_set", {
                "state": "paused", "denied_categories": ["preference"], "retention": "durable",
                "existing_history": "retain", "source": "user:synthetic", "expected_version": 0})
            replay = await self.server.call_tool("capture_consent_history", {"limit": 10})
            return initial[1], changed[1], replay[1]
        initial, changed, history = asyncio.run(run())
        self.assertEqual(initial["version"], 0)
        self.assertFalse(initial["explicit"])
        self.assertEqual(changed["state"], "paused")
        self.assertEqual(changed["version"], 1)
        self.assertEqual([item["version"] for item in history["results"]], [1])
        self.assertTrue(all(write for write, _ in self.calls))

    def test_candidate_tools_require_a_distinct_explicit_aggregate_store(self):
        with self.assertRaisesRegex(ValueError, "explicitly configured aggregate store"):
            register_candidate_tools(self.server, self.service, invoke=self.invoke)
        authority = type("Authority", (), {"backend": self.aggregate.backend,
                            "scope": self.aggregate.scope})()
        with self.assertRaisesRegex(ValueError, "separate OpenSearch store"):
            register_candidate_tools(self.server, self.service, aggregate_store=self.aggregate,
                                     authority_store=authority, invoke=self.invoke)
        self.assertEqual(asyncio.run(self.server.list_tools()), [])

    def test_capture_and_inspect_are_write_only_and_project_no_internal_payload(self):
        register_candidate_tools(self.server, self.service, aggregate_store=self.aggregate,
                                 authority_store=self.authority, invoke=self.invoke, actor="reviewer")
        # Exercise handlers directly through FastMCP; obtain the id from the response payload.
        async def run():
            captured = await self.server.call_tool("candidate_capture", {
                "turn_id": "turn-1", "content": "source text", "facts": ["A proposal"], "request_id": "capture-1"})
            import json
            result = json.loads(captured[0].text)
            candidate = result["candidates"][0]
            inspected = await self.server.call_tool("candidate_inspect", {"candidate_id": candidate["id"]})
            return candidate, json.loads(inspected[0].text)
        candidate, inspected = asyncio.run(run())
        self.assertNotIn("content", candidate)
        self.assertEqual(inspected["content"], "A proposal")
        self.assertNotIn("memory_id", inspected)
        self.assertNotIn("turn_aggregate_id", inspected)
        self.assertEqual(self.calls, [(True, "candidate_capture"), (True, "candidate_inspect")])

    def test_approval_confirmation_required_and_rejection_stays_nonrecallable(self):
        register_candidate_tools(self.server, self.service, aggregate_store=self.aggregate,
                                 authority_store=self.authority, invoke=self.invoke, actor="reviewer")
        async def run():
            captured = self.service.capture("turn-2", "source", ["approve me", "reject me"], request_id="capture-2")
            approve, reject = captured["candidates"]
            with self.assertRaises(ToolError):
                await self.server.call_tool("candidate_approve", {
                    "candidate_id": approve["id"], "confirmed_content_sha256": "0" * 64, "request_id": "bad"})
            approved = await self.server.call_tool("candidate_approve", {
                "candidate_id": approve["id"], "confirmed_content_sha256": approve["confirmation_sha256"], "request_id": "approve-2"})
            recovered = await self.server.call_tool("candidate_recover", {
                "candidate_id": approve["id"], "confirmed_content_sha256": approve["confirmation_sha256"], "request_id": "approve-2"})
            rejected = await self.server.call_tool("candidate_reject", {
                "candidate_id": reject["id"], "request_id": "reject-2"})
            return json.loads(approved[0].text), json.loads(recovered[0].text), json.loads(rejected[0].text), approve, reject
        approved, recovered, rejected, approve, reject = asyncio.run(run())
        self.assertEqual(self.service.inspect(approve["id"])["status"], "approved")
        self.assertEqual(self.service.inspect(reject["id"])["status"], "rejected")
        self.assertNotIn("content", approved)
        self.assertEqual(recovered["authority_memory_id"], approved["authority_memory_id"])
        self.assertEqual(rejected["status"], "rejected")
        self.assertTrue(all(write for write, _ in self.calls))


if __name__ == "__main__":
    unittest.main()
