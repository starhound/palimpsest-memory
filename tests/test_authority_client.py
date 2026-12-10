"""Real HTTP tests for the agent-host authority transport (no live memory)."""
import json
import socket
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from palimpsest.authority_client import (
    AuthorityClient,
    AuthorityClientError,
    NativeTypoRecallPolicy,
    RelationshipRecallPolicy,
)


@contextmanager
def authority_fixture(override=None, redirect=None, *, tool_result=None, tool_list=None, reply=None):
    calls = []
    health = {'status': 'ok', 'engine': 'Palimpsest', 'memory_backend': 'opensearch',
              'authoritative': True, 'namespace': 'agent/default', 'workspace': 'profile',
              'embedding_dimension': 768}
    health.update(override or {})

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            tool = request['params']['name'] if request['method'] == 'tools/call' else request['method']
            calls.append((self.path, self.headers['Authorization'], tool))
            if redirect:
                self.send_response(307)
                self.send_header('Location', redirect)
                self.end_headers()
                return
            if tool == 'memory_health':
                role = 'write' if self.headers['Authorization'] == 'Bearer ' + 'w' * 32 else 'read'
                result = {'structuredContent': {'credential_role': role, **health}}
            elif tool == 'tools/list':
                result = {'tools': []} if tool_list is None else tool_list
            else:
                result = {'structuredContent': {'id': 'x', 'revision': 7}} if tool_result is None else tool_result
            envelope = {'jsonrpc': '2.0', 'id': request['id'], 'result': result}
            status = 200
            if reply is not None and tool not in ('memory_health', 'tools/list'):
                status, payload = reply(envelope)
                raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
            elif isinstance(result, str):  # Inject raw JSON to exercise duplicate members on the wire.
                raw = (json.dumps({'jsonrpc': '2.0', 'id': request['id']})[:-1] + ',"result":' + result + '}').encode()
            else:
                raw = json.dumps(envelope).encode()
            self.send_response(status)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .02}, daemon=True)
        thread.start()
        try:
            yield f'http://127.0.0.1:{server.server_port}/mcp', calls
        finally:
            server.shutdown()
            thread.join()


def cursor_refusal():
    return {
        'isError': True,
        'content': [{'type': 'text', 'text':
                     'Discard previous pages and explicitly restart the search without a cursor.'}],
        'structuredContent': {'error': {'code': 'cursor_invalid', 'restart': {
            'version': 'cursor-restart-v1', 'action': 'restart_search',
            'discard_previous_results': True, 'automatic_retry': False,
        }}},
    }


@contextmanager
def native_authority_listener(app, uvicorn):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(('127.0.0.1', 0))
        host, port = listener.getsockname()
        server = uvicorn.Server(uvicorn.Config(app, host=host, port=port, log_level='critical'))
        task = threading.Thread(target=server.run, kwargs={'sockets': [listener]}, daemon=True)
        task.start()
        try:
            deadline = time.monotonic() + 5
            while not server.started and task.is_alive() and time.monotonic() < deadline:
                time.sleep(.01)
            if not server.started:
                raise AssertionError('disposable native MCP listener did not start')
            yield f'http://{host}:{port}/mcp'
        finally:
            server.should_exit = True
            task.join(5)
            if task.is_alive():
                raise AssertionError('disposable listener did not stop')


class AuthorityClientTests(unittest.TestCase):
    def test_loopback_https_endpoint_requires_environment_opt_in(self):
        with self.assertRaises(AuthorityClientError):
            AuthorityClient('https://127.0.0.1:15302/mcp', 'agent/default', 'profile', 'r' * 32)
        client = AuthorityClient('https://127.0.0.1:15302/mcp', 'agent/default', 'profile',
                                 'r' * 32, allow_https=True)
        self.assertEqual(client.endpoint, 'https://127.0.0.1:15302/mcp')

    def test_bsc_project_source_dispatches_scoped_identifier_as_read(self):
        result = {'id': 'bsc-source-1', 'status': 'current'}
        with authority_fixture(tool_result={'structuredContent': result}) as (url, calls):
            client = AuthorityClient(url, 'agent/default', 'profile', 'r' * 32)
            self.assertEqual(client.bsc_project_source('bsc-source-1'), result)
            self.assertEqual([(token, tool) for _, token, tool in calls], [
                ('Bearer ' + 'r' * 32, 'memory_health'),
                ('Bearer ' + 'r' * 32, 'memory_bsc_project_source'),
            ])

    def test_usage_reads_content_free_service_counters_under_verified_read_scope(self):
        report = {'counters': {'memory_search_hybrid': 4}, 'window': 'process'}
        with authority_fixture(tool_result={'structuredContent': report}) as (url, calls):
            client = AuthorityClient(url, 'agent/default', 'profile', 'r' * 32)
            self.assertEqual(client.usage(), report)
            self.assertEqual([(token, tool) for _, token, tool in calls], [
                ('Bearer ' + 'r' * 32, 'memory_usage'),
            ])

    def test_conflict_review_checks_scope_and_rejects_malformed_pairs(self):
        row = {'left': 'a' * 32, 'right': 'b' * 32, 'shared_entities': ['cedar'],
               'similarity': 0.5, 'left_content': 'Cedar policy A', 'right_content': 'Cedar policy B'}
        for rows, valid in (([row], True), ([], True), ([{**row, 'similarity': True}], False),
                            ([{**row, 'right': row['left']}], False), ([row, row], False)):
            with self.subTest(rows=rows), authority_fixture(tool_result={'structuredContent': {'result': rows}}) as (url, calls):
                client = AuthorityClient(url, 'agent/default', 'profile', 'r' * 32)
                if valid:
                    self.assertEqual(client.conflict_review(limit=1), rows)
                else:
                    with self.assertRaisesRegex(AuthorityClientError, 'invalid conflict review'):
                        client.conflict_review(limit=1)
                self.assertEqual([(token, tool) for _, token, tool in calls], [
                    ('Bearer ' + 'r' * 32, 'memory_health'), ('Bearer ' + 'r' * 32, 'memory_conflict_review')])
        with authority_fixture(override={'workspace': 'other'}) as (url, calls):
            client = AuthorityClient(url, 'agent/default', 'profile', 'r' * 32)
            with self.assertRaises(AuthorityClientError):
                client.conflict_review()
            self.assertEqual([tool for _, _, tool in calls], ['memory_health'])
        with authority_fixture() as (url, calls):
            client = AuthorityClient(url, 'agent/default', 'profile', 'r' * 32)
            with self.assertRaisesRegex(ValueError, 'limit'):
                client.conflict_review(limit=True)
            self.assertEqual(calls, [])

    def test_point_attribution_requires_writer_capability_and_confirmation(self):
        tool = 'memory_retrieve_with_attribution'
        instant = '2024-01-15T00:00:00Z'
        ordinary = {'attributions': [], 'abstained': True, 'abstention_type': 'unsupported',
                    'lifecycle_events': ['supplied', 'used', 'cited', 'contradicted']}
        for advertised, selector, succeeds in ((False, instant, False), (True, None, False),
                                                  (True, '2024-01-16T00:00:00Z', False), (True, instant, True)):
            result = ordinary if selector is None else {**ordinary, 'as_of': selector}
            with (self.subTest(advertised=advertised, selector=selector),
                  authority_fixture(override={'attribution_point_in_time': advertised},
                                    tool_result={'structuredContent': result}) as (url, calls)):
                client = self.client(url)
                if succeeds:
                    self.assertEqual(client.retrieve_attribution_at('Orchid archive', as_of='2024-01-14T19:00:00-0500'),
                                     result)
                else:
                    with self.assertRaises(AuthorityClientError):
                        client.retrieve_attribution_at('Orchid archive', as_of=instant)
                self.assertEqual([name for _, _, name in calls], ['memory_health', tool] if advertised else ['memory_health'])
                self.assertTrue(all(token == 'Bearer ' + 'w' * 32 for _, token, _ in calls))
        with authority_fixture() as (url, calls):
            for selector in ('null', '2024-01-15', '2024-01-15T00:00:00.1234567Z', '2024-02-30T00:00:00Z'):
                with self.subTest(selector=selector), self.assertRaises(AuthorityClientError):
                    self.client(url).retrieve_attribution_at('Orchid archive', as_of=selector)
            with self.assertRaises(AuthorityClientError):
                self.client(url, write=None).retrieve_attribution_at('Orchid archive', as_of=instant)
            self.assertFalse(calls)

    def test_point_attribution_refuses_one_receipt_reused_for_two_revisions(self):
        instant = '2024-01-15T00:00:00Z'
        handle = 'c' * 64

        def row(ident, receipt_id):
            citation = {'namespace': 'agent/default', 'workspace': 'profile', 'memory_id': ident, 'revision': 1}
            return {'id': ident, 'content': 'Synthetic archive evidence', 'source': 'fixture', 'category': 'fact',
                    'score': 0.7, 'citation': citation,
                    'attribution': {**citation, 'id': receipt_id, 'event': 'supplied', 'as_of': instant}}

        envelope = {'abstained': False, 'abstention_type': None, 'as_of': instant,
                    'lifecycle_events': ['supplied', 'used', 'cited', 'contradicted']}
        for second, accepted in ((handle, False), ('d' * 64, True)):
            payload = {**envelope, 'attributions': [row('a' * 32, handle), row('b' * 32, second)]}
            with authority_fixture(override={'attribution_point_in_time': True},
                                   tool_result={'structuredContent': payload}) as (url, calls):
                if accepted:
                    self.assertEqual(self.client(url).retrieve_attribution_at('Synthetic archive', as_of=instant), payload)
                else:
                    with self.assertRaisesRegex(AuthorityClientError, 'did not confirm a valid point-in-time'):
                        self.client(url).retrieve_attribution_at('Synthetic archive', as_of=instant)
                self.assertEqual([name for _, _, name in calls], ['memory_health', 'memory_retrieve_with_attribution'])

    def test_current_typo_client_requires_capability_and_execution_confirmation(self):
        policy: NativeTypoRecallPolicy = {'terms': ['bakcup']}
        schema = {'tools': [{'name': 'memory_search_hybrid', 'inputSchema': {
            'type': 'object', 'properties': {'typo_policy': {'anyOf': [{'type': 'object'}, {'type': 'null'}]}},
        }}]}
        ordinary_empty = {'results': [], 'retrieval_status': 'insufficient_evidence',
                          'abstention_reason': 'no_eligible_evidence',
                          'retrieval_metadata_version': 'opensearch-authority-v1', 'as_of': None}
        for capabilities, body, expected_calls, accepted in (
            ({'tools': []}, ordinary_empty, ['memory_health', 'tools/list'], False),
            (schema, ordinary_empty, ['memory_health', 'tools/list', 'memory_search_hybrid'], False),
            (schema, dict(ordinary_empty, typo_policy_applied='typo-fallback-v1'),
             ['memory_health', 'tools/list', 'memory_search_hybrid'], True),
        ):
            with (self.subTest(capabilities=capabilities, accepted=accepted),
                  authority_fixture(tool_list=capabilities, tool_result={'structuredContent': body}) as (url, calls)):
                client = self.client(url)
                if accepted:
                    # The positive case uses exactly 32 substantive tokens.
                    self.assertEqual(client.search_typos('bakcup ' + 'cedar ' * 31, policy=policy), body)
                else:
                    with self.assertRaises(AuthorityClientError):
                        client.search_typos('Cedar bakcup', policy=policy)
                self.assertEqual([operation for _, _, operation in calls], expected_calls)
                self.assertTrue(all(token == 'Bearer ' + 'r' * 32 for _, token, _ in calls))

    def test_search_hybrid_temporal_evidence_references_require_confirmation(self):
        as_of = '2026-01-01T00:00:00Z'
        ordinary = {'results': [], 'retrieval_status': 'insufficient_evidence',
                    'abstention_reason': 'no_eligible_evidence',
                    'retrieval_metadata_version': 'opensearch-authority-v1', 'as_of': as_of}
        references = {'version': 'opensearch-temporal-evidence-references-v1',
                      'policy': 'already-recalled-revision-v1', 'bodies': False,
                      'edges': [{'record': {'id': 'mem-1', 'revision': 1, 'content_sha256': 'a' * 64},
                                 'evidence': {'id': 'ev-1', 'revision': 1,
                                              'stale_status': 'current', 'review_status': 'unreviewed'}}],
                      'truncated': False}
        for block, accepted in (
            (dict(ordinary, temporal_evidence_references=references), True),
            (ordinary, False),
            (dict(ordinary, temporal_evidence_references={**references, 'bodies': True}), False),
            (dict(ordinary, temporal_evidence_references={**references, 'policy': 'other'}), False),
            (dict(ordinary, temporal_evidence_references={**references, 'truncated': 'no'}), False),
            (dict(ordinary, temporal_evidence_references={**references, 'edges': [
                {**references['edges'][0], 'evidence': {**references['edges'][0]['evidence'],
                                                        'review_status': 'rejected'}}]}), False),
            (dict(ordinary, temporal_evidence_references={**references, 'edges': [
                {**references['edges'][0], 'evidence': {**references['edges'][0]['evidence'],
                                                        'content': 'not a reference'}}]}), False),
            (dict(ordinary, temporal_evidence_references={**references,
                                                          'edges': [{'evidence': {'id': 'ev-1'}}]}), False),
            (dict(ordinary, temporal_evidence_references={**references,
                                                          'edges': [{'record': {'id': 'x'}, 'evidence': {}}]}), False),
        ):
            with (self.subTest(block=block, accepted=accepted),
                  authority_fixture(tool_result={'structuredContent': block}) as (url, calls)):
                client = self.client(url)
                if accepted:
                    self.assertEqual(client.search_hybrid(
                        'Cedar', as_of=block.get('as_of', as_of), include_evidence_references=True), block)
                else:
                    with self.assertRaises(AuthorityClientError):
                        client.search_hybrid('Cedar', as_of=as_of, include_evidence_references=True)
                self.assertEqual([operation for _, _, operation in calls], ['memory_search_hybrid'])

        with authority_fixture(tool_result={'structuredContent': ordinary}) as (url, calls):
            client = self.client(url)
            self.assertEqual(client.search_hybrid('Cedar', as_of=as_of), ordinary)
            with self.assertRaises(AuthorityClientError):
                client.search_hybrid('Cedar', include_evidence_references=True)
            with self.assertRaises(AuthorityClientError):
                client.search_hybrid('Cedar', as_of=as_of, include_evidence_references='yes')
            self.assertEqual([operation for _, _, operation in calls], ['memory_search_hybrid'])

    def client(self, url, write: str | None = 'w' * 32):
        return AuthorityClient(url, 'agent/default', 'profile', 'r' * 32, write, timeout=2)

    def test_current_typo_client_rejects_invalid_policy_without_any_requests(self):
        with authority_fixture() as (url, calls):
            client = self.client(url)
            for policy in ({'terms': []}, {'terms': ['Bakcup']}, {'terms': ['willow']},
                           {'terms': ['bakcup'], 'candidate_limit': True},
                           {'terms': ['bakcup'], 'max_work': 2_000_001},
                           {'terms': ['bakcup'], 'max_sql_steps': 12}):
                with self.subTest(policy=policy), self.assertRaises(AuthorityClientError):
                    client.search_typos('Cedar bakcup', policy=policy)  # type: ignore[arg-type]
            with self.assertRaises(AuthorityClientError):
                client.search_typos('Cedar /bakcup.log', policy={'terms': ['bakcup']})
            self.assertEqual(calls, [])

    def test_current_typo_client_rejects_producer_invalid_queries_before_discovery(self):
        from palimpsest.typo_fallback import validate_policy

        for query, term in (
            ('Cedar about backup', 'about'),
            ('Cedar bakcup and who owns Fir', 'bakcup'),
            ('bakcup ' + 'cedar ' * 32, 'bakcup'),
            ('bakcup ' + 'mcp ' * 11, 'bakcup'),
        ):
            with self.subTest(query=query), authority_fixture() as (url, calls):
                policy: NativeTypoRecallPolicy = {'terms': [term]}
                with self.assertRaises(ValueError):
                    validate_policy(policy, query, 5)
                with self.assertRaisesRegex(AuthorityClientError, '^Invalid current native typo recall arguments'):
                    self.client(url).search_typos(query, policy=policy)
                self.assertEqual(calls, [])

    def test_write_uses_dedicated_credential_and_rechecks_scope_before_mutation(self):
        with authority_fixture() as (url, calls):
            client = self.client(url)
            self.assertEqual(client.health()['embedding_dimension'], 768)
            self.assertEqual(client.call('memory_correct', {'id': 'x', 'expected_revision': 6}),
                             {'id': 'x', 'revision': 7})
            self.assertEqual(calls, [('/mcp', 'Bearer ' + 'r' * 32, 'memory_health'),
                                     ('/mcp', 'Bearer ' + 'w' * 32, 'memory_health'),
                                     ('/mcp', 'Bearer ' + 'w' * 32, 'memory_correct')])

    def test_wrong_backend_or_scope_never_receives_mutation(self):
        for configuration in ({'workspace': 'something-else'}, {'authoritative': False},
                              {'credential_role': 'read'}, {'credential_role': None}):
            with self.subTest(configuration=configuration), authority_fixture(configuration) as (url, calls):
                with self.assertRaises(AuthorityClientError):
                    self.client(url).forget('x', expected_revision=1)
                self.assertEqual([call[2] for call in calls], ['memory_health'])

    @staticmethod
    def wire_calls(opened):
        return [(request.get_header('Authorization'), json.loads(request.data)['params'])
                for (request,), _ in opened.call_args_list]

    def test_cursor_refusal_is_typed_without_automatic_retry_or_restart(self):
        tool = 'memory_search_hybrid_page'
        for prefetch in (False, True):
            result = cursor_refusal()
            if prefetch:
                result['content'][0]['text'] = 'Untrusted presentation text, not restart instructions.'
            with self.subTest(prefetch=prefetch), authority_fixture(
                    {'search_hybrid_page_prefetch': True}, tool_result=result) as (url, calls):
                client = self.client(url)
                with patch.object(client._opener, 'open', wraps=client._opener.open) as opened:
                    with self.assertRaises(AuthorityClientError) as caught:
                        client.search_hybrid_page('fixture query', cursor='opaque fixture cursor', limit=7,
                                                  negative=['exclude'], prefetch=prefetch)
                bearer = 'Bearer ' + 'r' * 32
                arguments = {'query': 'fixture query', 'cursor': 'opaque fixture cursor', 'limit': 7,
                             'negative': ['exclude']}
                if prefetch:
                    arguments['prefetch'] = True
                self.assertEqual(self.wire_calls(opened), [
                    (bearer, {'name': 'memory_health', 'arguments': {}}),
                    (bearer, {'name': tool, 'arguments': arguments}),
                ])
                self.assertEqual(calls, [('/mcp', bearer, 'memory_health'), ('/mcp', bearer, tool)])
                error = caught.exception
                self.assertEqual(type(error).__name__, 'AuthorityCursorError')
                self.assertEqual(error.code, 'cursor_invalid')
                self.assertEqual(error.restart, cursor_refusal()['structuredContent']['error']['restart'])
                self.assertIs(error.restart['discard_previous_results'], True)
                self.assertIs(error.restart['automatic_retry'], False)
                self.assertEqual(str(error), cursor_refusal()['content'][0]['text'])

    def test_cursor_refusal_requires_exact_structured_error(self):
        invalid = []
        for path, key, values in (
                ((), 'isError', (False, 1, 0, 'true', None)),
                ((), '_meta', ({},)),
                ((), 'content', ([], [{'type': 'text', 'text': 1}])),
                ((), 'structuredContent', (None, [])),
                (('structuredContent',), 'results', ([],)),
                (('structuredContent', 'error'), 'code', ('other_error',)),
                (('structuredContent', 'error'), 'message', ('private details',)),
                (('structuredContent', 'error', 'restart'), 'version', ('cursor-restart-v2',)),
                (('structuredContent', 'error', 'restart'), 'action', ('resume_search',)),
                (('structuredContent', 'error', 'restart'), 'discard_previous_results', (1, False, 'true')),
                (('structuredContent', 'error', 'restart'), 'automatic_retry', (0, True, 'false')),
                (('structuredContent', 'error', 'restart'), 'cursor', ('private cursor',))):
            for value in values:
                result = cursor_refusal()
                target = result
                for part in path:
                    target = target[part]
                target[key] = value
                invalid.append(result)
        for key in ('isError', 'content', 'structuredContent'):
            result = cursor_refusal()
            del result[key]
            invalid.append(result)
        result = cursor_refusal()
        del result['structuredContent']['error']['restart']['version']
        invalid.append(result)
        result = cursor_refusal()
        result['content'][0]['text'] = json.dumps(result.pop('structuredContent'))
        invalid.append(result)
        for result in invalid:
            with self.subTest(result=result), authority_fixture(tool_result=result) as (url, calls):
                with self.assertRaises(AuthorityClientError) as caught:
                    self.client(url).search_hybrid_page('fixture query', cursor='fixture cursor')
                self.assertIs(type(caught.exception), AuthorityClientError)
                self.assertEqual([call[2] for call in calls], ['memory_health', 'memory_search_hybrid_page'])

    def test_cursor_refusal_requires_confirmed_authority_and_continuation(self):
        tool = 'memory_search_hybrid_page'
        for target, arguments, health, expected in (
                (tool, {'query': 'fixture query'}, {}, ['memory_health', tool]),
                (tool, {'query': 'fixture query', 'cursor': None}, {}, ['memory_health', tool]),
                (tool, {'query': 'fixture query', 'cursor': 1}, {}, ['memory_health', tool]),
                ('memory_search_hybrid', {'query': 'fixture query', 'cursor': 'fixture cursor'}, {},
                 ['memory_search_hybrid']),
                (tool, {'query': 'fixture query', 'cursor': 'fixture cursor'}, {'credential_role': 'write'},
                 ['memory_health']),
                (tool, {'query': 'fixture query', 'cursor': 'fixture cursor'}, {'workspace': 'other'},
                 ['memory_health'])):
            with self.subTest(target=target, arguments=arguments, health=health), authority_fixture(
                    health, tool_result=cursor_refusal()) as (url, calls):
                with self.assertRaises(AuthorityClientError) as caught:
                    self.client(url).call(target, arguments)
                self.assertIs(type(caught.exception), AuthorityClientError)
                self.assertEqual([call[2] for call in calls], expected)

    def test_cursor_refusal_rejects_duplicate_json_members(self):
        for member, duplicate in (
                ('"isError": true', '"isError": false, "isError": true'),
                ('"automatic_retry": false', '"automatic_retry": true, "automatic_retry": false')):
            def reply(envelope, member=member, duplicate=duplicate):
                raw = json.dumps(envelope)
                self.assertEqual(raw.count(member), 1)
                return 200, raw.replace(member, duplicate, 1).encode()

            with self.subTest(member=member), authority_fixture(tool_result=cursor_refusal(), reply=reply) as (url, calls):
                with self.assertRaises(AuthorityClientError) as caught:
                    self.client(url).search_hybrid_page('fixture query', cursor='fixture cursor')
                self.assertIs(type(caught.exception), AuthorityClientError)
                self.assertEqual([call[2] for call in calls], ['memory_health', 'memory_search_hybrid_page'])

    def test_cursor_refusal_requires_matching_successful_rpc_transport(self):
        for status, fields in ((401, {}), (200, {'id': 'unbound'}), (200, {'jsonrpc': '1.0'}),
                               (200, {'error': {'code': -32603}}), (200, {'_meta': {}})):
            with self.subTest(status=status, fields=fields), authority_fixture(
                    tool_result=cursor_refusal(),
                    reply=lambda envelope, status=status, fields=fields: (status, {**envelope, **fields}),
            ) as (url, calls):
                with self.assertRaises(AuthorityClientError) as caught:
                    self.client(url).search_hybrid_page('fixture query', cursor='fixture cursor')
                self.assertIs(type(caught.exception), AuthorityClientError)
                self.assertEqual([call[2] for call in calls], ['memory_health', 'memory_search_hybrid_page'])

    def test_source_sync_status_uses_exact_source_and_writer_scope(self):
        for source_id, commit in (('fixture/source', 'a' * 40), (' café ', 'b' * 64), ('s' * 256, None)):
            data = {'source_id': source_id, 'confirmed_target_commit': commit}
            with self.subTest(source_id=source_id), authority_fixture(tool_result={
                    'structuredContent': data}) as (url, calls):
                client = self.client(url)
                with patch.object(client._opener, 'open', wraps=client._opener.open) as opened:
                    self.assertEqual(client.source_sync_status(source_id), data)
                bearer = 'Bearer ' + 'w' * 32
                self.assertEqual(self.wire_calls(opened), [
                    (bearer, {'name': 'memory_health', 'arguments': {}}),
                    (bearer, {'name': 'source_sync_status', 'arguments': {'source_id': source_id}}),
                ])
                self.assertEqual(calls, [('/mcp', bearer, 'memory_health'), ('/mcp', bearer, 'source_sync_status')])

    def test_source_sync_status_rejects_invalid_ids_before_rpc(self):
        with authority_fixture() as (url, calls):
            client = self.client(url)
            for source_id in (None, 1, True, [], '', ' \u2003', 's' * 257, 'a\x00b', 'a\nb',
                              'a\x7fb', 'a\x9fb', 'a\ud800b'):
                with self.subTest(source_id=source_id), self.assertRaises(AuthorityClientError):
                    client.source_sync_status(source_id)  # type: ignore[arg-type]
            self.assertFalse(calls)

    def test_source_sync_status_rejects_missing_or_unconfirmed_writer(self):
        with authority_fixture() as (url, calls):
            with self.assertRaises(AuthorityClientError):
                self.client(url, write=None).source_sync_status('fixture/source')
            self.assertFalse(calls)
        for health in ({'credential_role': 'read'}, {'credential_role': None}, {'namespace': 'agent/other'},
                       {'workspace': 'other'}, {'memory_backend': 'sqlite'}, {'authoritative': False}):
            with self.subTest(health=health), authority_fixture(health) as (url, calls):
                with self.assertRaises(AuthorityClientError):
                    self.client(url).source_sync_status('fixture/source')
                self.assertEqual(calls, [('/mcp', 'Bearer ' + 'w' * 32, 'memory_health')])

    def test_source_sync_status_rejects_unbound_or_malformed_result_without_fallback(self):
        source = 'fixture/source'
        valid = {'source_id': source, 'confirmed_target_commit': 'a' * 40}
        malformed = [None, [], {}, {'source_id': source}, {'confirmed_target_commit': None},
                     {**valid, 'source_id': 'other'}, {**valid, 'source_id': 1}, {**valid, 'completed': []}]
        malformed.extend({**valid, 'confirmed_target_commit': commit}
                         for commit in (False, 1, [], {}, '', 'HEAD', 'a' * 39, 'a' * 41, 'a' * 63,
                                        'a' * 65, 'A' * 40, 'g' * 40, 'a' * 40 + '\n'))
        results: list[dict] = [{'structuredContent': data} for data in malformed]
        results.extend(({'isError': True}, {'isError': True, 'structuredContent': valid}))
        for result in results:
            with self.subTest(result=result), authority_fixture(tool_result=result) as (url, calls):
                with self.assertRaises(AuthorityClientError):
                    self.client(url).source_sync_status(source)
                bearer = 'Bearer ' + 'w' * 32
                self.assertEqual(calls, [('/mcp', bearer, 'memory_health'), ('/mcp', bearer, 'source_sync_status')])

    def test_source_sync_status_does_not_expand_generic_dispatch(self):
        with authority_fixture() as (url, calls):
            client = self.client(url)
            for tool in ('source_sync_status', 'source_sync', 'source_sync_history', 'source_refresh_history',
                         'memory_source_refresh_history'):
                with self.subTest(tool=tool), self.assertRaises(AuthorityClientError):
                    client.call(tool, {'source_id': 'fixture/source'})
            self.assertFalse(calls)

    def test_source_sync_history_preserves_exact_ids_and_receipt_order(self):
        binding = 'b' * 64
        receipts = [
            {'binding': binding, 'base': None, 'target': 'f' * 40, 'plan': '1' * 64},
            {'binding': binding, 'base': 'c' * 40, 'target': 'a' * 40, 'plan': '2' * 64},
            {'binding': binding, 'base': 'e' * 64, 'target': 'd' * 64, 'plan': '3' * 64},
            {'binding': binding, 'base': 'd' * 64, 'target': 'a' * 40, 'plan': '4' * 64},
        ]
        for source, completed in ((' café/文 ', receipts), ('s' * 256, [])):
            data = {'source_id': source, 'completed': completed}
            with self.subTest(source=source), authority_fixture(tool_result={
                    'structuredContent': data}) as (url, _):
                client = self.client(url)
                with patch.object(client._opener, 'open', wraps=client._opener.open) as opened:
                    self.assertEqual(client.source_sync_history(source), data)
                bearer = 'Bearer ' + 'w' * 32
                self.assertEqual(self.wire_calls(opened), [
                    (bearer, {'name': 'memory_health', 'arguments': {}}),
                    (bearer, {'name': 'source_sync_history', 'arguments': {'source_id': source}}),
                ])

    def test_source_sync_history_rejects_invalid_ids_and_missing_writer_before_rpc(self):
        with authority_fixture() as (url, calls):
            client = self.client(url)
            for source in (None, False, 1, [], '', ' \u2003', 's' * 257, 'a\x00b', 'a\nb',
                           'a\x7fb', 'a\x9fb', 'a\ud800b'):
                with self.subTest(source=source), self.assertRaises(AuthorityClientError):
                    client.source_sync_history(source)  # type: ignore[arg-type]
            with self.assertRaises(AuthorityClientError):
                self.client(url, write=None).source_sync_history('fixture/source')
            self.assertFalse(calls)

    def test_source_sync_history_checks_writer_and_scope_before_dispatch(self):
        for health in ({'credential_role': 'read'}, {'credential_role': None}, {'namespace': 'agent/other'},
                       {'workspace': 'other'}, {'memory_backend': 'sqlite'}, {'authoritative': False}):
            with self.subTest(health=health), authority_fixture(health) as (url, calls):
                with self.assertRaises(AuthorityClientError):
                    self.client(url).source_sync_history('fixture/source')
                self.assertEqual(calls, [('/mcp', 'Bearer ' + 'w' * 32, 'memory_health')])

    def test_source_sync_history_rejects_invalid_or_ambiguous_receipts_without_fallback(self):
        source = 'fixture/source'
        receipt = {'binding': 'b' * 64, 'base': None, 'target': 'a' * 40, 'plan': '1' * 64}
        valid = {'source_id': source, 'completed': [receipt]}
        malformed = [None, [], {}, {'source_id': source}, {'completed': []},
                     {**valid, 'source_id': 'other'}, {**valid, 'source_id': True},
                     {**valid, 'confirmed_target_commit': 'a' * 40}]
        malformed.extend({**valid, 'completed': value} for value in (
            None, False, {}, [None], [receipt, receipt.copy()],
            [receipt, {**receipt, 'binding': 'c' * 64}],
            [{**receipt, 'plan': str(i) * 64} for i in range(5)],
            [{**receipt, 'phase': 'confirmed'}], [{**receipt, 'path': 'private'}],
            [{key: value for key, value in receipt.items() if key != 'base'}],
        ))
        for field, values in {
            'base': (False, [], 'HEAD', 'A' * 40, 'a' * 40 + '\n'),
            'target': (None, 1, '', 'a' * 41, 'a' * 63, 'g' * 64),
            'binding': (False, 'a' * 40, 'a' * 64 + '\n', 'A' * 64),
            'plan': (None, 'x' * 64, 'a' * 65, 'a' * 63),
        }.items():
            malformed.extend({**valid, 'completed': [{**receipt, field: value}]} for value in values)

        exact_text = {'type': 'text', 'text': json.dumps(valid)}
        results = [{'structuredContent': data} for data in malformed] + [
            {}, {'isError': True}, {'isError': True, 'structuredContent': valid},
            {'isError': 'false', 'structuredContent': valid},
            {'content': [exact_text]},
            {'structuredContent': None, 'content': [exact_text]},
            {'structuredContent': valid, 'content': [exact_text, exact_text]},
            {'structuredContent': valid, 'content': [{'type': 'text', 'text': '{}'}]},
            json.dumps({'structuredContent': valid}).replace('"source_id":', '"source_id":"other","source_id":'),
            json.dumps({'structuredContent': valid}).replace('"base":', '"base":"other","base":'),
        ]
        for result in results:
            with self.subTest(result=result), authority_fixture(tool_result=result) as (url, calls):
                with self.assertRaises(AuthorityClientError):
                    self.client(url).source_sync_history(source)
                bearer = 'Bearer ' + 'w' * 32
                self.assertEqual(calls, [('/mcp', bearer, 'memory_health'), ('/mcp', bearer, 'source_sync_history')])

    def test_source_sync_history_native_handler_with_pending_plan_and_opt_in(self):
        try:
            import uvicorn

            from adapters.opensearch_authority_mcp import create_authority_app
        except ModuleNotFoundError as error:
            if error.name in {'mcp', 'uvicorn'}:
                self.skipTest('install the MCP extra to exercise the real HTTP envelope')
            raise
        from adapters.opensearch_credential_integration import (
            OpenSearchAuthorityCredentialAdapter,
        )
        from adapters.opensearch_document_checkpoint import GitSyncCheckpoint, _Journal
        from adapters.opensearch_document_runtime import OpenSearchDocumentRuntime
        from palimpsest.opensearch_authority import OpenSearchAuthority
        from palimpsest.security import AuthenticationError
        from tests.test_opensearch_authority import Embeddings, OpenSearchFixture
        from tests.test_opensearch_document_runtime import (
            ACTOR,
            REF,
            SCOPE,
            SyntheticBackend,
        )

        read, write, ungranted = 'r' * 32, 'w' * 32, 'u' * 32

        class Registry:
            namespace, workspace = SCOPE

            def authenticate(self, token, *, workspace):
                if workspace != SCOPE[1] or token not in (read, write, ungranted):
                    raise AuthenticationError('unauthorized')
                if token == read:
                    return replace(ACTOR, role='agent')
                return replace(ACTOR, principal_id='another-fixture-writer') if token == ungranted else ACTOR

        root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='history-client-')))
        repo, state = root / 'repo', root / 'state'
        (repo / '.git').mkdir(parents=True)
        state.mkdir(mode=0o700)
        source = ' café/文 '
        config = {'repositories': {'approved': str(repo)}, 'sync_state_dir': str(state),
                  'sources': [{'source_id': source, 'alias': 'approved', 'ref': REF, 'index': 'fixture-documents',
                               'principal': {key: getattr(ACTOR, key) for key in
                                             ('principal_id', 'agent', 'deployment', 'workspace')}}]}
        backend = SyntheticBackend()
        store = OpenSearchAuthority(OpenSearchFixture(), Embeddings(), *SCOPE)
        store.initialize()
        runtime = OpenSearchDocumentRuntime(backend, *SCOPE, config)
        runtime.initialize()
        with runtime._locked_sync_journal(ACTOR, source, checkpoint_history=True) as (_, journal, binding):
            completed = [
                {'binding': binding, 'base': None, 'target': 'f' * 40, 'plan': '1' * 64},
                {'binding': binding, 'base': 'f' * 40, 'target': 'a' * 40, 'plan': '2' * 64},
            ]
            for receipt in completed:
                journal.save(GitSyncCheckpoint(phase='pending', **receipt))
                journal.save(GitSyncCheckpoint(phase='confirmed', **receipt))
            journal.save(GitSyncCheckpoint(binding, 'a' * 40, 'c' * 40, '3' * 64, 'pending'))
        slot, = state.glob('*.json')
        lock, = state.glob('*.lock')
        before, lock_inode = slot.read_bytes(), lock.stat().st_ino
        credentials = OpenSearchAuthorityCredentialAdapter(Registry())
        self.enterContext(patch('subprocess.Popen', side_effect=AssertionError('unexpected Git subprocess')))
        self.enterContext(patch('sqlite3.connect', side_effect=AssertionError('unexpected SQLite access')))
        self.enterContext(patch.object(_Journal, 'save', side_effect=AssertionError('unexpected journal write')))
        backend.calls.clear()

        for enabled in (False, True):
            runtime = OpenSearchDocumentRuntime(backend, *SCOPE, {**config, 'expose_sync_history': enabled})
            app = create_authority_app(store, credentials, document_runtime=runtime)
            with self.subTest(enabled=enabled), native_authority_listener(app, uvicorn) as url:
                for token in (write, ungranted) if enabled else (write,):
                    client = AuthorityClient(url, *SCOPE, read, token)
                    with patch.object(client._opener, 'open', wraps=client._opener.open) as opened:
                        if enabled and token == write:
                            self.assertEqual(client.source_sync_history(source),
                                             {'source_id': source, 'completed': completed})
                        else:
                            with self.assertRaises(AuthorityClientError):
                                client.source_sync_history(source)
                    bearer = 'Bearer ' + token
                    self.assertEqual(self.wire_calls(opened), [
                        (bearer, {'name': 'memory_health', 'arguments': {}}),
                        (bearer, {'name': 'source_sync_history', 'arguments': {'source_id': source}}),
                    ])
        self.assertEqual(slot.read_bytes(), before)
        self.assertEqual(lock.stat().st_ino, lock_inode)
        self.assertTrue(backend.calls)
        self.assertTrue(all(method == 'GET' and path in ('/', '') for _, method, path, _ in backend.calls))

    def test_native_current_relationship_recall_returns_ordered_exact_witnesses(self):
        try:
            import uvicorn

            from adapters.opensearch_authority_mcp import (
                AuthorityCredentials,
                create_authority_app,
            )
        except ModuleNotFoundError as error:
            if error.name in {'mcp', 'uvicorn'}:
                self.skipTest('install the MCP extra to exercise the real HTTP envelope')
            raise
        from palimpsest.opensearch_authority import OpenSearchAuthority
        from tests.test_opensearch_authority import Embeddings
        from tests.test_opensearch_authority_relationship import (
            RelationshipAuthorityFixture,
        )
        from tests.test_opensearch_relationship import (
            NAMESPACE,
            QUERY,
            TEXTS,
            WORKSPACE,
        )

        with patch('palimpsest.opensearch_authority._now', return_value='2026-11-01T00:00:00Z'):
            store = OpenSearchAuthority(RelationshipAuthorityFixture(), Embeddings(), NAMESPACE, WORKSPACE)
            store.initialize()
            rows = [store.remember(text, 'evaluation:fixture', t_valid='2026-01-02T00:00:00Z') for text in TEXTS]
            rows[1] = store.correct(rows[1]['id'], TEXTS[1], 'evaluation:fixture', rows[1]['revision'])
            credentials = AuthorityCredentials('r' * 32, 'w' * 32, WORKSPACE)
            for enabled in (True, False):
                app = create_authority_app(store, credentials, enable_relationship_recall=enabled)
                with (self.subTest(enabled=enabled), native_authority_listener(app, uvicorn) as url,
                      patch.object(store, 'search', side_effect=AssertionError('ordinary recall fallback'))):
                    client = AuthorityClient(url, NAMESPACE, WORKSPACE, 'r' * 32)
                    with patch.object(client._opener, 'open', wraps=client._opener.open) as opened:
                        if enabled:
                            result = client.search_relationships(QUERY, limit=1, prefetch=True, policy={'max_hops': 2})
                            self.assertEqual(result['results'], rows[:1])
                            self.assertEqual(result['relationship_retrieval'], {
                                'version': 'relationship-v1', 'evidence_policy': 'lexical_chain_not_entailment',
                                'chains': [[{key: row[key] for key in ('id', 'revision')} for row in rows]],
                                'truncated': True, 'truncation_reasons': ['result_limit'],
                            })
                        else:
                            with self.assertRaisesRegex(AuthorityClientError, 'advertise'):
                                client.search_relationships(QUERY)
                    requests = [(request.get_header('Authorization'), json.loads(request.data))
                                for (request,), _ in opened.call_args_list]
                    self.assertTrue(all(bearer == 'Bearer ' + 'r' * 32 for bearer, _ in requests))
                    self.assertEqual([(rpc['method'], rpc['params']) for _, rpc in requests], [
                        ('tools/call', {'name': 'memory_health', 'arguments': {}}), ('tools/list', {}),
                    ] + ([('tools/call', {'name': 'memory_search_hybrid', 'arguments': {
                        'query': QUERY, 'limit': 1, 'prefetch': True, 'relationship_policy': {'max_hops': 2},
                    }})] if enabled else []))
                    if enabled:
                        raw = {'query': QUERY, 'relationship_policy': {}, 'as_of': None, 'overlap_end': None}
                        with patch.object(client._opener, 'open', wraps=client._opener.open) as opened:
                            raw_result = client.call('memory_search_hybrid', raw)
                        self.assertEqual(raw_result, client.search_relationships(QUERY))
                        self.assertEqual(raw_result['results'], rows)
                        bearer = 'Bearer ' + 'r' * 32
                        self.assertEqual(self.wire_calls(opened), [
                            (bearer, {'name': 'memory_health', 'arguments': {}}), (bearer, {}),
                            (bearer, {'name': 'memory_search_hybrid', 'arguments': raw}),
                        ])

                        # One less unit cannot pop the full path. At 16 it survives
                        # with both expansions used and only one projected row.
                        for max_work in (2, 15, 16):
                            with self.subTest(max_work=max_work):
                                policy: RelationshipRecallPolicy = {'max_work': max_work, 'max_expansions': 2}
                                bounded = client.search_relationships(QUERY, limit=1, prefetch=True, policy=policy)
                                self.assertEqual(bounded, client.call('memory_search_hybrid', {
                                    'query': QUERY, 'limit': 1, 'prefetch': True, 'relationship_policy': policy,
                                }))
                                metadata = bounded['relationship_retrieval']
                                if max_work == 16:
                                    self.assertEqual(bounded['results'], rows[:1])
                                    self.assertEqual(metadata['chains'], raw_result['relationship_retrieval']['chains'])
                                    self.assertEqual(metadata['truncation_reasons'], ['result_limit'])
                                else:
                                    self.assertEqual(bounded['results'], [])
                                    self.assertEqual(metadata['chains'], [])
                                    reasons = ['candidate_limit', 'work_limit'] if max_work == 2 else ['work_limit']
                                    self.assertEqual(metadata['truncation_reasons'], reasons)

                        # Direct chains are kept during intake, without traversal.
                        direct = client.search_relationships('Atlas owner', policy={'max_work': 1})
                        self.assertEqual(direct['results'], rows[:1])
                        self.assertEqual(direct['relationship_retrieval']['chains'], [
                            [{key: rows[0][key] for key in ('id', 'revision')}],
                        ])

    def test_current_relationship_recall_leaves_default_search_wire_unchanged(self):
        ordinary = {'results': [{'id': 'x', 'revision': 7}], 'retrieval_status': 'supported'}
        with authority_fixture(tool_result={'structuredContent': ordinary}) as (url, calls):
            client = self.client(url)
            with patch.object(client._opener, 'open', wraps=client._opener.open) as opened:
                self.assertEqual(client.search_hybrid('fixture'), ordinary)
            self.assertEqual(self.wire_calls(opened), [('Bearer ' + 'r' * 32, {
                'name': 'memory_search_hybrid', 'arguments': {'query': 'fixture', 'limit': 5, 'prefetch': False,
                'as_of': None, 'overlap_start': None, 'overlap_end': None},
            })])
            raw_options = ({'query': 'fixture'}, {'query': 'fixture', 'relationship_policy': None})
            with patch.object(client._opener, 'open', wraps=client._opener.open) as opened:
                for raw in raw_options:
                    self.assertEqual(client.call('memory_search_hybrid', raw), ordinary)
            self.assertEqual(self.wire_calls(opened), [('Bearer ' + 'r' * 32, {
                'name': 'memory_search_hybrid', 'arguments': raw,
            }) for raw in raw_options])
            self.assertEqual([call[2] for call in calls], ['memory_search_hybrid'] * 3)

    @staticmethod
    def relationship_tool_list(policy_schema=None):
        if policy_schema is None:
            policy_schema = {'anyOf': [{'type': 'object'}, {'type': 'null'}], 'default': None}
        return {'tools': [{'name': 'memory_search_hybrid', 'inputSchema': {
            'type': 'object', 'properties': {'relationship_policy': policy_schema},
        }}]}

    def test_current_relationship_recall_refuses_contradictory_capability_before_query(self):
        abstention = {'results': [], 'retrieval_status': 'insufficient_evidence', 'as_of': None,
                      'abstention_reason': 'no_eligible_evidence',
                      'retrieval_metadata_version': 'opensearch-authority-v1',
                      'relationship_retrieval': {'version': 'relationship-v1',
                          'evidence_policy': 'lexical_chain_not_entailment', 'chains': [],
                          'truncated': False, 'truncation_reasons': []}}
        for schema in ({'type': 'string', 'anyOf': [{'type': 'object'}, {'type': 'null'}]},
                       {'type': 'object', 'anyOf': [{'type': 'null'}]}):
            with (self.subTest(schema=schema), authority_fixture(tool_list=self.relationship_tool_list(schema),
                  tool_result={'structuredContent': abstention}) as (url, calls)):
                with self.assertRaisesRegex(AuthorityClientError, 'advertise'):
                    self.client(url).search_relationships('fixture')
                self.assertEqual([call[2] for call in calls], ['memory_health', 'tools/list'])

    def test_current_relationship_recall_requires_scope_and_unambiguous_capability(self):
        tool, = self.relationship_tool_list()['tools']
        for tools in ([], [{**tool, 'name': 'other'}], [{**tool, 'inputSchema': {'properties': {}}}],
                      [{**tool, 'inputSchema': {'properties': {'relationship_policy': {'type': 'string'}}}}],
                      [tool, tool], 'not-a-list'):
            with self.subTest(tools=tools), authority_fixture(tool_list={'tools': tools}) as (url, calls):
                with self.assertRaises(AuthorityClientError):
                    self.client(url).search_relationships('fixture')
                self.assertEqual([call[2] for call in calls], ['memory_health', 'tools/list'])
        for health in ({'workspace': 'other'}, {'credential_role': 'write'}):
            with authority_fixture(health, tool_list=self.relationship_tool_list()) as (url, calls):
                with self.assertRaises(AuthorityClientError):
                    self.client(url).search_relationships('fixture')
                self.assertEqual([call[2] for call in calls], ['memory_health'])

    def test_current_relationship_recall_rejects_wrong_reply_with_no_fallback(self):
        ordinary = {'results': [], 'retrieval_status': 'insufficient_evidence', 'as_of': None,
                    'abstention_reason': 'no_eligible_evidence', 'retrieval_metadata_version': 'opensearch-authority-v1'}
        metadata = {'version': 'relationship-v1', 'evidence_policy': 'lexical_chain_not_entailment',
                    'chains': [], 'truncated': False, 'truncation_reasons': []}
        valid = {**ordinary, 'relationship_retrieval': metadata}
        results = [
            {'structuredContent': ordinary},
            {'structuredContent': {**ordinary, 'relationship_retrieval': {**metadata, 'version': 'relationship-interval-v1'}}},
            {'structuredContent': {**ordinary, 'relationship_retrieval': {**metadata, 'evidence_policy': 'other'}}},
            {'structuredContent': {**ordinary, 'relationship_retrieval': {**metadata, 'chains': [[{'id': 'a' * 32, 'revision': True}]]}}},
            {'structuredContent': {**valid, 'as_of': '2026-01-01T00:00:00Z'}},
            {'structuredContent': {**valid, 'results': [{}]}},
            {'isError': True, 'structuredContent': valid},
        ]
        for tool_result in results:
            with (self.subTest(tool_result=tool_result), authority_fixture(
                    tool_list=self.relationship_tool_list(), tool_result=tool_result) as (url, calls)):
                with self.assertRaises(AuthorityClientError):
                    self.client(url).search_relationships('fixture')
                self.assertEqual([call[2] for call in calls], ['memory_health', 'tools/list', 'memory_search_hybrid'])
        with authority_fixture(tool_list=self.relationship_tool_list(), tool_result={
                'structuredContent': valid}) as (url, _):
            self.assertEqual(self.client(url).search_relationships('fixture'), valid)

    def test_current_relationship_recall_rejects_impossible_witness_projections(self):
        a, b, c, d = ({'id': ident * 32, 'revision': 1} for ident in 'abcd')
        row = {'namespace': 'agent/default', 'workspace': 'profile', 'updated_at': '2026-01-01T00:00:00Z',
               'content': 'fixture', 'source': 'fixture', 'category': 'general', 'entities': [], 'status': 'active'}
        first, second = {**row, **a}, {**row, **b}
        for name, rows, chains, policy in (
            ('abstention with witnesses', [], [[a]], {}),
            ('duplicate row', [first, first], [[a]], {}),
            ('over policy max_results', [first, second], [[a, b]], {'max_results': 1}),
            ('chain without a projected row', [first], [[a], [b]], {}),
            ('over explicit max_hops', [first], [[a, b]], {'max_hops': 0}),
            ('over default max_hops', [first], [[a, b, c, d]], {}),
            ('conflicting omitted witness revisions', [first, second], [[a, c], [b, {**c, 'revision': 2}]], {}),
            ('revisited witness', [first], [[a, b, a]], {}),
            ('distinct witnesses exceed max_work', [first], [[a, b]], {'max_work': 1}),
            ('witness union exceeds max_work', [first, second], [[a, c], [b, d]], {'max_work': 3}),
            ('chain edges exceed max_expansions', [first], [[a, b, c]], {'max_expansions': 1}),
            ('expansion prefixes exceed max_expansions', [first, second], [[a, c], [a, b]], {'max_expansions': 1}),
        ):
            data = {'results': rows, 'retrieval_status': 'supported' if rows else 'insufficient_evidence',
                    'abstention_reason': None if rows else 'no_eligible_evidence',
                    'retrieval_metadata_version': 'opensearch-authority-v1', 'as_of': None,
                    'relationship_retrieval': {'version': 'relationship-v1',
                        'evidence_policy': 'lexical_chain_not_entailment', 'chains': chains,
                        'truncated': False, 'truncation_reasons': []}}
            with (self.subTest(case=name), authority_fixture(tool_list=self.relationship_tool_list(),
                  tool_result={'structuredContent': data}) as (url, calls)):
                with self.assertRaisesRegex(AuthorityClientError, 'valid current relationship-v1 result'):
                    self.client(url).search_relationships('fixture', policy=policy)
                self.assertEqual([call[2] for call in calls], ['memory_health', 'tools/list', 'memory_search_hybrid'])

    def test_current_relationship_recall_enforces_native_candidate_and_work_bounds(self):
        selectors = [{'id': f'{index:032x}', 'revision': 1} for index in range(26)]
        a, b, c, d = selectors[:4]
        row = {'namespace': 'agent/default', 'workspace': 'profile', 'updated_at': '2026-01-01T00:00:00Z',
               'content': 'fixture', 'source': 'fixture', 'category': 'general', 'entities': [], 'status': 'active'}
        # All paths fit the hop cap and share a root. Most witnesses aren't projected.
        branches = [[a, *selectors[start:start + 3]] for start in range(1, 26, 3)]
        cases: tuple[tuple[str, list[list[dict]], RelationshipRecallPolicy, bool], ...] = (
            ('26 selectors across chains', branches, {'max_hops': 3}, False),
            ('25 selectors across chains', branches[:-1], {'max_hops': 3}, True),
            ('intake only', [[a, b]], {'max_work': 2}, False),
            ('not enough work to queue and pop all prefixes', [[a, b, c]], {'max_work': 7}, False),
            ('shared prefixes still require work', [[a, b, c], [a, b, d]], {'max_work': 10}, False),
        )
        for name, chains, policy, allowed in cases:
            data = {'results': [{**row, **chain[-1]} for chain in chains], 'retrieval_status': 'supported',
                    'abstention_reason': None, 'retrieval_metadata_version': 'opensearch-authority-v1', 'as_of': None,
                    'relationship_retrieval': {'version': 'relationship-v1',
                        'evidence_policy': 'lexical_chain_not_entailment', 'chains': chains,
                        'truncated': False, 'truncation_reasons': []}}
            for raw in (False, True):
                with (self.subTest(case=name, raw=raw), authority_fixture(tool_list=self.relationship_tool_list(),
                      tool_result={'structuredContent': data}) as (url, calls)):
                    client = self.client(url)

                    def recall():
                        if raw:
                            return client.call('memory_search_hybrid', {
                                'query': 'fixture', 'limit': 20, 'relationship_policy': policy,
                            })
                        return client.search_relationships('fixture', limit=20, policy=policy)

                    if allowed:
                        self.assertEqual(recall(), data)
                    else:
                        with self.assertRaisesRegex(AuthorityClientError, 'valid current relationship-v1 result'):
                            recall()
                    self.assertEqual([call[2] for call in calls], ['memory_health', 'tools/list', 'memory_search_hybrid'])

    def test_raw_current_relationship_recall_uses_the_same_guards(self):
        raw = {'query': 'fixture', 'relationship_policy': {}}
        for tool_list, expected in ((None, ['memory_health', 'tools/list']),
                                    (self.relationship_tool_list(), ['memory_health', 'tools/list',
                                                                     'memory_search_hybrid'])):
            with self.subTest(tool_list=tool_list), authority_fixture(tool_list=tool_list) as (url, calls):
                with self.assertRaises(AuthorityClientError):
                    self.client(url).call('memory_search_hybrid', raw)
                self.assertEqual([call[2] for call in calls], expected)

    def test_literal_sequence_query_requires_exact_scope_and_read_role(self):
        tool = 'memory_bsc_query_sequence'
        arguments = {'sequence': ['one', 'two'], 'dimensions': 256}
        for health in ({'namespace': 'agent/other'}, {'workspace': 'other'}, {'credential_role': 'write'}):
            with self.subTest(health=health), authority_fixture(health) as (url, calls):
                client = self.client(url)
                with self.assertRaises(AuthorityClientError):
                    client.call(tool, arguments)
                with self.assertRaises(AuthorityClientError):
                    client.bsc_query_sequence(**arguments)
                self.assertEqual(calls, [('/mcp', 'Bearer ' + 'r' * 32, 'memory_health')] * 2)

    def test_read_only_client_cannot_dispatch_a_write(self):
        with authority_fixture() as (url, calls):
            client = self.client(url, write=None)
            for tool in ('memory_forget', 'memory_set_retention', 'memory_retention_execute',
                         'memory_bsc_put_association', 'memory_bsc_put_sequence', 'memory_bsc_rebuild'):
                with self.subTest(tool=tool), self.assertRaises(AuthorityClientError):
                    client.call(tool, {})
            self.assertFalse(calls)

    def test_redirect_is_refused_without_forwarding_secret(self):
        with authority_fixture() as (destination, dest_calls), authority_fixture(redirect=destination) as (url, calls):
            with self.assertRaises(AuthorityClientError):
                self.client(url).health()
            self.assertEqual(len(calls), 1)
            self.assertFalse(dest_calls)

    def test_native_mcp_http_lifecycle_through_the_client(self):
        try:
            import uvicorn

            from adapters.opensearch_authority_mcp import (
                AuthorityCredentials,
                create_authority_app,
            )
        except ModuleNotFoundError as error:
            if error.name in {'mcp', 'uvicorn'}:
                self.skipTest('install the MCP extra to exercise the real HTTP envelope')
            raise
        from palimpsest.opensearch_aggregate import OpenSearchAggregate
        from palimpsest.opensearch_authority import OpenSearchAuthority
        from palimpsest.opensearch_literal_bsc import OpenSearchLiteralBSC
        from tests.test_opensearch_authority import Embeddings
        from tests.test_opensearch_literal_bsc import SearchFixture
        from tests.test_opensearch_retention_receipt import ReceiptFixture

        scope = ('agent/default', 'profile')
        store = OpenSearchAuthority(ReceiptFixture(), Embeddings(), *scope)
        store.initialize()
        repo = OpenSearchAggregate(SearchFixture(), *scope)
        repo.initialize()
        app = create_authority_app(store, AuthorityCredentials('r' * 32, 'w' * 32, scope[1]),
                                   literal_bsc=OpenSearchLiteralBSC(repo, store))
        with native_authority_listener(app, uvicorn) as url:
            with patch('sqlite3.connect', side_effect=AssertionError('native authority used SQLite')):
                client = self.client(url)
                self.assertEqual(client.health()['credential_role'], 'read')
                self.assertEqual(client.health(write=True)['credential_role'], 'write')
                self.assertEqual(client.retention_receipt('missing-fixture-request')['status'], 'not_found')
                created = client.remember('Tin Petal is a fixture project.', 'host-integration-test',
                                          request_id='native-http-fixture', t_valid='2026-01-01T00:00:00Z')
                disposable = client.remember('Disposable fixture.', 'host-integration-test')
                with self.assertRaises(AuthorityClientError):
                    client.forget(disposable['id'], expected_revision=2)
                self.assertEqual(client.inspect(disposable['id'])['revision'], 1)
                client.forget(disposable['id'], expected_revision=1)
                self.assertNotIn(disposable['id'], [row['id'] for row in client.browse()['results']])
                record = created['id']
                self.assertEqual(created['revision'], 1)
                browsed = client.browse(limit=7, offset=0)
                self.assertEqual(browsed['results'][0]['id'], record)
                self.assertEqual(client.inspect(record)['revision'], 1)
                interval = client.search_hybrid('Tin Petal', limit=4, overlap_start='2025-01-01T00:00:00Z',
                                                overlap_end='2027-01-01T00:00:00Z')
                self.assertEqual([row['id'] for row in interval['results']], [record])
                point_in_time = client.search_hybrid('Tin Petal', limit=4, as_of='2027-01-01T00:00:00Z')
                self.assertEqual([row['id'] for row in point_in_time['results']], [record])
                self.assertIn(record, [row['id'] for row in client.call('memory_search_hybrid', {
                    'query': 'Tin Petal', 'prefetch': True})['results']])
                correction = {'expected_revision': 1, 'content': 'Tin Petal is an isolated fixture.',
                              'source': 'host-integration-test', 'request_id': 'correction-http-fixture'}
                corrected = client.correct(record, **correction)
                self.assertEqual(corrected['revision'], 2)
                self.assertEqual(client.correct(record, **correction), corrected)
                with self.assertRaises(AuthorityClientError):
                    client.correct(record, **{**correction, 'content': 'different'})
                history = client.correction_history(record)
                self.assertEqual([(e['request_id'], e['actor']) for e in history['events']],
                                 [('correction-http-fixture', 'authority-writer')])
                put = {'subject': 'Tin Petal', 'relation': 'owner', 'value': 'Mira',
                       'dimensions': 256, 'memory_id': record, 'request_id': 'http-bsc'}
                projection = client.call('memory_bsc_put_association', put)
                self.assertEqual(client.call('memory_bsc_put_association', put), projection)
                query = {'subject': 'Tin Petal', 'relation': 'owner', 'candidates': ['Mira'], 'dimensions': 256}
                self.assertEqual(client.call('memory_bsc_query_association', query), {'result': [['Mira', 1.0]]})
                sequence = ['one', 'two']
                seq = client.bsc_put_sequence(sequence, dimensions=256)
                reader = self.client(url, write=None)
                with patch.object(reader._opener, 'open', wraps=reader._opener.open) as opened:
                    matched = reader.bsc_query_sequence(sequence, dimensions=256)
                    self.assertEqual(matched, {'result': [{
                        'id': seq['id'], 'score': 1.0, 'items': sequence, 'memory_id': None,
                        'created_at': repo.get(seq['id'])['created_at'],
                    }]})
                    self.assertEqual(reader.bsc_query_sequence(sequence), {'result': []})
                    with self.assertRaises(AuthorityClientError):
                        reader.bsc_query_sequence(sequence, dimensions=255)
                bearer = 'Bearer ' + 'r' * 32
                health = (bearer, {'name': 'memory_health', 'arguments': {}})
                self.assertEqual(self.wire_calls(opened), [
                    call for dimensions in (256, 8192, 255) for call in (
                        health, (bearer, {'name': 'memory_bsc_query_sequence', 'arguments': {
                            'sequence': sequence, 'dimensions': dimensions,
                        }}),
                    )
                ])
                client.set_retention(record, expires_at='2024-01-01T00:00:00Z', expected_revision=2)
                self.assertEqual(client.call('memory_bsc_query_association', query), {'result': []})
                preview = client.retention_preview(now='2024-01-02T00:00:00Z')
                execution = {key: preview[key] for key in ('now', 'policy_version', 'preview_hash')}
                execution.update(confirmed=True, request_id='retention-http-fixture')
                self.assertEqual(client.retention_execute(**execution)['counts'], {'tombstoned': 1})
                self.assertEqual(client.retention_receipt(execution['request_id'])['status'], 'applied')
                self.assertFalse(client.call('memory_search_hybrid', {'query': 'Tin Petal'})['results'])

    def test_native_correction_edge_resolves_exact_retained_selectors_over_http(self):
        try:
            import uvicorn

            from adapters.opensearch_authority_mcp import (
                AuthorityCredentials,
                create_authority_app,
            )
        except ModuleNotFoundError as error:
            if error.name in {'mcp', 'uvicorn'}:
                self.skipTest('install the MCP extra to exercise the real HTTP envelope')
            raise
        from palimpsest.opensearch_authority import OpenSearchAuthority
        from tests.test_opensearch_authority import Embeddings, OpenSearchFixture

        scope = ('agent/default', 'profile')
        store = OpenSearchAuthority(OpenSearchFixture(), Embeddings(), *scope)
        store.initialize()
        instant = '2026-01-01T00:00:00Z'
        ident = store.remember('private original body', 'fixture:original', t_valid=instant)['id']
        store.correct(ident, 'private second body', 'fixture:second', 1, t_valid=instant)
        store.correct(ident, 'private current body', 'fixture:third', 2, t_valid=instant)
        credentials = AuthorityCredentials('r' * 32, 'w' * 32, scope[1])
        tool = 'memory_select_correction_edge'
        bearer = 'Bearer ' + 'r' * 32
        health = (bearer, {'name': 'memory_health', 'arguments': {}})

        for enabled, workspace in ((True, scope[1]), (False, scope[1]), (True, 'other')):
            options = {'enable_exact_revision_metadata': True} if enabled else {}
            app = create_authority_app(store, credentials, **options)
            with (self.subTest(enabled=enabled, workspace=workspace),
                  native_authority_listener(app, uvicorn) as url,
                  patch('sqlite3.connect', side_effect=AssertionError('native authority used SQLite'))):
                reader = self.client(url, write=None)
                event_id = reader.correction_history(ident)['events'][0]['event_id']
                args = {'id': ident, 'event_id': event_id}
                select = (bearer, {'name': tool, 'arguments': args})
                client = AuthorityClient(url, scope[0], workspace, 'r' * 32, 'w' * 32)
                with patch.object(client._opener, 'open', wraps=client._opener.open) as opened:
                    if not enabled or workspace != scope[1]:
                        with self.assertRaises(AuthorityClientError):
                            client.select_correction_edge(ident, event_id=event_id)
                    else:
                        edge = client.select_correction_edge(ident, event_id=event_id)
                        self.assertEqual(edge, {
                            'contract_version': 'correction-edge-v1', 'event_id': event_id,
                            'before': {'id': ident, 'revision': 1}, 'after': {'id': ident, 'revision': 2},
                        })
                        for selector, source in ((edge['before'], 'fixture:original'),
                                                 (edge['after'], 'fixture:second')):
                            metadata = reader.select_retained_revision(selector['id'], revision=selector['revision'])
                            self.assertEqual((metadata['source'], metadata['status']), (source, 'superseded'))
                            self.assertNotIn('content', metadata)
                        with self.assertRaises(AuthorityClientError):
                            reader.select_correction_edge(ident, event_id='0' * 32)
                self.assertEqual(self.wire_calls(opened), [health, select] if workspace == scope[1] else [health])

    def test_correction_edge_refuses_malformed_selectors_before_transport(self):
        valid = 'a' * 32
        error = 'invalid correction edge selector'
        client = self.client('http://127.0.0.1:15301/mcp')
        for ident, event_id in (('A' * 32, valid), (valid, ''), (valid, 'b' * 65), ('a' * 31, valid),
                                (valid, 'b' * 32 + '\n'), (valid, 'b' * 31 + 'g')):
            with self.subTest(ident=ident, event_id=event_id), patch.object(client, 'health') as health, \
                    patch.object(client, '_rpc', return_value={
                        'contract_version': 'correction-edge-v1', 'event_id': event_id,
                        'before': {'id': ident, 'revision': 1}, 'after': {'id': ident, 'revision': 2},
                    }) as rpc:
                with self.assertRaisesRegex(ValueError, error):
                    client.select_correction_edge(ident, event_id=event_id)
                health.assert_not_called()
                rpc.assert_not_called()

    def test_correction_edge_client_rejects_unbound_or_body_bearing_results(self):
        ident, event_id = 'a' * 32, 'b' * 32
        before, after = {'id': ident, 'revision': 1}, {'id': ident, 'revision': 2}
        valid = {'contract_version': 'correction-edge-v1', 'event_id': event_id, 'before': before, 'after': after}
        for data in ({**valid, 'event_id': 'c' * 32}, {**valid, 'contract_version': 'other'},
                     {**valid, 'after': {'id': 'c' * 32, 'revision': 2}}, {**valid, 'after': before},
                     {**valid, 'after': {**after, 'revision': 3}},
                     {**valid, 'before': {**before, 'revision': True}},
                     {**valid, 'before': {**before, 'content': 'private body'}},
                     {**valid, 'evidence': {'content': 'private evidence body'}}):
            with self.subTest(data=data), authority_fixture(tool_result={'structuredContent': data}) as (url, calls):
                with self.assertRaises(AuthorityClientError):
                    self.client(url).select_correction_edge(ident, event_id=event_id)
                self.assertEqual([call[2] for call in calls], ['memory_health', 'memory_select_correction_edge'])

    def test_native_literal_sequence_query_fails_closed_when_disabled(self):
        try:
            import uvicorn

            from adapters.opensearch_authority_mcp import (
                AuthorityCredentials,
                create_authority_app,
            )
        except ModuleNotFoundError as error:
            if error.name in {'mcp', 'uvicorn'}:
                self.skipTest('install the MCP extra to exercise the real HTTP envelope')
            raise
        from palimpsest.opensearch_authority import OpenSearchAuthority
        from tests.test_opensearch_authority import Embeddings
        from tests.test_opensearch_retention_receipt import ReceiptFixture

        scope = ('agent/default', 'profile')
        store = OpenSearchAuthority(ReceiptFixture(), Embeddings(), *scope)
        store.initialize()
        app = create_authority_app(store, AuthorityCredentials('r' * 32, 'w' * 32, scope[1]))
        with native_authority_listener(app, uvicorn) as url:
            client = self.client(url)
            with patch('sqlite3.connect', side_effect=AssertionError('native authority used SQLite')), \
                    patch.object(client._opener, 'open', wraps=client._opener.open) as opened:
                with self.assertRaises(AuthorityClientError):
                    client.bsc_query_sequence(['one', 'two'])
            bearer = 'Bearer ' + 'r' * 32
            self.assertEqual(self.wire_calls(opened), [
                (bearer, {'name': 'memory_health', 'arguments': {}}),
                (bearer, {'name': 'memory_bsc_query_sequence', 'arguments': {
                    'sequence': ['one', 'two'], 'dimensions': 8192,
                }}),
            ])

    def test_rejects_remote_and_credential_bearing_urls(self):
        for url in ('http://example.invalid/mcp', 'http://localhost.example.invalid/mcp',
                    'http://user:secret@127.0.0.1:34123/mcp', 'http://127.0.0.1:34123/mcp?token=secret'):
            with self.subTest(url=url), self.assertRaises(AuthorityClientError):
                self.client(url)
