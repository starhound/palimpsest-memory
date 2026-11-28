"""Provenance eligibility must agree before ranking and after optional work."""
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from palimpsest.identity import Identity
from palimpsest.retrieval import support_decision
from palimpsest.service import Service
from palimpsest.store import Store
from palimpsest.vector_store import SQLiteVectorStore
from tests.retention_fixtures import bind_synthetic_write, drain_repair


class SyntheticProvider:
    model_id = 'eligibility-fixture-v1'
    dimension = 2

    def __init__(self, fail=False, hook=None):
        self.fail = fail
        self.hook = hook
        self.calls = []

    def embed(self, texts):
        self.calls.append(list(texts))
        if self.hook:
            self.hook()
        if self.fail:
            raise RuntimeError('synthetic provider unavailable')
        return SimpleNamespace(model_id=self.model_id, dimension=self.dimension,
                               normalized=True, vectors=[(1., 0.) for _ in texts])


class UnverifiableRetrievalTests(unittest.TestCase):
    query = 'synthetic eligibility beacon'

    def setUp(self):
        env = patch.dict(os.environ, {
            'PALIMPSEST_MEMORY_BACKEND': 'deterministic',
            'PALIMPSEST_EMBEDDING_ENABLED': '0', 'REMOTE_GPU_EMBEDDING_URL': '',
            'PALIMPSEST_LANGFUSE_ENABLED': '0', 'LANGFUSE_ENABLED': '0',
        })
        env.start()
        self.addCleanup(env.stop)
        for target in ('socket.create_connection', 'socket.socket.connect', 'socket.socket.connect_ex'):
            trap = patch(target, side_effect=AssertionError('network forbidden'))
            trap.start()
            self.addCleanup(trap.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(Path(tmp.name) / 'synthetic.sqlite3', namespace='n', workspace='w')
        self.service = Service(self.store, require_principal=True,
                               tracer=SimpleNamespace(enabled=False))
        self.actor = Identity('reviewer', 'fixture', 'w')
        self.fact = self.store.remember(self.query, 'synthetic-test')
        self.ident = self.fact['id']
        self.backend = SQLiteVectorStore(str(Path(tmp.name) / 'synthetic-vectors.sqlite3'))
        self.addCleanup(self.backend.close)
        bind_synthetic_write(self.store, self.fact, self.backend)
        self.service.dispatch('provenance_repair', {
            'id': self.ident, 'source_ref': 'synthetic-evidence:1',
        }, principal=self.actor)
        drain_repair(self.store, self.backend, self.actor)

    def update(self, **values):
        with self.store._connection(write=True) as db:
            db.execute('UPDATE memories SET ' + ','.join(k + '=?' for k in values) + ' WHERE id=?',
                       (*values.values(), self.ident))

    def inspect(self):
        return self.service.dispatch('provenance_inspect', {'id': self.ident}, principal=self.actor)

    def vector_backend(self):
        return self.backend

    def materialize_vector(self):
        # Exercise a real disposable destination and durable intent. An unbound
        # SimpleNamespace backend must not discharge unknown historical jobs.
        from palimpsest.research import ResearchLayer
        layer = ResearchLayer(self.store)
        layer.vector_store = self.backend
        layer.vector_provider = SyntheticProvider()
        self.assertEqual(layer.embed_current_memories(principal=self.actor)['embedded'], 1)

    def routes(self, **kwargs):
        return {
            'store-search': lambda: self.store.search(self.query, principal=self.actor, **kwargs),
            'store-hybrid': lambda: self.store.search_hybrid(self.query, principal=self.actor, **kwargs),
            **{op: (lambda op=op: self.service.dispatch(op, dict(query=self.query, **kwargs),
                                                       principal=self.actor)['results'])
               for op in ('search', 'search_hybrid', 'embedding_search')},
        }

    def assert_routes(self, expected, **kwargs):
        for name, route in self.routes(**kwargs).items():
            with self.subTest(route=name, context=kwargs):
                self.assertEqual(self.ident in [r['id'] for r in route()], expected)

    def test_fresh_verified_baseline_then_unverifiable_is_excluded(self):
        self.assertEqual(self.inspect()['classification'], 'verified')
        self.assertTrue(self.inspect()['eligible'])
        self.assert_routes(True)
        self.update(provenance_status='unverifiable')
        self.assertEqual(self.inspect()['classification'], 'unverifiable')
        self.assertFalse(self.inspect()['eligible'])
        self.assert_routes(False)

    def test_all_unverified_states_and_explicit_legacy_policy(self):
        cases = [
            ({'provenance_status': 'legacy'}, 'repairable'),
            ({'provenance_status': 'unknown'}, 'unverifiable'),
            ({'provenance_status': ''}, 'unverifiable'),
            ({'provenance_status': 'future-provenance-state'}, 'unverifiable'),
            ({'provenance_status': 'superseded'}, 'superseded'),
            ({'provenance_complete': 0}, 'repairable'),
            ({'provenance_complete': '0'}, 'repairable'),
            ({'stale_status': 'unverifiable'}, 'unverifiable'),
            ({'stale_status': 'unknown'}, 'unverifiable'),
            ({'stale_status': ''}, 'unverifiable'),
            ({'stale_status': 'superseded'}, 'superseded'),
            ({'status': 'superseded'}, 'superseded'),
            ({'status': 'deleted'}, 'permanently_ineligible'),
            ({'status': 'tombstoned'}, 'permanently_ineligible'),
            ({'superseded_by': 'synthetic-successor'}, 'superseded'),
        ]
        cases += [({'category': c}, 'permanently_ineligible') for c in
                  ('secret', 'prompt_injection', 'do_not_remember', 'deleted', 'query_negative')]
        for changes, classification in cases:
            with self.subTest(changes=changes):
                self.update(provenance_status='verified', provenance_complete=1,
                            stale_status='current', category='general', status='active', superseded_by=None)
                self.assert_routes(True)
                self.update(**changes)
                self.assertEqual(self.inspect()['classification'], classification)
                self.assertFalse(self.inspect()['eligible'])
                self.assert_routes(False)

    def test_verified_imported_and_omitted_legacy_columns_keep_compatibility(self):
        for status in ('verified', 'imported'):
            for stale in ('current', 'revalidated'):
                with self.subTest(status=status, stale=stale):
                    self.update(provenance_status=status, stale_status=stale)
                    self.assertTrue(self.inspect()['eligible'])
                    self.assert_routes(True)
        # Historical callers omit status columns; completeness is still explicit.
        self.assertTrue(support_decision({'provenance_complete': True}).supported)
        self.assertFalse(support_decision({'provenance_complete': False}).supported)
        # Only absent historical columns get defaults, not explicit unknowns.
        for column in ('provenance_status', 'stale_status'):
            for value in (None, ''):
                with self.subTest(column=column, value=value):
                    self.assertFalse(support_decision({'provenance_complete': True, column: value}).supported)

    def test_rejection_reasons_do_not_mislabel_complete_unverifiable_as_incomplete(self):
        row = dict(self.fact, provenance_complete=1, provenance_status='unverifiable')
        decision = support_decision(row)
        self.assertFalse(decision.supported)
        self.assertTrue(decision.provenance_complete)
        self.assertIn('provenance_unverifiable', decision.rejection_reasons)
        self.assertNotIn('provenance_incomplete', decision.rejection_reasons)
        row['provenance_status'] = 'legacy'
        self.assertIn('provenance_legacy', support_decision(row).rejection_reasons)
        row.update(provenance_status='verified', provenance_complete=0)
        self.assertIn('provenance_incomplete', support_decision(row).rejection_reasons)
        row.update(provenance_complete=1, provenance_status='SYNTHETIC_PRIVATE_STATE')
        self.assertEqual(support_decision(row).rejection_reasons, ('provenance_unverifiable',))

    def test_entity_neighbor_and_its_evidence_packet_share_the_gate(self):
        owner = self.store.remember('Atlas gateway owner is Mira', 'synthetic-test')
        team = self.store.remember('Mira belongs to Platform team', 'synthetic-test')
        for fact in (owner, team):
            self.store.provenance_repair(fact['id'], user_confirmed=True)
        query = 'Who owns the Atlas gateway and which team is that owner in?'
        for op in ('search', 'search_hybrid'):
            with self.subTest(operation=op):
                args = dict(query=query, limit=8)
                baseline = self.service.dispatch(op, args, principal=self.actor)['results']
                self.assertIn(team['id'], [r['id'] for r in baseline])
                with self.store._connection(write=True) as db:
                    db.execute('UPDATE memories SET provenance_status=? WHERE id=?',
                               ('unverifiable', team['id']))
                rows = self.service.dispatch(op, args, principal=self.actor)['results']
                self.assertNotIn(team['id'], [r['id'] for r in rows])
                self.assertTrue(all(team['id'] not in r.get('query_support_evidence_ids', []) for r in rows))
                with self.store._connection(write=True) as db:
                    db.execute('UPDATE memories SET provenance_status=? WHERE id=?', ('verified', team['id']))

    def test_provider_and_vector_failure_cannot_reintroduce_ineligible_candidates(self):
        # Only disposable SQLite and a bounded synthetic provider are used.
        backend = self.vector_backend()
        for fail in (False, True):
            with self.subTest(provider_fails=fail):
                provider = SyntheticProvider(fail=fail)
                self.service.research.vector_provider = provider
                self.service.research.vector_store = backend
                self.update(provenance_status='verified')
                self.assertEqual(self.service.research.forget_cleanup_process()['pending'], 0)
                self.materialize_vector()
                self.assert_routes(True)
                self.assertTrue(provider.calls)
                self.update(provenance_status='unverifiable')
                self.assert_routes(False)

    def test_late_provider_change_is_rechecked_even_on_fallback(self):
        self.assert_routes(True)
        provider = SyntheticProvider(fail=True, hook=lambda: self.update(provenance_status='unverifiable'))
        self.service.research.vector_provider = provider
        self.service.research.vector_store = self.vector_backend()
        for op in ('search_hybrid', 'embedding_search'):
            with self.subTest(operation=op):
                self.update(provenance_status='verified')
                self.assertEqual(self.service.research.forget_cleanup_process()['pending'], 0)
                self.materialize_vector()
                result = self.service.dispatch(op, {'query': self.query}, principal=self.actor)
                self.assertFalse(self.inspect()['eligible'])
                self.assertEqual(result['results'], [])

    def test_vector_backend_failure_uses_only_eligible_store_candidates(self):
        self.service.research.vector_provider = SyntheticProvider()
        backend = self.vector_backend()
        self.service.research.vector_store = backend
        self.assertEqual(self.service.research.forget_cleanup_process()['pending'], 0)
        self.materialize_vector()
        with patch.object(backend, 'get', side_effect=RuntimeError('synthetic backend unavailable')):
            self.assert_routes(True)
            self.update(provenance_status='unverifiable')
            self.assert_routes(False)

    def test_store_and_public_hybrid_recheck_after_native_ranking(self):
        from palimpsest import holographic
        original = holographic.encode_text
        def invalidate(text, *args, **kwargs):
            self.update(provenance_status='unverifiable')
            return original(text, *args, **kwargs)
        for public in (False, True):
            with self.subTest(public=public):
                self.update(provenance_status='verified')
                self.assert_routes(True)
                with patch.object(holographic, 'encode_text', side_effect=invalidate) as encoded:
                    rows = (self.service.dispatch('search_hybrid', {'query': self.query},
                                                  principal=self.actor)['results']
                            if public else self.store.search_hybrid(self.query))
                self.assertTrue(encoded.called, 'late invalidation must actually execute')
                self.assertEqual(rows, [])
                self.assertFalse(self.inspect()['eligible'])

    def test_historical_revision_retains_temporal_exception_not_unverifiable_exception(self):
        self.update(t_valid='2020-01-01T00:00:00Z')
        replacement = self.store.correct(self.ident, self.query + ' revised', 'synthetic-correction')
        self.update(t_invalid='2022-01-01T00:00:00Z')
        with self.store._connection(write=True) as db:
            db.execute('UPDATE memories SET t_valid=? WHERE id=?',
                       ('2022-01-01T00:00:00Z', replacement['id']))
        self.assertEqual(self.inspect()['classification'], 'superseded')
        self.assert_routes(True, as_of='2021-01-01T00:00:00Z')
        self.update(provenance_status='unverifiable')
        self.assert_routes(False, as_of='2021-01-01T00:00:00Z')
        self.update(provenance_status='verified')
        self.assert_routes(True, as_of='2021-01-01T00:00:00Z')
        self.assert_routes(False, as_of='2023-01-01T00:00:00Z')


if __name__ == '__main__':
    unittest.main()
