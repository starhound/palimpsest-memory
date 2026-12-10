"""Offline parity for current-search retention, not migration or erasure."""
import copy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from palimpsest.identity import Identity
from palimpsest.opensearch_authority import OpenSearchAuthority
from palimpsest.service import Service
from palimpsest.store import Store
from tests.retention_fixtures import repair_verified
from tests.test_opensearch_authority import Embeddings, OpenSearchFixture


class RetentionSuppressionParity(unittest.TestCase):
    def test_current_search_suppresses_at_expiry_without_erasing_payload(self):
        before = '2099-01-01T23:59:59Z'
        expiry = '2099-01-02T00:00:00Z'
        after = '2099-01-02T00:00:01Z'
        deadline = '2099-01-02T01:00:00+01:00'
        expiring = 'Copper Orchid expiring'
        survivor = 'Copper Orchid survivor'
        owner = Identity('owner', 'deploy', 'w')
        backend = OpenSearchFixture()
        native = OpenSearchAuthority(backend, Embeddings(), 'retention-fixture', 'w')
        native.initialize()
        with tempfile.TemporaryDirectory() as tmp:
            local = Store(Path(tmp) / 'memory.db', namespace='retention-fixture', workspace='w')
            with patch.dict('os.environ', {'PALIMPSEST_EMBEDDING_ENABLED': '0',
                                          'PALIMPSEST_LANGFUSE_ENABLED': '0'}):
                service = Service(local)
            with patch.object(local, '_now', return_value=before), patch(
                'palimpsest.opensearch_authority._now', return_value=before
            ):
                # SQLite retention requires an owner; create native records separately.
                local_ids, native_ids = {}, {}
                for content in (expiring, survivor):
                    row = service.dispatch('remember', dict(
                        content=content, source='user', category='fact', visibility='private'), principal=owner)
                    local_ids[content] = repair_verified(service, row, owner)['id']
                    native_ids[content] = native.remember(content, 'user', category='fact')['id']
                self.assertEqual(service.dispatch('set_retention', dict(
                    fact_id=local_ids[expiring], expires_at=deadline, policy='suppress'), principal=owner),
                    {'fact_id': local_ids[expiring], 'expires_at': deadline, 'policy': 'suppress'})
                native.set_retention(native_ids[expiring], deadline, expected_revision=1)

            with local._connection() as db:
                local_before = list(db.iterdump())
            native_before = copy.deepcopy(backend.documents)
            sequence = backend.next_sequence
            self.assertEqual(native_before[native_ids[expiring]]['_source']['content'], expiring)
            self.assertIn(expiring, '\n'.join(local_before))
            for now, expected in ((before, (expiring, survivor)), (expiry, (survivor,)), (after, (survivor,))):
                with self.subTest(now=now), patch.object(local, '_now', return_value=now), patch(
                    'palimpsest.opensearch_authority._now', return_value=now
                ):
                    local_rows = service.dispatch('search', {'query': 'Copper Orchid'}, principal=owner)['results']
                    with patch('sqlite3.connect', side_effect=AssertionError('no SQLite fallback')), patch.object(
                        native, '_write', side_effect=AssertionError('search must not write')
                    ):
                        native_rows = native.search('Copper Orchid')
                    self.assertCountEqual([(row['id'], row['content']) for row in local_rows],
                                          [(local_ids[content], content) for content in expected])
                    self.assertCountEqual([(row['id'], row['content']) for row in native_rows],
                                          [(native_ids[content], content) for content in expected])
                    self.assertEqual(backend.documents, native_before)
                    self.assertEqual(backend.next_sequence, sequence)
                    with local._connection() as db:
                        self.assertEqual(list(db.iterdump()), local_before)
