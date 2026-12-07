import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from starlette.testclient import TestClient

from adapters.opensearch_authority_mcp import AuthorityCredentials, create_authority_app
from adapters.opensearch_candidate_mcp import register_candidate_tools
from adapters.opensearch_credential_integration import (
    OpenSearchAuthorityCredentialAdapter,
)
from palimpsest.opensearch_aggregate import OpenSearchAggregate
from palimpsest.opensearch_authority import OpenSearchAuthority
from palimpsest.opensearch_candidates import OpenSearchCandidateService
from palimpsest.security import AuthenticationError, Principal
from tests.test_hermes_turn_capture import load_provider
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
        self.assertEqual(set(tools["candidate_capture_automatic"].inputSchema["required"]),
                         {"turn_id", "content", "facts", "request_id", "expected_consent_actor",
                          "expected_consent_version"})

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

    def automatic_client(self):
        class Registry:
            namespace, workspace = 'synthetic', 'candidate-mcp-test'

            def authenticate(self, token, workspace=None):
                identities = {'w' * 32: ('writer-one', 'read-write'),
                              'b' * 32: ('writer-two', 'read-write'), 'r' * 32: ('reader', 'agent')}
                if workspace != self.workspace or token not in identities:
                    raise AuthenticationError('unauthorized')
                actor, role = identities[token]
                return Principal(actor, 'agent', 'deployment', workspace, role, 'synthetic')

        app = create_authority_app(self.authority, OpenSearchAuthorityCredentialAdapter(Registry()),
                                   candidate_service=self.service)
        self.enterContext(patch('sqlite3.connect', side_effect=AssertionError('no SQLite')))
        return self.enterContext(TestClient(app, base_url='http://127.0.0.1:15301', client=('127.0.0.1', 12345)))

    def rpc(self, client, name, args, token='w'):
        result = client.post('/mcp', headers={'Accept': 'application/json, text/event-stream',
                             'Authorization': 'Bearer ' + token * 32}, json={
                                 'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                                 'params': {'name': name, 'arguments': args}}).json()['result']
        if result.get('isError'):
            raise RuntimeError(result['content'][0]['text'])
        return result.get('structuredContent') or json.loads(result['content'][0]['text'])

    def consent(self, client, version, *, token='w', state='active', retention='durable', denied=()):
        return self.rpc(client, 'capture_consent_set', {
            'state': state, 'denied_categories': list(denied), 'retention': retention,
            'existing_history': 'retain', 'source': 'synthetic', 'expected_version': version,
        }, token)

    def test_exhausted_consent_can_be_revoked_only_at_exact_version_by_owner(self):
        actor = 'writer-one'
        receipt = self.service._consent_default(actor, self.aggregate.namespace, self.aggregate.workspace)
        for version in range(1, 501):
            self.aggregate.create(self.service._consent_id(actor, version),
                                  {**receipt, 'version': version, 'explicit': True},
                                  request_id=f'fixture-consent-{version}')
        client = self.automatic_client()
        inspect = 'capture_consent_inspect'
        self.assertEqual(self.rpc(client, inspect, {})['version'], 500)
        with patch.object(self.service, 'capture_consent_set', wraps=self.service.capture_consent_set) as setter:
            # A reader at version zero must be stopped by the MCP write gate,
            # not by a mismatch between the reader's own history and v500.
            with self.assertRaisesRegex(RuntimeError, 'write credential required'):
                self.consent(client, 0, token='r', state='revoked')
            setter.assert_not_called()
        for token, version, state in (('b', 500, 'revoked'),
                                      ('w', 499, 'revoked'), ('w', 500, 'active'),
                                      ('w', 500, 'paused')):
            with self.subTest(token=token, version=version, state=state), self.assertRaises(RuntimeError):
                self.consent(client, version, token=token, state=state)
        self.assertEqual(self.rpc(client, inspect, {})['state'], 'active')
        revoked = self.consent(client, 500, state='revoked')
        self.assertEqual((revoked['version'], revoked['state'], revoked['actor']), (501, 'revoked', actor))
        self.assertEqual(self.rpc(client, inspect, {}), revoked)
        self.assertEqual(self.rpc(client, inspect, {}, token='b')['version'], 0)
        for version in (500, 501):
            with self.assertRaises(RuntimeError):
                self.consent(client, version, state='revoked')
        history = self.rpc(client, 'capture_consent_history', {'limit': 500})['results']
        self.assertEqual([item['version'] for item in history], list(range(501, 1, -1)))
        self.assertEqual(history[0], revoked)
        with self.assertRaises(RuntimeError):
            self.rpc(client, 'capture_consent_history', {'limit': 501})

    def capture_docs(self):
        return {key: doc['_source'] for key, doc in self.aggregate.backend.docs.items()
                if doc['_source']['resource_id'].startswith(('turn-', 'candidate-'))}

    def test_automatic_capture_requires_current_explicit_writer_grant_at_mcp(self):
        client = self.automatic_client()
        manual = {'turn_id': 'synthetic-turn', 'content': 'synthetic source',
                  'facts': ['synthetic proposal'], 'request_id': 'synthetic-request'}
        auto = {**manual, 'expected_consent_actor': 'writer-one', 'expected_consent_version': 1}
        tool = 'candidate_capture_automatic'
        for body in (manual, auto, {**auto, 'expected_consent_version': 0}):
            with self.assertRaises(RuntimeError):
                self.rpc(client, tool, body)
        # The legacy Hermes automatic request marker must not pass the manual tool.
        with self.assertRaises(RuntimeError):
            self.rpc(client, 'candidate_capture', {**manual, 'request_id': 'hermes-turn:synthetic'})
        self.assertEqual(self.capture_docs(), {})

        policy = self.consent(client, 0)
        self.assertEqual(self.rpc(client, 'capture_consent_inspect', {}), policy)
        self.consent(client, 0, token='b')  # Even an active grant at the same version is not interchangeable.
        for token, body in (('b', auto), ('r', auto), ('w', {**auto, 'expected_consent_version': True})):
            with self.assertRaises(RuntimeError):
                self.rpc(client, tool, body, token)
        self.assertEqual(self.capture_docs(), {})
        captured = self.rpc(client, tool, auto)
        persisted = self.capture_docs()
        self.assertEqual(len(persisted), 2)
        for row in persisted.values():
            self.assertEqual(row['payload']['automatic_consent'], {'actor': 'writer-one', 'version': 1})
        self.assertEqual(self.rpc(client, tool, auto), captured)
        with self.assertRaises(RuntimeError):
            self.rpc(client, 'candidate_capture', manual)  # Cannot replay an automatic turn as manual.
        with self.assertRaises(RuntimeError):
            self.rpc(client, tool, {**auto, 'expected_consent_actor': 'writer-two'}, token='b')
        with self.assertRaises(RuntimeError):
            self.rpc(client, tool, {**auto, 'facts': ['different synthetic proposal']})
        self.assertEqual(self.capture_docs(), persisted)

        self.consent(client, 1)  # A new active version rejects the old expectation, too.
        read = self.aggregate.get

        def unavailable(resource_id):
            if resource_id == self.service._consent_id('writer-one', 2):
                raise ValueError('synthetic malformed read, not a missing receipt')
            return read(resource_id)

        with patch.object(self.aggregate, 'get', side_effect=unavailable), self.assertRaises(RuntimeError):
            self.rpc(client, tool, {**auto, 'turn_id': 'fresh-turn'})
        with self.assertRaises(RuntimeError):
            self.rpc(client, tool, auto)
        with self.assertRaises(RuntimeError):  # No rebinding an existing turn to the new grant.
            self.rpc(client, tool, {**auto, 'expected_consent_version': 2})
        for version, change in enumerate(({'state': 'paused'}, {'denied': ('general',)},
                                          {'retention': 'no_capture'}, {'state': 'revoked'}), 2):
            self.consent(client, version, **change)
            with self.assertRaises(RuntimeError):
                self.rpc(client, tool, {**auto, 'turn_id': 'fresh-turn', 'expected_consent_version': version + 1})
        with self.assertRaises(RuntimeError):
            self.rpc(client, tool, auto)
        self.assertEqual(self.capture_docs(), persisted)

    def test_partial_automatic_capture_resumes_only_under_original_current_grant(self):
        client = self.automatic_client()
        self.consent(client, 0)
        tool = 'candidate_capture_automatic'
        create = self.aggregate.create

        def interrupt(resource_id, payload, **kwargs):
            if payload.get('content') == 'second proposal':
                raise RuntimeError('synthetic interruption')
            return create(resource_id, payload, **kwargs)

        def partial(turn):
            body = {'turn_id': turn, 'content': 'synthetic source', 'request_id': turn,
                    'facts': ['first proposal', 'second proposal'], 'expected_consent_actor': 'writer-one',
                    'expected_consent_version': 1}
            with patch.object(self.aggregate, 'create', side_effect=interrupt), self.assertRaises(RuntimeError):
                self.rpc(client, tool, body)
            return body

        resume = partial('resume-same-grant')
        self.assertEqual(len(self.capture_docs()), 2)
        self.assertEqual(len(self.rpc(client, tool, resume)['candidates']), 2)
        stale = partial('blocked-after-revocation')
        persisted = self.capture_docs()
        self.assertEqual(len(persisted), 5)
        self.consent(client, 1, state='revoked')
        with self.assertRaises(RuntimeError):
            self.rpc(client, tool, stale)
        self.assertEqual(self.capture_docs(), persisted)

    def test_primary_hermes_cli_captures_only_pending_proposals_with_current_grant(self):
        client = self.automatic_client()
        self.consent(client, 0)
        self.consent(client, 1)
        calls = []

        def route(tool, args, token):
            calls.append((tool, args, token))
            return self.rpc(client, tool, args, token)

        module = load_provider()
        writer = SimpleNamespace(namespace=self.authority.namespace, workspace=self.authority.workspace,
                                 _rpc=route, _write_token='w', health=lambda *, write: None)
        settings = SimpleNamespace(write_token_file='synthetic-writer')
        with patch.object(module.PalimpsestProvider, '_probe', return_value=(settings, '')), \
                patch.object(module, 'build_authority_client', return_value=writer):
            provider = module.PalimpsestProvider()
            proposal = 'Remember that I prefer synthetic tea.'
            for context in ({'platform': 'gateway', 'agent_context': 'primary'},
                            {'platform': 'cli', 'agent_context': 'subagent'},
                            {'platform': 'cli', 'agent_context': 'primary', 'parent_session_id': 'parent'}):
                provider.initialize('session', hermes_home='synthetic-home', **context)
                provider.sync_turn(proposal, '', session_id='session')
            self.assertEqual(calls, [])
            self.assertEqual(self.capture_docs(), {})
            provider.initialize('previous-session', hermes_home='synthetic-home', platform='cli', agent_context='primary')
            provider.initialize('session', hermes_home='synthetic-home', platform='cli', agent_context='primary')
            # A delayed callback from a previous session must not borrow the current route.
            for callback_session in ('previous-session', '', 'unrelated-session'):
                provider.sync_turn(proposal, '', session_id=callback_session)
            self.assertEqual(calls, [])
            self.assertEqual(self.capture_docs(), {})
            provider.sync_turn(proposal, '', session_id='session')
            provider.shutdown()
            provider.sync_turn('Remember that I prefer synthetic coffee.', '', session_id='session')

        self.assertEqual([(tool, token) for tool, _, token in calls],
                         [('capture_consent_inspect', 'w'), ('candidate_capture_automatic', 'w')])
        self.assertEqual(calls[1][1]['expected_consent_actor'], 'writer-one')
        self.assertEqual(calls[1][1]['expected_consent_version'], 2)
        self.assertEqual(len(self.capture_docs()), 2)
        for row in self.capture_docs().values():
            self.assertEqual(row['status'], 'pending')
            self.assertEqual(row['payload']['automatic_consent'], {'actor': 'writer-one', 'version': 2})
        self.assertEqual(self.authority.browse()['results'], [])

    def test_hermes_mcp_does_not_fall_back_when_grant_changes_after_inspection(self):
        client = self.automatic_client()
        self.consent(client, 0)
        calls = []

        def route(tool, args, token):
            calls.append(tool)
            result = self.rpc(client, tool, args, token)
            if tool == 'capture_consent_inspect':
                # Supersede the policy before enqueue; legacy manual capture would still allow this.
                self.consent(client, 1)
            return result

        writer = SimpleNamespace(namespace=self.authority.namespace, workspace=self.authority.workspace,
                                 _rpc=route, _write_token='w', health=lambda *, write: None)
        hook = load_provider()._build_turn_capture(writer)
        self.assertIsNone(hook('synthetic-session', 'Remember that I prefer synthetic tea.', ''))
        self.assertEqual(calls, ['capture_consent_inspect', 'candidate_capture_automatic'])
        self.assertEqual(self.capture_docs(), {})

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
