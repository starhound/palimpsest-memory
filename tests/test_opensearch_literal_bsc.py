import hashlib
import os
import subprocess
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from palimpsest import holographic
from palimpsest.native_search_backends import NativeOpenSearchVectorStore
from palimpsest.opensearch_aggregate import AggregateConflict, OpenSearchAggregate
from palimpsest.opensearch_authority import OpenSearchAuthority
from palimpsest.opensearch_literal_bsc import OpenSearchLiteralBSC
from palimpsest.security import AuthenticationError, Principal, RoleError
from tests.retention_fixtures import remember_verified
from tests.test_opensearch_aggregate import Fixture
from tests.test_opensearch_authority import Embeddings, OpenSearchFixture


class LiteralBSCCommandTests(unittest.TestCase):
    def test_strict_policy_requires_a_separate_index_and_registry(self):
        command = [sys.executable, '-m', 'adapters.palimpsest_mcp_http',
                   '--storage-backend', 'opensearch', '--authority-literal-bsc-strict-sources']
        env = dict(os.environ)
        env.pop('PALIMPSEST_OPENSEARCH_AUTHORITY_CREDENTIAL_INDEX', None)
        for extra in ([], ['--authority-literal-bsc-index', 'synthetic-bsc']):
            with self.subTest(extra=extra):
                result = subprocess.run(command + extra, env=env, capture_output=True, text=True, timeout=15)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn('--authority-literal-bsc-strict-sources requires', result.stderr)
                self.assertIn('--credential-registry-index', result.stderr)


class SearchFixture(Fixture):
    def _request(self, method, path, body=None, **kwargs):
        if method == 'POST' and path.startswith('/_search'):
            assert isinstance(body, dict)
            hits = []
            for doc in self.docs.values():
                row = doc['_source']
                ident = row['resource_id']
                if ident.startswith('bsc-'):
                    hits.append({'_id': doc['_id'], '_index': self.index, '_source': {'resource_id': ident, 'namespace': row['namespace'], 'workspace': row['workspace']}, 'sort': [ident]})
            hits.sort(key=lambda hit: hit['sort'])
            if 'search_after' in body:
                hits = [hit for hit in hits if hit['sort'] > body['search_after']]
            return {'timed_out': False, '_shards': {'total': 1, 'successful': 1, 'skipped': 0, 'failed': 0},
                    'hits': {'hits': hits[:body['size']]}}
        return super()._request(method, path, body, **kwargs)


def assert_canary_source_excluded(test, bsc, remember, put_canary):
    control = remember('Synthetic control', 'fixture')
    canary = remember('Synthetic probe', 'canary')
    bsc.bsc_put_association('Cedar', 'owner', 'Mira', memory_id=control['id'], dimensions=512)
    sequence = bsc.bsc_put_sequence(['review', 'approve'], memory_id=control['id'], dimensions=512)
    put_canary(sequence, canary)
    test.assertEqual(bsc.bsc_query_association('Cedar', 'owner', ['Mira'], dimensions=512), [('Mira', 1.0)])
    with test.subTest(kind='association'):
        test.assertEqual(bsc.bsc_query_association('Orchid', 'owner', ['Mira'], dimensions=512), [])
    with test.subTest(kind='sequence'):
        results = bsc.bsc_query_sequence(['review', 'approve'], dimensions=512)
        test.assertEqual([(r['id'], r['memory_id'], r['score']) for r in results], [(sequence['id'], control['id'], 1.0)])


def put_legacy_canary(bsc, sequence, canary):
    # Pre-gate OpenSearch could persist correctly bound canary projections.
    # Copy real projection payloads with only the source link changed.
    orphan = bsc.bsc_put_association('Orchid', 'owner', 'Mira', dimensions=512)
    association_payload = bsc.repo._read(orphan['id'])['_source']['payload']
    bsc.repo.update(orphan['id'], expected_revision=1, changes={'retired': True}, request_id='retire-standalone')
    sequence_payload = bsc.repo._read(sequence['id'])['_source']['payload']
    binding = {'authority': list(bsc.authority._pin), 'revision': canary['revision'],
               'content_sha256': hashlib.sha256(canary['content'].encode()).hexdigest()}
    for payload in (association_payload, sequence_payload):
        args = dict(payload['args'], memory_id=canary['id'])
        key = 'legacy-canary-' + payload['kind']
        bsc.repo.create('bsc-' + key, dict(payload, args=args, binding=binding), request_id=key)


ADMIN = Principal('admin-id', 'admin', 'fixture', 'workspace', 'admin', 'admin-credential')
OWNER = Principal('owner-id', 'analyst', 'fixture', 'workspace', 'read-write', 'owner-credential')
OTHER = Principal('other-id', 'analyst', 'other', 'workspace', 'read-write', 'other-credential')
POLICY = dict(visibility='private', owner_agent=OWNER.agent, owner_deployment=OWNER.deployment,
              support_score=0.7, provenance_complete=True, provenance_status='verified',
              stale_status='current', conflict_status=None)


def assert_strict_source_policy(test, authority, repo):
    strict = OpenSearchLiteralBSC(repo, authority, strict_sources=True, support_threshold=0.7)
    default = OpenSearchLiteralBSC(repo, authority)
    memory_id = authority.remember('Synthetic report', 'fixture')['id']
    link = dict(memory_id=memory_id, dimensions=256, principal=OWNER)
    legacy = default.bsc_put_sequence(['legacy'], **link)
    query_sequence = dict(sequence=['report'], dimensions=256)
    query_association = dict(subject='Cedar', relation='owner', candidates=['Mira'], dimensions=256)
    test.assertIn(legacy['id'], {r['id'] for r in default.bsc_query_sequence(**query_sequence)})
    with patch.object(holographic, 'similarity', side_effect=AssertionError('ineligible source scored')):
        test.assertEqual(strict.bsc_query_sequence(**query_sequence, principal=OWNER), [])
    with test.assertRaisesRegex(ValueError, 'linked memory not available'):
        strict.bsc_put_sequence(['report'], **link)

    def set_policy(policy, revision, request_id, principal=ADMIN):
        return strict.set_source_policy(memory_id, policy, expected_source_revision=1,
                                        expected_revision=revision, request_id=request_id, principal=principal)

    with test.assertRaises(RoleError):
        set_policy(POLICY, 0, 'writer-spoof', principal=OWNER)
    with test.assertRaisesRegex(ValueError, 'invalid source policy'):
        set_policy(dict(POLICY, owner_deployment=None), 0, 'invalid')
    with test.assertRaisesRegex(ValueError, 'invalid source policy'):
        set_policy(dict(POLICY, support_score=True), 0, 'invalid-score')
    with test.assertRaises(AggregateConflict):
        strict.set_source_policy(memory_id, POLICY, expected_source_revision=2,
                                 expected_revision=0, request_id='wrong-source-revision', principal=ADMIN)
    test.assertEqual(set_policy(POLICY, 0, 'approve')['revision'], 1)
    for actor in (None, OTHER, ADMIN):
        with test.subTest(actor=actor), test.assertRaisesRegex(ValueError, 'linked memory not available'):
            strict.bsc_put_association('Cedar', 'owner', 'Mira', **dict(link, principal=actor))
    strict.bsc_put_association('Cedar', 'owner', 'Mira', **link)
    sequence = strict.bsc_put_sequence(['report'], **link)
    test.assertEqual(strict.bsc_query_association(**query_association, principal=OWNER), [('Mira', 1.0)])
    test.assertEqual(strict.bsc_query_sequence(**query_sequence, principal=OWNER)[0]['id'], sequence['id'])
    test.assertNotIn(sequence['id'], {r['id'] for r in default.bsc_query_sequence(**query_sequence)})
    for actor in (None, OTHER, ADMIN):
        with test.subTest(actor=actor), patch.object(holographic, 'similarity', side_effect=AssertionError('invisible source scored')):
            test.assertEqual(strict.bsc_query_association(**query_association, principal=actor), [])
            test.assertEqual(strict.bsc_query_sequence(**query_sequence, principal=actor), [])

    similarity = holographic.similarity
    for query, deny in (
        (lambda: strict.bsc_query_association(**query_association, principal=OWNER), dict(POLICY, support_score=0.69)),
        (lambda: strict.bsc_query_sequence(**query_sequence, principal=OWNER), dict(POLICY, owner_deployment=OTHER.deployment)),
    ):
        revision = 1 if deny['support_score'] < 0.7 else 3

        def deny_during_score(*args, deny=deny, revision=revision):
            set_policy(deny, revision, f'deny-{revision}')
            return similarity(*args)

        with patch.object(holographic, 'similarity', side_effect=deny_during_score) as score:
            test.assertEqual(query(), [])
            test.assertTrue(score.called)
        with patch.object(holographic, 'similarity', side_effect=AssertionError('denied source scored')):
            test.assertEqual(query(), [])
        set_policy(POLICY, revision + 1, f'reapprove-{revision}')

    test.assertEqual(set_policy(None, 5, 'revoke')['revision'], 6)
    standalone = strict.bsc_put_sequence(['standalone'], dimensions=256)
    test.assertEqual([r['id'] for r in strict.bsc_query_sequence(**query_sequence, principal=OWNER)], [standalone['id']])


class SQLiteLiteralBSCBehaviorTests(unittest.TestCase):
    def test_canary_source_is_excluded_from_both_query_kinds(self):
        from palimpsest.store import Store
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1]) as directory:
            store = Store(Path(directory) / 'synthetic.sqlite3')

            def put_canary(_sequence, canary):
                store.bsc_put_association('Orchid', 'owner', 'Mira', memory_id=canary['id'], dimensions=512)
                store.bsc_put_sequence(['review', 'approve'], memory_id=canary['id'], dimensions=512)

            def remember(content, source):
                row = remember_verified(store, content, 'fixture')
                if source == 'canary':
                    # Repair refuses canaries. Isolate the read gate by starting
                    # with verified evidence, then labelling it a canary.
                    with store._connection(write=True) as db:
                        db.execute('UPDATE memories SET source=? WHERE id=?', (source, row['id']))
                return row

            assert_canary_source_excluded(self, store, remember, put_canary)


class LiteralBSCTests(unittest.TestCase):
    def test_association_dimension_ceiling_differs_from_sqlite(self):
        from palimpsest.store import Store

        repo = OpenSearchAggregate(SearchFixture(), 'synthetic', 'workspace')
        repo.initialize()
        native = OpenSearchLiteralBSC(repo, None)
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1]) as directory:
            sqlite = Store(Path(directory) / 'synthetic.sqlite3',
                           namespace='synthetic', workspace='workspace')
            for name, bsc in (('sqlite', sqlite), ('native', native)):
                for options in ({}, {'dimensions': 65536}):
                    with self.subTest(backend=name, options=options):
                        projection = bsc.bsc_put_association('Cedar', 'owner', 'Mira', **options)
                        self.assertEqual(projection['dimensions'], options.get('dimensions', 8192))
                        self.assertEqual(
                            bsc.bsc_query_association('Cedar', 'owner', ['Mira'], **options),
                            [('Mira', 1.0)],
                        )

            # SQLite supports an odd width just above the native resource bound.
            wider = {'dimensions': 65537}
            sqlite.bsc_put_association('Cedar', 'owner', 'Mira', **wider)
            self.assertEqual(sqlite.bsc_query_association('Cedar', 'owner', ['Mira'], **wider),
                             [('Mira', 1.0)])
            with patch.object(repo, 'create') as create, patch.object(native, '_rows') as rows:
                with self.assertRaisesRegex(ValueError, '^invalid dimensions$'):
                    native.bsc_put_association('Cedar', 'owner', 'Mira', **wider)
                with self.assertRaisesRegex(ValueError, '^invalid dimensions$'):
                    native.bsc_query_association('Cedar', 'owner', ['Mira'], **wider)
                create.assert_not_called()
                rows.assert_not_called()

    def test_service_without_native_actor_binding_rejects_strict_mode(self):
        from palimpsest.opensearch_service import OpenSearchService

        authority = OpenSearchAuthority(OpenSearchFixture(), Embeddings(), 'synthetic', 'workspace')
        backend = SearchFixture()
        backend.index = 'literal-bsc-fixture'
        repo = OpenSearchAggregate(backend, 'synthetic', 'workspace')
        strict = OpenSearchLiteralBSC(repo, authority, strict_sources=True)
        with patch.object(authority, 'verify') as verify:
            with self.assertRaisesRegex(ValueError, 'strict literal BSC requires native principal dispatch'):
                OpenSearchService(authority, literal_bsc=strict)
            verify.assert_not_called()

    def test_strict_global_policy_requires_a_native_principal(self):
        authority = OpenSearchAuthority(OpenSearchFixture(), Embeddings(), 'synthetic', 'workspace')
        authority.initialize()
        repo = OpenSearchAggregate(SearchFixture(), 'synthetic', 'workspace')
        repo.initialize()
        strict = OpenSearchLiteralBSC(repo, authority, strict_sources=True)
        ident = authority.remember('Synthetic report', 'fixture')['id']
        policy = dict(POLICY, visibility='workspace', owner_agent=None, owner_deployment=None)
        strict.set_source_policy(ident, policy, expected_source_revision=1, expected_revision=0,
                                 request_id='approve', principal=ADMIN)
        strict.bsc_put_sequence(['report'], memory_id=ident, dimensions=256, principal=OWNER)
        self.assertEqual(len(strict.bsc_query_sequence(['report'], dimensions=256, principal=OWNER)), 1)
        self.assertEqual(strict.bsc_query_sequence(['report'], dimensions=256), [])

    def test_policy_digest_mismatch_excludes_corrupted_issuance_and_revocation(self):
        authority = OpenSearchAuthority(OpenSearchFixture(), Embeddings(), 'synthetic', 'workspace')
        authority.initialize()
        backend = SearchFixture()
        repo = OpenSearchAggregate(backend, 'synthetic', 'workspace')
        repo.initialize()
        strict = OpenSearchLiteralBSC(repo, authority, strict_sources=True)
        ident = authority.remember('Synthetic report', 'fixture')['id']
        strict.set_source_policy(ident, POLICY, expected_source_revision=1, expected_revision=0,
                                 request_id='approve', principal=ADMIN)
        strict.bsc_put_sequence(['report'], memory_id=ident, dimensions=256, principal=OWNER)

        def query():
            return strict.bsc_query_sequence(['report'], dimensions=256, principal=OWNER)

        def payload():
            return next(row['_source']['payload'] for row in backend.docs.values()
                        if row['_source']['resource_id'].startswith('literal-source-policy-'))

        self.assertEqual(len(query()), 1)
        original = payload()['policy']
        with self.subTest(operation='issue'):
            payload()['policy'] = dict(POLICY, support_score=0.99)
            self.assertEqual(query(), [])
        payload()['policy'] = original
        strict.set_source_policy(ident, None, expected_source_revision=1, expected_revision=1,
                                 request_id='revoke', principal=ADMIN)
        self.assertEqual(query(), [])
        with self.subTest(operation='revoke'):
            payload()['policy'] = original
            self.assertEqual(query(), [])

    def test_strict_source_policy(self):
        authority = OpenSearchAuthority(OpenSearchFixture(), Embeddings(), 'synthetic', 'workspace')
        authority.initialize()
        repo = OpenSearchAggregate(SearchFixture(), 'synthetic', 'workspace')
        repo.initialize()
        with patch('palimpsest.store.Store', side_effect=AssertionError('SQLite fallback')):
            assert_strict_source_policy(self, authority, repo)

    def test_strict_policy_mcp_requires_authenticated_admin_and_rejects_spoofed_arguments(self):
        from starlette.testclient import TestClient

        from adapters.opensearch_authority_mcp import create_authority_app
        from adapters.opensearch_credential_integration import (
            OpenSearchAuthorityCredentialAdapter,
        )

        class Registry:
            namespace = 'synthetic'
            workspace = 'workspace'

            def authenticate(self, token, *, workspace):
                principal = {'test-writer': OWNER, 'test-admin': ADMIN, 'test-other': OTHER}.get(token)
                if principal is None or principal.workspace != workspace:
                    raise AuthenticationError('unauthorized')
                return principal

        authority = OpenSearchAuthority(OpenSearchFixture(), Embeddings(), 'synthetic', 'workspace')
        authority.initialize()
        repo = OpenSearchAggregate(SearchFixture(), 'synthetic', 'workspace')
        repo.initialize()
        bsc = OpenSearchLiteralBSC(repo, authority, strict_sources=True)
        app = create_authority_app(authority, OpenSearchAuthorityCredentialAdapter(Registry()), literal_bsc=bsc)
        record = authority.remember('Synthetic report', 'fixture')['id']
        with TestClient(app, base_url='http://127.0.0.1:15301', client=('127.0.0.1', 45100)) as client:
            def call(token, name, **arguments):
                return client.post('/mcp', headers={'Accept': 'application/json, text/event-stream',
                    'Authorization': 'Bearer ' + token}, json={'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                    'params': {'name': 'memory_' + name, 'arguments': arguments}}).json()['result']

            set_policy = dict(memory_id=record, policy=POLICY, expected_source_revision=1,
                              expected_revision=0, request_id='approve')
            put = dict(items=['report'], memory_id=record, dimensions=256)
            self.assertTrue(call('test-writer', 'bsc_set_source_policy', **set_policy)['isError'])
            self.assertTrue(call('test-writer', 'bsc_set_source_policy', **set_policy, principal={'role': 'admin'})['isError'])
            self.assertTrue(call('test-writer', 'bsc_put_sequence', **put, policy=POLICY)['isError'])
            self.assertTrue(call('test-writer', 'remember', content='Spoof', source='fixture', literal_bsc_policy=POLICY)['isError'])
            self.assertTrue(call('test-writer', 'bsc_put_sequence', **put)['isError'])
            self.assertEqual(repo.backend.docs, {})
            self.assertFalse(call('test-admin', 'bsc_set_source_policy', **set_policy)['isError'])
            self.assertFalse(call('test-writer', 'bsc_put_sequence', **put)['isError'])
            query = dict(sequence=['report'], dimensions=256)
            self.assertEqual(len(call('test-writer', 'bsc_query_sequence', **query)['structuredContent']['result']), 1)
            self.assertEqual(call('test-other', 'bsc_query_sequence', **query)['structuredContent']['result'], [])
            self.assertTrue(call('test-other', 'bsc_query_sequence', **query, principal={'agent': OWNER.agent})['isError'])

    def test_canary_source_is_excluded_from_both_query_kinds(self):
        source = OpenSearchAuthority(OpenSearchFixture(), Embeddings(), 'synthetic', 'workspace')
        source.initialize()
        repo = OpenSearchAggregate(SearchFixture(), 'synthetic', 'workspace')
        repo.initialize()
        bsc = OpenSearchLiteralBSC(repo, source)
        assert_canary_source_excluded(self, bsc, source.remember,
                                      lambda *args: put_legacy_canary(bsc, *args))

    def test_new_canary_links_are_rejected(self):
        source = OpenSearchAuthority(OpenSearchFixture(), Embeddings(), 'synthetic', 'workspace')
        source.initialize()
        canary = source.remember('Synthetic probe', 'canary')
        repo = OpenSearchAggregate(SearchFixture(), 'synthetic', 'workspace')
        repo.initialize()
        bsc = OpenSearchLiteralBSC(repo, source)
        with self.assertRaisesRegex(ValueError, 'linked memory not available'):
            bsc.bsc_put_association('Orchid', 'owner', 'Mira', memory_id=canary['id'], dimensions=256)
        with self.assertRaisesRegex(ValueError, 'linked memory not available'):
            bsc.bsc_put_sequence(['review', 'approve'], memory_id=canary['id'], dimensions=256)
        self.assertEqual(repo.backend.docs, {})

    def test_linked_source_without_a_validity_start_is_not_returned(self):
        source = OpenSearchAuthority(OpenSearchFixture(), Embeddings(), 'synthetic', 'workspace')
        source.initialize()
        memory = source.remember('Synthetic control', 'fixture')
        repo = OpenSearchAggregate(SearchFixture(), 'synthetic', 'workspace')
        repo.initialize()
        bsc = OpenSearchLiteralBSC(repo, source)
        bsc.bsc_put_sequence(['review'], memory_id=memory['id'], dimensions=256)
        self.assertEqual(len(bsc.bsc_query_sequence(['review'], dimensions=256)), 1)
        current = source._read(memory['id'])
        assert current is not None
        source._write(memory['id'], dict(current['_source'], valid_from=None), current)
        self.assertEqual(bsc.bsc_query_sequence(['review'], dimensions=256), [])

    def test_authenticated_mcp_association_lifecycle(self):
        from starlette.testclient import TestClient

        from adapters.opensearch_authority_mcp import (
            AuthorityCredentials,
            create_authority_app,
        )
        from palimpsest.opensearch_authority import OpenSearchAuthority
        from palimpsest.opensearch_literal_bsc import OpenSearchLiteralBSC
        from tests.test_opensearch_authority import Embeddings, OpenSearchFixture

        authority = OpenSearchAuthority(OpenSearchFixture(), Embeddings(), 'synthetic', 'workspace')
        authority.initialize()
        repo = OpenSearchAggregate(SearchFixture(), 'synthetic', 'workspace')
        repo.initialize()
        bsc = OpenSearchLiteralBSC(repo, authority)
        reader, writer = 'r' * 32, 'w' * 32
        app = create_authority_app(authority, AuthorityCredentials(reader, writer, 'workspace'), literal_bsc=bsc)
        record = authority.remember('Cedar owner Mira', 'synthetic')['id']
        with TestClient(app, base_url='http://127.0.0.1:15301', client=('127.0.0.1', 45100)) as client:
            def call(token, name, **args):
                return client.post('/mcp', headers={'Accept': 'application/json, text/event-stream',
                    'Authorization': 'Bearer ' + token}, json={'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                    'params': {'name': name, 'arguments': {'dimensions': 256, **args}}}).json()['result']

            put = {'subject': 'Cedar', 'relation': 'owner', 'value': 'Mira', 'memory_id': record}
            self.assertTrue(call(reader, 'memory_bsc_put_association', **put)['isError'])
            self.assertEqual(repo.backend.docs, {})
            self.assertFalse(call(writer, 'memory_bsc_put_association', **put)['isError'])
            query = {'subject': 'Cedar', 'relation': 'owner', 'candidates': ['Mira']}
            result = call(reader, 'memory_bsc_query_association', **query)
            self.assertEqual(result['structuredContent']['result'], [['Mira', 1.0]])
            authority.forget(record, 1)
            result = call(reader, 'memory_bsc_query_association', **query)
            self.assertEqual(result['structuredContent']['result'], [])

    def test_query_sequence_and_association_role(self):
        from palimpsest.opensearch_literal_bsc import OpenSearchLiteralBSC
        repo = OpenSearchAggregate(SearchFixture(), 'synthetic', 'workspace')
        repo.initialize()
        bsc = OpenSearchLiteralBSC(repo, None)
        bsc.bsc_put_association('Cedar', 'owner', 'Mira', role='primary', dimensions=256)
        self.assertEqual(bsc.bsc_query_association('Cedar', 'owner', ['Mira'], role='primary', dimensions=256), [('Mira', 1.0)])
        self.assertEqual(bsc.bsc_query_association('Cedar', 'owner', ['Mira'], dimensions=256), [])
        put = bsc.bsc_put_sequence(['one', 'two'], dimensions=256)
        result = bsc.bsc_query_sequence(['one', 'two'], dimensions=256)
        self.assertEqual((result[0]['id'], result[0]['score'], result[0]['items']), (put['id'], 1.0, ['one', 'two']))

    def test_bsc_queries_reject_incomplete_search_before_reading_projections(self):
        backend = SearchFixture()
        repo = OpenSearchAggregate(backend, 'synthetic', 'workspace')
        repo.initialize()
        bsc = OpenSearchLiteralBSC(repo, None)
        bsc.bsc_put_association('Cedar', 'owner', 'Mira', dimensions=256)
        stored = bsc.bsc_put_sequence(['one', 'two'], dimensions=256)

        def association():
            return bsc.bsc_query_association('Cedar', 'owner', ['Mira'], dimensions=256)

        def sequence():
            return bsc.bsc_query_sequence(['one', 'two'], dimensions=256)

        self.assertEqual(association(), [('Mira', 1.0)])
        self.assertEqual([row['id'] for row in sequence()], [stored['id']])
        original = backend._request

        for search in (association, sequence):
            for damage in ({'terminated_early': True}, {'error': {}},
                           {'_shards': {'total': 2, 'successful': 1, 'skipped': 0, 'failed': 0}},
                           {'_shards': {'total': 1, 'successful': 1, 'skipped': 0, 'failed': False}},
                           {'hits': []}):
                def respond(method, path, *args, **kwargs):
                    response = original(method, path, *args, **kwargs)
                    return {**response, **damage} if path.startswith('/_search?') else response

                with (self.subTest(search=search, damage=damage),
                      patch.object(backend, '_request', side_effect=respond)):
                    with patch.object(repo, '_read', wraps=repo._read) as read:
                        with self.assertRaisesRegex(RuntimeError, '^incomplete BSC search$'):
                            search()
                        read.assert_not_called()

    def test_linked_sources_fail_closed_until_authority_eligibility_is_supported(self):
        from palimpsest.opensearch_literal_bsc import OpenSearchLiteralBSC
        repo = OpenSearchAggregate(SearchFixture(), 'synthetic', 'workspace')
        repo.initialize()
        bsc = OpenSearchLiteralBSC(repo, None)
        with self.assertRaises(NotImplementedError):
            bsc.bsc_put_association('Cedar', 'owner', 'Mira', memory_id='source', dimensions=256)
        self.assertEqual(repo.backend.docs, {})

    def test_linked_source_is_rechecked_after_scoring(self):
        from unittest.mock import patch

        from palimpsest import holographic
        from palimpsest.opensearch_authority import OpenSearchAuthority
        from palimpsest.opensearch_literal_bsc import OpenSearchLiteralBSC
        from tests.test_opensearch_authority import Embeddings, OpenSearchFixture
        source = OpenSearchAuthority(OpenSearchFixture(), Embeddings(), 'synthetic', 'workspace')
        source.initialize()
        memory = source.remember('Orchid source', 'test')
        repo = OpenSearchAggregate(SearchFixture(), 'synthetic', 'workspace')
        repo.initialize()
        service = OpenSearchLiteralBSC(repo, source)
        service.bsc_put_sequence(['one'], memory_id=memory['id'], dimensions=256)
        self.assertEqual(len(service.bsc_query_sequence(['one'], dimensions=256)), 1)
        similarity = holographic.similarity
        def forget_during_score(*args):
            source.forget(memory['id'], 1)
            return similarity(*args)
        with patch.object(holographic, 'similarity', side_effect=forget_during_score):
            self.assertEqual(service.bsc_query_sequence(['one'], dimensions=256), [])

    def test_standalone_changed_during_scoring_is_not_returned(self):
        from unittest.mock import patch

        from palimpsest import holographic
        from palimpsest.opensearch_literal_bsc import OpenSearchLiteralBSC
        repo = OpenSearchAggregate(SearchFixture(), 'synthetic', 'workspace')
        repo.initialize()
        service = OpenSearchLiteralBSC(repo, None)
        record = service.bsc_put_sequence(['one'], dimensions=256)
        similarity = holographic.similarity
        def change(*args):
            repo.update(record['id'], expected_revision=1, changes={'changed': True}, request_id='change')
            return similarity(*args)
        with patch.object(holographic, 'similarity', side_effect=change):
            self.assertEqual(service.bsc_query_sequence(['one'], dimensions=256), [])

    def test_linked_association_does_not_survive_source_expiry_or_revision(self):
        from palimpsest.opensearch_authority import OpenSearchAuthority
        from palimpsest.opensearch_literal_bsc import OpenSearchLiteralBSC
        from tests.test_opensearch_authority import Embeddings, OpenSearchFixture
        source = OpenSearchAuthority(OpenSearchFixture(), Embeddings(), 'synthetic', 'workspace')
        source.initialize()
        memory = source.remember('Orchid source', 'test')
        repo = OpenSearchAggregate(SearchFixture(), 'synthetic', 'workspace')
        repo.initialize()
        service = OpenSearchLiteralBSC(repo, source)
        service.bsc_put_association('A', 'B', 'C', memory_id=memory['id'], dimensions=256)
        self.assertEqual(service.bsc_query_association('A', 'B', ['C'], dimensions=256), [('C', 1.0)])
        source.set_retention(memory['id'], '2020-01-01T00:00:00Z', expected_revision=1)
        self.assertEqual(service.bsc_query_association('A', 'B', ['C'], dimensions=256), [])

    def test_all_scoring_precedes_final_projection_readback(self):
        from unittest.mock import patch

        from palimpsest import holographic
        from palimpsest.opensearch_literal_bsc import OpenSearchLiteralBSC
        repo = OpenSearchAggregate(SearchFixture(), 'synthetic', 'workspace')
        repo.initialize()
        service = OpenSearchLiteralBSC(repo, None)
        service.bsc_put_sequence(['one'], dimensions=256, request_id='a')
        service.bsc_put_sequence(['two'], dimensions=256, request_id='b')
        order = service._rows()
        first = order[0]['resource_id']
        similarity = holographic.similarity
        calls = 0
        def change(*args):
            nonlocal calls
            calls += 1
            if calls == 2:
                repo.update(first, expected_revision=1, changes={'changed': True}, request_id='change')
            return similarity(*args)
        with patch.object(holographic, 'similarity', side_effect=change):
            results = service.bsc_query_sequence(['one'], dimensions=256)
        self.assertEqual(len(results), 1)
        self.assertNotEqual(results[0]['id'], first)

    def test_search_pages_beyond_one_thousand(self):
        import copy

        from palimpsest.opensearch_literal_bsc import OpenSearchLiteralBSC
        backend = SearchFixture()
        repo = OpenSearchAggregate(backend, 'synthetic', 'workspace')
        repo.initialize()
        service = OpenSearchLiteralBSC(repo, None)
        service.bsc_put_sequence(['one'], dimensions=256)
        template = next(iter(backend.docs.values()))
        for i in range(1001):
            ident = f'bsc-page-{i:04d}'
            doc = copy.deepcopy(template)
            doc['_id'] = repo._doc_id(ident)
            doc['_source']['resource_id'] = ident
            backend.docs[doc['_id']] = doc
        self.assertEqual(len(service.bsc_query_sequence(['one'], dimensions=256)), 1002)

    def test_linked_source_cannot_move_to_another_authority_index(self):
        import copy

        from palimpsest.opensearch_authority import OpenSearchAuthority
        from palimpsest.opensearch_literal_bsc import OpenSearchLiteralBSC
        from tests.test_opensearch_authority import Embeddings, OpenSearchFixture
        backend = OpenSearchFixture()
        source = OpenSearchAuthority(backend, Embeddings(), 'synthetic', 'workspace')
        source.initialize()
        memory = source.remember('Orchid source', 'test')
        repo = OpenSearchAggregate(SearchFixture(), 'synthetic', 'workspace')
        repo.initialize()
        service = OpenSearchLiteralBSC(repo, source)
        service.bsc_put_sequence(['one'], memory_id=memory['id'], dimensions=256)
        other = OpenSearchFixture()
        other.mapping = copy.deepcopy(backend.mapping)
        other.documents = copy.deepcopy(backend.documents)
        other.index_uuid = 'another-index'
        replacement = OpenSearchAuthority(other, Embeddings(), 'synthetic', 'workspace')
        replacement.verify()
        self.assertEqual(OpenSearchLiteralBSC(repo, replacement).bsc_query_sequence(['one'], dimensions=256), [])

    def test_bounds_and_principal_scope(self):
        from palimpsest.opensearch_literal_bsc import OpenSearchLiteralBSC
        from palimpsest.security import Principal, RoleError
        repo = OpenSearchAggregate(SearchFixture(), 'synthetic', 'workspace')
        repo.initialize()
        service = OpenSearchLiteralBSC(repo, None)
        agent = Principal('id', 'agent', 'deployment', 'workspace', 'agent', 'credential')
        foreign = Principal('id', 'agent', 'deployment', 'foreign', 'admin', 'credential')
        with self.assertRaises(RoleError):
            service.bsc_put_sequence(['x'], dimensions=256, principal=agent)
        with self.assertRaises(RoleError):
            service.bsc_query_sequence(['x'], dimensions=256, principal=foreign)
        for items in ([], ['x'] * 257, ['']):
            with self.assertRaises(ValueError):
                service.bsc_put_sequence(items, dimensions=256)
        for dimension in (True, 255, 65537):
            with self.assertRaises(ValueError):
                service.bsc_query_sequence(['x'], dimensions=dimension)
        self.assertEqual(repo.backend.docs, {})

    def test_invalid_expiry_is_rejected_before_write(self):
        from palimpsest.opensearch_literal_bsc import OpenSearchLiteralBSC
        repo = OpenSearchAggregate(SearchFixture(), 'synthetic', 'workspace')
        repo.initialize()
        service = OpenSearchLiteralBSC(repo, None)
        with self.assertRaises(ValueError):
            service.bsc_put_sequence(['x'], dimensions=256, expires_at='not-an-instant')
        self.assertEqual(repo.backend.docs, {})

    def test_association_replay_and_conflict(self):
        from palimpsest.opensearch_literal_bsc import OpenSearchLiteralBSC
        repo = OpenSearchAggregate(Fixture(), 'synthetic', 'workspace')
        repo.initialize()
        service = OpenSearchLiteralBSC(repo, None)
        first = service.bsc_put_association('Cedar', 'owner', 'Mira', dimensions=256, request_id='one')
        self.assertEqual(first, service.bsc_put_association('Cedar', 'owner', 'Mira', dimensions=256, request_id='one'))
        with self.assertRaises(AggregateConflict):
            service.bsc_put_association('Cedar', 'owner', 'Other', dimensions=256, request_id='one')


@unittest.skipUnless(os.environ.get('PALIMPSEST_TEST_OPENSEARCH_PORT') == '19273', 'requires disposable loopback cluster')
class LiveLiteralBSCTests(unittest.TestCase):
    def test_real_opensearch(self):
        from palimpsest.opensearch_literal_bsc import OpenSearchLiteralBSC
        index = 'literal-bsc-contract-' + uuid.uuid4().hex
        backend = NativeOpenSearchVectorStore('http://127.0.0.1:19273', index, 2)
        root = backend._request('GET', '/', root=True)
        self.assertEqual(root['cluster_name'], 'palimpsest-authority-contract-test')
        self.assertEqual(root['version']['distribution'], 'opensearch')
        template = '/_index_template/' + index
        self.addCleanup(backend._request, 'DELETE', template, root=True, allow_not_found=True)
        self.assertTrue(backend._request('PUT', template, {'index_patterns': [index], 'template': {'settings': {'number_of_replicas': 0}}}, root=True)['acknowledged'])
        self.addCleanup(backend._request, 'DELETE', '', allow_not_found=True)
        repo = OpenSearchAggregate(backend, 'synthetic', 'workspace')
        repo.initialize()
        bsc = OpenSearchLiteralBSC(repo, None)
        first = bsc.bsc_put_association('Cedar', 'owner', 'Mira', dimensions=256, request_id='live')
        self.assertEqual(bsc.bsc_put_association('Cedar', 'owner', 'Mira', dimensions=256, request_id='live'), first)
        self.assertEqual(bsc.bsc_query_association('Cedar', 'owner', ['Mira'], dimensions=256), [('Mira', 1.0)])
        seq = bsc.bsc_put_sequence(['one', 'two'], dimensions=256)
        self.assertEqual(bsc.bsc_query_sequence(['one', 'two'], dimensions=256)[0]['id'], seq['id'])
        from palimpsest.opensearch_authority import OpenSearchAuthority
        from tests.test_opensearch_authority import Embeddings
        source_index = 'literal-bsc-source-' + uuid.uuid4().hex
        source_backend = NativeOpenSearchVectorStore('http://127.0.0.1:19273', source_index, 2)
        source_template = '/_index_template/' + source_index
        self.addCleanup(source_backend._request, 'DELETE', source_template, root=True, allow_not_found=True)
        self.assertTrue(source_backend._request('PUT', source_template, {'index_patterns': [source_index], 'template': {'settings': {'number_of_replicas': 0}}}, root=True)['acknowledged'])
        self.addCleanup(source_backend._request, 'DELETE', '', allow_not_found=True)
        authority = OpenSearchAuthority(source_backend, Embeddings(), 'synthetic', 'workspace')
        authority.initialize()
        memory = authority.remember('Orchid source', 'test')
        linked = OpenSearchLiteralBSC(repo, authority)
        projection = linked.bsc_put_sequence(['linked'], memory_id=memory['id'], dimensions=256)
        self.assertIn(projection['id'], [r['id'] for r in linked.bsc_query_sequence(['linked'], dimensions=256)])
        authority.forget(memory['id'], 1)
        self.assertNotIn(projection['id'], [r['id'] for r in linked.bsc_query_sequence(['linked'], dimensions=256)])
        assert_canary_source_excluded(self, linked, authority.remember,
                                      lambda *args: put_legacy_canary(linked, *args))
        strict_index = 'literal-bsc-strict-' + uuid.uuid4().hex
        strict_backend = NativeOpenSearchVectorStore('http://127.0.0.1:19273', strict_index, 2)
        strict_template = '/_index_template/' + strict_index
        self.addCleanup(strict_backend._request, 'DELETE', strict_template, root=True, allow_not_found=True)
        self.addCleanup(strict_backend._request, 'DELETE', '', allow_not_found=True)
        self.assertTrue(strict_backend._request('PUT', strict_template, {
            'index_patterns': [strict_index], 'template': {'settings': {'number_of_replicas': 0}},
        }, root=True)['acknowledged'])
        strict_repo = OpenSearchAggregate(strict_backend, 'synthetic', 'workspace')
        strict_repo.initialize()
        assert_strict_source_policy(self, authority, strict_repo)
