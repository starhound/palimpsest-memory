"""Opt-in transfer between the disposable contract and restore clusters.

Set PALIMPSEST_TEST_OPENSEARCH_CROSS_CLUSTER=1, PORT=19273 (CI) or
19274 (local rehearsal), and RESTORE_HOST=127.0.0.2 (both prefixed
PALIMPSEST_TEST_OPENSEARCH_). Set
PALIMPSEST_TEST_OPENSEARCH_REPOSITORY to the exact private path.repo on
both nodes. The launcher owns removal of that disposable filesystem root
once both processes have stopped.

Run CrossClusterSnapshotTests in this module to exercise real teardown:
verify destination indices and the read-only repository absent, then read
back the verified source snapshot before deleting it. A missing, changed,
or unreadable verified snapshot must stop teardown before any source
resource is deleted. Replacement is injected only in the offline fixture
suite, not against the live nodes. This read-before-delete check is not
atomic and does not establish product restore parity or multi-index atomicity.
"""
import hashlib
import json
import os
import unittest
from contextlib import ExitStack, contextmanager
from copy import deepcopy
from unittest.mock import patch

from starlette.testclient import TestClient

from adapters.opensearch_authority_mcp import AuthorityCredentials, create_authority_app
from adapters.opensearch_credential_integration import (
    OpenSearchAuthorityCredentialAdapter,
)
from palimpsest.opensearch_authority import OpenSearchAuthority, WriteConflict
from palimpsest.opensearch_credentials import OpenSearchCredentialRegistry
from palimpsest.opensearch_provenance import OpenSearchProvenanceService
from palimpsest.opensearch_revision import correction_history, select_correction_edge
from tests.opensearch_cross_cluster_fixture import CrossClusterFixture
from tests.test_opensearch_authority import Embeddings, OpenSearchFixture


@contextmanager
def _replay_read_only(case, authority, registry):
    # Permit only reads, including the registry's POST search. Track
    # attempts separately in case the MCP layer catches an exception.
    forbidden = []

    def read_only(request):
        def checked(method, path, *args, **kwargs):
            if method != 'GET' and (method, path) != ('POST', '/_search?allow_partial_search_results=false'):
                forbidden.append((method, path))
                raise AssertionError('unexpected backend mutation')
            return request(method, path, *args, **kwargs)
        return checked

    with ExitStack() as stack:
        for backend in (authority.backend, registry.backend):
            stack.enter_context(patch.object(backend, '_request', side_effect=read_only(backend._request)))
        embed = stack.enter_context(patch.object(authority.embedder, 'embed',
                                                 side_effect=AssertionError('replay embedded content')))
        yield
        embed.assert_not_called()
    case.assertEqual(forbidden, [])


@contextmanager
def _authenticated_mcp(authority, registry):
    app = create_authority_app(authority, OpenSearchAuthorityCredentialAdapter(registry))
    with TestClient(app, base_url='http://127.0.0.1:15301', client=('127.0.0.1', 12345)) as client:
        def call(tool, arguments, token, **scope_headers):
            headers = {'Accept': 'application/json, text/event-stream', **scope_headers}
            if token is not None:
                headers['Authorization'] = 'Bearer ' + token
            return client.post('/mcp', headers=headers, json={
                'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                'params': {'name': tool, 'arguments': arguments},
            })
        yield call


def _exercise_authenticated_recovery(case, source, registry, restored, restored_registry, snapshot, restore):
    def result(response, *, error=None) -> dict:
        case.assertEqual(response.status_code, 200)
        reply = response.json()['result']
        case.assertIs(reply['isError'], error is not None, reply)
        if error is not None:
            block, = reply['content']
            case.assertEqual(block['type'], 'text')
            case.assertTrue(block['text'].endswith(error), reply)
            case.assertNotIn('structuredContent', reply)
            return {}
        if 'structuredContent' in reply:
            return reply['structuredContent']
        # Legacy dict-returning tools may expose their JSON as MCP text.
        block, = reply['content']
        case.assertEqual(block['type'], 'text')
        return json.loads(block['text'])

    def deny(response, status, error):
        case.assertEqual(response.status_code, status)
        case.assertEqual(response.json(), {'error': error})

    workspace = source.workspace
    admin = registry.provision('fixture-admin', 'test', workspace, 'admin')
    writer = registry.provision('fixture-writer', 'test', workspace, 'read-write')
    other = registry.provision('fixture-other-writer', 'test', workspace, 'read-write')
    reader = registry.provision('fixture-reader', 'test', workspace, 'agent')
    admin_principal = registry.authenticate(admin['token'], workspace=workspace)
    rotated = registry.rotate(writer['credential_id'], actor=admin_principal)
    seed = {'content': 'Copper Orchid policy', 'source': 'fixture:initial',
            'request_id': 'authenticated-restore-remember', 't_valid': '2024-01-01T00:00:00Z'}
    case.assertNotEqual(rotated['credential_id'], writer['credential_id'])

    with _authenticated_mcp(source, registry) as call:
        with _replay_read_only(case, source, registry):
            deny(call('memory_remember', seed, writer['token']), 401, 'unauthorized')
        original = result(call('memory_remember', seed, rotated['token']))
        case.assertEqual(original['revision'], 1)
        ident = original['id']
        args = {'id': ident, 'expected_revision': 1, 'request_id': 'authenticated-restore-correction',
                'content': 'Steel Otter policy', 'source': 'fixture:correction', 't_valid': '2024-02-01T00:00:00Z'}
        history_args = {'id': ident}
        acknowledged = result(call('memory_correct', args, rotated['token']))
        case.assertEqual((acknowledged['id'], acknowledged['revision'], acknowledged['content']),
                         (ident, 2, args['content']))
        history = result(call('memory_correction_history', history_args, reader['token']))
        case.assertEqual(history['event_count'], 1)
        event, = history['events']
        case.assertEqual((event['actor'], event['request_id'], event['old_fact_id'], event['new_fact_id'],
                          event['old_source'], event['source_ref']),
                         (writer['principal_id'], args['request_id'], ident, ident, seed['source'], args['source']))

        # Recover a different credential of the committing principal, not
        # merely the same bearer. Both indexes are quiescent at snapshot time.
        replacement = registry.rotate(rotated['credential_id'], actor=admin_principal)
        snapshot()
        conflict = 'memory revision conflict; inspect before retrying'
        unavailable = 'memory unavailable or invalid arguments'
        superseding = {'id': ident, 'expected_revision': 2, 'request_id': 'authenticated-restore-superseding',
                       'content': 'Silver Heron policy', 'source': 'fixture:superseding',
                       't_valid': '2024-03-01T00:00:00Z'}
        current = result(call('memory_correct', superseding, replacement['token']))
        case.assertEqual((current['id'], current['revision'], current['content']),
                         (ident, 3, superseding['content']))
        with _replay_read_only(case, source, registry):
            result(call('memory_correct', args, replacement['token']), error=conflict)

        forgotten = result(call('memory_forget', {'id': ident, 'expected_revision': 3}, admin['token']))
        case.assertEqual((forgotten['id'], forgotten['revision'], forgotten['status']), (ident, 4, 'deleted'))
        with _replay_read_only(case, source, registry):
            result(call('memory_correct', args, replacement['token']), error=unavailable)
            result(call('memory_inspect', history_args, reader['token']), error=unavailable)
        registry.revoke(replacement['credential_id'], actor=admin_principal)
        restore()

        with _replay_read_only(case, restored, restored_registry), _authenticated_mcp(
                restored, restored_registry) as target_call:
            for token in (None, writer['token'], rotated['token']):
                deny(target_call('memory_correct', args, token), 401, 'unauthorized')
            for header in ('x-palimpsest-namespace', 'x-palimpsest-workspace'):
                deny(target_call('memory_correct', args, replacement['token'], **{header: 'foreign'}),
                     403, 'scope is server-controlled')
            result(target_call('memory_correct', args, reader['token']), error='write credential required')
            result(target_call('memory_correct', args, other['token']), error=conflict)
            result(target_call('memory_correct', {**args, 'content': 'Changed synthetic policy'},
                               replacement['token']), error=conflict)
            case.assertEqual(result(target_call('memory_correct', args, replacement['token'])), acknowledged)
            case.assertEqual(result(target_call('memory_correction_history', history_args, reader['token'])), history)

        # Restoring the old credential state must not revive the source token.
        with _replay_read_only(case, source, registry):
            deny(call('memory_correct', args, replacement['token']), 401, 'unauthorized')


def _assert_nested_revision_hit(case, response, index, ident, revision):
    case.assertIs(response['timed_out'], False)
    shards = response['_shards']
    for counter in ('total', 'successful', 'skipped', 'failed'):
        case.assertIs(type(shards[counter]), int, counter)
    case.assertGreater(shards['total'], 0)
    case.assertEqual(shards['successful'], shards['total'])
    case.assertEqual(shards['skipped'], 0)
    case.assertEqual(shards['failed'], 0)

    parents = response['hits']['hits']
    case.assertEqual(len(parents), 1)
    parent = parents[0]
    children = parent['inner_hits']['matched_revision']['hits']['hits']
    case.assertEqual(len(children), 1)
    child = children[0]
    for hit in (parent, child):
        case.assertEqual((hit['_index'], hit['_id']), (index, ident))
    case.assertEqual(child['_nested']['field'], 'temporal_history')
    revisions = child['fields']['temporal_history.revision']
    case.assertEqual(revisions, [revision])
    case.assertIs(type(revisions[0]), int)
    # Lucene cosine scores identical vectors as 1.0 and orthogonal vectors as 0.5.
    score = child['_score']
    case.assertIn(type(score), (int, float))
    case.assertAlmostEqual(score, 1.0, places=6)


class NestedRevisionResponseTests(unittest.TestCase):
    def test_rejects_same_parent_with_wrong_child_or_score_and_incomplete_shards(self):
        shards = {'total': 1, 'successful': 1, 'skipped': 0, 'failed': 0}
        child = {'_index': 'restored', '_id': 'record', '_nested': {'field': 'temporal_history', 'offset': 1},
                 '_score': 1.0, 'fields': {'temporal_history.revision': [2]}}
        parent = {'_index': 'restored', '_id': 'record',
                  'inner_hits': {'matched_revision': {'hits': {'hits': [child]}}}}
        response = {'timed_out': False, '_shards': shards, 'hits': {'hits': [parent]}}
        _assert_nested_revision_hit(self, response, 'restored', 'record', 2)

        for target, key, value in (
            (child, 'fields', {'temporal_history.revision': [1]}),
            (child, 'fields', {'temporal_history.revision': [3]}),
            (child, '_score', 0.5),
            (response, 'timed_out', True),
            (shards, 'total', 2),
            (shards, 'total', 1.0),
            (shards, 'successful', True),
            (shards, 'skipped', 1),
            (shards, 'failed', False),
            (shards, 'failed', 1),
        ):
            with self.subTest(key=key, value=value), patch.dict(target, {key: value}):
                with self.assertRaises(AssertionError):
                    _assert_nested_revision_hit(self, response, 'restored', 'record', 2)


class AuthenticatedRecoveryProtocolTests(unittest.TestCase):
    def test_mcp_replays_snapshot_receipt_only_for_bound_principal(self):
        class RegistryBackend(OpenSearchFixture):
            def _request(self, method, path, body=None, **kwargs):
                if method != 'POST' or path.split('?')[0] != '/_search':
                    return super()._request(method, path, body, **kwargs)
                assert body is not None
                filters = body['query']['bool']['filter']
                hits = [deepcopy(hit) for _, hit in sorted(self.documents.items()) if all(
                    hit['_source'].get(key) == value for clause in filters for key, value in clause['term'].items())]
                if '_source' in body:
                    for hit in hits:
                        hit['_source'] = {key: hit['_source'][key] for key in body['_source']}
                return {'timed_out': False, '_shards': {'total': 1, 'successful': 1, 'skipped': 0, 'failed': 0},
                        'hits': {'hits': hits, 'total': {'value': len(hits), 'relation': 'eq'}}}

        scope = ('cross-cluster-credential-test', 'synthetic')
        source = OpenSearchAuthority(OpenSearchFixture(), Embeddings(), *scope)
        registry = OpenSearchCredentialRegistry(RegistryBackend(), *scope)
        restored = OpenSearchAuthority(OpenSearchFixture(), Embeddings(), *scope)
        restored_registry = OpenSearchCredentialRegistry(RegistryBackend(), *scope)
        pairs = ((source.backend, restored.backend), (registry.backend, restored_registry.backend))
        snapshots = []

        def snapshot():
            snapshots.extend(deepcopy((backend.mapping, backend.documents)) for backend, _ in pairs)

        def restore():
            for (_, target), (mapping, docs) in zip(pairs, snapshots, strict=True):
                target.mapping, target.documents = deepcopy((mapping, docs))

        with patch('sqlite3.connect', side_effect=AssertionError('no SQLite')) as sqlite:
            source.initialize()
            registry.initialize()
            _exercise_authenticated_recovery(self, source, registry, restored, restored_registry, snapshot, restore)
            sqlite.assert_not_called()
        for (backend, target), (_, docs) in zip(pairs, snapshots, strict=True):
            self.assertNotEqual(backend.documents, docs)
            self.assertEqual(target.documents, docs)


@unittest.skipUnless(os.environ.get('PALIMPSEST_TEST_OPENSEARCH_CROSS_CLUSTER') == '1',
                     'requires explicit opt-in to disposable cross-cluster restore')
class CrossClusterSnapshotTests(unittest.TestCase):
    def test_restored_registry_authorizes_exact_correction_replay(self):
        # Use the fixture's second index slot for the credential registry. Its
        # '-evidence' suffix is just a fixture name; no evidence service is used.
        fixture = CrossClusterFixture(self, os.environ.get('PALIMPSEST_TEST_OPENSEARCH_PORT'),
                                      os.environ.get('PALIMPSEST_TEST_OPENSEARCH_RESTORE_HOST'),
                                      os.environ.get('PALIMPSEST_TEST_OPENSEARCH_REPOSITORY', ''),
                                      with_evidence=True)
        scope = ('cross-cluster-credential-test', 'synthetic')
        source = OpenSearchAuthority(fixture.source.source, Embeddings(), *scope)
        registry = OpenSearchCredentialRegistry(fixture.evidence_source, *scope)
        restored = OpenSearchAuthority(fixture.target.source, Embeddings(), *scope)
        restored_registry = OpenSearchCredentialRegistry(fixture.evidence_destination, *scope)
        pairs = ((fixture.source, (source.backend, registry.backend)),
                 (fixture.target, (restored.backend, restored_registry.backend)))
        before, divergent = [], []

        def rows(pair):
            node, backends = pair
            return [node.documents(backend) for backend in backends]

        def identities(pair):
            node, backends = pair
            node.assert_cluster()
            uuids = []
            for backend in backends:
                settings = node.index_settings(backend)
                self.assertEqual(settings['number_of_replicas'], '0')
                self.assertIsInstance(settings['uuid'], str)
                self.assertNotIn(settings['uuid'].strip(), ('', '_na_'))
                uuids.append(settings['uuid'])
            self.assertEqual(len(set(uuids)), len(backends))
            return tuple(uuids)

        def snapshot():
            before.extend(rows(pairs[0]))
            self.assertEqual([len(docs) for docs in before], [1, 4])
            fixture.snapshot()

        def restore():
            divergent.extend(rows(pairs[0]))
            for saved, changed in zip(before, divergent, strict=True):
                self.assertNotEqual(saved, changed)
            fixture.restore()
            self.assertNotEqual(fixture.source.cluster_uuid, fixture.target.cluster_uuid)
            self.assertEqual(identities(pairs[0]), source_uuids)
            self.assertTrue(set(identities(pairs[1])).isdisjoint(source_uuids))
            self.assertEqual(rows(pairs[1]), before)

        with patch('sqlite3.connect', side_effect=AssertionError('no SQLite')) as sqlite:
            fixture.initialize(source)
            fixture.initialize(registry)
            source_uuids = identities(pairs[0])
            _exercise_authenticated_recovery(self, source, registry, restored, restored_registry, snapshot, restore)
            sqlite.assert_not_called()
        self.assertEqual(rows(pairs[1]), before)
        self.assertEqual(rows(pairs[0]), divergent)

    def test_readonly_target_restores_exact_point_in_time_rows(self):
        fixture = CrossClusterFixture(self, os.environ.get('PALIMPSEST_TEST_OPENSEARCH_PORT'),
                                      os.environ.get('PALIMPSEST_TEST_OPENSEARCH_RESTORE_HOST'),
                                      os.environ.get('PALIMPSEST_TEST_OPENSEARCH_REPOSITORY', ''))
        namespace, workspace = 'cross-cluster-test', 'synthetic'
        source = OpenSearchAuthority(fixture.source.source, Embeddings(), namespace, workspace)
        fixture.initialize(source)
        start = '2024-01-01T00:00:00Z'
        first_edit = '2024-02-01T00:00:00Z'
        second_edit = '2024-03-01T00:00:00Z'
        original = source.remember('Copper Orchid charter', 'fixture:cross-cluster', t_valid=start)
        ident = original['id']
        middle = source.correct(ident, 'Steel Otter archive', 'fixture:first-edit', 1,
                                t_valid=first_edit, actor='fixture-writer', request_id='first-edit')
        retry = dict(ident=ident, content='Golden Orchid charter', source='fixture:second-edit',
                     expected_revision=2, t_valid=second_edit, actor='fixture-writer', request_id='second-edit')
        acknowledged = source.correct(**retry)
        self.assertEqual([row['revision'] for row in (original, middle, acknowledged)], [1, 2, 3])

        forgotten = source.remember('Forgotten Orchid ledger', 'fixture:forgotten', t_valid=start)['id']
        source.forget(forgotten, 1)
        expired = source.remember('Expired Orchid ledger', 'fixture:expired', t_valid=start)['id']
        expiry = source.set_retention(expired, first_edit, expected_revision=1)

        expected_row = source.inspect(ident)
        self.assertEqual([row['revision'] for row in expected_row['history']], [1, 2])
        expected_history = correction_history(source, ident)
        self.assertEqual(expected_history['event_count'], 2)
        self.assertEqual([event['request_id'] for event in expected_history['events']], ['first-edit', 'second-edit'])
        first_event, second_event = (event['event_id'] for event in expected_history['events'])
        self.assertNotEqual(first_event, second_event)

        def assert_correction_edges(authority):
            # Use the original event IDs even after restore, and check both a
            # historical-to-historical edge and a historical-to-tip edge.
            for event_id, before, after in ((first_event, 1, 2), (second_event, 2, 3)):
                with self.subTest(index=authority.backend.index, event_id=event_id):
                    self.assertEqual(select_correction_edge(authority, ident, event_id), {
                        'contract_version': 'correction-edge-v1', 'event_id': event_id,
                        'before': {'id': ident, 'revision': before},
                        'after': {'id': ident, 'revision': after},
                    })

        assert_correction_edges(source)
        expected = fixture.source.documents(source.backend)
        self.assertEqual(set(expected), {ident, forgotten, expired})
        for row in expected.values():
            self.assertEqual((row['namespace'], row['workspace']), (namespace, workspace))
        self.assertEqual(expected[forgotten]['state'], 'forgotten')
        self.assertNotIn('content', expected[forgotten])
        self.assertEqual(expected[expired]['expires_at'], expiry['expires_at'])

        fixture.snapshot()
        later = source.remember('Cobalt Orchid after snapshot', 'fixture:after-snapshot')
        divergent = fixture.source.documents(source.backend)
        self.assertEqual(set(divergent), set(expected) | {later['id']})
        self.assertEqual({key: divergent[key] for key in expected}, expected)

        fixture.restore()
        restored = OpenSearchAuthority(fixture.target.source, Embeddings(), namespace, workspace)
        restored.verify()  # Read-only verification; never initialize the destination.
        settings = fixture.target.index_settings(restored.backend)
        self.assertEqual(settings['number_of_replicas'], '0')
        self.assertNotEqual(settings['uuid'], fixture.source.index_settings(source.backend)['uuid'])
        self.assertEqual(restored.inspect(ident), expected_row)
        self.assertEqual(correction_history(restored, ident), expected_history)
        assert_correction_edges(restored)
        self.assertEqual(restored.browse()['results'], [acknowledged])
        # Isolate candidate discovery from temporal reranking: neither the
        # tip vector nor lexical matching can satisfy this nested-only query.
        # Reverse the probe for a same-parent negative control: the Orchid
        # vector must select revision 1, not revision 2 or the Orchid tip.
        for query, revision in (('Steel Otter archive', 2), ('Copper Orchid charter', 1)):
            with self.subTest(nested_query=query):
                nested_hits = restored.backend._request('POST', '/_search?allow_partial_search_results=false', {
                    'size': 3, '_source': False, 'query': {'nested': {
                        'path': 'temporal_history', 'query': {'knn': {'temporal_history.vector': {
                            'vector': restored._vector(query), 'k': 3,
                            'filter': {'bool': {'filter': restored._active_filters()}},
                        }}},
                        'inner_hits': {'name': 'matched_revision', '_source': False,
                                       'fields': ['temporal_history.revision']},
                    }},
                })
                _assert_nested_revision_hit(self, nested_hits, restored.backend.index, ident, revision)
        for when, query, revision in (
            (start, 'Copper Orchid charter', original),
            (first_edit, 'Steel Otter archive', middle),
            (second_edit, 'Golden Orchid charter', acknowledged),
        ):
            with self.subTest(as_of=when):
                # The middle revision has a different vector from the tip and
                # no matching terms in the tip, so lexical recall cannot find it.
                self.assertEqual(restored.search(query, as_of=when), [{
                    **revision, 'embedding_score': 1.0, 'score': 1.0,
                    'retrieval_method': 'opensearch-temporal-revision-vector-v1',
                }])
        self.assertEqual(restored.search('Steel Otter archive', overlap_start=first_edit,
                                         overlap_end=second_edit),
                         restored.search('Steel Otter archive', as_of=first_edit))
        self.assertEqual(restored.search('Steel Otter archive', as_of=second_edit), [])
        for unavailable, query in ((forgotten, 'Forgotten Orchid ledger'), (expired, 'Expired Orchid ledger')):
            with self.subTest(query=query):
                with self.assertRaisesRegex(ValueError, 'memory not available'):
                    restored.inspect(unavailable)
                self.assertEqual(restored.search(query, as_of=start), [])

        # The repository stays read-only on the destination. An exact replay
        # must return the acknowledged result without modifying the restored index.
        self.assertEqual(restored.correct(**retry), acknowledged)
        with self.assertRaises(WriteConflict):
            restored.correct(**{**retry, 'content': 'Changed synthetic payload'})
        self.assertEqual(correction_history(restored, ident), expected_history)
        for scope in (('foreign', workspace), (namespace, 'foreign')):
            with self.subTest(scope=scope):
                foreign = OpenSearchAuthority(restored.backend, Embeddings(), *scope)
                with self.assertRaisesRegex(ValueError, 'schema, model or scope does not match'):
                    foreign.inspect(ident)
        self.assertEqual(fixture.target.documents(restored.backend), expected)
        self.assertEqual(fixture.source.documents(source.backend), divergent)

    def test_restored_cross_cluster_evidence_preserves_current_reference(self):
        fixture = CrossClusterFixture(self, os.environ.get('PALIMPSEST_TEST_OPENSEARCH_PORT'),
                                      os.environ.get('PALIMPSEST_TEST_OPENSEARCH_RESTORE_HOST'),
                                      os.environ.get('PALIMPSEST_TEST_OPENSEARCH_REPOSITORY', ''),
                                      with_evidence=True)
        guard = patch('sqlite3.connect', side_effect=AssertionError('no SQLite'))
        guard.start()
        self.addCleanup(guard.stop)
        namespace, workspace = 'cross-cluster-evidence-test', 'synthetic'
        source = OpenSearchAuthority(fixture.source.source, Embeddings(), namespace, workspace)
        evidence = OpenSearchProvenanceService(fixture.evidence_source, namespace, workspace)
        fixture.initialize(source)
        fixture.initialize(evidence)

        content = 'Copper Orchid recovery charter'
        locator = 'fixture://cross-cluster-evidence'
        digest = hashlib.sha256(content.encode()).hexdigest()
        ident = source.remember(content, 'fixture:original', t_valid='2024-01-01T00:00:00Z')['id']

        def append(evidence_id, version):
            evidence.append(evidence_id, content='Synthetic evidence: ' + evidence_id,
                            source=locator, source_id=ident, request_id=evidence_id,
                            provenance={'source_hash': digest, 'source_version': version})

        append('old-revision', '1')
        # Keep the hash unchanged so a hash-only match would admit old evidence.
        self.assertEqual(source.correct(ident, content, 'fixture:corrected', 1,
                                       t_valid='2024-02-01T00:00:00Z')['revision'], 2)
        append('current', '2')
        append('marked-stale', '2')
        self.assertIs(evidence.stale_revalidate('marked-stale', source_hash='0' * 64,
                                               request_id='mark-stale')['eligible'], False)
        source_backends = (source.backend, evidence.backend)
        target_backends = (fixture.target.source, fixture.evidence_destination)

        def documents(node, backends):
            return tuple(node.documents(backend) for backend in backends)

        def index_uuids(node, backends):
            uuids = set()
            for backend in backends:
                settings = node.index_settings(backend)
                self.assertEqual(settings['number_of_replicas'], '0')
                self.assertIsInstance(settings['uuid'], str)
                self.assertNotIn(settings['uuid'].strip(), ('', '_na_'))
                uuids.add(settings['uuid'])
            self.assertEqual(len(uuids), len(backends))
            return uuids

        source_uuids = index_uuids(fixture.source, source_backends)
        expected = documents(fixture.source, source_backends)
        self.assertEqual(set(expected[0]), {ident})
        self.assertEqual(len(expected[1]), 3)
        for index in expected:
            for row in index.values():
                self.assertEqual((row['namespace'], row['workspace']), (namespace, workspace))

        # Both inputs are quiescent during the snapshot; no cross-index atomicity is assumed.
        fixture.snapshot()
        forgotten = source.forget(ident, 2)
        self.assertEqual((forgotten['revision'], forgotten['status']), (3, 'deleted'))
        closed = evidence.close('current', request_id='close-after-snapshot')
        self.assertEqual((closed['revision'], closed['status']), (2, 'closed'))
        divergent = documents(fixture.source, source_backends)
        for before, after in zip(expected, divergent, strict=True):
            self.assertNotEqual(before, after)

        fixture.restore()
        for node in (fixture.source, fixture.target):
            node.assert_cluster()
        self.assertNotEqual(fixture.source.cluster_uuid, fixture.target.cluster_uuid)
        self.assertEqual(index_uuids(fixture.source, source_backends), source_uuids)
        self.assertTrue(source_uuids.isdisjoint(index_uuids(fixture.target, target_backends)))
        restored = OpenSearchAuthority(target_backends[0], Embeddings(), namespace, workspace)
        restored_evidence = OpenSearchProvenanceService(target_backends[1], namespace, workspace)
        restored.verify()  # Never initialize or repair either destination.
        self.assertEqual(restored_evidence.verify(), {
            'valid': True, 'count': 3, 'invalid_ids': [], 'content_included': False,
        })
        for authority_backend, evidence_backend in (source_backends, target_backends):
            for scope in (('foreign', workspace), (namespace, 'foreign')):
                with self.subTest(index=authority_backend.index, scope=scope):
                    with self.assertRaisesRegex(ValueError, 'schema, model or scope does not match'):
                        OpenSearchAuthority(authority_backend, Embeddings(), *scope).verify()
                    with self.assertRaisesRegex(ValueError, 'schema, scope or settings do not match'):
                        OpenSearchProvenanceService(evidence_backend, *scope).verify()
        self.assertEqual(documents(fixture.target, target_backends), expected)

        reader, writer = 'synthetic-reader-' * 3, 'synthetic-writer-' * 3
        app = create_authority_app(restored, AuthorityCredentials(reader, writer, workspace),
                                   provenance_service=restored_evidence)
        current_ref = {'id': 'current', 'source_id': ident, 'source_hash': digest, 'source_version': '2'}
        with TestClient(app, base_url='http://127.0.0.1:15301', client=('127.0.0.1', 12345)) as client:
            def call(tool, arguments, token, *, include_evidence=False):
                response = client.post('/mcp', headers={
                    'Accept': 'application/json, text/event-stream', 'Authorization': 'Bearer ' + token,
                }, json={'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                         'params': {'name': tool, 'arguments': arguments}})
                self.assertEqual(response.status_code, 200)
                if not include_evidence:
                    self.assertNotIn('Synthetic evidence:', response.text)
                    self.assertNotIn(locator, response.text)
                return response.json()['result']

            def graph(revision):
                reply = call('memory_search_hybrid', {'query': 'Copper Orchid', 'limit': 1}, reader)
                self.assertIs(reply['isError'], False)
                recall = reply.get('structuredContent') or json.loads(reply['content'][0]['text'])
                self.assertEqual([(row['id'], row['revision']) for row in recall['results']], [(ident, revision)])
                graph = recall['source_provenance']
                self.assertIs(graph['truncated'], False)
                self.assertNotIn(content, json.dumps(graph))
                return graph['edges']

            self.assertEqual(graph(2), [{'relation': 'evidence_for',
                'record': {'id': ident, 'revision': 2, 'content_sha256': digest},
                'evidence': {'id': 'current', 'revision': 1, 'stale_status': 'current', 'review_status': 'unreviewed'},
            }])
            reply = call('memory_evidence_read', current_ref, writer, include_evidence=True)
            self.assertIs(reply['isError'], False)
            read = reply.get('structuredContent') or json.loads(reply['content'][0]['text'])
            self.assertEqual((read['id'], read['source_id'], read['content'], read['source']),
                             ('current', ident, 'Synthetic evidence: current', locator))
            self.assertEqual((read['revision'], read['provenance']['source_hash'],
                              read['provenance']['source_version']), (1, digest, '2'))
            for ref in ({**current_ref, 'id': 'old-revision', 'source_version': '1'},
                        {**current_ref, 'id': 'old-revision'}, {**current_ref, 'id': 'marked-stale'}):
                with self.subTest(ref=ref):
                    self.assertIs(call('memory_evidence_read', ref, writer)['isError'], True)
            self.assertEqual(documents(fixture.target, target_backends), expected)

            # Advance only the restored authority, again leaving the digest unchanged.
            advanced = restored.correct(ident, content, 'fixture:restored-edit', 2,
                                        t_valid='2024-03-01T00:00:00Z')
            self.assertEqual(advanced['revision'], 3)
            self.assertEqual(graph(3), [])
            self.assertIs(call('memory_evidence_read', current_ref, writer)['isError'], True)
            self.assertIs(call('memory_evidence_read', {**current_ref, 'source_version': '3'}, writer)['isError'], True)

        self.assertEqual(fixture.target.documents(restored_evidence.backend), expected[1])
        self.assertEqual(documents(fixture.source, source_backends), divergent)
