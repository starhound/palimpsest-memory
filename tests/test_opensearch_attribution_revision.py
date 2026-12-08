"""Authenticated exact-revision resolution from owned attribution receipts."""
import hashlib
import json
import unittest
from unittest.mock import patch

from starlette.testclient import TestClient

from adapters.opensearch_authority_mcp import create_authority_app
from adapters.opensearch_credential_integration import (
    OpenSearchAuthorityCredentialAdapter,
)
from palimpsest.authority_client import AuthorityClient, AuthorityClientError
from palimpsest.identity import Identity
from palimpsest.opensearch_attribution import (
    OpenSearchRetrievalAttribution,
    resolve_attribution_revision,
)
from palimpsest.opensearch_authority import OpenSearchAuthority
from palimpsest.security import AuthenticationError, Principal
from tests.test_opensearch_attribution import CONTENT, KEY, QUERY, AttributionFixture
from tests.test_opensearch_authority import Embeddings, OpenSearchFixture

READ_TOKEN = 'synthetic-reader-' + 'r' * 32
WRITE_A = 'synthetic-writer-a-' + 'a' * 32
WRITE_B = 'synthetic-writer-b-' + 'b' * 32


class Registry:
    namespace, workspace = 'n', 'w'

    def authenticate(self, token, workspace=None):
        if workspace != 'w' or token not in (WRITE_A, WRITE_B, READ_TOKEN):
            raise AuthenticationError('unauthorized')
        role = 'agent' if token == READ_TOKEN else 'read-write'
        agent = 'fixture-owner' if token in (WRITE_A, READ_TOKEN) else token
        return Principal(agent, agent, 'deployment', workspace, role, token)


class AttributionRevisionTests(unittest.TestCase):
    def setUp(self):
        self.memory = OpenSearchFixture()
        self.authority = OpenSearchAuthority(self.memory, Embeddings(), 'n', 'w')
        self.authority.initialize()
        self.backend = AttributionFixture()
        self.attribution = OpenSearchRetrievalAttribution(self.authority, self.backend, key=KEY)
        self.attribution.initialize()
        self.row = self.authority.remember(CONTENT, 'synthetic:source', 'fact', request_id='seed')
        self.app = create_authority_app(
            self.authority, OpenSearchAuthorityCredentialAdapter(Registry()),
            attribution_service=self.attribution, enable_exact_revision_metadata=True,
        )
        self.client = TestClient(self.app, base_url='http://127.0.0.1:15341', client=('127.0.0.1', 45100))
        self.client.__enter__()

    def tearDown(self):
        self.client.__exit__(None, None, None)

    def rpc(self, name, args, token=WRITE_A):
        return self.client.post('/mcp', headers={
            'Accept': 'application/json, text/event-stream', 'Authorization': f'Bearer {token}',
        }, json={'jsonrpc':'2.0','id':1,'method':'tools/call',
                'params':{'name':name,'arguments':args}}).json()['result']

    def test_owned_attribution_receipt_resolves_only_its_exact_revision(self):
        initial = self.rpc('memory_retrieve_with_attribution', {'query': QUERY})['structuredContent']
        aid = initial['attributions'][0]['attribution']['id']
        self.authority.correct(self.row['id'], 'Orchid archive uses silver shelves', 'synthetic:corrected', 1)
        app = create_authority_app(
            self.authority, OpenSearchAuthorityCredentialAdapter(Registry()),
            attribution_service=self.attribution, enable_exact_revision_metadata=True,
        )
        self.client.__exit__(None, None, None)
        self.client = TestClient(app, base_url='http://127.0.0.1:15341', client=('127.0.0.1', 45100))
        self.client.__enter__()
        with patch.object(self.authority, 'search', side_effect=AssertionError('must not rerun retrieval')):
            result = self.rpc('memory_attribution_revision', {'attribution_id': aid})
        self.assertFalse(result['isError'], result)
        metadata = result['structuredContent']
        self.assertEqual(set(metadata), {'id','revision','updated_at','category','status',
                                        't_valid','t_invalid','content_sha256',
                                        'attribution_id','namespace','workspace'})
        self.assertEqual((metadata['attribution_id'], metadata['namespace'], metadata['workspace']), (aid, 'n', 'w'))
        self.assertEqual((metadata['id'], metadata['revision'], metadata['status']),
                         (self.row['id'], 1, 'superseded'))
        self.assertEqual(metadata['content_sha256'], hashlib.sha256(CONTENT.encode()).hexdigest())
        self.assertNotIn('Orchid', json.dumps(result))
        self.assertNotIn('synthetic:source', json.dumps(result))
        with patch.object(self.attribution._index, '_read', wraps=self.attribution._index._read) as receipt_read:
            invalid = self.rpc('memory_attribution_revision', {'attribution_id':'not-an-id'})
            self.assertTrue(invalid['isError'], invalid)
            receipt_read.assert_not_called()
        current = self.rpc('memory_retrieve_with_attribution', {'query': QUERY})['structuredContent']
        current_aid = current['attributions'][0]['attribution']['id']
        current_metadata = self.rpc('memory_attribution_revision', {'attribution_id': current_aid})['structuredContent']
        self.assertEqual((current_metadata['id'], current_metadata['revision'], current_metadata['status']),
                         (self.row['id'], 2, 'active'))
        self.assertFalse(self.rpc('memory_attribution_revision', {'attribution_id': aid}, READ_TOKEN)['isError'])
        self.assertTrue(self.rpc('memory_attribution_revision', {'attribution_id': aid}, WRITE_B)['isError'])

    def test_forget_and_expiry_refuse_receipt_resolution(self):
        result = self.rpc('memory_retrieve_with_attribution', {'query': QUERY})['structuredContent']
        aid = result['attributions'][0]['attribution']['id']
        self.authority.set_retention(self.row['id'], '2000-01-01T00:00:00Z', expected_revision=1)
        expired = self.rpc('memory_attribution_revision', {'attribution_id': aid})
        self.assertTrue(expired['isError'], expired)
        self.assertNotIn('content_sha256', json.dumps(expired))

    def test_rejects_selector_readback_for_wrong_identity(self):
        result = self.rpc('memory_retrieve_with_attribution', {'query': QUERY})['structuredContent']
        aid = result['attributions'][0]['attribution']['id']
        wrong = {'id': 'f' * 32, 'revision': 1}
        with patch('palimpsest.opensearch_revision.select_retained_revision', return_value=wrong):
            with self.assertRaisesRegex(RuntimeError, 'readback mismatch'):
                resolve_attribution_revision(self.attribution, aid, principal=Identity('fixture-owner', 'deployment', 'w'))
        self.authority.forget(self.row['id'], 1)
        forgotten = self.rpc('memory_attribution_revision', {'attribution_id': aid})
        self.assertTrue(forgotten['isError'], forgotten)

    def test_changed_receipt_after_revision_read_refuses_metadata(self):
        result = self.rpc('memory_retrieve_with_attribution', {'query': QUERY})['structuredContent']
        aid = result['attributions'][0]['attribution']['id']
        principal = Identity('fixture-owner', 'deployment', 'w')
        event = self.attribution.attribution_receipt(aid, principal=principal)
        with patch.object(self.attribution, 'attribution_receipt', side_effect=[event, {**event, 'revision': 2}]):
            refused = self.rpc('memory_attribution_revision', {'attribution_id': aid})
        self.assertTrue(refused['isError'], refused)
        self.assertNotIn('structuredContent', refused)

    def test_opt_in_requires_attribution_and_exact_revision_options(self):
        apps = (
            create_authority_app(self.authority, OpenSearchAuthorityCredentialAdapter(Registry()),
                                 attribution_service=self.attribution),
            create_authority_app(self.authority, OpenSearchAuthorityCredentialAdapter(Registry()),
                                 enable_exact_revision_metadata=True),
        )
        for app in apps:
            with TestClient(app, base_url='http://127.0.0.1:15342', client=('127.0.0.1', 45100)) as client:
                names = {tool['name'] for tool in client.post('/mcp', headers={
                    'Accept':'application/json, text/event-stream','Authorization':f'Bearer {WRITE_A}'},
                    json={'jsonrpc':'2.0','id':1,'method':'tools/list','params':{}}).json()['result']['tools']}
                self.assertNotIn('memory_attribution_revision', names)

    def test_typed_client_validates_exact_metadata_response(self):
        result = self.rpc('memory_retrieve_with_attribution', {'query': QUERY})['structuredContent']
        aid = result['attributions'][0]['attribution']['id']
        self.client.__exit__(None, None, None)
        import uvicorn

        from tests.test_authority_client import native_authority_listener

        app = create_authority_app(
            self.authority, OpenSearchAuthorityCredentialAdapter(Registry()),
            attribution_service=self.attribution, enable_exact_revision_metadata=True,
        )
        with native_authority_listener(app, uvicorn) as endpoint:
            client = AuthorityClient(endpoint, 'n', 'w', READ_TOKEN, WRITE_A)
            with patch.object(self.authority, 'search', side_effect=AssertionError('must not rerun retrieval')):
                with patch('sqlite3.connect', side_effect=AssertionError('SQLite fallback forbidden')):
                    metadata = client.attribution_revision(aid)
            self.assertEqual((metadata['id'], metadata['revision']), (self.row['id'], 1))
            with patch.object(client, 'health', side_effect=AssertionError('invalid ID before I/O')):
                with self.assertRaises(ValueError):
                    client.attribution_revision('invalid')
        client = AuthorityClient.__new__(AuthorityClient)
        client.health = lambda **kwargs: {'status':'ok','workspace':'w'}
        client.namespace, client.workspace, client._read_token = 'n', 'w', READ_TOKEN
        expected = {
            'id': self.row['id'], 'revision': 1, 'updated_at':'2026-01-01T00:00:00Z',
            'category':'fact','status':'superseded',
            't_valid':None,'t_invalid':None,'content_sha256':hashlib.sha256(CONTENT.encode()).hexdigest(),
            'attribution_id': 'a' * 64, 'namespace': 'n', 'workspace': 'w',
        }
        with patch.object(client, '_rpc', return_value=expected):
            response = client.attribution_revision('a' * 64)
        self.assertEqual((response['id'], response['revision']), (self.row['id'], 1))
        for changes in ({'attribution_id': 'b' * 64}, {'namespace': 'other'}, {'workspace': 'other'}):
            with self.subTest(changes=changes), patch.object(client, '_rpc', return_value={**expected, **changes}), \
                    self.assertRaises(AuthorityClientError):
                client.attribution_revision('a' * 64)
        with patch.object(client, '_rpc', return_value={**expected, 'content': 'leaked'}), \
                self.assertRaises(AuthorityClientError):
            client.attribution_revision('a' * 64)


if __name__ == '__main__':
    unittest.main()
