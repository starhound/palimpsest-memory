"""Synthetic OpenSearch attribution contract and overlapping SQLite behavior."""
import copy
import hashlib
import hmac
import json
import os
import unittest
import uuid
from typing import Any
from unittest.mock import patch

from palimpsest.identity import Identity
from palimpsest.native_search_backends import NativeOpenSearchVectorStore, WriteConflict
from palimpsest.opensearch_aggregate import OpenSearchAggregate
from palimpsest.opensearch_attribution import (
    POLICY_VERSION,
    OpenSearchRetrievalAttribution,
)
from palimpsest.opensearch_authority import OpenSearchAuthority
from palimpsest.retrieval import RequestQuerySupport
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
            def call(token, tool='memory_retrieve_with_attribution', **args):
                if tool == 'memory_retrieve_with_attribution':
                    args = {'query': QUERY, **args}
                return client.post('/mcp', headers={'Accept': 'application/json, text/event-stream',
                                   'Authorization': 'Bearer ' + token}, json={'jsonrpc': '2.0', 'id': 1,
                                   'method': 'tools/call', 'params': {'name': tool, 'arguments': args}})

            self.assertEqual(call('invalid').status_code, 401)
            page = call('reader', 'memory_search_hybrid_page', query=QUERY, limit=1).json()['result']
            self.assertEqual(page.get('structuredContent', {}).get('snapshot_result_count'), 1, page)
            excluded = call('reader', 'memory_search_hybrid_page', query=QUERY, negative=['copper']).json()['result']
            self.assertEqual(excluded.get('structuredContent', {}).get('results'), [], excluded)
            self.assertTrue(call('reader').json()['result']['isError'])
            self.assertTrue(call('writer-a', principal='spoof').json()['result']['isError'])
            self.assertEqual(self.backend.documents, {})
            first = call('writer-a').json()['result']['structuredContent']
            replay = call('writer-a').json()['result']['structuredContent']
            second = call('writer-b').json()['result']['structuredContent']
            self.assertEqual(first, replay)
            self.assertNotEqual(first['attributions'][0]['attribution']['id'],
                                second['attributions'][0]['attribution']['id'])
            receipt = first['attributions'][0]['attribution']
            handle = receipt['id']
            result = call('writer-a', 'memory_attribution_receipt', attribution_id=handle).json()['result']
            self.assertEqual(result.get('structuredContent'), receipt, result)
            self.assertTrue(call('writer-b', 'memory_attribution_receipt', attribution_id=handle).json()['result']['isError'])
            result = call('writer-a', 'memory_attribution_feedback', attribution_id=handle,
                          usefulness=1, request_id='fixture-feedback').json()['result']
            self.assertFalse(result['isError'], result)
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
        payload = dict(doc['_source']['payload'])
        self.assertRegex(payload.pop('seal'), r'^[0-9a-f]{64}$')
        self.assertEqual(payload, {
            'policy_version': POLICY_VERSION, 'memory_id': self.row['id'],
            'memory_revision': 1, 'event': 'supplied',
        })
        self.assertNotIn(receipt, json.dumps(self.backend.documents))
        self.assertEqual(self.service.attribution_receipt(receipt, principal=self.actor), item['attribution'])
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

    def test_query_wrapper_uses_normalized_readmission_and_exact_raw_receipt_commitments(self):
        query = f'WhAt\t{QUERY}? '
        wrapped = f'cAn you tell me\t{query}'
        with patch('palimpsest.opensearch_attribution.RequestQuerySupport', wraps=RequestQuerySupport) as support, \
                patch.object(self.authority, 'search', wraps=self.authority.search) as search:
            result = self.retrieve(wrapped)
        search.assert_called_once_with(wrapped, limit=5)
        support.assert_called_once_with(query)
        item, = result['attributions']

        def commit(*parts):
            material = [POLICY_VERSION, parts[0], 'n', 'w', ('cluster-a', 'index-a'), *parts[1:]]
            message = json.dumps(material, ensure_ascii=True, sort_keys=True, separators=(',', ':'))
            return hmac.new(KEY, message.encode('ascii'), hashlib.sha256).hexdigest()

        actor = [self.actor.agent, self.actor.deployment]
        receipt = commit('event', actor, wrapped, self.row['id'], 1, 'supplied')
        self.assertEqual(item['attribution']['id'], receipt)
        storage_key = commit('receipt-storage', 'event', actor, receipt)
        doc_id = hashlib.sha256(json.dumps(['n', 'w', storage_key], separators=(',', ':')).encode('ascii')).hexdigest()
        self.assertEqual(set(self.backend.documents), {doc_id})
        self.assertEqual(self.backend.documents[doc_id]['_source']['resource_id'], storage_key)
        self.assertEqual(self.service.attribution_receipt(receipt, principal=self.actor), item['attribution'])
        saved = copy.deepcopy(self.backend.documents)
        self.assertEqual(self.retrieve(wrapped), result)
        self.assertEqual(self.backend.documents, saved)
        plain, = self.retrieve(query)['attributions']
        self.assertEqual(plain['score'], item['score'])
        self.assertNotEqual(plain['attribution']['id'], receipt)

    def test_feedback_replays_after_reopen_with_no_plaintext_or_memory_side_effect(self):
        item, = self.retrieve()['attributions']
        aid = item['attribution']['id']
        request_id, note = 'synthetic-idempotency-token', 'synthetic private feedback note'
        before_memory = copy.deepcopy(self.memory.documents)
        args: dict[str, Any] = {'principal': self.actor, 'request_id': request_id, 'note': note,
                               'usefulness': 1, 'factuality': 0.25}
        first = self.service.attribution_feedback(aid, **args)
        fid = first['id']
        self.assertRegex(fid, r'^[0-9a-f]{64}$')
        self.assertEqual(first, {'id': fid, 'attribution_id': aid, 'namespace': 'n', 'workspace': 'w',
                                 'memory_id': self.row['id'], 'revision': 1,
                                 'usefulness': 1.0, 'factuality': 0.25})
        saved = copy.deepcopy(self.backend.documents)
        self.assertEqual(len(saved), 2)
        stored = json.dumps([self.backend.mapping, saved])
        for private in (QUERY, CONTENT, SOURCE, self.actor.agent, self.actor.deployment, KEY.hex(),
                        request_id, note, hashlib.sha256(note.encode()).hexdigest(), aid, fid):
            self.assertNotIn(private, stored)
        for private in (request_id, note):
            self.assertNotIn(private, json.dumps(first))
        authority = OpenSearchAuthority(self.memory, Embeddings(), 'n', 'w')
        self.service = OpenSearchRetrievalAttribution(authority, self.backend, key=KEY)
        with patch.object(authority, 'search', side_effect=AssertionError('must not recall')):
            self.assertEqual(self.service.feedback_receipt(aid, fid, principal=self.actor), first)
            self.assertEqual(self.service.attribution_feedback(aid, **{**args, 'usefulness': 1.0}), first)
            for changes in ({'note': note + ' '}, {'usefulness': None}, {'factuality': 0.5}):
                with self.assertRaisesRegex(WriteConflict, '^attribution feedback replay conflict$'):
                    self.service.attribution_feedback(aid, **{**args, **changes})
        self.assertEqual(self.backend.documents, saved)
        self.assertEqual(self.memory.documents, before_memory)

    def test_feedback_request_binding_is_owner_scoped_and_read_checks_parent(self):
        aid = self.retrieve()['attributions'][0]['attribution']['id']
        sibling = self.retrieve(event='cited')['attributions'][0]['attribution']['id']
        claim = self.service.attribution_feedback(aid, request_id='same-key', principal=self.actor)
        fid = claim['id']
        with self.assertRaisesRegex(WriteConflict, 'replay conflict'):
            self.service.attribution_feedback(sibling, request_id='same-key', principal=self.actor)
        with self.assertRaisesRegex(ValueError, '^attribution receipt not found$'):
            self.service.feedback_receipt(sibling, fid, principal=self.actor)
        for actor in (Identity('other-agent', self.actor.deployment, 'w'),
                      Identity(self.actor.agent, 'other-deployment', 'w')):
            before = copy.deepcopy(self.backend.documents)
            for call, args in ((self.service.attribution_receipt, (aid,)),
                               (self.service.attribution_receipt, ('f' * 64,)),
                               (self.service.attribution_feedback, (aid,)),
                               (self.service.feedback_receipt, (aid, fid))):
                with self.assertRaisesRegex(ValueError, '^attribution receipt not found$'):
                    call(*args, principal=actor)
            self.assertEqual(self.backend.documents, before)
            own = self.retrieve(principal=actor)['attributions'][0]['attribution']['id']
            with self.assertRaisesRegex(ValueError, '^attribution receipt not found$'):
                self.service.feedback_receipt(own, fid, principal=actor)
            own_feedback = self.service.attribution_feedback(own, request_id='same-key', principal=actor)
            self.assertNotEqual(own_feedback['id'], fid)
        self.assertEqual(self.service.feedback_receipt(aid, fid, principal=self.actor), claim)

    def test_receipt_metadata_and_feedback_survive_correction_and_forget(self):
        item, = self.retrieve()['attributions']
        event = item['attribution']
        aid = event['id']
        self.authority.correct(self.row['id'], 'Orchid archive moved to a new hall', SOURCE, 1)
        self.authority.forget(self.row['id'], 2)
        self.assertTrue(self.retrieve()['abstained'])
        self.assertEqual(self.service.attribution_receipt(aid, principal=self.actor), event)
        a = self.service.attribution_feedback(aid, factuality=0.0, principal=self.actor)
        b = self.service.attribution_feedback(aid, factuality=0.0, principal=self.actor)
        self.assertNotEqual(a['id'], b['id'])
        self.assertEqual(a['revision'], 1)
        self.assertEqual(self.service.feedback_receipt(aid, a['id'], principal=self.actor), a)

    def test_legacy_receipt_is_not_owned_until_reissued_by_eligible_retrieval(self):
        # Compute the original on-disk contract independently of the new one.
        material = [POLICY_VERSION, 'event', 'n', 'w', self.authority._pin,
                    [self.actor.agent, self.actor.deployment], QUERY, self.row['id'], 1, 'supplied']
        aid = hmac.new(KEY, json.dumps(material, ensure_ascii=True, separators=(',', ':')).encode('ascii'),
                       hashlib.sha256).hexdigest()
        payload = {'policy_version': POLICY_VERSION, 'memory_id': self.row['id'],
                   'memory_revision': 1, 'event': 'supplied'}
        self.service._index.create(aid, payload, request_id=aid)
        legacy = copy.deepcopy(self.backend.documents)
        for call in (self.service.attribution_receipt, self.service.attribution_feedback):
            with self.assertRaisesRegex(ValueError, '^attribution receipt not found$'):
                call(aid, principal=self.actor)
        self.assertTrue(self.retrieve(negative=['copper shelves'])['abstained'])
        self.assertEqual(self.backend.documents, legacy)
        event = self.retrieve()['attributions'][0]['attribution']
        self.assertEqual(event['id'], aid)
        self.assertEqual(self.service.attribution_receipt(aid, principal=self.actor), event)
        self.assertEqual(len(self.backend.documents), 2)
        for key, doc in legacy.items():
            self.assertEqual(self.backend.documents[key], doc)

    def test_receipt_seals_reject_tampering_even_with_recomputed_create_digest(self):
        aid = self.retrieve()['attributions'][0]['attribution']['id']
        feedback = self.service.attribution_feedback(aid, usefulness=0, principal=self.actor)
        event_doc, feedback_doc = self.backend.documents.values()
        for doc, field, value, read, args in (
            (event_doc, 'event', 'cited', self.service.attribution_receipt, (aid,)),
            (feedback_doc, 'usefulness', 1.0, self.service.feedback_receipt, (aid, feedback['id'])),
        ):
            row = doc['_source']
            before = copy.deepcopy(row)
            row['payload'][field] = value
            encoded = json.dumps(row['payload'], sort_keys=True, ensure_ascii=True, separators=(',', ':'))
            row['create_digest'] = hashlib.sha256(encoded.encode('utf-8')).hexdigest()
            with self.assertRaisesRegex(RuntimeError, '^attribution unavailable or outcome unconfirmed$'):
                read(*args, principal=self.actor)
            doc['_source'] = before
        self.assertEqual(self.service.feedback_receipt(aid, feedback['id'], principal=self.actor), feedback)

    def test_feedback_exact_create_race_and_uncertain_write_replay(self):
        aid = self.retrieve()['attributions'][0]['attribution']['id']
        handle = self.backend._request

        def concurrent_create(method, path, body=None, **kw):
            result = handle(method, path, body, **kw)
            if method == 'PUT' and path.startswith('/_create/'):
                raise WriteConflict('synthetic concurrent creation')
            return result

        with patch.object(self.backend, '_request', side_effect=concurrent_create):
            first = self.service.attribution_feedback(aid, request_id='raced', principal=self.actor)
        self.assertEqual(self.service.attribution_feedback(aid, request_id='raced', principal=self.actor), first)
        self.assertEqual(len(self.backend.documents), 2)

        def lost_ack(method, path, body=None, **kw):
            result = handle(method, path, body, **kw)
            if method == 'PUT' and path.startswith('/_create/'):
                raise RuntimeError('synthetic private feedback note')
            return result

        with patch.object(self.backend, '_request', side_effect=lost_ack):
            with self.assertRaisesRegex(RuntimeError, '^attribution unavailable or outcome unconfirmed$'):
                self.service.attribution_feedback(aid, request_id='unconfirmed', principal=self.actor)
        self.assertEqual(len(self.backend.documents), 3)
        retry = self.service.attribution_feedback(aid, request_id='unconfirmed', principal=self.actor)
        self.assertEqual(self.service.feedback_receipt(aid, retry['id'], principal=self.actor), retry)
        self.assertEqual(len(self.backend.documents), 3)

    def test_parent_disappearing_after_feedback_commit_leaves_unconfirmed_receipt(self):
        aid = self.retrieve()['attributions'][0]['attribution']['id']
        parent_key, = self.backend.documents
        handle = self.backend._request

        def remove_parent(method, path, body=None, **kw):
            result = handle(method, path, body, **kw)
            if method == 'PUT' and path.startswith('/_create/'):
                self.backend.documents.pop(parent_key)
            return result

        with patch.object(self.backend, '_request', side_effect=remove_parent):
            with self.assertRaisesRegex(RuntimeError, '^attribution unavailable or outcome unconfirmed$'):
                self.service.attribution_feedback(aid, request_id='orphaned', principal=self.actor)
        feedback, = self.backend.documents.values()
        self.assertIn('attribution_key', feedback['_source']['payload'])
        with self.assertRaisesRegex(ValueError, '^attribution receipt not found$'):
            self.service.attribution_feedback(aid, request_id='orphaned', principal=self.actor)

    def test_feedback_validation_precedes_backend_access(self):
        aid = 'a' * 64
        cases = ({'usefulness': True}, {'usefulness': float('nan')}, {'factuality': float('inf')},
                 {'usefulness': 1.1}, {'factuality': -1}, {'factuality': '0.5'}, {'note': 'x' * 4097},
                 {'note': '\x00'}, {'note': None}, {'note': '\ud83d\ude00'}, {'request_id': ' '},
                 {'request_id': 'x' * 257}, {'request_id': '\ud83d\ude00'},
                 {'attribution_id': aid + '\n'}, {'attribution_id': aid.upper()},
                 {'principal': Identity('\ud83d\ude00', self.actor.deployment, 'w')},
                 {'principal': Identity(self.actor.agent, self.actor.deployment, 'foreign')})
        with (patch.object(self.memory, '_request') as memory, patch.object(self.backend, '_request') as backend):
            for changes in cases:
                with self.subTest(fields=list(changes)), self.assertRaises(ValueError):
                    self.service.attribution_feedback(**{'attribution_id': aid, 'principal': self.actor, **changes})
            with self.assertRaises(ValueError):
                self.service.attribution_receipt(aid[:32], principal=self.actor)
            with self.assertRaises(ValueError):
                self.service.feedback_receipt(aid, 'invalid', principal=self.actor)
            memory.assert_not_called()
            backend.assert_not_called()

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
        for namespace, workspace, index_uuid in (('n2', 'w', 'index-a'), ('n', 'w2', 'index-a'),
                                           ('n', 'w', 'replaced-authority')):
            other = OpenSearchFixture()
            other.index_uuid = index_uuid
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
        ((sql_id,), (native_id,)) = first
        feedback = {'usefulness': 0.75, 'factuality': 0.0, 'note': 'synthetic comparison',
                    'request_id': 'feedback-overlap'}
        improvements = self.service.improvements
        assert improvements is not None
        sql_feedback = improvements.attribution_feedback
        native_feedback = native.attribution_feedback
        sql_claim = sql_feedback(sql_id, **feedback)
        assert sql_claim is not None
        native_claim = native_feedback(native_id, principal=self.principal, **feedback)
        for field in ('usefulness', 'factuality'):
            self.assertEqual(sql_claim[field], native_claim[field])
        self.assertEqual(sql_feedback(sql_id, **feedback), sql_claim)
        self.assertEqual(native_feedback(native_id, principal=self.principal, **feedback), native_claim)
        changed = {**feedback, 'note': 'synthetic change'}
        with self.assertRaisesRegex(ValueError, 'replay conflict'):
            sql_feedback(sql_id, **changed)
        with self.assertRaisesRegex(WriteConflict, 'replay conflict'):
            native_feedback(native_id, principal=self.principal, **changed)
        self.assertTrue(all(a != b for a, b in zip(first, compare(event='cited'), strict=True)))
        self.assertEqual(len(backend.documents), 3)
        self.store.forget(original['id'])
        authority.forget(current['id'], 1)
        self.assertEqual(compare(), [(), ()])
        self.assertEqual(len(backend.documents), 3)


@unittest.skipUnless(os.environ.get('PALIMPSEST_TEST_OPENSEARCH_PORT') == '19273',
                     'requires the disposable contract node on loopback port 19273')
class LiveOpenSearchAttributionTests(unittest.TestCase):
    def test_live_claim_is_readable_after_reopen_and_not_by_another_owner(self):
        def clean(backend, path, **kw):
            backend._request('DELETE', path, allow_not_found=True, **kw)
            result = backend._request('GET', path, allow_not_found=True, **kw)
            self.assertEqual(result.get('status'), 404)

        def index(label):
            name = 'palimpsest-attribution-' + label + '-' + uuid.uuid4().hex
            backend = NativeOpenSearchVectorStore('http://127.0.0.1:19273', name, 2, auth_mode='none')
            root = backend._request('GET', '/', root=True)
            self.assertEqual(root['cluster_name'], 'palimpsest-authority-contract-test')
            self.assertEqual(root['version']['distribution'], 'opensearch')
            template = '/_index_template/' + name
            self.addCleanup(clean, backend, template, root=True)
            self.assertIs(backend._request('PUT', template, {'index_patterns': [name],
                          'template': {'settings': {'number_of_replicas': 0}}}, root=True)['acknowledged'], True)
            self.addCleanup(clean, backend, '')
            return backend

        memory, receipts = index('memory'), index('receipts')
        authority = OpenSearchAuthority(memory, Embeddings(), 'contract-test', 'synthetic-fixtures')
        authority.initialize()
        service = OpenSearchRetrievalAttribution(authority, receipts, key=KEY)
        service.initialize()
        actor = Identity('synthetic-agent', 'synthetic-deployment', authority.workspace)
        row = authority.remember(CONTENT, SOURCE, 'fact')
        item, = service.retrieve(QUERY, principal=actor)['attributions']
        event = item['attribution']
        aid = event['id']
        args = {'usefulness': 0.75, 'factuality': 0.0, 'note': 'synthetic private note',
                'request_id': 'synthetic-request'}
        claim = service.attribution_feedback(aid, principal=actor, **args)
        authority.forget(row['id'], row['revision'])
        reopened_authority = OpenSearchAuthority(memory, Embeddings(), 'contract-test', 'synthetic-fixtures')
        reopened = OpenSearchRetrievalAttribution(reopened_authority, receipts, key=KEY)
        self.assertEqual(reopened.attribution_receipt(aid, principal=actor), event)
        self.assertEqual(reopened.feedback_receipt(aid, claim['id'], principal=actor), claim)
        self.assertEqual(reopened.attribution_feedback(aid, principal=actor, **args), claim)
        foreign = Identity(actor.agent, 'different-synthetic-deployment', actor.workspace)
        with self.assertRaisesRegex(ValueError, '^attribution receipt not found$'):
            reopened.feedback_receipt(aid, claim['id'], principal=foreign)


if __name__ == '__main__':
    unittest.main()
