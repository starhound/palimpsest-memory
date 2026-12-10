"""Synthetic authenticated MCP and SQLite correction-history contract tests."""
import copy
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from starlette.testclient import TestClient

from adapters.opensearch_authority_mcp import AuthorityCredentials, create_authority_app
from adapters.opensearch_revision_mcp import inspect_retained
from palimpsest.opensearch_authority import OpenSearchAuthority
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified
from tests.test_opensearch_authority import Embeddings, OpenSearchFixture

START = '2026-01-01T00:00:00Z'
EDIT = '2026-02-01T00:00:00Z'
EXPIRY = '2026-03-01T00:00:00Z'
BEFORE_EXPIRY = '2026-02-28T23:59:59.999999Z'
READER = 'synthetic-reader-' + 'r' * 32
WRITER = 'synthetic-writer-' + 'w' * 32
TOOL = 'memory_correction_history'


class RevisionMcpTests(unittest.TestCase):
    def setUp(self):
        self.backend = OpenSearchFixture()
        self.store = OpenSearchAuthority(self.backend, Embeddings(), 'contract', 'revision')
        self.store.initialize()
        app = create_authority_app(self.store, AuthorityCredentials(READER, WRITER, 'revision'))
        self.resources = ExitStack()
        self.addCleanup(self.resources.close)
        self.client = self.resources.enter_context(TestClient(app, base_url='http://127.0.0.1:15321',
                                                             client=('127.0.0.1', 12345)))

    def rpc(self, method, params, token: str | None = READER, **headers):
        if token is not None:
            headers['Authorization'] = 'Bearer ' + token
        return self.client.post('/mcp', headers={'Accept': 'application/json, text/event-stream', **headers},
                                json={'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params})

    def call(self, name, arguments, token=READER):
        return self.rpc('tools/call', {'name': name, 'arguments': arguments}, token).json()['result']

    def payload(self, result):
        self.assertFalse(result['isError'], result)
        if 'structuredContent' in result:
            return result['structuredContent']
        return json.loads(result['content'][0]['text'])

    def history(self, ident, **arguments):
        result = self.call(TOOL, {'id': ident, **arguments})
        self.assertFalse(result['isError'], result)
        return result['structuredContent']

    def remember(self, content='Orchid phase copper'):
        return self.store.remember(content, 'fixture:initial', category='fact', t_valid=START)['id']

    def correct(self, ident, expected_revision=1):
        return self.store.correct(ident, 'Orchid phase silver', 'fixture:corrected',
                                  expected_revision, t_valid=EDIT)

    def assert_unavailable(self, ident):
        result = self.call(TOOL, {'id': ident})
        self.assertTrue(result['isError'], result)
        self.assertNotIn('structuredContent', result)
        self.assertNotIn('Orchid', json.dumps(result))
        self.assertNotIn('fixture:', json.dumps(result))

    def test_authenticated_closed_read_schema_and_empty_history(self):
        ident = self.remember()
        params = {'name': TOOL, 'arguments': {'id': ident}}
        with patch.object(self.store, '_read', wraps=self.store._read) as read:
            for token in (None, 'invalid'):
                self.assertEqual(self.rpc('tools/call', params, token).status_code, 401)
            self.assertEqual(self.rpc('tools/call', params, **{'x-palimpsest-workspace': 'spoof'}).status_code, 403)
            for extra in ({'workspace': 'spoof'}, {'namespace': 'spoof'}, {'limit': 0},
                          {'limit': 501}, {'limit': True}, {'limit': '2'}, {'limit': 1.0}):
                self.assertTrue(self.call(TOOL, {'id': ident, **extra})['isError'])
            read.assert_not_called()
        tools = self.rpc('tools/list', {}).json()['result']['tools']
        tool = next(t for t in tools if t['name'] == TOOL)
        schema = tool['inputSchema']
        self.assertIs(tool['annotations']['readOnlyHint'], True)
        self.assertIs(schema['additionalProperties'], False)
        self.assertEqual(schema['required'], ['id'])
        self.assertEqual(set(schema['properties']), {'id', 'limit'})
        self.assertEqual({k: schema['properties']['limit'][k] for k in ('type', 'default', 'minimum', 'maximum')},
                         {'type': 'integer', 'default': 50, 'minimum': 1, 'maximum': 500})
        empty = self.history(ident, limit=500)
        self.assertEqual(empty['events'], [])
        self.assertEqual(empty['event_count'], 0)
        self.assertFalse(empty['truncated'])
        self.assertEqual(self.payload(self.call(TOOL, {'id': ident}, WRITER)), empty)

    def test_opt_in_exact_revision_metadata(self):
        name = 'memory_select_retained_revision'
        ident = self.remember()
        self.store.correct(ident, 'Orchid phase silver', 'fixture:corrected', 1, t_valid=START)
        args = {'id': ident, 'revision': 1}
        default_tools = self.rpc('tools/list', {}).json()['result']['tools']
        self.assertNotIn(name, {tool['name'] for tool in default_tools})
        self.assertTrue(self.call(name, args)['isError'])

        app = create_authority_app(self.store, AuthorityCredentials(READER, WRITER, 'revision'),
                                   enable_exact_revision_metadata=True)
        self.client = self.resources.enter_context(TestClient(app, base_url='http://127.0.0.1:15321',
                                                             client=('127.0.0.1', 12345)))
        tools = self.rpc('tools/list', {}).json()['result']['tools']
        edge_name = 'memory_select_correction_edge'
        self.assertEqual([tool for tool in tools if tool['name'] not in (name, edge_name)], default_tools)
        edge_tool = next(tool for tool in tools if tool['name'] == edge_name)
        self.assertIs(edge_tool['annotations']['readOnlyHint'], True)
        self.assertIs(edge_tool['inputSchema']['additionalProperties'], False)
        self.assertEqual(set(edge_tool['inputSchema']['required']), {'id', 'event_id'})
        tool = next(tool for tool in tools if tool['name'] == name)
        schema = tool['inputSchema']
        self.assertIs(tool['annotations']['readOnlyHint'], True)
        self.assertIs(schema['additionalProperties'], False)
        self.assertEqual(set(schema['required']), set(args))
        self.assertEqual(set(schema['properties']), set(args))
        params = {'name': name, 'arguments': args}
        with patch.object(self.store, '_read', wraps=self.store._read) as read:
            self.assertEqual(self.rpc('tools/call', params, None).status_code, 401)
            self.assertEqual(self.rpc('tools/call', params, **{'x-palimpsest-workspace': 'spoof'}).status_code, 403)
            for invalid in ({'id': ident}, *({**args, 'revision': v} for v in (0, True, '1', 1.0)),
                            *({**args, k: v} for k, v in (('namespace', 'spoof'), ('workspace', 'spoof'),
                                                           ('as_of', START), ('include_content', True)))):
                self.assertTrue(self.call(name, invalid)['isError'], invalid)
            read.assert_not_called()

        foreign = OpenSearchAuthority(OpenSearchFixture(), Embeddings(), 'contract', 'foreign')
        foreign.initialize()
        foreign_id = foreign.remember('Orchid foreign body', 'fixture:foreign', t_valid=START)['id']
        # Simulate a foreign document being returned by the scoped index.
        self.backend.documents[foreign_id] = foreign.backend.documents[foreign_id]
        with patch.object(self.store, 'search', side_effect=AssertionError('no search fallback')) as search:
            snapshot = self.payload(self.call(name, args))
            self.assertEqual(set(snapshot), {'id', 'revision', 'updated_at', 'source', 'category',
                                            'status', 't_valid', 't_invalid', 'content_sha256'})
            self.assertEqual((snapshot['id'], snapshot['revision'], snapshot['status'],
                              snapshot['t_valid'], snapshot['t_invalid']), (ident, 1, 'superseded', START, START))
            self.assertEqual(snapshot['content_sha256'], hashlib.sha256(b'Orchid phase copper').hexdigest())
            for unavailable in ({**args, 'revision': 3}, {**args, 'id': foreign_id}):
                result = self.call(name, unavailable)
                self.assertTrue(result['isError'], result)
                self.assertNotIn('structuredContent', result)
                self.assertNotIn('Orchid', json.dumps(result))
            search.assert_not_called()
        event_id = self.history(ident)['events'][0]['event_id']
        edge_args = {'id': ident, 'event_id': event_id}
        edge_result = self.call(edge_name, edge_args)
        self.assertEqual(self.payload(edge_result), {
            'contract_version': 'correction-edge-v1', 'event_id': event_id,
            'before': {'id': ident, 'revision': 1}, 'after': {'id': ident, 'revision': 2},
        })
        self.assertNotIn('Orchid', json.dumps(edge_result))
        self.assertTrue(self.call(edge_name, {**edge_args, 'include_content': True})['isError'])
        self.assertTrue(self.call(edge_name, {**edge_args, 'id': foreign_id})['isError'])
        recalled = self.payload(self.call('memory_search_hybrid', {'query': 'Orchid phase silver', 'as_of': START}))
        self.assertEqual([(row['id'], row['revision']) for row in recalled['results']], [(ident, 2)])

    def test_cli_exact_metadata_opt_in_rejects_sqlite_and_offline_authority(self):
        command = [sys.executable, '-m', 'adapters.palimpsest_mcp_http', '--authority-exact-revision-metadata']
        for args in ([], ['--storage-backend', 'opensearch', '--initialize-authority']):
            with self.subTest(args=args):
                result = subprocess.run(command + args, env={'PATH': os.defpath}, text=True, capture_output=True,
                                        timeout=12, check=False)
                self.assertEqual(result.returncode, 2)
                self.assertIn('--authority-exact-revision-metadata requires serving OpenSearch MCP HTTP',
                              result.stderr)

    def test_correction_records_authenticated_actor_and_request(self):
        ident = self.remember()
        args = {'id': ident, 'content': 'Orchid silver', 'source': 'fixture:corrected',
                'expected_revision': 1, 'request_id': 'request-1', 't_valid': EDIT}
        self.assertTrue(self.call('memory_correct', args, READER)['isError'])
        result = self.payload(self.call('memory_correct', args, WRITER))
        self.assertEqual(self.payload(self.call('memory_correct', args, WRITER)), result)
        event = self.history(ident)['events'][0]
        self.assertEqual((event['actor'], event['request_id']), ('authority-writer', 'request-1'))

    def test_exact_public_keys_and_diff_parity_with_sqlite(self):
        with patch.dict(os.environ, {'PALIMPSEST_MEMORY_BACKEND': 'deterministic',
                                     'PALIMPSEST_EMBEDDING_ENABLED': '0', 'LANGFUSE_ENABLED': '0'}):
            tmp = self.resources.enter_context(tempfile.TemporaryDirectory())
            sql = Store(Path(tmp) / 'revision.sqlite3', namespace='contract', workspace='revision')
            initial = 'Orchid ' + '€' * 180 + ' canopy'
            changed = 'Orchid ' + 'é' * 280 + ' canopy'
            first = remember_verified(sql, initial, 'fixture:initial', category='fact', t_valid=START)
            second = sql.correct(first['id'], changed, 'fixture:corrected', t_valid=EDIT, request_id='first')
            # Same effective instant and a source-only correction: causal order
            # must follow the revision list, not timestamps or content inequality.
            third = sql.correct(second['id'], changed, 'fixture:second', t_valid=EDIT, request_id='second')
            expected = sql.correction_history(third['id'])
            sql.forget(third['id'])
            forgotten = sql.correction_history(first['id'])

        ident = self.remember(initial)
        self.store.correct(ident, changed, 'fixture:corrected', 1, t_valid=EDIT)
        self.store.correct(ident, changed, 'fixture:second', 2, t_valid=EDIT)
        saved = copy.deepcopy(self.backend.documents[ident])
        actual = self.history(ident)
        self.assertEqual(set(actual), set(expected))
        self.assertEqual({k: actual[k] for k in ('contract_version', 'scope', 'event_count', 'truncated')},
                         {k: expected[k] for k in ('contract_version', 'scope', 'event_count', 'truncated')})
        self.assertEqual((actual['fact_id'], actual['chain_root']), (ident, ident))
        for i, (edge, sql_edge) in enumerate(zip(actual['events'], expected['events'], strict=True), 1):
            self.assertEqual(set(edge), set(sql_edge))
            equal_keys = set(edge) - {'old_fact_id', 'new_fact_id', 'event_id', 'actor', 'request_id',
                                      'policy_version', 'created_at'}
            self.assertEqual({k: edge[k] for k in equal_keys}, {k: sql_edge[k] for k in equal_keys})
            self.assertEqual((edge['old_fact_id'], edge['new_fact_id']), (ident, ident))
            self.assertNotEqual(sql_edge['old_fact_id'], sql_edge['new_fact_id'])
            self.assertEqual(edge['policy_version'], 'opensearch-correction-event-v1')
            self.assertIsNone(edge['actor'])
            self.assertIsNone(edge['request_id'])
            revisions = [*saved['_source']['history'], saved['_source']]
            self.assertEqual(edge['created_at'], revisions[i]['updated_at'])
        self.assertTrue(actual['events'][0]['field_diff']['fields']['content']['truncated'])
        self.assertNotIn('content', actual['events'][1]['field_diff']['fields'])
        self.assertEqual(len({edge['event_id'] for edge in actual['events']}), 2)
        bounded = self.history(ident, limit=1)
        self.assertEqual(bounded['event_count'], 2)
        self.assertTrue(bounded['truncated'])
        self.assertEqual(bounded['events'], actual['events'][:1])
        self.assertEqual(self.backend.documents[ident], saved)
        self.assertEqual(forgotten['event_count'], 2)
        self.assertTrue(all(e['field_diff']['status'] == 'unavailable' for e in forgotten['events']))
        self.store.forget(ident, 3)
        self.assert_unavailable(ident)
        row = self.backend.documents[ident]['_source']
        self.assertEqual(set(row), {'namespace', 'workspace', 'state', 'revision', 'updated_at'})
        with self.assertRaises(ValueError):
            inspect_retained(self.store, ident)

    def test_legacy_edge_does_not_invent_a_complete_diff(self):
        ident = self.remember()
        # Legacy documents did not have a validity interval to carry forward.
        self.backend.documents[ident]['_source'].pop('valid_from')
        self.correct(ident)
        self.assertEqual(self.backend.documents[ident]['_source']['temporal_history'], [])
        with patch.object(self.store.embedder, 'embed', side_effect=AssertionError('history must not embed')):
            history = self.history(ident)
        self.assertEqual(history['event_count'], 1)
        edge = history['events'][0]
        self.assertEqual(edge['effective_at'], EDIT)
        self.assertEqual(edge['field_diff'], {'version': 'correction-field-diff-v1',
                                             'basis': 'current-stored-revisions',
                                             'status': 'unavailable', 'fields': {}})

    def test_retention_version_gaps_soft_expiry_and_hard_expiry(self):
        ident = self.remember()
        clock = 'palimpsest.opensearch_authority._now'
        with patch(clock, return_value=BEFORE_EXPIRY):
            self.store.set_retention(ident, EXPIRY, expected_revision=1)
            self.correct(ident, 2)
            before = self.history(ident)['events'][0]
            self.assertIsNotNone(before['created_at'])
            self.store.set_retention(ident, EXPIRY, expected_revision=3)
            after = self.history(ident)
            self.assertEqual(after['event_count'], 1)
            self.assertEqual(after['events'][0], before)
            self.assertEqual(inspect_retained(self.store, ident), self.store.inspect(ident))
        with patch(clock, return_value=EXPIRY):
            self.assert_unavailable(ident)
            with self.assertRaises(ValueError):
                inspect_retained(self.store, ident)
            row = self.backend.documents[ident]['_source']
            self.assertEqual(row['state'], 'active')
            self.assertIn('content', row['history'][0])
            preview = self.store.retention_preview(EXPIRY)
            result = self.store.retention_execute(EXPIRY, preview['policy_version'],
                                                  preview['preview_hash'], True, 'fixture-retention')
            self.assertEqual(result['counts'], {'tombstoned': 1})
            self.assert_unavailable(ident)
            with self.assertRaises(ValueError):
                inspect_retained(self.store, ident)
        row = self.backend.documents[ident]['_source']
        self.assertEqual(row['state'], 'expired')
        self.assertEqual(set(row), {'namespace', 'workspace', 'state', 'revision', 'updated_at',
                                    'expires_at', 'retention_request_id', 'retention_receipt'})

    def test_expiry_between_readback_and_release_withholds_prepared_result(self):
        ident = self.remember()
        self.correct(ident)
        clock = 'palimpsest.opensearch_authority._now'
        with patch(clock, return_value=BEFORE_EXPIRY):
            self.store.set_retention(ident, EXPIRY, expected_revision=2)
        for read in (lambda: self.assert_unavailable(ident),
                     lambda: self.assertRaises(ValueError, inspect_retained, self.store, ident)):
            with patch(clock, side_effect=[BEFORE_EXPIRY, BEFORE_EXPIRY, EXPIRY]):
                read()

    def test_malformed_readback_and_lost_scope_fail_closed(self):
        ident = self.remember()
        self.correct(ident)
        valid = copy.deepcopy(self.backend.documents[ident])
        for key, value in (('_index', 'wrong-index'), ('_id', 'a' * 32), ('_seq_no', True),
                           ('_shards', {'failed': 1})):
            with self.subTest(key=key):
                self.backend.documents[ident] = {**valid, key: value}
                self.assert_unavailable(ident)
        for key, value in (('workspace', 'wrong-scope'), ('namespace', 'wrong-scope'),
                           ('history', valid['_source']['history'] * 2), ('valid_from', START)):
            with self.subTest(key=key):
                self.backend.documents[ident] = {**valid, '_source': {**valid['_source'], key: value}}
                self.assert_unavailable(ident)
        self.assert_unavailable('a' * 32)
        self.backend.documents[ident] = valid
        self.backend.index_uuid = 'replaced'
        self.assert_unavailable(ident)

    def test_superseding_readback_withholds_prepared_result(self):
        ident = self.remember()
        self.correct(ident)
        original = self.store._read
        calls = 0

        def forget_between_reads(key):
            nonlocal calls
            calls += 1
            if calls == 2:
                self.store.forget(ident, 2)
            return original(key)

        with patch.object(self.store, '_read', side_effect=forget_between_reads):
            self.assert_unavailable(ident)
        self.assertEqual(self.backend.documents[ident]['_source']['state'], 'forgotten')
