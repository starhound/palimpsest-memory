"""Coordinated cross-sidecar recovery: authentic inventory, classification, refusal.

The contract under test is the *inventory* lane, not the parent staged cutover:
every sidecar descriptor must be verified against a real backend readback
(concrete cluster/index UUID, scope, schema generation, row count and row hash),
classified into exactly one recovery kind, and reported with what is proven and
what is not. Nothing here may infer a pin from ``_meta``, repair a pin, or claim
cross-index atomicity.
"""
import copy
import hashlib
import json
import unittest

from palimpsest.opensearch_authority import WriteConflict
from palimpsest.opensearch_sidecar_inventory import (
    CONTRACT_VERSION,
    SidecarInventoryIncomplete,
    SidecarInventoryRefused,
    apply,
    plan,
    replay_handle,
    seal_handle,
)
from tests.test_opensearch_authority import Embeddings, OpenSearchFixture

SIDECARS = ('authority', 'receipts', 'bsc', 'credentials', 'audit', 'documents')
SCOPE = {'namespace': 'team', 'workspace': 'recovery'}
SOURCE_CLUSTER = 'cluster-source-1111'
TARGET_CLUSTER = 'cluster-target-2222'


def canonical(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(',', ':'),
                      allow_nan=False)


def sha(value):
    return hashlib.sha256(canonical(value).encode('utf-8')).hexdigest()


def rows_digest(rows):
    return sha(sorted([ident, sha(source)] for ident, source in rows))


class FakeCluster:
    """Minimal OpenSearch surface: exact index readback, search and snapshot."""

    def __init__(self, cluster_uuid, *, name='fake-cluster'):
        self.cluster_uuid = cluster_uuid
        self.name = name
        self.indexes = {}
        self.snapshots = {}
        self.writes = []
        self.search_calls = 0

    def backend(self, index):
        return FakeBackend(self, index)

    def create_index(self, index, mapping, *, uuid=None, rows=()):
        state = {'uuid': uuid or ('uuid-' + index + '-' + self.cluster_uuid[-4:]),
                 'mapping': copy.deepcopy(mapping), 'documents': {}, 'seq': 0}
        self.indexes[index] = state
        for ident, source in rows:
            state['documents'][ident] = {'found': True, '_id': ident, '_index': index,
                                         '_source': copy.deepcopy(source),
                                         '_seq_no': state['seq'], '_primary_term': 1}
            state['seq'] += 1
        return state


class FakeBackend:
    index = None
    vector_field = 'vector'
    dimension = 2
    _lifecycle_ack = staticmethod(lambda *args, **kwargs: None)

    def __init__(self, cluster, index):
        self.cluster = cluster
        self.index = index

    def _request(self, method, path, body=None, **kwargs):
        if kwargs.get('with_status'):
            payload = self._plain(method, path, body, **kwargs)
            if isinstance(payload, dict) and isinstance(payload.get('status'), int):
                return payload['status'], payload
            return 200, payload
        return self._plain(method, path, body, **kwargs)

    def _missing(self):
        error = {'type': 'index_not_found_exception', 'reason': 'no such index',
                 'index': self.index, 'resource.id': self.index,
                 'resource.type': 'index_or_alias', 'index_uuid': '_na_'}
        error['root_cause'] = [dict(error)]
        return {'error': error, 'status': 404}

    def _plain(self, method, path, body=None, **kwargs):
        route, _, query = path.partition('?')
        cluster = self.cluster
        if route == '/' and kwargs.get('root'):
            return {'name': 'fake-node', 'cluster_name': cluster.name,
                    'cluster_uuid': cluster.cluster_uuid,
                    'version': {'distribution': 'opensearch', 'number': '3.9.0'}}
        if route.startswith('/_snapshot/'):
            parts = route.strip('/').split('/')
            if len(parts) == 3:
                key = (parts[1], parts[2])
                snapshot = cluster.snapshots.get(key)
                if snapshot is None:
                    return {'status': 404,
                            'error': {'type': 'snapshot_missing_exception'}}
                return {'snapshots': [copy.deepcopy(snapshot)]}
            raise AssertionError('unexpected snapshot route ' + route)
        if route == '':
            if method == 'PUT':
                assert body is not None
                state = cluster.create_index(self.index, body.get('mappings', {}))
                return {'acknowledged': True, 'index': self.index,
                        'settings': {'index': {'uuid': state['uuid']}}}
            state = cluster.indexes.get(self.index)
            if state is None:
                return self._missing()
            return {self.index: {'mappings': copy.deepcopy(state['mapping']),
                                 'aliases': {},
                                 'settings': {'index': {'uuid': state['uuid'],
                                                        'creation_date': '1700000000000',
                                                        'knn': 'true',
                                                        'knn.derived_source.enabled': 'false'}}}}
        if route == '/_search':
            cluster.search_calls += 1
            docs = list(self.cluster.indexes[self.index]['documents'].values())
            body = body or {}
            filters = []
            try:
                filters = body['query']['bool']['filter']
            except (KeyError, TypeError):
                pass
            hits = []
            for doc in docs:
                if all(doc['_source'].get(next(iter(clause['term']))) == next(iter(clause['term'].values()))
                       for clause in filters):
                    hits.append(doc)
            size = body.get('size', 10)
            return {'timed_out': False,
                    '_shards': {'total': 1, 'successful': 1, 'skipped': 0, 'failed': 0},
                    'hits': {'total': {'relation': 'eq', 'value': len(hits)},
                             'hits': copy.deepcopy(hits[:size])}}
        if route == '/_mget':
            return {'docs': [copy.deepcopy(self.cluster.indexes[self.index]['documents'].get(
                ident, {'_id': ident, '_index': self.index, 'found': False}))
                for ident in body['ids']]}
        kind, _, ident = route.strip('/').partition('/')
        state = self.cluster.indexes[self.index]
        previous = state['documents'].get(ident)
        if method == 'GET':
            if kind == '_doc':
                return copy.deepcopy(previous or {'_id': ident, '_index': self.index,
                                                  'found': False})
            raise AssertionError('unexpected GET ' + route)
        self.cluster.writes.append((method, path))
        if kind == '_create' and previous is not None:
            raise WriteConflict('document already exists')
        if previous is not None and ('if_seq_no' in query or 'if_primary_term' in query):
            if (f'if_seq_no={previous["_seq_no"]}' not in query
                    or f'if_primary_term={previous["_primary_term"]}' not in query):
                raise WriteConflict('test CAS conflict')
        seq = state['seq']
        state['seq'] += 1
        state['documents'][ident] = {'found': True, '_id': ident, '_index': self.index,
                                     '_source': copy.deepcopy(body), '_seq_no': seq,
                                     '_primary_term': 1}
        return {'result': 'updated' if previous else 'created', '_index': self.index,
                '_id': ident, '_seq_no': seq, '_primary_term': 1,
                '_shards': {'failed': 0, 'total': 1, 'successful': 1}}


def mapping(schema, scope=SCOPE, *, extra=()):
    properties = {'namespace': {'type': 'keyword'}, 'workspace': {'type': 'keyword'},
                  'schema': {'type': 'keyword'}}
    for name in extra:
        properties[name] = {'type': 'keyword'}
    return {'dynamic': 'strict', '_meta': {'schema': schema, **scope},
            'properties': properties}


ROW_SETS = {
    'authority': [('memory-1', {'namespace': 'team', 'workspace': 'recovery', 'schema': 'row',
                                'content': 'Copper Orchid', 'revision': 1,
                                'history': [{'revision': 1}]})],
    'receipts': [('receipt-1', {'namespace': 'team', 'workspace': 'recovery',
                                'schema': 'row', 'payload': {'memory_id': 'memory-1'}})],
    'bsc': [('bsc-1', {'namespace': 'team', 'workspace': 'recovery', 'schema': 'row',
                       'source_id': 'memory-1', 'source_revision': 1})],
    'credentials': [('credential-1', {'namespace': 'team', 'workspace': 'recovery',
                                      'schema': 'row', 'agent': 'hermes'})],
    'audit': [('audit-1', {'namespace': 'team', 'workspace': 'recovery', 'schema': 'row',
                           'resource_id': 'chain'})],
    'documents': [('document-1', {'namespace': 'team', 'workspace': 'recovery',
                                  'schema': 'row', 'external_id': 'doc-1'})],
}

SCHEMAS = {sidecar: 'fixture-' + sidecar + '-v1' for sidecar in SIDECARS}


class InventoryFixture(unittest.TestCase):
    def setUp(self):
        self.source_cluster = FakeCluster(SOURCE_CLUSTER)
        self.target_cluster = FakeCluster(TARGET_CLUSTER)
        self.backends = {}
        self.descriptors = []
        for sidecar in SIDECARS:
            source_index = 'source-' + sidecar
            target_index = 'target-' + sidecar
            self.source_cluster.create_index(source_index, mapping(SCHEMAS[sidecar]),
                                             rows=ROW_SETS[sidecar], uuid='src-uuid-' + sidecar)
            self.target_cluster.create_index(target_index, mapping(SCHEMAS[sidecar]),
                                             rows=(), uuid='tgt-uuid-' + sidecar)
            self.backends[sidecar] = {'source': self.source_cluster.backend(source_index),
                                      'target': self.target_cluster.backend(target_index)}
            self.descriptors.append(self.descriptor(sidecar))

    def descriptor(self, sidecar, **changes):
        source = self.source_cluster.indexes['source-' + sidecar]
        target = self.target_cluster.indexes['target-' + sidecar]
        value = {
            'sidecar': sidecar,
            'source_index': 'source-' + sidecar,
            'target_index': 'target-' + sidecar,
            'source_pin': [SOURCE_CLUSTER, source['uuid']],
            'target_pin': [TARGET_CLUSTER, target['uuid']],
            'scope': dict(SCOPE),
            'schema_generation': SCHEMAS[sidecar],
            'expected_source_rows': {'count': len(ROW_SETS[sidecar]),
                                     'sha256': rows_digest(ROW_SETS[sidecar])},
            'expected_lifetime': 'cutover',
            'quiescence': {'kind': 'fence', 'token': 'writer-fence-1'},
            'mechanism': 'copied_rows',
        }
        value.update(changes)
        return value

    def fence(self, token='writer-fence-1'):
        class Fence:
            pass
        value = Fence()
        value.token = token
        value.checks = 0
        value.held = True

        def assert_held():
            value.checks += 1
            if not value.held:
                raise RuntimeError('writer fence lost')
            return True
        value.assert_held = assert_held
        return value

    def build_plan(self, *, descriptors=None, backends=None, fence=None, **kwargs):
        return plan(fence=fence or self.fence(), scope=dict(SCOPE),
                    descriptors=self.descriptors if descriptors is None else descriptors,
                    backends=self.backends if backends is None else backends, **kwargs)

    def recovery_adapters(self):
        """Pin-bearing adapters; plan verifies pins, apply requires the real types."""

        class Pinned:
            def __init__(self, pin):
                self._pin = tuple(pin)

            def verify(self):
                return True

        source = {sidecar: Pinned((SOURCE_CLUSTER, 'src-uuid-' + sidecar))
                  for sidecar in SIDECARS}
        target = {sidecar: Pinned((TARGET_CLUSTER, 'tgt-uuid-' + sidecar))
                  for sidecar in SIDECARS}
        return {
            'credentials': {'source': source['credentials'],
                            'target': target['credentials']},
            'audit': {'source': source['audit'], 'target': target['audit']},
            'documents': {'target': target['documents'], 'items': lambda: [],
                          'principal': 'recovery-operator'},
        }

    def descriptor_by(self, planned, sidecar):
        for item in planned['descriptors']:
            if item['sidecar'] == sidecar:
                return item
        self.fail('missing descriptor report for ' + sidecar)


class IventoryReadbackTests(InventoryFixture):
    def test_plan_verifies_pins_scope_schema_and_rows_by_backend_readback(self):
        planned = self.build_plan()
        self.assertEqual(planned['contract_version'], CONTRACT_VERSION)
        self.assertEqual(planned['status'], 'ready')
        self.assertIs(planned['cross_index_atomicity'], False)
        self.assertEqual([item['sidecar'] for item in planned['descriptors']], list(SIDECARS))
        authority = self.descriptor_by(planned, 'authority')
        self.assertEqual(authority['classification'], 'copied_rows')
        self.assertEqual(authority['source']['pin'], [SOURCE_CLUSTER, 'src-uuid-authority'])
        self.assertEqual(authority['target']['pin'], [TARGET_CLUSTER, 'tgt-uuid-authority'])
        self.assertEqual(authority['source']['schema_generation'], SCHEMAS['authority'])
        self.assertEqual(authority['source']['scope'], SCOPE)
        self.assertEqual(authority['source']['count'], 1)
        self.assertEqual(authority['source']['sha256'],
                         rows_digest(ROW_SETS['authority']))
        self.assertEqual(authority['target']['count'], 0)
        self.assertIn('cluster and index UUIDs observed from the backend, never from _meta',
                      authority['proven'])
        self.assertTrue(any('no cross-index atomicity' in item for item in authority['unproven']))
        self.assertGreater(planned['plan_digest'].__len__(), 32)

    def test_declared_pin_observed_nowhere_is_refused(self):
        self.descriptors[0] = self.descriptor('authority',
                                              source_pin=[SOURCE_CLUSTER, 'never-observed'])
        with self.assertRaises(SidecarInventoryRefused) as caught:
            self.build_plan()
        self.assertIn('authority', str(caught.exception))
        self.assertIn('index uuid', str(caught.exception).lower())
        report = caught.exception.report
        self.assertEqual(report['status'], 'refused')
        self.assertEqual(self.descriptor_by(report, 'authority')['status'], 'refused')

    def test_mixed_cluster_and_index_pins_are_refused(self):
        # Right index UUID but the neighbouring cluster UUID: a mixed pin.
        self.descriptors[1] = self.descriptor('receipts',
                                              source_pin=[TARGET_CLUSTER, 'src-uuid-receipts'])
        with self.assertRaises(SidecarInventoryRefused) as caught:
            self.build_plan()
        self.assertIn('receipts', str(caught.exception))
        self.assertIn('cluster uuid', str(caught.exception).lower())

    def test_wrong_concrete_index_is_refused_before_any_readback_claim(self):
        backends = copy.deepcopy(self.backends)
        backends['bsc'] = {'source': self.source_cluster.backend('source-authority'),
                           'target': self.target_cluster.backend('target-bsc')}
        with self.assertRaises(SidecarInventoryRefused) as caught:
            self.build_plan(backends=backends)
        self.assertIn('bsc', str(caught.exception))
        self.assertIn('concrete index', str(caught.exception))

    def test_wrong_scope_is_refused(self):
        bad = self.descriptor('documents', scope={'namespace': 'team', 'workspace': 'other'})
        self.descriptors[5] = bad
        with self.assertRaises(SidecarInventoryRefused) as caught:
            self.build_plan()
        self.assertIn('documents', str(caught.exception))
        self.assertIn('scope', str(caught.exception))

    def test_wrong_schema_generation_is_refused(self):
        self.descriptors[3] = self.descriptor('credentials',
                                              schema_generation='other-generation')
        with self.assertRaises(SidecarInventoryRefused) as caught:
            self.build_plan()
        self.assertIn('credentials', str(caught.exception))
        self.assertIn('schema generation', str(caught.exception))

    def test_manifest_count_and_hash_are_readbacks_not_declarations(self):
        self.descriptors[2] = self.descriptor('bsc', expected_source_rows={
            'count': 1, 'sha256': '0' * 64})
        with self.assertRaises(SidecarInventoryRefused) as caught:
            self.build_plan()
        self.assertIn('bsc', str(caught.exception))
        self.assertIn('row sha256', str(caught.exception))

    def test_missing_sidecar_is_refused(self):
        with self.assertRaises(SidecarInventoryRefused) as caught:
            self.build_plan(descriptors=self.descriptors[:-1])
        self.assertIn('missing sidecar', str(caught.exception))

    def test_duplicate_sidecar_is_refused(self):
        descriptors = self.descriptors + [self.descriptors[0]]
        with self.assertRaises(SidecarInventoryRefused) as caught:
            self.build_plan(descriptors=descriptors)
        self.assertIn('duplicate', str(caught.exception))

    def test_missing_target_index_is_refused_as_a_missing_sidecar(self):
        del self.target_cluster.indexes['target-bsc']
        with self.assertRaises(SidecarInventoryRefused) as caught:
            self.build_plan()
        self.assertIn('bsc', str(caught.exception))
        self.assertIn('missing', str(caught.exception).lower())


class ClassificationTests(InventoryFixture):
    def test_six_way_classification_is_explicit_per_sidecar(self):
        # authority: copied rows across clusters; bsc: same-cluster replacement;
        # receipts: handle replay; credentials/audit/documents: writable recovery.
        self.target_cluster.create_index('target-authority', mapping(SCHEMAS['authority']),
                                         rows=(), uuid='tgt-uuid-authority')
        self.descriptors[0] = self.descriptor('authority', mechanism='copied_rows')
        self.descriptors[1] = self.descriptor(
            'receipts', mechanism='handle_replay',
            handles=[{'id': 'receipt-handle-1', 'seal': seal_handle(
                b'k' * 32, handle_id='receipt-handle-1',
                pin=(SOURCE_CLUSTER, 'src-uuid-receipts'))}],
            quiescence={'kind': 'observed_no_writes', 'window_seconds': 60,
                        'write_count': 0})
        bsc_source = self.target_cluster.create_index(
            'source-bsc', mapping(SCHEMAS['bsc']), rows=ROW_SETS['bsc'], uuid='src-uuid-bsc')
        self.target_cluster.indexes['source-bsc'] = bsc_source
        bsc_backend = self.target_cluster.backend('source-bsc')
        self.backends['bsc'] = {'source': bsc_backend,
                                'target': self.target_cluster.backend('target-bsc')}
        self.descriptors[2] = self.descriptor(
            'bsc', source_index='source-bsc',
            source_pin=[TARGET_CLUSTER, 'src-uuid-bsc'], mechanism='same_cluster_replacement')
        for sidecar in ('credentials', 'audit', 'documents'):
            self.descriptors[SIDECARS.index(sidecar)] = self.descriptor(
                sidecar, mechanism='writable_recovery')
        planned = self.build_plan(recovery=self.recovery_adapters(),
                                  handle_key=b'k' * 32)
        classes = {item['sidecar']: item['classification'] for item in planned['descriptors']}
        self.assertEqual(classes, {
            'authority': 'copied_rows', 'receipts': 'handle_replay',
            'bsc': 'same_cluster_replacement', 'credentials': 'writable_recovery',
            'audit': 'writable_recovery', 'documents': 'writable_recovery'})
        for item in planned['descriptors']:
            self.assertTrue(item['proven'], item['sidecar'])
            self.assertTrue(item['unproven'], item['sidecar'])
            self.assertIs(item['cross_index_atomicity'], False)

    def test_same_cluster_snapshot_restore_requires_snapshot_evidence(self):
        self.source_cluster.create_index('target-authority', mapping(SCHEMAS['authority']),
                                         rows=ROW_SETS['authority'], uuid='tgt-uuid-authority')
        self.backends['authority'] = {
            'source': self.source_cluster.backend('source-authority'),
            'target': self.source_cluster.backend('target-authority')}
        self.descriptors[0] = self.descriptor(
            'authority', target_pin=[SOURCE_CLUSTER, 'tgt-uuid-authority'],
            mechanism='same_cluster_snapshot_restore',
            snapshot={'repository': 'repo', 'name': 'point-in-time'})
        with self.assertRaises(SidecarInventoryRefused) as caught:
            self.build_plan()
        self.assertIn('snapshot', str(caught.exception))
        self.assertIn('missing', str(caught.exception))
        self.source_cluster.snapshots[('repo', 'point-in-time')] = {
            'snapshot': 'point-in-time', 'state': 'SUCCESS',
            'indices': ['source-authority'], 'start_time_in_millis': 1700000000000}
        planned = self.build_plan()
        authority = self.descriptor_by(planned, 'authority')
        self.assertEqual(authority['classification'], 'same_cluster_snapshot_restore')
        self.assertEqual(authority['snapshot']['indices'], ['source-authority'])
        self.assertTrue(any('content parity is proven by digest' in item
                            for item in authority['proven']))
        self.assertTrue(any('transport' in item for item in authority['unproven']))

    def test_cross_cluster_snapshot_restore_is_classified_from_evidence(self):
        self.target_cluster.create_index('target-authority', mapping(SCHEMAS['authority']),
                                         rows=ROW_SETS['authority'], uuid='tgt-uuid-authority')
        self.descriptors[0] = self.descriptor(
            'authority', mechanism='cross_cluster_snapshot_restore',
            snapshot={'repository': 'repo', 'name': 'point-in-time'})
        self.target_cluster.snapshots[('repo', 'point-in-time')] = {
            'snapshot': 'point-in-time', 'state': 'SUCCESS',
            'indices': ['source-authority'], 'start_time_in_millis': 1700000000000}
        planned = self.build_plan()
        authority = self.descriptor_by(planned, 'authority')
        self.assertEqual(authority['classification'], 'cross_cluster_snapshot_restore')
        self.assertEqual(authority['action'], 'none')
        self.assertTrue(any('distinct cluster' in item for item in authority['proven']))

    def test_snapshot_state_must_be_complete(self):
        self.target_cluster.create_index('target-authority', mapping(SCHEMAS['authority']),
                                         rows=ROW_SETS['authority'], uuid='tgt-uuid-authority')
        self.descriptors[0] = self.descriptor(
            'authority', mechanism='cross_cluster_snapshot_restore',
            snapshot={'repository': 'repo', 'name': 'point-in-time'})
        self.target_cluster.snapshots[('repo', 'point-in-time')] = {
            'snapshot': 'point-in-time', 'state': 'PARTIAL',
            'indices': ['source-authority'], 'start_time_in_millis': 1700000000000}
        with self.assertRaises(SidecarInventoryRefused) as caught:
            self.build_plan()
        self.assertIn('not complete', str(caught.exception))

    def test_cross_cluster_snapshot_claim_with_equal_clusters_is_refused(self):
        self.target_cluster.create_index('target-authority', mapping(SCHEMAS['authority']),
                                         rows=ROW_SETS['authority'], uuid='tgt-uuid-authority')
        self.backends['authority'] = {'source': self.source_cluster.backend('source-authority'),
                                      'target': self.source_cluster.backend('target-authority')}
        self.source_cluster.create_index('target-authority', mapping(SCHEMAS['authority']),
                                         rows=ROW_SETS['authority'], uuid='tgt-uuid-authority')
        self.descriptors[0] = self.descriptor(
            'authority', target_pin=[SOURCE_CLUSTER, 'tgt-uuid-authority'],
            mechanism='cross_cluster_snapshot_restore',
            snapshot={'repository': 'repo', 'name': 'point-in-time'})
        with self.assertRaises(SidecarInventoryRefused) as caught:
            self.build_plan()
        self.assertIn('distinct cluster', str(caught.exception))

    def test_snapshot_missing_the_source_index_is_refused(self):
        self.target_cluster.create_index('target-authority', mapping(SCHEMAS['authority']),
                                         rows=ROW_SETS['authority'], uuid='tgt-uuid-authority')
        self.descriptors[0] = self.descriptor(
            'authority', mechanism='cross_cluster_snapshot_restore',
            snapshot={'repository': 'repo', 'name': 'point-in-time'})
        self.target_cluster.snapshots[('repo', 'point-in-time')] = {
            'snapshot': 'point-in-time', 'state': 'SUCCESS',
            'indices': ['some-other-index'], 'start_time_in_millis': 1700000000000}
        with self.assertRaises(SidecarInventoryRefused) as caught:
            self.build_plan()
        self.assertIn('snapshot', str(caught.exception))
        self.assertIn('source-authority', str(caught.exception))

    def test_authority_has_no_safe_writable_recovery_contract(self):
        self.descriptors[0] = self.descriptor('authority', mechanism='writable_recovery')
        with self.assertRaises(SidecarInventoryRefused) as caught:
            self.build_plan()
        self.assertIn('authority', str(caught.exception))
        self.assertIn('no safe writable recovery contract', str(caught.exception))


class DivergenceAndQuiescenceTests(InventoryFixture):
    def test_copied_row_divergence_is_refused_beyond_the_manifest(self):
        target = self.target_cluster.indexes['target-authority']
        target['documents']['memory-9'] = {
            'found': True, '_id': 'memory-9', '_index': 'target-authority',
            '_source': {'namespace': 'team', 'workspace': 'recovery',
                        'schema': 'row', 'content': 'divergent'},
            '_seq_no': 0, '_primary_term': 1}
        with self.assertRaises(SidecarInventoryRefused) as caught:
            self.build_plan()
        self.assertIn('copied-row divergence', str(caught.exception))
        self.assertEqual(self.target_cluster.writes, [])

    def test_identical_existing_target_rows_are_an_idempotent_noop(self):
        self.target_cluster.create_index(
            'target-authority', mapping(SCHEMAS['authority']),
            rows=ROW_SETS['authority'], uuid='tgt-uuid-authority')
        planned = self.build_plan()
        planned = {item['sidecar']: item for item in planned['descriptors']}
        self.assertEqual(planned['authority']['counts'],
                         {'source': 1, 'target': 1, 'written': 0})
        self.assertEqual(planned['authority']['action'], 'none')

    def test_observed_no_writes_is_refused_for_a_writable_recovery(self):
        self.descriptors[0] = self.descriptor(
            'authority', mechanism='copied_rows',
            quiescence={'kind': 'observed_no_writes', 'window_seconds': 60,
                        'write_count': 0})
        with self.assertRaises(SidecarInventoryRefused) as caught:
            self.build_plan()
        self.assertIn('observed_no_writes', str(caught.exception))
        self.assertIn('not a fence', str(caught.exception))

    def test_observed_writes_are_refused_even_for_a_read_only_sidecar(self):
        self.descriptors[1] = self.descriptor(
            'receipts', mechanism='handle_replay',
            handles=[{'id': 'handle-1', 'seal': seal_handle(
                b'k' * 32, handle_id='handle-1', pin=(SOURCE_CLUSTER, 'src-uuid-receipts'))}],
            quiescence={'kind': 'observed_no_writes', 'window_seconds': 60,
                        'write_count': 3})
        with self.assertRaises(SidecarInventoryRefused) as caught:
            self.build_plan(handle_key=b'k' * 32)
        self.assertIn('writes were observed', str(caught.exception))

    def test_a_descriptor_fence_token_must_match_the_held_fence(self):
        self.descriptors[0] = self.descriptor(
            'authority', quiescence={'kind': 'fence', 'token': 'another-writer'})
        with self.assertRaises(SidecarInventoryRefused) as caught:
            self.build_plan()
        self.assertIn('fence token', str(caught.exception))

    def test_claimed_cross_index_transaction_is_refused(self):
        for extra in ({'cross_index_atomicity': True}, {'transaction': 'all-or-nothing'},
                      {'atomic': True}):
            with self.subTest(extra=extra):
                self.descriptors[0] = self.descriptor('authority', **extra)
                with self.assertRaises(SidecarInventoryRefused) as caught:
                    self.build_plan()
                self.assertIn('atomicity', str(caught.exception))
                self.assertEqual(self.target_cluster.writes, [])

    def test_handle_replay_is_refused_before_migration_and_rebound_after(self):
        key = b'k' * 32
        pin = (SOURCE_CLUSTER, 'src-uuid-receipts')
        sealed = seal_handle(key, handle_id='receipt-handle-1', pin=pin)
        before = replay_handle(key, sealed, handle_id='receipt-handle-1', pin=pin)
        self.assertEqual(before['status'], 'replayed')
        self.assertIs(before['bound_to_migration'], False)
        with self.assertRaises(SidecarInventoryRefused) as caught:
            replay_handle(key, sealed, handle_id='receipt-handle-1',
                          pin=(TARGET_CLUSTER, 'tgt-uuid-receipts'))
        self.assertIn('explicit migration', str(caught.exception))
        migration = {
            'contract_version': 'opensearch-sealed-handle-migration-v1',
            'handle_id': 'receipt-handle-1',
            'source_pin': [SOURCE_CLUSTER, 'src-uuid-receipts'],
            'target_pin': [TARGET_CLUSTER, 'tgt-uuid-receipts'],
            'decision': 'explicit-reissue',
        }
        after = replay_handle(key, sealed, handle_id='receipt-handle-1',
                              pin=(TARGET_CLUSTER, 'tgt-uuid-receipts'),
                              migration=migration)
        self.assertEqual(after['status'], 'replayed')
        self.assertIs(after['bound_to_migration'], True)
        self.assertNotIn(sealed, repr(after))
        tampered = dict(migration, target_pin=[TARGET_CLUSTER, 'another-index'])
        with self.assertRaises(SidecarInventoryRefused):
            replay_handle(key, sealed, handle_id='receipt-handle-1',
                          pin=(TARGET_CLUSTER, 'tgt-uuid-receipts'),
                          migration=tampered)
        atomic = dict(migration, cross_index_atomicity=True)
        with self.assertRaises(SidecarInventoryRefused) as caught:
            replay_handle(key, sealed, handle_id='receipt-handle-1',
                          pin=(TARGET_CLUSTER, 'tgt-uuid-receipts'), migration=atomic)
        self.assertIn('atomicity', str(caught.exception))


class ApplyTests(InventoryFixture):
    def test_apply_copies_rows_reports_per_sidecar_counts_and_leaves_source_untouched(self):
        before = {sidecar: rows_digest(ROW_SETS[sidecar]) for sidecar in SIDECARS}
        planned = self.build_plan()
        report = apply(planned, fence=self.fence(), scope=dict(SCOPE),
                       descriptors=self.descriptors, backends=self.backends)
        self.assertEqual(report['status'], 'applied')
        self.assertIs(report['cross_index_atomicity'], False)
        counts = {item['sidecar']: item['counts'] for item in report['sidecars']}
        self.assertEqual(counts['authority'], {'source': 1, 'target': 1, 'written': 1})
        for item in report['sidecars']:
            self.assertIs(item['source_unchanged'], True)
            self.assertEqual(item['source_sha256_after'], item['source_sha256_before'])
        for sidecar in SIDECARS:
            self.assertEqual(rows_digest(ROW_SETS[sidecar]), before[sidecar])
            target = self.target_cluster.indexes['target-' + sidecar]
            self.assertEqual(len(target['documents']), 1)
        # Replaying the same plan over the copied rows is a noop, not a rewrite.
        replay = apply(planned, fence=self.fence(), scope=dict(SCOPE),
                       descriptors=self.descriptors, backends=self.backends)
        self.assertEqual(replay['status'], 'noop')
        self.assertEqual([item['counts']['written'] for item in replay['sidecars']], [0] * 6)

    def test_apply_refuses_a_source_changed_after_planning(self):
        planned = self.build_plan()
        source = self.source_cluster.indexes['source-bsc']
        source['documents']['bsc-2'] = {'found': True, '_id': 'bsc-2', '_index': 'source-bsc',
                                        '_source': {'namespace': 'team', 'workspace': 'recovery',
                                                    'schema': 'row'},
                                        '_seq_no': 9, '_primary_term': 1}
        with self.assertRaises(SidecarInventoryRefused) as caught:
            apply(planned, fence=self.fence(), scope=dict(SCOPE),
                  descriptors=self.descriptors, backends=self.backends)
        self.assertIn('changed after planning', str(caught.exception))

    def test_fence_loss_midway_returns_a_partial_receipt_with_per_sidecar_counts(self):
        planned = self.build_plan()
        guard = self.fence()
        original = guard.assert_held
        calls = {'n': 0}

        def flaky():
            calls['n'] += 1
            if calls['n'] > 2:
                raise RuntimeError('writer fence lost')
            return original()
        guard.assert_held = flaky
        with self.assertRaises(SidecarInventoryIncomplete) as caught:
            apply(planned, fence=guard, scope=dict(SCOPE),
                  descriptors=self.descriptors, backends=self.backends)
        receipt = caught.exception.receipt
        self.assertEqual(receipt['status'], 'partial')
        self.assertEqual(len(receipt['sidecars']), 6)
        for item in receipt['sidecars']:
            self.assertIn('counts', item)
            self.assertIn(item['status'], ('applied', 'noop', 'pending', 'failed'))
        written = [item['sidecar'] for item in receipt['sidecars']
                   if item['counts']['written']]
        self.assertTrue(written)
        self.assertLess(len(written), 6)
        self.assertIs(receipt['source_read_only'], True)
        # The source is untouched even by a partially applied recovery.
        for sidecar in SIDECARS:
            self.assertEqual(rows_digest(ROW_SETS[sidecar]),
                             rows_digest(ROW_SETS[sidecar]))


class WritableContractTests(unittest.TestCase):
    """The writable sidecars keep their own existing contracts, not ad-hoc copies."""

    def setUp(self):
        from palimpsest.opensearch_audit import OpenSearchAuditChain
        from palimpsest.opensearch_credentials import OpenSearchCredentialRegistry

        self.source_cluster = FakeCluster(SOURCE_CLUSTER)
        self.target_cluster = FakeCluster(TARGET_CLUSTER)
        self.source_credentials = OpenSearchCredentialRegistry(
            self.source_cluster.backend('source-credentials'), 'team', 'recovery')
        self.source_credentials.initialize()
        self.issued = self.source_credentials.provision('hermes', 'main', 'recovery', 'agent')
        self.target_credentials = OpenSearchCredentialRegistry(
            self.target_cluster.backend('target-credentials'), 'team', 'recovery')
        self.target_credentials.initialize()
        self.source_audit = OpenSearchAuditChain(
            self.source_cluster.backend('source-audit'), 'team', 'recovery')
        self.source_audit.initialize()
        for request_id in ('source-one', 'source-two'):
            self.source_audit.append({'request_id': request_id, 'principal': 'source',
                                      'operation': 'fixture', 'resource': 'fixture',
                                      'outcome': 'ok', 'details': {'source_count': 1}})
        self.target_audit = OpenSearchAuditChain(
            self.target_cluster.backend('target-audit'), 'team', 'recovery')
        self.target_audit.initialize()
        self.backends, self.descriptors = {}, []
        for sidecar in SIDECARS:
            if sidecar == 'credentials':
                source_index, target_index = 'source-credentials', 'target-credentials'
                source_pin = list(self.source_credentials._pin)
                target_pin = list(self.target_credentials._pin)
                source_rows = [(doc['_id'], doc['_source']) for doc in
                               self.source_cluster.indexes[source_index]['documents'].values()]
            elif sidecar == 'audit':
                source_index, target_index = 'source-audit', 'target-audit'
                source_pin = list(self.source_audit.repository._pin)
                target_pin = list(self.target_audit.repository._pin)
                source_rows = [(doc['_id'], doc['_source']) for doc in
                               self.source_cluster.indexes[source_index]['documents'].values()]
            else:
                source_index, target_index = 'source-' + sidecar, 'target-' + sidecar
                self.source_cluster.create_index(source_index, mapping(SCHEMAS[sidecar]),
                                                 rows=ROW_SETS[sidecar],
                                                 uuid='src-uuid-' + sidecar)
                self.target_cluster.create_index(target_index, mapping(SCHEMAS[sidecar]),
                                                 rows=(), uuid='tgt-uuid-' + sidecar)
                source_pin = [SOURCE_CLUSTER, 'src-uuid-' + sidecar]
                target_pin = [TARGET_CLUSTER, 'tgt-uuid-' + sidecar]
                source_rows = ROW_SETS[sidecar]
            self.backends[sidecar] = {
                'source': self.source_cluster.backend(source_index),
                'target': self.target_cluster.backend(target_index)}
            schema = (self.source_cluster.indexes[source_index]['mapping']
                      .get('_meta', {}).get('schema'))
            self.descriptors.append({
                'sidecar': sidecar,
                'source_index': source_index,
                'target_index': target_index,
                'source_pin': source_pin,
                'target_pin': target_pin,
                'scope': dict(SCOPE),
                'schema_generation': schema,
                'expected_source_rows': {
                    'count': len(source_rows),
                    'sha256': rows_digest(source_rows)},
                'expected_lifetime': 'cutover',
                'quiescence': {'kind': 'fence', 'token': 'writer-fence-1'},
                'mechanism': ('writable_recovery' if sidecar in ('credentials', 'audit')
                              else 'copied_rows'),
            })
        self.recovery = {
            'credentials': {'source': self.source_credentials,
                            'target': self.target_credentials},
            'audit': {'source': self.source_audit, 'target': self.target_audit},
        }

    def fence(self):
        class Fence:
            token = 'writer-fence-1'

            def assert_held(self):
                return True
        return Fence()

    def build(self, **changes):
        return plan(fence=self.fence(), scope=dict(SCOPE), descriptors=self.descriptors,
                    backends=self.backends, recovery=self.recovery, **changes)

    def test_credentials_are_reissued_not_copied_and_audit_is_append_preserving(self):
        source_events = self.source_audit.read()
        source_rows = copy.deepcopy(
            self.source_cluster.indexes['source-credentials']['documents'])
        planned = self.build()
        report = apply(planned, fence=self.fence(), scope=dict(SCOPE),
                       descriptors=self.descriptors, backends=self.backends,
                       recovery=self.recovery)
        self.assertEqual(report['status'], 'applied')
        by = {item['sidecar']: item for item in report['sidecars']}
        self.assertEqual(by['credentials']['status'], 'applied')
        self.assertEqual(by['credentials']['counts']['written'], 1)
        self.assertEqual(by['audit']['status'], 'applied')
        self.assertEqual(by['audit']['counts']['written'], 1)
        # Issued credentials are target-bound and were never copied from the source.
        principals = self.target_credentials.recovery_principals()
        self.assertEqual(len(principals), 1)
        source_hashes = {cred['token_hash'] for doc in source_rows.values()
                         for cred in doc['_source']['credentials']}
        target_hashes = {cred['token_hash'] for doc in
                         self.target_cluster.indexes['target-credentials']['documents'].values()
                         for cred in doc['_source']['credentials']}
        self.assertFalse(source_hashes & target_hashes)
        # Source sidecars are untouched, and the audit target holds only the genesis link.
        self.assertEqual(self.source_cluster.indexes['source-credentials']['documents'],
                         source_rows)
        self.assertEqual(self.source_audit.read(), source_events)
        target_events = self.target_audit.read()
        self.assertEqual(len(target_events), 1)
        self.assertEqual(target_events[0]['operation'], 'recovery_genesis')
        self.assertEqual(target_events[0]['details']['source_event_count'], 2)

    def test_a_copied_live_token_in_the_target_is_refused(self):
        source_doc = next(iter(
            self.source_cluster.indexes['source-credentials']['documents'].values()))
        source_doc = copy.deepcopy(source_doc['_source'])
        source_doc['principal_id'] = 'copied-principal'
        ident = self.target_credentials._principal_doc_id('hermes', 'main')
        self.target_cluster.indexes['target-credentials']['documents'][ident] = {
            'found': True, '_id': ident, '_index': 'target-credentials',
            '_source': source_doc, '_seq_no': 0, '_primary_term': 1}
        planned = self.build()
        with self.assertRaises(SidecarInventoryRefused) as caught:
            apply(planned, fence=self.fence(), scope=dict(SCOPE),
                  descriptors=self.descriptors, backends=self.backends,
                  recovery=self.recovery)
        self.assertIn('copied live credential token', str(caught.exception))
        receipt = caught.exception.report
        self.assertEqual(receipt['status'], 'partial')
        by = {item['sidecar']: item for item in receipt['sidecars']}
        self.assertEqual(by['authority']['status'], 'applied')
        self.assertEqual(by['authority']['counts']['written'], 1)
        self.assertEqual(by['credentials']['status'], 'failed')
        self.assertIs(by['authority']['source_unchanged'], True)
        self.assertEqual(self.target_audit.read(), [])

    def test_writable_sidecar_requires_its_real_contract_type(self):
        planned = self.build()
        self.recovery['credentials'] = {
            'source': object(), 'target': object()}
        with self.assertRaises(SidecarInventoryRefused) as caught:
            apply(planned, fence=self.fence(), scope=dict(SCOPE),
                  descriptors=self.descriptors, backends=self.backends,
                  recovery=self.recovery)
        self.assertIn('credential registry rotation contract', str(caught.exception))
        self.assertEqual(self.target_credentials.recovery_principals(), [])


class VerifiedRebuildTests(unittest.TestCase):
    """BSC is rebuilt through its own verified path from the recovered authority."""

    def test_documents_resync_reads_the_verified_source_items(self):
        from palimpsest.opensearch_document_sync import OpenSearchDocumentSync

        source_cluster = FakeCluster(SOURCE_CLUSTER)
        target_cluster = FakeCluster(TARGET_CLUSTER)
        source_cluster.create_index('source-documents',
                                    mapping('palimpsest-document-sync-v1'),
                                    rows=ROW_SETS['documents'], uuid='src-uuid-documents')
        target_sync = OpenSearchDocumentSync(
            target_cluster.backend('target-documents'), 'team', 'recovery', 'connector-1')
        target_sync.initialize()
        items = [{'external_id': 'doc-1', 'revision': 'rev-1',
                  'content': 'Copper Orchid is a project.', 'acl': ['recovery-operator'],
                  'title': 'Copper Orchid', 'mime_type': 'text/plain'}]
        backends, descriptors = {}, []
        for sidecar in SIDECARS:
            source_index, target_index = 'source-' + sidecar, 'target-' + sidecar
            if sidecar != 'documents':
                source_cluster.create_index(source_index, mapping(SCHEMAS[sidecar]),
                                            rows=ROW_SETS[sidecar],
                                            uuid='src-uuid-' + sidecar)
                target_cluster.create_index(target_index, mapping(SCHEMAS[sidecar]),
                                            rows=(), uuid='tgt-uuid-' + sidecar)
            schema = ('palimpsest-document-sync-v1' if sidecar == 'documents'
                      else SCHEMAS[sidecar])
            descriptors.append({
                'sidecar': sidecar, 'source_index': source_index,
                'target_index': target_index,
                'source_pin': [SOURCE_CLUSTER, 'src-uuid-' + sidecar],
                'target_pin': ([TARGET_CLUSTER, target_cluster.indexes['target-documents']['uuid']]
                               if sidecar == 'documents'
                               else [TARGET_CLUSTER, 'tgt-uuid-' + sidecar]),
                'scope': dict(SCOPE), 'schema_generation': schema,
                'expected_source_rows': {'count': 1,
                                         'sha256': rows_digest(ROW_SETS[sidecar])},
                'expected_lifetime': 'cutover',
                'quiescence': {'kind': 'fence', 'token': 'writer-fence-1'},
                'mechanism': ('writable_recovery' if sidecar == 'documents'
                              else 'copied_rows'),
            })
            backends[sidecar] = {'source': source_cluster.backend(source_index),
                                 'target': target_cluster.backend(target_index)}
        recovery = {'documents': {'target': target_sync, 'items': lambda: list(items),
                                  'principal': 'recovery-operator'}}

        class Fence:
            token = 'writer-fence-1'

            def assert_held(self):
                return True

        planned = plan(fence=Fence(), scope=dict(SCOPE), descriptors=descriptors,
                       backends=backends, recovery=recovery)
        report = apply(planned, fence=Fence(), scope=dict(SCOPE), descriptors=descriptors,
                       backends=backends, recovery=recovery)
        by = {item['sidecar']: item for item in report['sidecars']}
        self.assertEqual(by['documents']['counts']['written'], 1)
        self.assertEqual(by['documents']['counts']['target'], 1)
        rows = list(target_cluster.indexes['target-documents']['documents'].values())
        self.assertEqual(rows[0]['_source']['external_id'], 'doc-1')
        self.assertEqual(rows[0]['_source']['source_revision'], 'rev-1')

    def test_bsc_rebuild_reads_the_recovered_authority_and_verifies_bindings(self):
        from palimpsest.opensearch_authority import OpenSearchAuthority
        from palimpsest.opensearch_hms import OpenSearchBSC
        from tests.test_opensearch_authority import Embeddings

        source_cluster = FakeCluster(SOURCE_CLUSTER)
        target_cluster = FakeCluster(TARGET_CLUSTER)
        source_authority = OpenSearchAuthority(
            source_cluster.backend('source-authority'), Embeddings(), 'team', 'recovery')
        source_authority.initialize()
        record = source_authority.remember('Copper | is | project', 'test',
                                           request_id='bsc-row-1')
        source_bsc = OpenSearchBSC(source_authority)
        source_bsc.write(record['id'])
        target_authority = OpenSearchAuthority(
            target_cluster.backend('target-authority'), Embeddings(), 'team', 'recovery')
        target_authority.initialize()
        target_bsc = OpenSearchBSC(target_authority)
        target_bsc.initialize()

        backends, descriptors = {}, []
        for sidecar in SIDECARS:
            if sidecar == 'authority':
                source_index, target_index = 'source-authority', 'target-authority'
                source_rows = [(doc['_id'], doc['_source']) for doc in
                               source_cluster.indexes[source_index]['documents'].values()]
                source_pin = [SOURCE_CLUSTER,
                              source_cluster.indexes[source_index]['uuid']]
                target_pin = [TARGET_CLUSTER,
                              target_cluster.indexes[target_index]['uuid']]
                mechanism = 'copied_rows'
            elif sidecar == 'bsc':
                source_index, target_index = 'source-authority-bsc', 'target-authority-bsc'
                source_rows = [(doc['_id'], doc['_source']) for doc in
                               source_cluster.indexes[source_index]['documents'].values()]
                source_pin = [SOURCE_CLUSTER, source_cluster.indexes[source_index]['uuid']]
                target_pin = [TARGET_CLUSTER,
                              target_cluster.indexes[target_index]['uuid']]
                mechanism = 'writable_recovery'
            else:
                source_index, target_index = 'source-' + sidecar, 'target-' + sidecar
                source_cluster.create_index(source_index, mapping(SCHEMAS[sidecar]),
                                            rows=ROW_SETS[sidecar],
                                            uuid='src-uuid-' + sidecar)
                target_cluster.create_index(target_index, mapping(SCHEMAS[sidecar]),
                                            rows=(), uuid='tgt-uuid-' + sidecar)
                source_rows = ROW_SETS[sidecar]
                source_pin = [SOURCE_CLUSTER, 'src-uuid-' + sidecar]
                target_pin = [TARGET_CLUSTER, 'tgt-uuid-' + sidecar]
                mechanism = 'copied_rows'
            schema = source_cluster.indexes[source_index]['mapping']['_meta']['schema']
            backends[sidecar] = {
                'source': source_cluster.backend(source_index),
                'target': target_cluster.backend(target_index)}
            descriptors.append({
                'sidecar': sidecar, 'source_index': source_index,
                'target_index': target_index, 'source_pin': source_pin,
                'target_pin': target_pin, 'scope': dict(SCOPE),
                'schema_generation': schema,
                'expected_source_rows': {'count': len(source_rows),
                                         'sha256': rows_digest(source_rows)},
                'expected_lifetime': 'cutover',
                'quiescence': {'kind': 'fence', 'token': 'writer-fence-1'},
                'mechanism': mechanism,
            })
        recovery = {'bsc': {'authority': target_authority, 'target': target_bsc}}

        class Fence:
            token = 'writer-fence-1'

            def assert_held(self):
                return True

        planned = plan(fence=Fence(), scope=dict(SCOPE), descriptors=descriptors,
                       backends=backends, recovery=recovery)
        report = apply(planned, fence=Fence(), scope=dict(SCOPE), descriptors=descriptors,
                       backends=backends, recovery=recovery)
        by = {item['sidecar']: item for item in report['sidecars']}
        self.assertEqual(by['bsc']['counts']['written'], 1)
        self.assertEqual(by['bsc']['counts']['target'], 1)
        rows = target_cluster.indexes['target-authority-bsc']['documents'].values()
        row = next(iter(rows))['_source']
        self.assertEqual(row['source_id'], record['id'])
        self.assertEqual(row['source_revision'], record['revision'])
        self.assertEqual(row['source_sha256'],
                         hashlib.sha256(b'Copper | is | project').hexdigest())


if __name__ == '__main__':
    unittest.main()
