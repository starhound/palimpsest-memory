"""Logical retention purge parity; not physical erasure from disk or backups."""
import os
import tempfile
from pathlib import Path
from unittest.mock import patch

from palimpsest.identity import Identity
from palimpsest.opensearch_authority import OpenSearchAuthority
from palimpsest.service import Service
from palimpsest.store import Store
from tests.test_opensearch_authority import Embeddings, OpenSearchFixture
from tests.test_opensearch_retention_receipt import DisposableRetentionOpenSearch


class RetentionCutoffParity(DisposableRetentionOpenSearch):
    def test_fixture_cutoff_parity(self):
        native = OpenSearchAuthority(OpenSearchFixture(), Embeddings(), 'retention-fixture', 'w')
        native.initialize()
        self.assert_cutoff_parity(native)

    def test_live_cutoff_parity(self):
        self.assert_cutoff_parity(self.open_retention_authority())

    def assert_cutoff_parity(self, native):
        backend = native.backend

        cutoff = '2099-01-02T00:00:00Z'
        deadlines = ('2099-01-01T23:59:59Z', cutoff, '2099-01-02T00:00:01Z')
        payloads = ('Copper Orchid before', 'Copper Orchid boundary', 'Copper Orchid after')
        owner = Identity('owner', 'deploy', 'w')
        with tempfile.TemporaryDirectory(dir=os.environ.get('RUNNER_TEMP') or None) as tmp:
            path = Path(tmp) / 'memory.db'
            local = Store(path, namespace='retention-fixture', workspace='w')
            service = Service(local)
            local_ids, native_ids = [], []
            for payload, deadline in zip(payloads, deadlines, strict=True):
                local_id = service.dispatch('remember', dict(content=payload, source='user',
                                                             visibility='private'), principal=owner)['id']
                service.dispatch('set_retention', dict(fact_id=local_id, expires_at=deadline), principal=owner)
                local_ids.append(local_id)
                native_id = native.remember(payload, 'user')['id']
                native.set_retention(native_id, deadline, expected_revision=1)
                native_ids.append(native_id)

            for now, count in zip(deadlines, (1, 2, 3), strict=True):
                self.assertEqual(local.retention_preview(now, principal=owner)['counts']['eligible'], count)
                preview = native.retention_preview(now)
                self.assertCountEqual([item['id'] for item in preview['items']], native_ids[:count])

            def execute(store, preview, **kwargs):
                return store.retention_execute(cutoff, preview['policy_version'],
                                               preview['preview_hash'], True, 'cutoff', **kwargs)

            local_plan = local.retention_preview(cutoff, principal=owner)
            native_plan = native.retention_preview(cutoff)
            local_result = execute(local, local_plan, principal=owner)
            native_result = execute(native, native_plan)
            self.assertEqual(native_result['counts']['tombstoned'], 2)

            local = Store(path, namespace='retention-fixture', workspace='w')
            native = OpenSearchAuthority(backend, Embeddings(), native.namespace, native.workspace)
            self.assertEqual(local.retention_preview(cutoff, principal=owner)['counts']['eligible'], 0)
            self.assertEqual(native.retention_preview(cutoff)['counts']['eligible'], 0)
            with local._connection() as db:
                sqlite_before = list(db.iterdump())
            before = [backend._request('GET', '/_doc/' + ident) for ident in native_ids]
            self.assertEqual(execute(local, local_plan, principal=owner), local_result)
            with patch.object(native, '_write', side_effect=AssertionError('replay must not write')):
                self.assertEqual(execute(native, native_plan), native_result)
            after = [backend._request('GET', '/_doc/' + ident) for ident in native_ids]
            self.assertEqual(after, before)

            with local._connection() as db:
                sqlite_after = list(db.iterdump())
                self.assertEqual(sqlite_after, sqlite_before)
                dump = '\n'.join(sqlite_after)
                for ident in local_ids[:2]:
                    row = db.execute('SELECT conflict_status FROM memories WHERE id=?', (ident,)).fetchone()
                    self.assertEqual(row['conflict_status'], 'retention_purged')
            for ident, payload, doc in zip(native_ids[:2], payloads[:2], after[:2], strict=True):
                self.assertNotIn(payload, dump)
                source = doc['_source']
                self.assertEqual(source['state'], 'expired')
                self.assertTrue({'content', 'vector', 'history'}.isdisjoint(source))
                with self.assertRaisesRegex(ValueError, 'memory not available'):
                    native.inspect(ident)
            self.assertIn(payloads[2], dump)
            with patch('palimpsest.opensearch_authority._now', return_value=cutoff):
                self.assertEqual(native.inspect(native_ids[2])['content'], payloads[2])
