"""Same-query SQLite/native typed recall differential, with no search service."""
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


class TypedPrefetchTests(unittest.TestCase):
    def test_projection_and_prefetch_are_independent_eligibility_gates(self):
        scope = {'namespace': 'synthetic', 'workspace': 'typed-prefetch'}
        for kind, args, content, value in (
            ('association', ('Cedar', 'owner'), 'Cedar | owner | Mira', 'Mira'),
            ('sequence', ('Cedar',), 'Cedar | step:2 | Launch', 'Launch'),
        ):
            for category in ('general', 'operational'):
                with self.subTest(kind=kind, category=category), tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
                    namespace, workspace = scope['namespace'], scope['workspace']
                    sqlite = Store(Path(directory) / 'memory.db', namespace, workspace)
                    authority = OpenSearchAuthority(OpenSearchFixture(), Embeddings(), namespace, workspace,
                                                    operational=True)
                    authority.initialize()
                    sqlite_row = remember_verified(sqlite, content, 'fixture', category=category)
                    native_row = authority.remember(content, 'fixture', category=category)
                    native = OpenSearchBSC(authority)
                    # The fixture backend is shallow-copied by OpenSearchBSC;
                    # use a separate document map just as the real indices do.
                    native.backend.documents = {}
                    native.backend.mapping = None
                    native.initialize()
                    key = native._key(native_row['id'], native_row['revision'])
                    for projection in (False, True):
                        if projection:
                            self.assertEqual(native.write(native_row['id'])['id'], key)
                        saved = native.backend.documents.copy()
                        for prefetch in (False, True):
                            with self.subTest(projection=projection, prefetch=prefetch):
                                eligible = not prefetch or category == 'general'
                                options = dict(limit=1, prefetch=prefetch)
                                local = getattr(sqlite, f'bsc_{kind}_recall')(*args, **options)
                                with patch.object(native.backend, '_request', wraps=native.backend._request) as request:
                                    remote = getattr(native, f'recall_{kind}')(*args, **options)
                                self.assert_packet(local, kind, sqlite_row, value, scope, eligible)
                                self.assert_packet(remote, kind, native_row, value, scope, eligible and projection)
                                self.assertEqual([c.args[:2] for c in request.call_args_list],
                                                 [('GET', ''), ('GET', '/_doc/' + key)] if eligible else [])
                                self.assertEqual(native.backend.documents, saved)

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
