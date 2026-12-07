"""Same-query SQLite/native typed recall differential, with no search service."""
import copy
import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from palimpsest.opensearch_authority import OpenSearchAuthority
from palimpsest.opensearch_hms import OpenSearchBSC
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified
from tests.test_opensearch_authority import Embeddings, OpenSearchFixture


class ProjectionFixture(OpenSearchFixture):
    def _request(self, method, path, body=None, *, with_status=False, **kwargs):
        result = super()._request(method, path, body, **kwargs)
        if not with_status:
            return result
        if method != 'GET':
            raise AssertionError('expected a projection read')
        if path == '' and self.mapping is None:
            return 404, {'status': 404, 'error': {'type': 'index_not_found_exception', 'index': self.index}}
        if path.startswith('/_doc/') and path.removeprefix('/_doc/') not in self.documents:
            return 404, result
        return 200, result


class TypedPrefetchTests(unittest.TestCase):
    def test_typed_recall_matches_sqlite_with_or_without_projection(self):
        scope = {'namespace': 'synthetic', 'workspace': 'typed-prefetch'}
        for kind, args, content, value in (
            ('association', ('Cedar', 'owner'), 'Cedar | owner | Mira', 'Mira'),
            ('association', ('Cedar', 'step:2'), 'Cedar | step:2 | Launch', 'Launch'),
            ('sequence', ('Cedar',), 'Cedar | step:2 | Launch', 'Launch'),
        ):
            for category in ('general', 'operational'):
                with self.subTest(kind=kind, args=args, category=category), tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
                    namespace, workspace = scope['namespace'], scope['workspace']
                    sqlite = Store(Path(directory) / 'memory.db', namespace, workspace)
                    authority = OpenSearchAuthority(ProjectionFixture(), Embeddings(), namespace, workspace,
                                                    operational=True)
                    authority.initialize()
                    sqlite_row = remember_verified(sqlite, content, 'fixture', category=category)
                    native_row = authority.remember(content, 'fixture', category=category)
                    native = OpenSearchBSC(authority)
                    # The fixture backend is shallow-copied by OpenSearchBSC;
                    # use a separate document map just as the real indices do.
                    native.backend.documents = {}
                    native.backend.mapping = None
                    key = native._key(native_row['id'], native_row['revision'])
                    unprojected = {}
                    for projection in ('missing_index', 'missing_doc', 'present'):
                        if projection == 'missing_doc':
                            native.initialize()
                        elif projection == 'present':
                            self.assertEqual(native.write(native_row['id'])['id'], key)
                        projection_state = copy.deepcopy((native.backend.mapping, native.backend.documents,
                                                          native.backend.next_sequence))
                        source_state = copy.deepcopy((authority.backend.mapping, authority.backend.documents,
                                                      authority.backend.next_sequence))
                        for prefetch in (False, True):
                            with self.subTest(projection=projection, prefetch=prefetch):
                                eligible = not prefetch or category == 'general'
                                options = dict(limit=1, prefetch=prefetch)
                                local = getattr(sqlite, f'bsc_{kind}_recall')(*args, **options)
                                with (patch.object(native.backend, '_request', wraps=native.backend._request) as request,
                                      patch.object(authority.backend, '_request',
                                                   wraps=authority.backend._request) as source_request):
                                    remote = getattr(native, f'recall_{kind}')(*args, **options)
                                expected_reads = [('GET', '')] if eligible else []
                                if eligible and projection != 'missing_index':
                                    expected_reads.append(('GET', '/_doc/' + key))
                                self.assertEqual([c.args[:2] for c in request.call_args_list], expected_reads)
                                for c in source_request.call_args_list:
                                    method, path = c.args[:2]
                                    self.assertTrue(method == 'GET' or (
                                        method == 'POST' and path.partition('?')[0] in ('/_search', '/_mget')
                                    ), (method, path))
                                self.assertEqual((native.backend.mapping, native.backend.documents,
                                                  native.backend.next_sequence), projection_state)
                                self.assertEqual((authority.backend.mapping, authority.backend.documents,
                                                  authority.backend.next_sequence), source_state)
                                if projection == 'missing_index':
                                    unprojected[prefetch] = remote
                                self.assert_packet(local, kind, sqlite_row, value, scope, eligible)
                                self.assert_packet(remote, kind, native_row, value, scope, eligible)
                                if projection == 'present':
                                    self.assertEqual(remote, unprojected[prefetch])

    def assert_packet(self, packet, kind, source, value, scope, supported):
        self.assertEqual(packet['retrieval_status'], 'supported' if supported else 'insufficient_evidence')
        self.assertEqual(packet['abstention_reason'], None if supported else f'no_eligible_literal_{kind}')
        self.assertEqual(packet['observed_result_count'], int(supported))
        self.assertEqual(packet['omitted_result_count'], 0)
        expected = dict(scope, id=source['id'], content=source['content'], value=value,
                        source_content_sha256=hashlib.sha256(source['content'].encode()).hexdigest())
        if 'revision' in source:
            expected['revision'] = source['revision']
        self.assertEqual([{k: row[k] for k in expected} for row in packet['results']],
                         [expected] if supported else [])
