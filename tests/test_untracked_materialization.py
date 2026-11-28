"""Untracked remote writes must not poison rerank eligibility silently."""
import tempfile
from pathlib import Path
import unittest
from unittest.mock import Mock
from palimpsest.store import Store
from palimpsest.research import ResearchLayer
from tests.retention_fixtures import remember_verified
from tests.test_hms_vector_fusion import Provider

class UntrackedMaterializationTests(unittest.TestCase):
    def test_refuse_write_before_embedding_or_creating_unknown_cleanup_job(self):
        with tempfile.TemporaryDirectory() as d:
            store=Store(Path(d)/'db');layer=ResearchLayer(store);provider=Provider();layer.vector_provider=provider
            backend=Mock();backend.get.return_value=None;layer.vector_store=backend
            remember_verified(store,'Cedar owner is Nia.','synthetic')
            # Fixture classification helpers may invalidate existing rows; clear
            # only synthetic setup jobs to isolate the materialization transition.
            with store._connection(write=True) as db:db.execute('DELETE FROM forget_cleanup_jobs')
            result=layer.embed_current_memories()
            self.assertEqual(result['status'],'unsupported-destination')
            self.assertEqual(result['reason'],'stable-cleanup-identity-required')
            self.assertEqual(result['embedded'],0)
            backend.upsert.assert_not_called();self.assertEqual(provider.calls,[])
            with store._connection() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM forget_cleanup_jobs').fetchone()[0],0)
    def test_unknown_historical_job_is_not_cleared_by_refusal(self):
        with tempfile.TemporaryDirectory() as d:
            store=Store(Path(d)/'db');layer=ResearchLayer(store);layer.vector_provider=Provider();layer.vector_store=Mock()
            fact=remember_verified(store,'Cedar owner is Nia.','synthetic')
            from palimpsest.vector_invalidation import enqueue
            with store._connection(write=True) as db:enqueue(store,db,fact['id'])
            layer.embed_current_memories()
            with store._connection() as db:self.assertEqual(db.execute('SELECT unknown_target FROM forget_cleanup_jobs WHERE fact_id=?',(fact['id'],)).fetchone()[0],1)
