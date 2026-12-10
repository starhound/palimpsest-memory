import base64
import hashlib
import json
import unittest
from contextlib import contextmanager
from unittest.mock import Mock

from palimpsest.opensearch_memory_documents import OpenSearchMemoryDocuments
from tests.test_opensearch_authority import Embeddings, OpenSearchFixture


def _fixture_identity(backend):
    root = backend._request('GET', '/', root=True)
    version = root.get('version') if isinstance(root, dict) else None
    uuid = root.get('cluster_uuid') if isinstance(root, dict) else None
    if (not isinstance(version, dict)
            or (root.get('cluster_name'), root.get('name'), version.get('distribution'), version.get('number'))
            != ('palimpsest-authority-contract-test', 'disposable-contract-node', 'opensearch', '3.9.0')
            or not isinstance(uuid, str) or not uuid.strip() or uuid == '_na_'):
        raise AssertionError('expected the owned disposable OpenSearch cluster')
    return uuid


@contextmanager
def _owned_document_indexes(*backends):
    identities = [_fixture_identity(backend) for backend in backends]
    if len(set(identities)) != 1:
        raise AssertionError('memory document fixture indexes must share the same disposable cluster')
    try:
        yield
    finally:
        for backend in reversed(backends):
            if _fixture_identity(backend) != identities[0]:
                raise AssertionError('disposable OpenSearch cluster changed before cleanup')
            backend._request('DELETE', '', allow_not_found=True)


class MemoryDocumentTests(unittest.TestCase):
    def setUp(self):
        self.backend = OpenSearchFixture()
        self.backend.index = 'memory-documents-fixture'
        self.docs = OpenSearchMemoryDocuments(self.backend, 'team', 'workspace')
        self.docs.initialize()
        self.owner = {'agent': 'hermes', 'deployment': 'main', 'workspace': 'workspace', 'role': 'read-write'}

    def sync(self, name='MEMORY.md', text='trusted entry\n', revision=0):
        raw = text.encode()
        return self.docs.sync(name, base64.b64encode(raw).decode(), hashlib.sha256(raw).hexdigest(), revision,
                              principal=self.owner)

    def test_sync_reads_and_advances_scoped_document_atomically(self):
        saved = self.sync()
        self.assertEqual(saved, {'name': 'MEMORY.md', 'revision': 1,
                                 'sha256': hashlib.sha256(b'trusted entry\n').hexdigest(),
                                 'entry_count': 1})
        self.assertEqual(self.docs.document('MEMORY.md', principal=self.owner),
                         {'name': 'MEMORY.md', 'content': 'trusted entry\n', 'revision': 1,
                          'sha256': saved['sha256'], 'entries': ['trusted entry'], 'entry_count': 1})
        with self.assertRaisesRegex(ValueError, 'revision conflict'):
            self.sync('MEMORY.md', 'lost update\n', 0)
        self.assertEqual(self.docs.document('MEMORY.md', principal=self.owner)['content'], 'trusted entry\n')

    def test_other_owner_cannot_read_or_mutate_and_invalid_hash_refuses(self):
        self.sync()
        other = {'agent': 'other', 'deployment': 'main', 'workspace': 'workspace'}
        wrong_scope = {'agent': 'other', 'deployment': 'main', 'workspace': 'elsewhere'}
        self.assertIsNone(self.docs.document('MEMORY.md', principal=other))
        with self.assertRaises(PermissionError):
            self.docs.sync('MEMORY.md', base64.b64encode(b'no').decode(), hashlib.sha256(b'no').hexdigest(), 0,
                           principal=wrong_scope)
        with self.assertRaisesRegex(ValueError, 'SHA256'):
            self.docs.sync('USER.md', base64.b64encode(b'x').decode(), '0'*64, 0, principal=self.owner)
        self.assertIsNone(self.docs.document('USER.md', principal=self.owner))

    def test_replay_same_hash_does_not_advance_revision(self):
        first = self.sync()
        replay = self.sync(revision=0)
        self.assertEqual(replay, first)
        self.assertEqual(self.docs.document('MEMORY.md', principal=self.owner)['revision'], 1)

    def test_existing_snapshot_replays_without_new_fields_or_reindexing(self):
        content = 'older first paragraph\n\nolder second paragraph'
        digest = hashlib.sha256(content.encode()).hexdigest()
        owner = ('hermes', 'main', 'workspace')
        ident = self.docs._id(owner, 'MEMORY.md')
        prior = {'namespace': 'team', 'workspace': 'workspace', 'owner_agent': 'hermes',
                 'owner_deployment': 'main', 'name': 'MEMORY.md', 'content': content,
                 'sha256': digest, 'revision': 1}
        self.assertNotIn('entries', self.docs._mapping()['properties'])
        self.backend._request('PUT', f'/_create/{ident}', prior)
        read = self.docs.document('MEMORY.md', principal=self.owner)
        assert read is not None
        self.assertEqual(read['entries'], ['older first paragraph', 'older second paragraph'])
        self.assertEqual(self.sync(text=content, revision=0)['entry_count'], 2)
        self.assertEqual(self.backend.documents[ident]['_source'], prior)

    def test_invalid_owner_and_missing_role_refuse_before_create(self):
        raw = b'not admitted'
        args = ('USER.md', base64.b64encode(raw).decode(), hashlib.sha256(raw).hexdigest(), 0)
        for principal in ({**self.owner, 'role': None}, {**self.owner, 'agent': 'hermes\x00other'}):
            with self.subTest(principal=principal), self.assertRaises(PermissionError):
                self.docs.sync(*args, principal=principal)
        self.assertIsNone(self.docs.document('USER.md', principal=self.owner))

    def test_wrong_disposable_identity_prevents_create_and_cleanup(self):
        valid = {'cluster_name': 'palimpsest-authority-contract-test', 'name': 'disposable-contract-node',
                 'cluster_uuid': 'synthetic-cluster', 'version': {'distribution': 'opensearch', 'number': '3.9.0'}}
        for changes in ({'cluster_name': 'unrelated'}, {'name': 'unrelated'}, {'cluster_uuid': ''},
                        {'cluster_uuid': '_na_'}, {'version': {'distribution': 'elasticsearch', 'number': '3.9.0'}},
                        {'version': {'distribution': 'opensearch', 'number': '3.8.0'}}):
            first, wrong = Mock(), Mock()
            first._request.return_value, wrong._request.return_value = valid, {**valid, **changes}
            with self.subTest(changes=changes), self.assertRaisesRegex(AssertionError, 'owned disposable'):
                with _owned_document_indexes(first, wrong):
                    self.fail('fixture body must not run on an unverified cluster')
            for backend in (first, wrong):
                backend._request.assert_called_once_with('GET', '/', root=True)

    def test_replaced_disposable_identity_prevents_cleanup(self):
        valid = {'cluster_name': 'palimpsest-authority-contract-test', 'name': 'disposable-contract-node',
                 'cluster_uuid': 'synthetic-cluster', 'version': {'distribution': 'opensearch', 'number': '3.9.0'}}
        backend = Mock()
        backend._request.side_effect = [valid, {**valid, 'cluster_uuid': 'replacement-cluster'}]
        with self.assertRaisesRegex(AssertionError, 'changed before cleanup'):
            with _owned_document_indexes(backend):
                pass
        self.assertEqual([call.args[0] for call in backend._request.call_args_list], ['GET', 'GET'])


if __name__ == '__main__':
    unittest.main()


class NativeMemoryDocumentMcpTests(unittest.TestCase):
    def test_authenticated_mcp_exposes_scoped_atomic_document_contract(self):
        import json
        from starlette.testclient import TestClient
        from adapters.opensearch_authority_mcp import create_authority_app
        from adapters.opensearch_credential_integration import OpenSearchAuthorityCredentialAdapter
        from palimpsest.opensearch_authority import OpenSearchAuthority
        from palimpsest.security import AuthenticationError, Principal

        authority_backend = OpenSearchFixture()
        store = OpenSearchAuthority(authority_backend, Embeddings(), 'team', 'workspace')
        store.initialize()
        documents_backend = OpenSearchFixture()
        documents_backend.index = 'memory-documents-fixture'
        documents = OpenSearchMemoryDocuments(documents_backend, 'team', 'workspace')
        documents.initialize()
        read, write = 'r' * 32, 'w' * 32

        class Registry:
            namespace, workspace = 'team', 'workspace'

            def authenticate(self, token, workspace=None):
                if token not in (read, write) or workspace != self.workspace:
                    raise AuthenticationError('unauthorized')
                return Principal('principal-' + token[0], 'hermes', 'primary', self.workspace,
                                 'read-write' if token == write else 'agent', token)

        app = create_authority_app(store, OpenSearchAuthorityCredentialAdapter(Registry()),
                                   memory_documents=documents)
        url = 'http://127.0.0.1:15302/mcp'
        with TestClient(app, base_url=url, client=('127.0.0.1', 12346)) as http:
            def rpc(method, params, token=read):
                return http.post(url, headers={'Accept': 'application/json, text/event-stream',
                                               'Authorization': 'Bearer ' + token}, json={
                    'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params})

            listing = rpc('tools/list', {})
            self.assertEqual(listing.status_code, 200, listing.text)
            names = {tool['name'] for tool in listing.json()['result']['tools']}
            self.assertTrue({'memory_document', 'memory_doc_sync'} <= names)
            raw = b'approved snapshot\n'
            args = {'name': 'MEMORY.md', 'content_b64': base64.b64encode(raw).decode(),
                    'sha256': hashlib.sha256(raw).hexdigest(), 'expected_revision': 0}
            denied = rpc('tools/call', {'name': 'memory_doc_sync', 'arguments': args}, read).json()['result']
            self.assertTrue(denied['isError'])
            self.assertEqual(documents_backend.documents, {})
            saved = rpc('tools/call', {'name': 'memory_doc_sync', 'arguments': args}, write).json()['result']
            self.assertFalse(saved.get('isError'), saved)
            observed = rpc('tools/call', {'name': 'memory_document', 'arguments': {'name': 'MEMORY.md'}}, read).json()['result']
            payload = observed.get('structuredContent', {}).get('result')
            if payload is None:
                payload = json.loads(observed['content'][0]['text'])
            self.assertEqual(payload['content'], raw.decode())
            self.assertEqual(payload['revision'], 1)
            stale = {**args, 'content_b64': base64.b64encode(b'lost update').decode(),
                     'sha256': hashlib.sha256(b'lost update').hexdigest()}
            conflict = rpc('tools/call', {'name': 'memory_doc_sync', 'arguments': stale}, write).json()['result']
            self.assertTrue(conflict['isError'])
            self.assertEqual(documents.document('MEMORY.md', principal=Principal(
                'principal-r', 'hermes', 'primary', 'workspace', 'agent', read))['content'], raw.decode())

    @unittest.skipUnless(__import__('os').environ.get('PALIMPSEST_REQUIRE_LIVE_OPENSEARCH') == '1',
                         'requires the owned disposable OpenSearch fixture')
    def test_live_authenticated_document_roundtrip(self):
        import os
        import sqlite3
        import tempfile
        import uuid
        from unittest.mock import patch
        from starlette.testclient import TestClient
        from adapters.opensearch_authority_mcp import create_authority_app
        from adapters.opensearch_credential_integration import OpenSearchAuthorityCredentialAdapter
        from adapters.palimpsest_mcp_http import _authority_memory_documents
        from palimpsest.native_search_backends import NativeOpenSearchVectorStore
        from palimpsest.opensearch_authority import OpenSearchAuthority
        from palimpsest.security import AuthenticationError, Principal
        from palimpsest.store import Store

        port = os.environ['PALIMPSEST_TEST_OPENSEARCH_PORT']
        self.assertTrue(port.isascii() and port.isdecimal() and 1 <= int(port) <= 65535)
        base = f'http://127.0.0.1:{port}'
        suffix = uuid.uuid4().hex[:12]
        namespace, workspace = 'doc-live-' + suffix, 'test-workspace'
        main_index, docs_index = 'mem-' + suffix, 'memdocs-' + suffix
        memory_backend = NativeOpenSearchVectorStore(base, main_index, 2)
        store = OpenSearchAuthority(memory_backend, Embeddings(), namespace, workspace)
        docs = _authority_memory_documents(store, docs_index)
        assert docs is not None
        document_backend = docs.backend
        read, write = 'r' * 32, 'w' * 32

        class Registry:
            def authenticate(self, token, workspace=None):
                if token not in (read, write) or workspace != 'test-workspace':
                    raise AuthenticationError('unauthorized')
                return Principal('live-' + token[0], 'hermes', 'primary', workspace,
                                 'read-write' if token == write else 'agent', token)

        Registry.namespace = namespace
        Registry.workspace = workspace
        sqlite_connect = sqlite3.connect
        sqlite_reference_path = None

        def no_sqlite_fallback(database, *args, **kwargs):
            if sqlite_reference_path is None or os.fspath(database) != sqlite_reference_path:
                raise AssertionError('SQLite fallback forbidden')
            return sqlite_connect(database, *args, **kwargs)

        with _owned_document_indexes(memory_backend, document_backend):
            store.initialize()
            docs.initialize()
            mismatched_owner = Principal('wrong-scope', 'hermes', 'primary', 'elsewhere', 'read-write', write)
            probe = b'must not be written'
            with self.assertRaises(PermissionError):
                docs.sync('USER.md', base64.b64encode(probe).decode(), hashlib.sha256(probe).hexdigest(),
                          0, principal=mismatched_owner)
            self.assertEqual(document_backend._request('POST', '/_search', {
                'query': {'match_all': {}}, 'track_total_hits': True, 'size': 0})
                             ['hits']['total']['value'], 0)
            app = create_authority_app(store, OpenSearchAuthorityCredentialAdapter(Registry()),
                                       memory_documents=docs)
            url = 'http://127.0.0.1:15303/mcp'
            with patch('sqlite3.connect', side_effect=no_sqlite_fallback):
                with TestClient(app, base_url=url, client=('127.0.0.1', 12347)) as http:
                    def rpc(method, params, token=read):
                        response = http.post(url, headers={'Accept': 'application/json, text/event-stream',
                            'Authorization': 'Bearer ' + token}, json={
                            'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params})
                        self.assertEqual(response.status_code, 200, response.text)
                        return response.json()['result']

                    names = {tool['name'] for tool in rpc('tools/list', {})['tools']}
                    self.assertTrue({'memory_document', 'memory_doc_sync'} <= names)
                    raw = 'real OpenSearch document ☃\n\nsecond durable fact'.encode()
                    args = {'name': 'USER.md', 'content_b64': base64.b64encode(raw).decode(),
                            'sha256': hashlib.sha256(raw).hexdigest(), 'expected_revision': 0}
                    sqlite_fd, sqlite_path = tempfile.mkstemp(prefix='doc-sync-reference-', suffix='.sqlite3')
                    os.close(sqlite_fd)
                    os.unlink(sqlite_path)
                    sqlite_reference_path = sqlite_path
                    self.addCleanup(lambda: [os.path.exists(path) and os.unlink(path)
                        for path in (sqlite_path, sqlite_path + '-wal', sqlite_path + '-shm')])
                    sqlite_reference = Store(sqlite_path, namespace=namespace, workspace=workspace)
                    sqlite_saved = sqlite_reference.doc_sync('USER.md', args['content_b64'], args['sha256'], 0)
                    self.assertEqual(sqlite_saved['entry_count'], 2)
                    denied = rpc('tools/call', {'name': 'memory_doc_sync', 'arguments': args})
                    self.assertTrue(denied['isError'])
                    written = rpc('tools/call', {'name': 'memory_doc_sync', 'arguments': args}, write)
                    self.assertFalse(written['isError'], written)
                    write_data = written.get('structuredContent', {}).get('result')
                    if write_data is None:
                        write_data = json.loads(written['content'][0]['text'])
                    readback = rpc('tools/call', {'name': 'memory_document',
                        'arguments': {'name': 'USER.md'}})
                    data = readback.get('structuredContent', {}).get('result')
                    if data is None:
                        data = json.loads(readback['content'][0]['text'])
                    self.assertEqual((data['content'], data['revision'], data['sha256']),
                                     (raw.decode(), 1, args['sha256']))
                    self.assertEqual(write_data['entry_count'], 2)
                    self.assertEqual(data['entries'], ['real OpenSearch document ☃', 'second durable fact'])
                    self.assertEqual(data['entry_count'], sqlite_saved['entry_count'])
                    other_owner = Principal('live-other', 'different-agent', 'primary', workspace, 'agent', read)
                    self.assertIsNone(docs.document('USER.md', principal=other_owner))
                    replay = rpc('tools/call', {'name': 'memory_doc_sync', 'arguments': args}, write)
                    self.assertFalse(replay['isError'], replay)
                    replay_data = replay.get('structuredContent', {}).get('result')
                    if replay_data is None:
                        replay_data = json.loads(replay['content'][0]['text'])
                    self.assertEqual((replay_data['revision'], replay_data['entry_count']), (1, 2))
                    replacement = 'replacement-only fact'
                    replacement_raw = replacement.encode()
                    replaced = rpc('tools/call', {'name': 'memory_doc_sync', 'arguments': {
                        'name': 'USER.md', 'content_b64': base64.b64encode(replacement_raw).decode(),
                        'sha256': hashlib.sha256(replacement_raw).hexdigest(), 'expected_revision': 1}}, write)
                    self.assertFalse(replaced['isError'], replaced)
                    replaced_read = rpc('tools/call', {'name': 'memory_document',
                        'arguments': {'name': 'USER.md'}})
                    replaced_data = replaced_read.get('structuredContent', {}).get('result')
                    if replaced_data is None:
                        replaced_data = json.loads(replaced_read['content'][0]['text'])
                    self.assertEqual(replaced_data['entries'], ['replacement-only fact'])
                    sqlite_replaced = sqlite_reference.doc_sync('USER.md',
                        base64.b64encode(replacement_raw).decode(), hashlib.sha256(replacement_raw).hexdigest(), 1)
                    self.assertEqual(replaced_data['entry_count'], sqlite_replaced['entry_count'])
                    self.assertEqual(sqlite_reference.search('second durable fact'), [])
                    self.assertNotIn('real OpenSearch document', repr(replaced_data['entries']))
                    self.assertNotIn('second durable fact', repr(replaced_data['entries']))
                    stale = {**args, 'content_b64': base64.b64encode(b'conflict').decode(),
                             'sha256': hashlib.sha256(b'conflict').hexdigest()}
                    self.assertTrue(rpc('tools/call', {'name': 'memory_doc_sync',
                        'arguments': stale}, write)['isError'])
                    from concurrent.futures import ThreadPoolExecutor
                    from threading import Barrier
                    owner = Principal('live-w', 'hermes', 'primary', workspace, 'read-write', write)
                    gate = Barrier(2)

                    def contender(text):
                        value = text.encode()
                        gate.wait()
                        return docs.sync('USER.md', base64.b64encode(value).decode(),
                            hashlib.sha256(value).hexdigest(), 2, principal=owner)

                    with ThreadPoolExecutor(max_workers=2) as pool:
                        futures = [pool.submit(contender, value) for value in ('racing A', 'racing B')]
                        outcomes = []
                        for future in futures:
                            try:
                                outcomes.append(future.result(timeout=10))
                            except (RuntimeError, ValueError):
                                outcomes.append(None)
                    self.assertEqual(sum(result is not None for result in outcomes), 1, outcomes)
                    final = docs.document('USER.md', principal=Principal(
                        'live-r', 'hermes', 'primary', workspace, 'agent', read))
                    assert final is not None
                    self.assertEqual(final['revision'], 3)
                    self.assertIn(final['content'], ('racing A', 'racing B'))
