"""Operation-bound forget receipts in the OpenSearch authority and MCP surface."""
import copy
import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Lock
from unittest.mock import patch

from starlette.testclient import TestClient

from adapters.opensearch_authority_mcp import AuthorityCredentials, create_authority_app
from palimpsest.authority_client import AuthorityClient
from palimpsest.opensearch_authority import OpenSearchAuthority, WriteConflict
from palimpsest.security import AuthenticationError, Principal
from tests.test_opensearch_authority import Embeddings, OpenSearchFixture

_READ = 'fixture-read-' + 'r' * 32
_WRITE = 'fixture-write-' + 'w' * 32
_WRITE_B = 'fixture-write-b-' + 'b' * 32
_OLD_TOMBSTONE_KEYS = {'namespace', 'workspace', 'state', 'revision', 'updated_at'}
_RECEIPT_KEYS = {'contract_version', 'operation', 'scope', 'target', 'expected_revision',
                 'revision', 'actor', 'digest'}


class ForgetReceiptTests(unittest.TestCase):
    def setUp(self):
        self.backend = OpenSearchFixture()
        self.provider = Embeddings()
        self.store = OpenSearchAuthority(self.backend, self.provider, 'vm', 'default')
        self.store.initialize()

    def remember(self, content='Copper Orchid synthetic canary payload.', request_id=None):
        return self.store.remember(content, 'synthetic-source', request_id=request_id)

    def test_old_no_id_forget_is_compatible_and_never_confirmable_by_id(self):
        record = self.remember()
        ident = record['id']
        self.assertEqual(self.store.forget(ident, 1),
                         {'id': ident, 'status': 'deleted', 'revision': 2})
        row = self.backend.documents[ident]['_source']
        self.assertEqual(set(row), _OLD_TOMBSTONE_KEYS)
        self.assertNotIn('Copper Orchid synthetic canary payload.', repr(row))
        with self.assertRaisesRegex(ValueError, '^memory not available$'):
            self.store.forget(ident, 1, request_id='new-id-after-old-tombstone', actor='a')
        self.assertEqual(self.backend.documents[ident]['_source'], row)
        with patch.object(self.backend, '_request') as requests:
            for revision in (0, -1, True, '1', None):
                with self.subTest(revision=revision), self.assertRaisesRegex(
                        ValueError, '^expected_revision must be a positive integer$'):
                    self.store.forget(ident, revision, request_id='invalid-revision', actor='a')
            requests.assert_not_called()

    def test_initialize_upgrades_legacy_mapping_with_forget_receipt_fields(self):
        legacy = copy.deepcopy(self.backend.mapping)
        for field in ('forget_request_id', 'forget_receipt'):
            legacy['properties'].pop(field)
        self.backend.mapping = legacy
        reopened = OpenSearchAuthority(self.backend, self.provider, 'vm', 'default')
        with self.assertRaisesRegex(RuntimeError, 'history upgrade'):
            reopened.verify()
        reopened.initialize()
        self.assertEqual(self.backend.mapping['properties']['forget_request_id'], {'type': 'keyword'})
        self.assertEqual(self.backend.mapping['properties']['forget_receipt'],
                         {'type': 'object', 'enabled': False})
        self.assertEqual(reopened.verify(), 'palimpsest-authority-v1')

    def test_receipt_is_atomic_content_free_and_replays_once_after_restart(self):
        record = self.remember(request_id='create-receipt')
        ident = record['id']
        calls = []
        request = self.backend._request

        def counted(method, path, body=None, **kwargs):
            calls.append((method, path, body))
            return request(method, path, body, **kwargs)

        with patch.object(self.backend, '_request', side_effect=counted):
            result = self.store.forget(ident, 1, request_id='forget-receipt', actor='agent:a')
        puts = [entry for entry in calls if entry[0] == 'PUT']
        self.assertEqual(len(puts), 1)
        self.assertTrue(puts[0][1].startswith('/_doc/' + ident))
        row = self.backend.documents[ident]['_source']
        self.assertEqual(set(row), _OLD_TOMBSTONE_KEYS | {'forget_request_id', 'forget_receipt'})
        self.assertEqual(row['state'], 'forgotten')
        self.assertEqual(row['revision'], 2)
        self.assertEqual(set(row['forget_receipt']), _RECEIPT_KEYS)
        self.assertEqual(row['forget_receipt']['contract_version'], 'opensearch-forget-v1')
        self.assertEqual(row['forget_receipt']['operation'], 'forget')
        self.assertEqual(row['forget_receipt']['scope'], {'namespace': 'vm', 'workspace': 'default'})
        self.assertEqual(row['forget_receipt']['target'], ident)
        self.assertEqual(row['forget_receipt']['expected_revision'], 1)
        self.assertEqual(row['forget_receipt']['revision'], 2)
        self.assertEqual(row['forget_receipt']['actor'], 'agent:a')
        self.assertRegex(row['forget_receipt']['digest'], r'^[a-f0-9]{64}$')
        self.assertEqual(puts[0][2], row)
        self.assertEqual(result['id'], ident)
        self.assertEqual(result['status'], 'deleted')
        self.assertEqual(result['revision'], 2)
        self.assertEqual(result['request_id'], 'forget-receipt')
        self.assertEqual(result['receipt'], row['forget_receipt'])
        for forbidden in ('Copper Orchid synthetic canary payload.', 'content', 'vector', 'history'):
            self.assertNotIn(forbidden, json.dumps(row))
            self.assertNotIn(forbidden, json.dumps(result))
        snapshot = copy.deepcopy(self.backend.documents)
        with self.assertRaises(ValueError):
            self.store.inspect(ident)
        self.assertEqual(self.store.search('Copper Orchid'), [])
        self.assertEqual(self.store.browse()['results'], [])

        reopened = OpenSearchAuthority(self.backend, self.provider, 'vm', 'default')
        replay_calls = []
        request = self.backend._request

        def replay_counted(method, path, body=None, **kwargs):
            replay_calls.append((method, path))
            return request(method, path, body, **kwargs)

        with patch.object(self.backend, '_request', side_effect=replay_counted):
            replayed = reopened.forget(ident, 1, request_id='forget-receipt', actor='agent:a')
        self.assertEqual(replayed, result)
        self.assertFalse(any(method == 'PUT' for method, _ in replay_calls))
        self.assertEqual(self.backend.documents, snapshot)
        with patch.object(self.backend, '_request', wraps=self.backend._request) as requests:
            self.assertEqual(reopened.forget(ident, 1, request_id='forget-receipt', actor='agent:a'),
                             result)
            self.assertFalse(any(call.args[0] == 'PUT' for call in requests.call_args_list))

    def test_matching_replay_refuses_mismatches_without_leaking_state(self):
        first = self.remember('Copper Orchid first synthetic canary.', request_id='create-first')
        second = self.remember('Silver Orchid second synthetic canary.', request_id='create-second')
        old = self.remember('Petal old no-id synthetic canary.', request_id='create-old')
        ident, other = first['id'], second['id']
        committed = self.store.forget(ident, 1, request_id='forget-first', actor='agent:a')
        old_committed = self.store.forget(old['id'], 1)
        self.assertEqual(old_committed, {'id': old['id'], 'status': 'deleted', 'revision': 2})
        snapshot = copy.deepcopy(self.backend.documents)
        refusals = (
            ('different request id', lambda: self.store.forget(
                ident, 1, request_id='forget-other', actor='agent:a')),
            ('different actor', lambda: self.store.forget(
                ident, 1, request_id='forget-first', actor='agent:b')),
            ('no actor', lambda: self.store.forget(
                ident, 1, request_id='forget-first')),
            ('newer revision', lambda: self.store.forget(
                ident, 2, request_id='forget-first', actor='agent:a')),
            ('unrelated active target reusing id', lambda: self.store.forget(
                other, 1, request_id='forget-first', actor='agent:a')),
            ('old tombstone with request id', lambda: self.store.forget(
                old['id'], 1, request_id='forget-old', actor='agent:a')),
        )
        for label, action in refusals:
            with self.subTest(label=label):
                with self.assertRaisesRegex(ValueError, '^memory not available$') as error:
                    action()
                self.assertEqual(str(error.exception), 'memory not available')
                self.assertEqual(self.backend.documents, snapshot)
        self.assertEqual(self.store.forget(ident, 1, request_id='forget-first', actor='agent:a'),
                         committed)
        self.assertEqual(self.backend.documents, snapshot)
        self.assertEqual(self.backend.documents[other]['_source']['state'], 'active')

    def test_tampered_scope_target_revision_operation_receipt_is_not_confirmed(self):
        record = self.remember(request_id='create-tamper')
        ident = record['id']
        committed = self.store.forget(ident, 1, request_id='forget-tamper', actor='agent:a')
        original = copy.deepcopy(self.backend.documents[ident])
        row = self.backend.documents[ident]['_source']
        tamperings = (
            ('receipt scope', row['forget_receipt'], 'scope', {'namespace': 'vm', 'workspace': 'other'}),
            ('receipt target', row['forget_receipt'], 'target', 'f' * 32),
            ('receipt expected revision', row['forget_receipt'], 'expected_revision', 2),
            ('receipt revision', row['forget_receipt'], 'revision', 3),
            ('receipt operation', row['forget_receipt'], 'operation', 'correct'),
            ('receipt actor', row['forget_receipt'], 'actor', 'agent:b'),
            ('receipt digest', row['forget_receipt'], 'digest', 'e' * 64),
            ('receipt version', row['forget_receipt'], 'contract_version', 'other'),
            ('request token', row, 'forget_request_id', 'e' * 64),
            ('tombstone revision', row, 'revision', 3),
        )
        for label, holder, key, value in tamperings:
            with self.subTest(label=label):
                saved = holder[key]
                holder[key] = value
                with self.assertRaisesRegex(ValueError, '^memory not available$'):
                    self.store.forget(ident, 1, request_id='forget-tamper', actor='agent:a')
                holder[key] = saved
        row['content'] = 'Copper Orchid synthetic tampered canary.'
        with self.assertRaisesRegex(ValueError, '^memory not available$'):
            self.store.forget(ident, 1, request_id='forget-tamper', actor='agent:a')
        self.backend.documents[ident] = original
        self.assertEqual(self.store.forget(ident, 1, request_id='forget-tamper', actor='agent:a'),
                         committed)

        other_backend = OpenSearchFixture()
        other = OpenSearchAuthority(other_backend, self.provider, 'vm', 'other')
        other.initialize()
        moved = copy.deepcopy(original)
        moved['_source']['workspace'] = 'other'
        other_backend.documents[ident] = moved
        with self.assertRaisesRegex(ValueError, '^memory not available$'):
            other.forget(ident, 1, request_id='forget-tamper', actor='agent:a')
        self.assertEqual(other_backend.documents[ident], moved)

    def test_lost_acknowledgement_commits_once_and_replays_after_restart(self):
        record = self.remember(request_id='create-lost')
        ident = record['id']
        request = self.backend._request
        state = {'drop': True, 'commits': 0}

        def lost_acknowledgement(method, path, body=None, **kwargs):
            reply = request(method, path, body, **kwargs)
            if method == 'PUT' and path.startswith('/_doc/' + ident):
                state['commits'] += 1
                if state['drop']:
                    state['drop'] = False
                    raise RuntimeError('synthetic lost acknowledgement after commit')
            return reply

        with patch.object(self.backend, '_request', side_effect=lost_acknowledgement):
            with self.assertRaisesRegex(RuntimeError, 'lost acknowledgement'):
                self.store.forget(ident, 1, request_id='forget-lost', actor='agent:a')
        row = self.backend.documents[ident]['_source']
        self.assertEqual((row['state'], row['revision']), ('forgotten', 2))
        self.assertEqual(row['forget_receipt']['target'], ident)
        committed_seq = self.backend.documents[ident]['_seq_no']
        reopened = OpenSearchAuthority(self.backend, self.provider, 'vm', 'default')
        with patch.object(self.backend, '_request', side_effect=lost_acknowledgement):
            replayed = reopened.forget(ident, 1, request_id='forget-lost', actor='agent:a')
        self.assertEqual((replayed['status'], replayed['revision']), ('deleted', 2))
        self.assertEqual(replayed['receipt']['target'], ident)
        self.assertEqual(state['commits'], 1)
        self.assertEqual(self.backend.documents[ident]['_seq_no'], committed_seq)
        self.assertEqual(reopened.forget(ident, 1, request_id='forget-lost', actor='agent:a'), replayed)
        self.assertEqual(state['commits'], 1)
        self.assertEqual(self.backend.documents[ident]['_seq_no'], committed_seq)

    def test_outage_before_commit_leaves_no_receipt_and_same_retry_commits_once(self):
        record = self.remember(request_id='create-outage')
        ident = record['id']
        before = copy.deepcopy(self.backend.documents)
        request = self.backend._request
        state = {'offline': True, 'commits': 0}

        def outage(method, path, body=None, **kwargs):
            if state['offline'] and method == 'PUT' and path.startswith('/_doc/' + ident):
                raise RuntimeError('synthetic authority outage before commit')
            reply = request(method, path, body, **kwargs)
            if method == 'PUT' and path.startswith('/_doc/' + ident):
                state['commits'] += 1
            return reply

        with patch.object(self.backend, '_request', side_effect=outage):
            with self.assertRaisesRegex(RuntimeError, 'outage before commit'):
                self.store.forget(ident, 1, request_id='forget-outage', actor='agent:a')
            self.assertEqual(self.backend.documents, before)
            self.assertEqual(self.backend.documents[ident]['_source']['state'], 'active')
            self.assertNotIn('forget_receipt', self.backend.documents[ident]['_source'])
            self.assertNotIn('forget_request_id', self.backend.documents[ident]['_source'])
            state['offline'] = False
            first = self.store.forget(ident, 1, request_id='forget-outage', actor='agent:a')
            replay = self.store.forget(ident, 1, request_id='forget-outage', actor='agent:a')
        self.assertEqual(first, replay)
        self.assertEqual((first['status'], first['revision']), ('deleted', 2))
        self.assertEqual(state['commits'], 1)
        self.assertEqual(self.backend.documents[ident]['_source']['state'], 'forgotten')

    def test_racing_identical_request_ids_confirm_once_with_one_mutation(self):
        record = self.remember('Copper Orchid race synthetic payload.', request_id='create-race')
        ident = record['id']
        backend_lock = Lock()
        request = self.backend._request
        commits = []

        def locked_request(method, path, body=None, **kwargs):
            with backend_lock:
                reply = request(method, path, body, **kwargs)
                if method == 'PUT' and path.startswith('/_doc/' + ident):
                    commits.append(copy.deepcopy(reply))
                return reply

        stores = [OpenSearchAuthority(self.backend, self.provider, 'vm', 'default') for _ in range(2)]
        for store in stores:
            store.initialize()
        barrier = Barrier(2)
        patches = []
        for store in stores:
            write = store._write

            def synchronized_write(write_id, row, previous=None, *, write=write):
                barrier.wait(timeout=10)
                return write(write_id, row, previous)

            patcher = patch.object(store, '_write', side_effect=synchronized_write)
            patcher.start()
            patches.append(patcher)
        self.addCleanup(lambda: [patcher.stop() for patcher in patches])
        with patch.object(self.backend, '_request', side_effect=locked_request):
            with ThreadPoolExecutor(max_workers=2) as workers:
                results = list(workers.map(
                    lambda store: store.forget(ident, 1, request_id='forget-race', actor='agent:a'),
                    stores))
        self.assertEqual(results[0], results[1])
        self.assertEqual(len(commits), 1)
        self.assertEqual((results[0]['status'], results[0]['revision']), ('deleted', 2))
        self.assertEqual(self.backend.documents[ident]['_source']['state'], 'forgotten')
        self.assertEqual(self.backend.documents[ident]['_source']['revision'], 2)
        self.assertEqual(self.backend.documents[ident]['_source']['forget_receipt']['target'], ident)

    def test_racing_distinct_request_ids_do_not_overwrite_the_winner_receipt(self):
        record = self.remember('Silver Orchid race synthetic payload.', request_id='create-race-2')
        ident = record['id']
        backend_lock = Lock()
        request = self.backend._request
        commits = []

        def locked_request(method, path, body=None, **kwargs):
            with backend_lock:
                reply = request(method, path, body, **kwargs)
                if method == 'PUT' and path.startswith('/_doc/' + ident):
                    commits.append(copy.deepcopy(reply))
                return reply

        stores = [OpenSearchAuthority(self.backend, self.provider, 'vm', 'default') for _ in range(2)]
        for store in stores:
            store.initialize()
        barrier = Barrier(2)
        patches = []
        for store in stores:
            write = store._write

            def synchronized_write(write_id, row, previous=None, *, write=write):
                barrier.wait(timeout=10)
                return write(write_id, row, previous)

            patcher = patch.object(store, '_write', side_effect=synchronized_write)
            patcher.start()
            patches.append(patcher)
        self.addCleanup(lambda: [patcher.stop() for patcher in patches])
        with patch.object(self.backend, '_request', side_effect=locked_request):
            with ThreadPoolExecutor(max_workers=2) as workers:
                futures = [workers.submit(store.forget, ident, 1,
                                          request_id=f'forget-race-{index}', actor='agent:a')
                           for index, store in enumerate(stores)]
                outcomes = []
                for future in futures:
                    try:
                        outcomes.append(future.result(timeout=10))
                    except WriteConflict as error:
                        outcomes.append(error)
        winners = [item for item in outcomes if isinstance(item, dict)]
        conflicts = [item for item in outcomes if isinstance(item, WriteConflict)]
        self.assertEqual((len(winners), len(conflicts)), (1, 1))
        self.assertEqual(len(commits), 1)
        stored = self.backend.documents[ident]['_source']
        self.assertEqual(stored['forget_receipt']['target'], ident)
        winner_request = winners[0]['request_id']
        self.assertEqual(winners[0]['receipt'], stored['forget_receipt'])
        loser_request = next(value for value in ('forget-race-0', 'forget-race-1')
                             if value != winner_request)
        with self.assertRaisesRegex(ValueError, '^memory not available$'):
            self.store.forget(ident, 1, request_id=loser_request, actor='agent:a')

    def test_client_forget_omits_request_id_for_old_authority_compatibility(self):
        client = object.__new__(AuthorityClient)
        with patch.object(AuthorityClient, 'call', return_value={'status': 'deleted'}) as call:
            client.forget('a' * 32, expected_revision=1)
            call.assert_called_with('memory_forget', {'id': 'a' * 32, 'expected_revision': 1})
            client.forget('a' * 32, expected_revision=1, request_id='caller-operation')
            call.assert_called_with('memory_forget', {
                'id': 'a' * 32, 'expected_revision': 1, 'request_id': 'caller-operation',
            })


class ForgetReceiptMcpTests(unittest.TestCase):
    def setUp(self):
        self.backend = OpenSearchFixture()
        self.provider = Embeddings()
        self.store = OpenSearchAuthority(self.backend, self.provider, 'vm', 'default')
        self.store.initialize()
        self.credentials = AuthorityCredentials(_READ, _WRITE, 'default')

    def post(self, client, method, params, token):
        return client.post('/mcp', headers={
            'Accept': 'application/json, text/event-stream',
            'Authorization': 'Bearer ' + token,
        }, json={'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params})

    def call(self, client, name, arguments, token):
        response = self.post(client, 'tools/call', {'name': name, 'arguments': arguments}, token)
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()['result']
        if not result.get('isError') and 'structuredContent' not in result:
            result['structuredContent'] = json.loads(result['content'][0]['text'])
        return result

    def data(self, result):
        self.assertFalse(result.get('isError'), result)
        return result.get('structuredContent') or json.loads(result['content'][0]['text'])

    def client(self, store=None, credentials=None):
        app = create_authority_app(store or self.store, credentials or self.credentials)
        return TestClient(app, base_url='http://127.0.0.1:15301', client=('127.0.0.1', 12345))

    def test_schema_backward_compatibility_and_authorized_replay_after_restart(self):
        first = self.store.remember('Copper Orchid no-id fixture.', 'synthetic', request_id='mcp-old')
        second = self.store.remember('Silver Orchid receipt fixture.', 'synthetic', request_id='mcp-new')
        with self.client() as client:
            listing = self.post(client, 'tools/list', {}, _READ).json()['result']['tools']
            forget = next(tool for tool in listing if tool['name'] == 'memory_forget')
            schema = forget['inputSchema']
            self.assertEqual(set(schema['properties']), {'id', 'expected_revision', 'request_id'})
            self.assertEqual(set(schema['required']), {'id', 'expected_revision'})
            self.assertFalse(schema.get('additionalProperties', True))
            old = self.data(self.call(client, 'memory_forget', {
                'id': first['id'], 'expected_revision': 1,
            }, _WRITE))
            self.assertEqual(old, {'id': first['id'], 'status': 'deleted', 'revision': 2})
            self.assertEqual(set(self.backend.documents[first['id']]['_source']),
                             _OLD_TOMBSTONE_KEYS)
            self.assertTrue(self.call(client, 'memory_forget', {
                'id': first['id'], 'expected_revision': 1, 'request_id': 'late-old-id',
            }, _WRITE)['isError'])
            self.assertTrue(self.call(client, 'memory_forget', {
                'id': second['id'], 'expected_revision': 1, 'request_id': 'mcp-receipt',
            }, _READ)['isError'])
            committed = self.data(self.call(client, 'memory_forget', {
                'id': second['id'], 'expected_revision': 1, 'request_id': 'mcp-receipt',
            }, _WRITE))
        self.assertEqual((committed['status'], committed['revision']), ('deleted', 2))
        self.assertEqual(committed['request_id'], 'mcp-receipt')
        self.assertEqual(set(committed['receipt']), _RECEIPT_KEYS)
        self.assertNotIn('Silver Orchid receipt fixture.', json.dumps(committed))
        snapshot = copy.deepcopy(self.backend.documents)
        seq = self.backend.documents[second['id']]['_seq_no']
        reopened = OpenSearchAuthority(self.backend, self.provider, 'vm', 'default')
        with self.client(store=reopened) as client:
            with patch.object(self.backend, '_request', wraps=self.backend._request) as requests:
                replayed = self.data(self.call(client, 'memory_forget', {
                    'id': second['id'], 'expected_revision': 1, 'request_id': 'mcp-receipt',
                }, _WRITE))
                self.assertEqual(replayed, committed)
                self.assertTrue(self.call(client, 'memory_forget', {
                    'id': second['id'], 'expected_revision': 1, 'request_id': 'mcp-receipt',
                }, _READ)['isError'])
                self.assertTrue(self.call(client, 'memory_forget', {
                    'id': second['id'], 'expected_revision': 1, 'request_id': 'wrong-request',
                }, _WRITE)['isError'])
                self.assertTrue(self.call(client, 'memory_forget', {
                    'id': second['id'], 'expected_revision': 2, 'request_id': 'mcp-receipt',
                }, _WRITE)['isError'])
                self.assertFalse(any(call.args[0] == 'PUT' for call in requests.call_args_list))
        self.assertEqual(self.backend.documents, snapshot)
        self.assertEqual(self.backend.documents[second['id']]['_seq_no'], seq)

    def test_lost_mcp_response_reconciles_after_restart_without_duplicate_write(self):
        record = self.store.remember('Amber Orchid lost response fixture.', 'synthetic')
        ident = record['id']
        request = self.backend._request
        state = {'drop': True, 'commits': 0}

        def drop_response(method, path, body=None, **kwargs):
            reply = request(method, path, body, **kwargs)
            if method == 'PUT' and path.startswith('/_doc/' + ident):
                state['commits'] += 1
                if state['drop']:
                    state['drop'] = False
                    raise RuntimeError('synthetic transport loss after commit')
            return reply

        with patch.object(self.backend, '_request', side_effect=drop_response):
            with self.client() as client:
                failed = self.call(client, 'memory_forget', {
                    'id': ident, 'expected_revision': 1, 'request_id': 'mcp-lost',
                }, _WRITE)
                self.assertTrue(failed['isError'])
        row = self.backend.documents[ident]['_source']
        self.assertEqual((row['state'], row['revision']), ('forgotten', 2))
        self.assertEqual(row['forget_receipt']['target'], ident)
        seq = self.backend.documents[ident]['_seq_no']
        reopened = OpenSearchAuthority(self.backend, self.provider, 'vm', 'default')
        with patch.object(self.backend, '_request', side_effect=drop_response):
            with self.client(store=reopened) as client:
                confirmed = self.data(self.call(client, 'memory_forget', {
                    'id': ident, 'expected_revision': 1, 'request_id': 'mcp-lost',
                }, _WRITE))
                self.assertEqual(confirmed, self.data(self.call(client, 'memory_forget', {
                    'id': ident, 'expected_revision': 1, 'request_id': 'mcp-lost',
                }, _WRITE)))
        self.assertEqual((confirmed['status'], confirmed['revision']), ('deleted', 2))
        self.assertEqual(state['commits'], 1)
        self.assertEqual(self.backend.documents[ident]['_seq_no'], seq)
        self.assertEqual(self.backend.documents[ident]['_source'], row)

    def test_replay_preserves_authorization_actor_scope_and_revocation(self):
        class TwoWriters:
            writer_label = 'two-writers'

            def __init__(self):
                self.active = {_READ, _WRITE, _WRITE_B}
                self.workspace = 'default'

            def authenticate(self, token, workspace=None):
                if token not in self.active or workspace != self.workspace:
                    raise AuthenticationError('unauthorized')
                return 'read' if token == _READ else 'write'

            def authenticate_principal(self, token, workspace):
                if token not in self.active or workspace != self.workspace:
                    raise AuthenticationError('unauthorized')
                if token == _READ:
                    return Principal('principal-read', 'reader', 'deploy', workspace, 'agent', 'cred-r')
                principal = 'principal-a' if token == _WRITE else 'principal-b'
                return Principal(principal, principal, 'deploy', workspace, 'read-write', 'cred-' + principal)

        credentials = TwoWriters()
        record = self.store.remember('Copper Orchid actor fixture.', 'synthetic', request_id='actor-create')
        ident = record['id']
        with self.client(credentials=credentials) as client:
            committed = self.data(self.call(client, 'memory_forget', {
                'id': ident, 'expected_revision': 1, 'request_id': 'actor-forget',
            }, _WRITE))
        self.assertEqual(committed['receipt']['actor'], 'principal-a')
        snapshot = copy.deepcopy(self.backend.documents)
        seq = self.backend.documents[ident]['_seq_no']
        with self.client(credentials=credentials) as client:
            with patch.object(self.backend, '_request', wraps=self.backend._request) as requests:
                self.assertTrue(self.call(client, 'memory_forget', {
                    'id': ident, 'expected_revision': 1, 'request_id': 'actor-forget',
                }, _WRITE_B)['isError'])
                self.assertTrue(self.call(client, 'memory_forget', {
                    'id': ident, 'expected_revision': 1, 'request_id': 'actor-forget',
                }, _READ)['isError'])
                spoof = client.post('/mcp', headers={
                    'Accept': 'application/json, text/event-stream',
                    'Authorization': 'Bearer ' + _WRITE,
                    'x-palimpsest-workspace': 'default',
                }, json={'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                        'params': {'name': 'memory_forget', 'arguments': {
                            'id': ident, 'expected_revision': 1, 'request_id': 'actor-forget'}}})
                self.assertEqual(spoof.status_code, 403)
                self.assertFalse(any(call.args[0] == 'PUT' for call in requests.call_args_list))
            self.assertEqual(self.backend.documents, snapshot)
            self.assertEqual(self.data(self.call(client, 'memory_forget', {
                'id': ident, 'expected_revision': 1, 'request_id': 'actor-forget',
            }, _WRITE)), committed)
            credentials.active.remove(_WRITE)
            revoked = self.post(client, 'tools/call', {'name': 'memory_forget', 'arguments': {
                'id': ident, 'expected_revision': 1, 'request_id': 'actor-forget',
            }}, _WRITE)
            self.assertEqual(revoked.status_code, 401)
        self.assertEqual(self.backend.documents, snapshot)
        self.assertEqual(self.backend.documents[ident]['_seq_no'], seq)


if __name__ == '__main__':
    unittest.main(verbosity=2)
