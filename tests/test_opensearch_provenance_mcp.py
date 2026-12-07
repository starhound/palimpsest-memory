import hashlib
import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

from starlette.testclient import TestClient

from adapters import palimpsest_mcp_http
from adapters.opensearch_authority_mcp import AuthorityCredentials, create_authority_app
from palimpsest.opensearch_authority import OpenSearchAuthority
from palimpsest.opensearch_provenance import OpenSearchProvenanceService
from tests.test_opensearch_authority import Embeddings, OpenSearchFixture
from tests.test_opensearch_provenance import SearchFixture


class ProvenanceMcpTests(unittest.TestCase):
    def setUp(self):
        self.backend = OpenSearchFixture()
        self.authority = OpenSearchAuthority(self.backend, Embeddings(), 'vm', 'default')
        self.authority.initialize()
        self.memory = self.authority.remember('Source body is current.', 'fixture')
        self.memory['source_hash'] = hashlib.sha256(self.memory['content'].encode()).hexdigest()
        self.evidence_backend = SearchFixture()
        self.evidence = OpenSearchProvenanceService(self.evidence_backend, 'vm', 'default')
        self.evidence.initialize()

    def app(self):
        reader, writer = 'reader-' + 'r' * 32, 'writer-' + 'w' * 32
        app = create_authority_app(self.authority, AuthorityCredentials(reader, writer, 'default'),
                                   provenance_service=self.evidence)
        return app, reader, writer

    def test_cli_rejects_colliding_evidence_destination_before_initialization(self):
        args = ['palimpsest-mcp-http', '--storage-backend', 'opensearch', '--initialize-authority',
                '--authority-evidence-index', self.authority.backend.index]
        stderr = io.StringIO()
        with patch('sys.argv', args), patch.object(OpenSearchAuthority, 'from_environment', return_value=self.authority), \
                patch.object(self.authority, 'initialize') as initialize, redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as rejected:
                palimpsest_mcp_http.main()
        self.assertEqual(rejected.exception.code, 2)
        self.assertIn('distinct authority, candidate, evidence, and BSC indexes', stderr.getvalue())
        initialize.assert_not_called()

    def test_cli_initializes_separate_evidence_index_only_when_opted_in(self):
        args = ['palimpsest-mcp-http', '--storage-backend', 'opensearch', '--initialize-authority',
                '--authority-evidence-index', 'fixture-evidence']
        with patch('sys.argv', args), patch.object(OpenSearchAuthority, 'from_environment', return_value=self.authority), \
                patch.object(OpenSearchProvenanceService, 'initialize', autospec=True) as initialize, redirect_stdout(io.StringIO()):
            self.assertEqual(palimpsest_mcp_http.main(), 0)
        evidence = initialize.call_args.args[0]
        self.assertEqual(evidence.backend.index, 'fixture-evidence')
        self.assertEqual(evidence.aggregates.scope, self.authority.scope)

    def test_authenticated_roles_schemas_append_and_bound_readback(self):
        app, reader, writer = self.app()
        with TestClient(app, base_url='http://127.0.0.1:15302', client=('127.0.0.1', 12345)) as client:
            def rpc(method, params, token=reader):
                return client.post('/mcp', headers={'Accept': 'application/json, text/event-stream',
                    'Authorization': 'Bearer ' + token}, json={'jsonrpc':'2.0','id':1,'method':method,'params':params})
            tools = rpc('tools/list', {}).json()['result']['tools']
            names = {t['name'] for t in tools}
            self.assertTrue({'memory_evidence_append','memory_evidence_list','memory_evidence_read',
                             'memory_evidence_revalidate','memory_evidence_verify','memory_evidence_close'} <= names)
            schemas = {tool['name']: tool['inputSchema'] for tool in tools}
            self.assertEqual(set(schemas['memory_evidence_append']['required']),
                {'id','content','source','source_id','source_hash','source_version','request_id'})
            self.assertEqual(set(schemas['memory_evidence_read']['required']),
                {'id','source_id','source_hash','source_version'})
            self.assertIs(schemas['memory_evidence_list']['additionalProperties'], False)
            self.assertIs(schemas['memory_evidence_append']['additionalProperties'], False)
            append_args = {'id':'evidence-1','content':'Synthetic evidence body','source':'fixture://source',
                'source_id':self.memory['id'],'source_hash':self.memory['source_hash'],
                'source_version':str(self.memory['revision']),'request_id':'append-1'}
            def call(name, args, token=reader):
                response = rpc('tools/call', {'name':name,'arguments':args}, token)
                result = response.json()['result']
                return result
            with patch.object(self.authority, 'inspect', wraps=self.authority.inspect) as inspect:
                self.assertTrue(call('memory_evidence_append', append_args)['isError'])
                inspect.assert_not_called()
            append_result = call('memory_evidence_append', append_args, writer)
            self.assertFalse(append_result['isError'], append_result)
            self.assertFalse(call('memory_evidence_list', {})['isError'])
            self.assertTrue(call('memory_evidence_read', {'id':'evidence-1','source_id':self.memory['id'],
                'source_hash':self.memory['source_hash'],'source_version':str(self.memory['revision'])})['isError'])
            self.assertFalse(call('memory_evidence_read', {'id':'evidence-1','source_id':self.memory['id'],
                'source_hash':self.memory['source_hash'],'source_version':str(self.memory['revision'])}, writer)['isError'])
            self.assertFalse(call('memory_evidence_revalidate', {'id':'evidence-1','source_id':self.memory['id'],
                'source_hash':self.memory['source_hash'],'source_version':str(self.memory['revision']),
                'request_id':'check-1'}, writer)['isError'])

    def test_corrupt_authoritative_source_body_rejects_append(self):
        app, _reader, writer = self.app()
        with TestClient(app, base_url='http://127.0.0.1:15304', client=('127.0.0.1', 12345)) as client:
            def call(name, args):
                raw = client.post('/mcp', headers={'Accept':'application/json, text/event-stream',
                    'Authorization':'Bearer '+writer}, json={'jsonrpc':'2.0','id':1,'method':'tools/call',
                    'params':{'name':name,'arguments':args}}).json()['result']
                if not raw.get('isError') and 'structuredContent' not in raw:
                    raw['structuredContent'] = json.loads(raw['content'][0]['text'])
                return raw
            doc = next(item for item in self.authority.backend.documents.values()
                       if item['_source']['content'] == self.memory['content'])
            doc['_source']['content'] = 'tampered without revision update'
            result = call('memory_evidence_append', {
                'id':'evidence-corrupt','content':'Evidence','source':'fixture://source',
                'source_id':self.memory['id'],'source_hash':self.memory['source_hash'],
                'source_version':str(self.memory['revision']),'request_id':'append-corrupt'})
            self.assertTrue(result['isError'])
            self.assertEqual(self.evidence.list()['results'], [])

    def test_stale_evidence_can_be_revalidated_but_soft_expired_source_cannot_be_read(self):
        app, reader, writer = self.app()
        source = self.memory
        binding = {'source_id': source['id'], 'source_hash': source['source_hash'],
                   'source_version': str(source['revision'])}
        evidence_id = 'evidence-revalidation-fixture'
        with TestClient(app, base_url='http://127.0.0.1:15303', client=('127.0.0.1', 12345)) as client:
            def call(name, args, token=writer):
                return client.post('/mcp', headers={'Accept': 'application/json, text/event-stream',
                                   'Authorization': 'Bearer ' + token}, json={'jsonrpc': '2.0', 'id': 1,
                                   'method': 'tools/call', 'params': {'name': name, 'arguments': args}}).json()['result']

            self.assertFalse(call('memory_evidence_append', {
                'id': evidence_id, 'content': 'Private synthetic evidence body', 'source': 'fixture://source',
                'request_id': 'fixture-append', **binding})['isError'])
            self.evidence.stale_revalidate(evidence_id, source_hash='0' * 64, request_id='stale-fixture')
            self.assertTrue(call('memory_evidence_read', {'id': evidence_id, **binding})['isError'])
            self.assertFalse(call('memory_evidence_revalidate', {
                'id': evidence_id, 'request_id': 'restore-fixture', **binding})['isError'])
            expiry = '2026-02-01T00:00:00Z'
            with patch('palimpsest.opensearch_authority._now', return_value='2026-01-01T00:00:00Z'):
                retained = self.authority.set_retention(source['id'], expiry, expected_revision=1)
                changed = {**binding, 'source_version': str(retained['revision'])}
                self.assertFalse(call('memory_evidence_append', {
                    'id': 'expiry-evidence', 'content': 'Private synthetic evidence body', 'source': 'fixture://source',
                    'request_id': 'fixture-expiry-append', **changed})['isError'])
            with patch('palimpsest.opensearch_authority._now', return_value=expiry):
                self.assertTrue(call('memory_evidence_read', {'id': 'expiry-evidence', **changed})['isError'])
                result = call('memory_evidence_list', {}, reader)
                self.assertFalse(result['isError'], result)
                page = result.get('structuredContent') or json.loads(result['content'][0]['text'])
                self.assertFalse(page['results'])

    def test_source_mutation_and_replacement_fail_closed(self):
        app, _reader, writer = self.app()
        with TestClient(app, base_url='http://127.0.0.1:15303', client=('127.0.0.1', 12345)) as client:
            def call(name, args):
                raw = client.post('/mcp', headers={'Accept':'application/json, text/event-stream',
                    'Authorization':'Bearer '+writer}, json={'jsonrpc':'2.0','id':1,'method':'tools/call',
                    'params':{'name':name,'arguments':args}}).json()['result']
                if not raw.get('isError') and 'structuredContent' not in raw:
                    raw['structuredContent'] = json.loads(raw['content'][0]['text'])
                return raw
            source = self.memory
            args = {'id':'evidence-2','content':'Evidence','source':'fixture://source','source_id':source['id'],
                'source_hash':source['source_hash'],'source_version':str(source['revision']),'request_id':'append-2'}
            self.assertFalse(call('memory_evidence_append', args)['isError'])
            self.authority.correct(source['id'], 'Source body replaced.', 'fixture', source['revision'])
            for operation in ('memory_evidence_read','memory_evidence_revalidate'):
                payload = {'id':'evidence-2','source_id':source['id'],'source_hash':source['source_hash'],
                           'source_version':str(source['revision'])}
                if operation.endswith('revalidate'):
                    payload['request_id'] = 'check-stale'
                self.assertTrue(call(operation, payload)['isError'])
            self.assertEqual(call('memory_evidence_list', {})['structuredContent']['results'], [])
            replaced = {**source, 'source_hash':'forged'}
            self.assertTrue(call('memory_evidence_append', {**args,'id':'evidence-3',
                'source_hash':replaced['source_hash'],'request_id':'append-3'})['isError'])


if __name__ == '__main__':
    unittest.main()
