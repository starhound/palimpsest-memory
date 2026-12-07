"""Synthetic OpenSearch attribution contract and overlapping SQLite behavior."""
import copy
import hashlib
import json
import unittest
from typing import Any
from unittest.mock import patch

from palimpsest.identity import Identity
from palimpsest.native_search_backends import WriteConflict
from palimpsest.opensearch_aggregate import OpenSearchAggregate
from palimpsest.opensearch_attribution import (
    POLICY_VERSION,
    OpenSearchRetrievalAttribution,
)
from palimpsest.opensearch_authority import OpenSearchAuthority
from palimpsest.service import Service
from palimpsest.store import Store
from tests import test_query_support
from tests.test_opensearch_authority import Embeddings, OpenSearchFixture

QUERY = 'Orchid archive'
CONTENT = 'Orchid archive uses copper shelves'
SOURCE = 'synthetic:source-label'
KEY = bytes(range(32))  # Deterministic test material, never an operator key.


class AttributionFixture(OpenSearchFixture):
    index = 'attribution-fixture'

    def __init__(self):
        super().__init__()
        self.index_uuid = 'attribution-a'


class OpenSearchAttributionTests(unittest.TestCase):
    def setUp(self):
        self.memory = OpenSearchFixture()
        self.authority = OpenSearchAuthority(self.memory, Embeddings(), 'n', 'w')
        self.authority.initialize()
        self.backend = AttributionFixture()
        self.service = OpenSearchRetrievalAttribution(self.authority, self.backend, key=KEY)
        self.service.initialize()
        self.actor = Identity('fixture-agent', 'fixture-deployment', 'w')
        self.row = self.authority.remember(CONTENT, SOURCE, 'fact', request_id='fixture-fact')

    def retrieve(self, query=QUERY, **kw):
        return self.service.retrieve(query, principal=kw.pop('principal', self.actor), **kw)

    def test_mcp_attribution_derives_writer_identity_from_each_request(self):
        from starlette.testclient import TestClient

        from adapters.opensearch_authority_mcp import create_authority_app
        from adapters.opensearch_credential_integration import (
            OpenSearchAuthorityCredentialAdapter,
        )
        from palimpsest.security import AuthenticationError, Principal

        class Registry:
            namespace, workspace = 'n', 'w'

            def authenticate(self, token, workspace=None):
                if workspace != 'w' or token not in ('writer-a', 'writer-b', 'reader'):
                    raise AuthenticationError('unauthorized')
                role = 'agent' if token == 'reader' else 'read-write'
                return Principal(token, token, 'deployment', workspace, role, token)

        app = create_authority_app(self.authority, OpenSearchAuthorityCredentialAdapter(Registry()),
                                   attribution_service=self.service)
        with TestClient(app, base_url='http://127.0.0.1:15301', client=('127.0.0.1', 45100)) as client:
            def call(token, **args):
                return client.post('/mcp', headers={'Accept': 'application/json, text/event-stream',
                                   'Authorization': 'Bearer ' + token}, json={'jsonrpc': '2.0', 'id': 1,
                                   'method': 'tools/call', 'params': {'name': 'memory_retrieve_with_attribution',
                                   'arguments': {'query': QUERY, **args}}})

            self.assertEqual(call('invalid').status_code, 401)
            self.assertTrue(call('reader').json()['result']['isError'])
            self.assertTrue(call('writer-a', principal='spoof').json()['result']['isError'])
            self.assertEqual(self.backend.documents, {})
            first = call('writer-a').json()['result']['structuredContent']
            replay = call('writer-a').json()['result']['structuredContent']
            second = call('writer-b').json()['result']['structuredContent']
            self.assertEqual(first, replay)
            self.assertNotEqual(first['attributions'][0]['attribution']['id'],
                                second['attributions'][0]['attribution']['id'])
            self.authority.forget(self.row['id'], 1)
            self.assertTrue(call('writer-a').json()['result']['structuredContent']['abstained'])

    def test_receipt_is_minimal_and_replays_after_reopen(self):
        before = copy.deepcopy(self.memory.documents)
        result = self.retrieve(negative=['fixture-negative'])
        item, = result['attributions']
        receipt = item['attribution']['id']
        self.assertRegex(receipt, r'^[0-9a-f]{64}$')
        self.assertEqual(item['citation'], {'namespace': 'n', 'workspace': 'w',
                                           'memory_id': self.row['id'], 'revision': 1})
        self.assertEqual(item['content'], CONTENT)
        self.assertEqual(item['source'], SOURCE)
        self.assertEqual(item['attribution']['event'], 'supplied')
        self.assertEqual(self.memory.documents, before)
        doc, = self.backend.documents.values()
        self.assertEqual(doc['_source']['payload'], {
            'policy_version': POLICY_VERSION, 'memory_id': self.row['id'],
            'memory_revision': 1, 'event': 'supplied',
        })
        diagnostics = json.dumps({k: v for k, v in result.items() if k != 'attributions'})
        serialized = json.dumps([self.backend.mapping, self.backend.documents,
                                  item['attribution'], item['citation'], diagnostics])
        for private in (QUERY, CONTENT, SOURCE, 'fixture-negative', self.actor.agent,
                        self.actor.deployment, hashlib.sha256(QUERY.encode()).hexdigest(), KEY.hex()):
            self.assertNotIn(private, serialized)
        saved = copy.deepcopy(self.backend.documents)
        authority = OpenSearchAuthority(self.memory, Embeddings(), 'n', 'w')
        self.service = OpenSearchRetrievalAttribution(authority, self.backend, key=KEY)
        self.service.verify()
        self.assertEqual(self.retrieve(limit=1), result)
        self.assertTrue(self.retrieve(negative=['copper shelves'])['abstained'])
        self.assertEqual(self.backend.documents, saved)

    def test_separate_workspace_gets_a_separate_receipt(self):
        first, = self.retrieve()['attributions']
        other = OpenSearchFixture()
        other.index = 'other-authority-fixture'
        other.index_uuid = 'other-authority-uuid'
        authority = OpenSearchAuthority(other, Embeddings(), 'n', 'other-workspace')
        authority.initialize()
        authority.remember(CONTENT, SOURCE, 'fact', request_id='fixture-fact')
        backend = AttributionFixture()
        backend.index = 'other-attribution-fixture'
        backend.index_uuid = 'other-attribution-uuid'
        service = OpenSearchRetrievalAttribution(authority, backend, key=KEY)
        service.initialize()
        principal = Identity(self.actor.agent, self.actor.deployment, 'other-workspace')
        second, = service.retrieve(QUERY, principal=principal)['attributions']
        self.assertNotEqual(first['attribution']['id'], second['attribution']['id'])
        self.assertEqual(second['attribution']['workspace'], 'other-workspace')
        self.assertEqual(len(self.backend.documents), 1)
        self.assertEqual(len(backend.documents), 1)

    def test_query_actor_deployment_event_and_revision_are_distinct(self):
        receipts = set()

        def add(**kwargs):
            item, = self.retrieve(**kwargs)['attributions']
            ident = item['attribution']['id']
            self.assertNotIn(ident, receipts)
            receipts.add(ident)
            return item

        add()
        add(query='archive Orchid')
        add(principal=Identity('other-agent', self.actor.deployment, 'w'))
        add(principal=Identity(self.actor.agent, 'other-deployment', 'w'))
        for event in ('used', 'cited', 'contradicted'):
            self.assertEqual(add(event=event)['attribution']['event'], event)
        self.authority.correct(self.row['id'], 'Orchid archive uses silver shelves', SOURCE, 1)
        self.assertEqual(add()['attribution']['revision'], 2)
        self.assertEqual(len(self.backend.documents), len(receipts))

    def test_multi_result_rank_order_and_per_result_replay(self):
        second = self.authority.remember('Orchid archive uses silver cabinets', SOURCE, 'fact')
        expected = [row['id'] for row in self.authority.search(QUERY, limit=2)]
        first = self.retrieve(limit=2)['attributions']
        self.assertEqual([row['id'] for row in first], expected)
        self.assertEqual({row['id'] for row in first}, {self.row['id'], second['id']})
        self.assertEqual(len({row['attribution']['id'] for row in first}), 2)
        self.assertEqual(self.retrieve(limit=1)['attributions'], first[:1])
        self.assertEqual(len(self.backend.documents), 2)

    def test_exact_create_race_replays_and_tampered_payload_conflicts(self):
        request = self.backend._request

        def concurrent_create(method, path, body=None, **kwargs):
            if method == 'PUT' and path.startswith('/_create/'):
                request(method, path, body, **kwargs)
                raise WriteConflict('synthetic concurrent creation')
            return request(method, path, body, **kwargs)

        with patch.object(self.backend, '_request', side_effect=concurrent_create):
            first = self.retrieve()
        self.assertEqual(self.retrieve(), first)
        doc, = self.backend.documents.values()
        doc['_source']['payload']['event'] = 'synthetic tamper'
        with self.assertRaisesRegex(WriteConflict, '^attribution replay conflict$'):
            self.retrieve()
        self.assertEqual(len(self.backend.documents), 1)

    def test_invalid_input_does_no_backend_work(self):
        cases: tuple[dict[str, Any], ...] = (
            {'principal': Identity('agent', 'deployment', 'other')}, {'principal': None},
            {'query': 'x' * 4097}, {'query': ' '}, {'limit': 21}, {'limit': True},
            {'event': 'synthetic-private-input'}, {'negative': ['x'] * 17},
            {'negative': ['x' * 257]}, {'negative': 'a string'},
        )
        for kwargs in cases:
            with (self.subTest(fields=list(kwargs)), patch.object(self.memory, '_request') as memory,
                  patch.object(self.backend, '_request') as backend):
                with self.assertRaises(ValueError):
                    self.retrieve(**kwargs)
                memory.assert_not_called()
                backend.assert_not_called()
        self.assertFalse(self.backend.documents)

    def test_dedicated_index_key_scope_authority_binding_and_opt_in(self):
        with self.assertRaisesRegex(ValueError, 'separate index'):
            OpenSearchRetrievalAttribution(self.authority, self.memory, key=KEY)
        with self.assertRaisesRegex(ValueError, '32-byte key'):
            OpenSearchRetrievalAttribution(self.authority, self.backend, key=b'')
        fresh = AttributionFixture()
        unused = OpenSearchRetrievalAttribution(self.authority, fresh, key=KEY)
        with self.assertRaisesRegex(RuntimeError, 'verification failed'):
            unused.verify()
        self.assertIsNone(fresh.mapping)
        OpenSearchAggregate(fresh, 'n', 'w').initialize()
        with self.assertRaisesRegex(RuntimeError, 'initialization failed'):
            unused.initialize()
        self.assertFalse(fresh.documents)

        first = self.retrieve()
        unchanged = copy.deepcopy(self.backend.documents)
        wrong_key = OpenSearchRetrievalAttribution(self.authority, self.backend, key=b'X' * 32)
        with self.assertRaisesRegex(RuntimeError, 'verification failed'):
            wrong_key.verify()
        # Use independently valid authorities, not invalid scope inputs, to
        # show the attribution mapping refuses both kinds of misbinding.
        for namespace, workspace, uuid in (('n2', 'w', 'index-a'), ('n', 'w2', 'index-a'),
                                           ('n', 'w', 'replaced-authority')):
            other = OpenSearchFixture()
            other.index_uuid = uuid
            authority = OpenSearchAuthority(other, Embeddings(), namespace, workspace)
            authority.initialize()
            service = OpenSearchRetrievalAttribution(authority, self.backend, key=KEY)
            with self.assertRaisesRegex(RuntimeError, 'verification failed'):
                service.verify()
        self.assertEqual(self.retrieve(), first)
        self.assertEqual(self.backend.documents, unchanged)
        self.backend.index_uuid = 'replaced-attribution'
        with self.assertRaisesRegex(RuntimeError, 'verification failed'):
            self.service.verify()

    def test_foreign_or_changed_row_cannot_authorize_receipt(self):
        candidates = self.authority.search(QUERY)
        doc = self.memory.documents[self.row['id']]
        for field, value in (('namespace', 'foreign'), ('workspace', 'foreign'), ('content', QUERY)):
            original = doc['_source'][field]
            doc['_source'][field] = value
            with patch.object(self.authority, 'search', return_value=candidates):
                self.assertEqual(self.retrieve()['attributions'], [])
            doc['_source'][field] = original
        self.assertFalse(self.backend.documents)

    def test_soft_expiry_and_forget_suppress_old_replay(self):
        first = self.retrieve()
        candidates = self.authority.search(QUERY)
        self.authority.forget(self.row['id'], 1)
        with patch.object(self.authority, 'search', return_value=candidates):
            self.assertTrue(self.retrieve()['abstained'])
        self.assertTrue(self.retrieve()['abstained'])
        other = self.authority.remember(CONTENT, SOURCE, 'fact', request_id='expiring-fact')
        self.authority.set_retention(other['id'], '2099-01-01T00:00:00Z', expected_revision=1)
        candidates = self.authority.search(QUERY)
        self.assertNotEqual(self.retrieve(), first)
        with patch.object(self.authority, 'search', return_value=candidates), \
                patch('palimpsest.opensearch_authority._now', return_value='2099-01-01T00:00:00Z'):
            self.assertEqual(self.retrieve()['attributions'], [])
        self.assertEqual(len(self.backend.documents), 2)

    def test_correction_during_receipt_write_blocks_delivery(self):
        request = self.backend._request

        def correct_during_commit(method, path, body=None, **kwargs):
            if method == 'PUT' and path.startswith('/_create/'):
                self.authority.correct(self.row['id'], 'Orchid archive moved to a new hall', SOURCE, 1)
            return request(method, path, body, **kwargs)

        with patch.object(self.backend, '_request', side_effect=correct_during_commit):
            self.assertTrue(self.retrieve()['abstained'])
        self.assertEqual(len(self.backend.documents), 1)  # Independent index commit is durable.
        row, = self.retrieve()['attributions']
        self.assertEqual(row['attribution']['revision'], 2)
        self.assertNotEqual(row['content'], CONTENT)

    def test_readback_failure_sanitizes_diagnostics_and_never_returns_results(self):
        handle = self.backend._request

        def unconfirmed(method, path, body=None, **kwargs):
            result = handle(method, path, body, **kwargs)
            if method == 'GET' and path.startswith('/_doc/') and self.backend.documents:
                raise RuntimeError(QUERY + ' ' + CONTENT)
            return result

        with patch.object(self.backend, '_request', side_effect=unconfirmed):
            with self.assertRaisesRegex(RuntimeError, '^attribution unavailable or outcome unconfirmed$') as caught:
                self.retrieve()
        self.assertTrue(caught.exception.__suppress_context__)
        self.assertEqual(len(self.backend.documents), 1)
        self.assertFalse(self.retrieve()['abstained'])
        self.assertEqual(len(self.backend.documents), 1)


class SQLiteAttributionOverlapTests(unittest.TestCase):
    service: Service
    principal: Identity
    store: Store
    setUp = test_query_support.QuerySupportTests.setUp
    remember = test_query_support.QuerySupportTests.remember

    def test_supported_negative_unsupported_replay_event_and_forget(self):
        fixture = OpenSearchFixture()
        authority = OpenSearchAuthority(fixture, Embeddings(), 'n', 'w')
        authority.initialize()
        current = authority.remember(CONTENT, SOURCE, 'fact')
        original = self.remember(CONTENT, SOURCE, category='fact')
        backend = AttributionFixture()
        native = OpenSearchRetrievalAttribution(authority, backend, key=KEY)
        native.initialize()

        def compare(query=QUERY, **kw):
            sql = self.service.dispatch('retrieval_attribution', {'query': query, **kw}, principal=self.principal)
            opensearch = native.retrieve(query, principal=self.principal, **kw)
            for field in ('abstained', 'abstention_type', 'lifecycle_events'):
                self.assertEqual(opensearch[field], sql[field])
            fields = ('content', 'source', 'category')
            self.assertEqual([tuple(row[f] for f in fields) for row in opensearch['attributions']],
                             [tuple(row[f] for f in fields) for row in sql['attributions']])
            return [tuple(row['attribution']['id'] for row in result['attributions'])
                    for result in (sql, opensearch)]

        self.assertEqual(compare(negative=['copper shelves']), [(), ()])
        self.assertEqual(compare(query='Orchid archive encryption key'), [(), ()])
        self.assertFalse(backend.documents)
        first = compare()
        self.assertTrue(all(len(ids) == 1 for ids in first))
        self.assertEqual(compare(), first)
        self.assertTrue(all(a != b for a, b in zip(first, compare(event='cited'), strict=True)))
        self.assertEqual(len(backend.documents), 2)
        self.store.forget(original['id'])
        authority.forget(current['id'], 1)
        self.assertEqual(compare(), [(), ()])
        self.assertEqual(len(backend.documents), 2)


if __name__ == '__main__':
    unittest.main()
