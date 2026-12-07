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
from unittest.mock import patch

from starlette.testclient import TestClient

from adapters.opensearch_authority_mcp import AuthorityCredentials, create_authority_app
from palimpsest.opensearch_authority import OpenSearchAuthority, WriteConflict
from palimpsest.opensearch_provenance import OpenSearchProvenanceService
from palimpsest.opensearch_revision import correction_history
from tests.opensearch_cross_cluster_fixture import CrossClusterFixture
from tests.test_opensearch_authority import Embeddings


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


@unittest.skipUnless(os.environ.get('PALIMPSEST_TEST_OPENSEARCH_CROSS_CLUSTER') == '1',
                     'requires explicit opt-in to disposable cross-cluster restore')
class CrossClusterSnapshotTests(unittest.TestCase):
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
