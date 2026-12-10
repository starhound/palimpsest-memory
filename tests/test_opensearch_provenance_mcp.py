import hashlib
import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

from starlette.testclient import TestClient

from adapters import palimpsest_mcp_http
from adapters.opensearch_authority_mcp import AuthorityCredentials, create_authority_app
from palimpsest.opensearch_aggregate import AggregateConflict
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

    def test_native_conflict_explain_is_registered_and_exactly_binds_two_sources(self):
        app, reader, writer = self.app()
        with TestClient(app, base_url='http://127.0.0.1:15302', client=('127.0.0.1', 12345)) as client:
            def rpc(method, params):
                return client.post('/mcp', headers={'Accept': 'application/json, text/event-stream',
                    'Authorization': 'Bearer ' + reader}, json={'jsonrpc':'2.0','id':1,'method':method,'params':params})
            names = {tool['name'] for tool in rpc('tools/list', {}).json()['result']['tools']}
            self.assertIn('memory_conflict_explain', names)
            other = self.authority.remember('Source body differs by authority.', 'fixture')
            response = rpc('tools/call', {'name':'memory_conflict_explain',
                'arguments':{'left':self.memory['id'],'right':other['id']}}).json()['result']
            self.assertFalse(response['isError'], response)
            payload = response.get('structuredContent') or json.loads(response['content'][0]['text'])
            self.assertEqual(payload['contract_version'], 'authority-conflict-v1')
            self.assertFalse(payload['automatic_selection'])
            self.assertEqual(set(payload['source_evidence']), {self.memory['id'], other['id']})


    def test_authenticated_roles_schemas_append_and_bound_readback(self):
        app, reader, writer = self.app()
        with TestClient(app, base_url='http://127.0.0.1:15302', client=('127.0.0.1', 12345)) as client:
            def rpc(method, params, token=reader):
                return client.post('/mcp', headers={'Accept': 'application/json, text/event-stream',
                    'Authorization': 'Bearer ' + token}, json={'jsonrpc':'2.0','id':1,'method':method,'params':params})
            tools = rpc('tools/list', {}).json()['result']['tools']
            names = {t['name'] for t in tools}
            self.assertTrue({'memory_evidence_append','memory_evidence_list','memory_evidence_read',
                             'memory_evidence_revalidate','memory_evidence_verify','memory_evidence_close',
                             'memory_evidence_review'} <= names)
            schemas = {tool['name']: tool['inputSchema'] for tool in tools}
            self.assertEqual(set(schemas['memory_evidence_append']['required']),
                {'id','content','source','source_id','source_hash','source_version','request_id'})
            self.assertEqual(set(schemas['memory_evidence_read']['required']),
                {'id','source_id','source_hash','source_version'})
            self.assertEqual(set(schemas['memory_evidence_review']['required']),
                {'id','decision','request_id'})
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

    def test_pre_review_append_receipt_replays_without_rewriting_legacy_payload(self):
        from palimpsest.opensearch_provenance import _sha

        args = {'id':'legacy-evidence','content':'Legacy evidence body','source':'fixture://legacy',
            'source_id':self.memory['id'],'provenance':{'source_hash':self.memory['source_hash'],
            'source_version':str(self.memory['revision'])}}
        legacy_payload = {'kind':'evidence','content':args['content'],'source':args['source'],
            'source_id':args['source_id'],'provenance':args['provenance'],
            'evidence_digest':_sha([self.evidence.namespace,self.evidence.workspace,args['source'],
                args['content'],args['source_id'],args['provenance']]),
            'status':'active','stale_status':'current','events':[]}
        self.evidence.aggregates.create(args['id'], legacy_payload, request_id='legacy-create')

        replay = self.evidence.append(args['id'], content=args['content'], source=args['source'],
            source_id=args['source_id'], provenance=args['provenance'], request_id='legacy-create')

        self.assertEqual(replay['id'], args['id'])
        self.assertEqual(self.evidence.read(args['id'])['review_status'], 'unreviewed')
        self.assertNotIn('review_events', self.evidence.read(args['id']))

    def test_review_replay_stays_bound_after_revalidation_and_close(self):
        self.evidence.append('review-lifecycle', content='review lifecycle', source='fixture://source',
            source_id=self.memory['id'], provenance={'source_hash':self.memory['source_hash'],
            'source_version':str(self.memory['revision'])}, request_id='review-lifecycle-create')
        reviewed = self.evidence.review('review-lifecycle', decision='approved',
            request_id='review-lifecycle-decision', actor='reviewer-1')
        self.evidence.stale_revalidate('review-lifecycle', source_hash=self.memory['source_hash'],
            source_version=str(self.memory['revision']), request_id='review-lifecycle-revalidate')
        revalidated = self.evidence._verified_row('review-lifecycle')
        replay = self.evidence.review('review-lifecycle', decision='approved',
            request_id='review-lifecycle-decision', actor='reviewer-1')
        self.assertEqual(replay['revision'], revalidated['revision'])
        self.assertGreater(replay['revision'], reviewed['revision'])
        with self.assertRaises(AggregateConflict):
            self.evidence.review('review-lifecycle', decision='approved',
                request_id='review-lifecycle-decision', actor='reviewer-2')

        closed = self.evidence.close('review-lifecycle', request_id='review-lifecycle-close')
        replay_after_close = self.evidence.review('review-lifecycle', decision='approved',
            request_id='review-lifecycle-decision', actor='reviewer-1')
        self.assertEqual(replay_after_close['status'], 'closed')
        self.assertEqual(replay_after_close['revision'], closed['revision'])
        corrupted = self.evidence._verified_row('review-lifecycle')
        corrupted = {**corrupted, 'payload': {**corrupted['payload'],
            'review_events': [{'request_id':'review-lifecycle-decision',
                'decision':'approved','actor':''}]}}
        with self.assertRaisesRegex(RuntimeError, 'review history'):
            self.evidence._verify_evidence(corrupted)

    def test_evidence_review_is_explicit_audited_and_idempotent(self):
        app, reader, writer = self.app()
        with TestClient(app, base_url='http://127.0.0.1:15305', client=('127.0.0.1', 12345)) as client:
            def call(name, args, token=writer):
                raw = client.post('/mcp', headers={'Accept':'application/json, text/event-stream',
                    'Authorization':'Bearer '+token}, json={'jsonrpc':'2.0','id':1,'method':'tools/call',
                    'params':{'name':name,'arguments':args}}).json()['result']
                if not raw.get('isError') and 'structuredContent' not in raw:
                    raw['structuredContent'] = json.loads(raw['content'][0]['text'])
                return raw

            appended = call('memory_evidence_append', {
                'id':'reviewed-evidence','content':'Synthetic evidence body','source':'fixture://source',
                'source_id':self.memory['id'],'source_hash':self.memory['source_hash'],
                'source_version':str(self.memory['revision']),'request_id':'review-append',
                'provenance_data':{'review_status':'approved'}})
            self.assertFalse(appended['isError'], appended)
            listed = client.post('/mcp', headers={'Accept':'application/json, text/event-stream',
                'Authorization':'Bearer '+reader}, json={'jsonrpc':'2.0','id':1,'method':'tools/list','params':{}}).json()['result']
            self.assertIn('memory_evidence_review', {item['name'] for item in listed['tools']})
            self.assertEqual(self.evidence.read('reviewed-evidence')['review_status'], 'unreviewed')
            self.assertTrue(call('memory_evidence_review', {
                'id':'reviewed-evidence','decision':'approved','request_id':'review-1'}, reader)['isError'])

            reviewed = call('memory_evidence_review', {
                'id':'reviewed-evidence','decision':'approved','request_id':'review-1'})
            self.assertFalse(reviewed['isError'], reviewed)
            self.assertEqual(reviewed['structuredContent']['review_status'], 'approved')
            self.assertTrue(call('memory_evidence_review', {
                'id':'reviewed-evidence','decision':'rejected','request_id':'review-2'})['isError'])
            self.assertEqual(call('memory_evidence_review', {
                'id':'reviewed-evidence','decision':'approved','request_id':'review-1'})['structuredContent'],
                reviewed['structuredContent'])
            self.assertTrue(call('memory_evidence_review', {
                'id':'reviewed-evidence','decision':'rejected','request_id':'review-1'})['isError'])
            self.assertTrue(call('memory_evidence_review', {
                'id':'reviewed-evidence','decision':'unknown','request_id':'review-2'})['isError'])
            rejected = self.evidence.append('rejected-evidence', content='Rejected synthetic body',
                source='fixture://source', source_id=self.memory['id'], provenance={
                    'source_hash':self.memory['source_hash'], 'source_version':str(self.memory['revision']),
                    'review_status':'approved'}, request_id='reject-append')
            self.assertEqual(rejected['review_status'], 'unreviewed')
            rejected_result = call('memory_evidence_review', {
                'id':'rejected-evidence','decision':'rejected','request_id':'review-rejected'})
            self.assertFalse(rejected_result['isError'], rejected_result)
            self.assertEqual(self.evidence.read('reviewed-evidence')['review_status'], 'approved')
            self.assertEqual(self.evidence.read('reviewed-evidence')['review_events'], [
                {'request_id':'review-1','decision':'approved','actor':'authority-writer'}])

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


_LIVE_PORT = __import__('os').environ.get('PALIMPSEST_TEST_OPENSEARCH_PORT')


@unittest.skipUnless(_LIVE_PORT, 'requires a verified disposable loopback OpenSearch node')
class LiveConflictMcpTests(unittest.TestCase):
    def test_conflict_explain_over_authenticated_native_mcp(self):
        from palimpsest.embedding_provider import EmbeddingBatch
        from palimpsest.native_search_backends import NativeOpenSearchVectorStore

        class Embeddings:
            model_id = 'conflict-fixture-v1'
            def embed(self, texts):
                return EmbeddingBatch(self.model_id, 2, tuple((1.0, 0.0) for _ in texts))

        index = 'palimpsest-conflict-review-' + __import__('uuid').uuid4().hex
        backend = NativeOpenSearchVectorStore(f'http://127.0.0.1:{_LIVE_PORT}', index, 2)
        root = backend._request('GET', '/', root=True)
        self.assertEqual((root['cluster_name'], root['name'], root['version']['number']),
                         ('palimpsest-authority-contract-test', 'disposable-contract-node', '3.9.0'))
        backend._request('PUT', '/_index_template/' + index, {'index_patterns':[index],
            'template':{'settings':{'number_of_replicas':0}}}, root=True)
        self.addCleanup(backend._request, 'DELETE', '/_index_template/' + index, root=True, allow_not_found=True)
        self.addCleanup(backend._request, 'DELETE', '', allow_not_found=True)
        authority = OpenSearchAuthority(backend, Embeddings(), 'vm', 'default')
        authority.initialize()
        left = authority.remember('Cedar retention is 30 days.', 'policy:cedar')['id']
        right = authority.remember('Cedar retention is 60 days.', 'policy:cedar')['id']
        reader, writer = 'reader-' + 'r' * 32, 'writer-' + 'w' * 32
        app = create_authority_app(authority, AuthorityCredentials(reader, writer, 'default'))
        with TestClient(app, base_url='http://127.0.0.1:15303', client=('127.0.0.1', 12346)) as client:
            response = client.post('/mcp', headers={'Accept':'application/json, text/event-stream',
                'Authorization':'Bearer ' + reader}, json={'jsonrpc':'2.0','id':1,'method':'tools/call',
                'params':{'name':'memory_conflict_explain','arguments':{'left':left,'right':right}}})
            result = response.json()['result']
            self.assertFalse(result['isError'], result)
            payload = result.get('structuredContent') or json.loads(result['content'][0]['text'])
            self.assertEqual(payload['decision'], 'abstain')
            self.assertEqual(payload['authority_comparison'], 'same_source_reference')
            self.assertFalse(payload['automatic_selection'])
            self.assertEqual(set(payload['source_evidence']), {left, right})

            def review():
                with patch('sqlite3.connect', side_effect=AssertionError('SQLite fallback forbidden')):
                    response = client.post('/mcp', headers={'Accept': 'application/json, text/event-stream',
                        'Authorization': 'Bearer ' + reader}, json={'jsonrpc': '2.0', 'id': 2,
                        'method': 'tools/call', 'params': {'name': 'memory_conflict_review', 'arguments': {'limit': 1}}})
                reply = response.json()['result']
                self.assertFalse(reply['isError'], reply)
                return reply['structuredContent']['result']

            import tempfile
            from pathlib import Path
            from palimpsest.store import Store
            with tempfile.TemporaryDirectory() as temp:
                sql = Store(Path(temp) / 'reference.db', namespace='vm', workspace='default')
                sql.remember('Cedar retention is 30 days.', 'policy:cedar')
                sql.remember('Cedar retention is 60 days.', 'policy:cedar')
                expected, = sql.conflict_review(limit=1)
            actual, = review()
            self.assertEqual({actual['left'], actual['right']}, {left, right})
            self.assertEqual({actual['left_content'], actual['right_content']},
                             {expected['left_content'], expected['right_content']})
            for key in ('shared_entities', 'similarity'):
                self.assertEqual(actual[key], expected[key])
            authority.forget(right, 1)
            self.assertEqual(review(), [])

        import uvicorn
        from palimpsest.authority_client import AuthorityClient, AuthorityClientError
        from tests.test_authority_client import AuthorityClientTests, native_authority_listener

        replacement = authority.remember('Cedar retention is 90 days.', 'policy:cedar')['id']
        native_app = create_authority_app(authority, AuthorityCredentials(reader, writer, 'default'))
        with native_authority_listener(native_app, uvicorn) as url, \
                patch('sqlite3.connect', side_effect=AssertionError('SQLite fallback forbidden')):
            sdk = AuthorityClient(url, 'vm', 'default', reader)
            actual, = sdk.conflict_review(limit=1)
            self.assertEqual({actual['left'], actual['right']}, {left, replacement})
            authority.forget(replacement, 1)
            self.assertEqual(sdk.conflict_review(), [])
            wrong = AuthorityClient(url, 'vm', 'wrong-scope', reader)
            with patch.object(wrong._opener, 'open', wraps=wrong._opener.open) as opened:
                with self.assertRaises(AuthorityClientError):
                    wrong.conflict_review()
                self.assertEqual(AuthorityClientTests.wire_calls(opened), [
                    ('Bearer ' + reader, {'name': 'memory_health', 'arguments': {}})])

if __name__ == '__main__':
    unittest.main()
