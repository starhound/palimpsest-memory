import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from palimpsest.identity import Identity
from palimpsest.service import Service
from palimpsest.store import Store


def remember_fixture(store, content, **kwargs):
    """Explicitly accept this synthetic fixture, not every legacy Store row."""
    row = store.remember(content, source="evaluation:fixture", **kwargs)
    store.provenance_repair(row["id"], source_ref="tests/test_relationship_retrieval.py",
                            user_confirmed=True)
    return row


class RelationshipRetrievalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / "memory.sqlite3", namespace="eval", workspace="w")
        remember_fixture(self.store, "Atlas gateway owner is Mira")
        remember_fixture(self.store, "Mira belongs to Platform team")

    def test_relational_query_includes_one_hop_entity_evidence(self):
        rows = self.store.search(
            "Who owns the Atlas gateway and which team is that owner in?",
            limit=8, resolve=False,
        )
        contents = [row["content"] for row in rows]
        self.assertIn("Atlas gateway owner is Mira", contents)
        self.assertIn("Mira belongs to Platform team", contents)
        self.assertEqual(rows[0]["content"], "Atlas gateway owner is Mira")
        self.assertEqual(rows[0]["retrieval_path"], "direct")
        self.assertEqual(rows[0]["retrieval_metadata_version"], "retrieval-v2")
        linked = next(row for row in rows if row["content"] == "Mira belongs to Platform team")
        self.assertEqual(linked["retrieval_path"], "entity-neighbor")
        self.assertEqual(linked["retrieval_metadata_version"], "retrieval-v2")
        self.assertEqual(linked["entity_bridge"], "Mira")

    def test_service_hybrid_search_preserves_relationship_provenance(self):
        with patch.dict(os.environ, {
            "PALIMPSEST_EMBEDDING_ENABLED": "0",
            "PALIMPSEST_MEMORY_BACKEND": "deterministic",
        }):
            service = Service(self.store)
            rows = service.dispatch("search_hybrid", {
                "query": "Who owns the Atlas gateway and which team is that owner in?",
                "limit": 8,
            })["results"]
        linked = next(row for row in rows if row["content"] == "Mira belongs to Platform team")
        self.assertEqual(linked["retrieval_path"], "entity-neighbor")
        self.assertEqual(linked["entity_bridge"], "Mira")
        self.assertEqual(linked["retrieval_metadata_version"], "retrieval-v2")

    def test_non_relational_query_does_not_expand_entity_neighbors(self):
        rows = self.store.search("What is the Atlas gateway?", limit=8, resolve=False)
        self.assertEqual([row["content"] for row in rows], ["Atlas gateway owner is Mira"])

    def test_entity_expansion_obeys_prefetch_operational_filter(self):
        remember_fixture(self.store, "Mira belongs to On-call Operations team", category="operational")
        query = "Who owns the Atlas gateway and which team is that owner in?"
        ordinary = self.store.search(query, limit=8, resolve=False, prefetch=False)
        prefetch = self.store.search(query, limit=8, resolve=False, prefetch=True)
        self.assertIn("Mira belongs to On-call Operations team", [row["content"] for row in ordinary])
        self.assertNotIn("Mira belongs to On-call Operations team", [row["content"] for row in prefetch])

    def test_entity_expansion_never_exceeds_requested_limit(self):
        rows = self.store.search(
            "Who owns the Atlas gateway and which team is that owner in?",
            limit=1, resolve=False,
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["content"], "Atlas gateway owner is Mira")

    def test_entity_expansion_respects_as_of_validity(self):
        with tempfile.TemporaryDirectory() as td:
            store = Store(Path(td) / "temporal.sqlite3", namespace="eval", workspace="w")
            remember_fixture(store, "Atlas gateway owner is Mira",
                           t_valid="2026-01-01T00:00:00Z")
            remember_fixture(store, "Mira belongs to Platform team",
                           t_valid="2026-06-01T00:00:00Z")
            query = "Who owns the Atlas gateway and which team is that owner in?"
            early = store.search(query, limit=8, resolve=False,
                                 as_of="2026-05-01T00:00:00Z")
            late = store.search(query, limit=8, resolve=False,
                                as_of="2026-07-01T00:00:00Z")
            self.assertNotIn("Mira belongs to Platform team", [row["content"] for row in early])
            self.assertIn("Mira belongs to Platform team", [row["content"] for row in late])

    def test_ambiguous_subjects_require_stable_visible_selection_before_expansion(self):
        atlas = remember_fixture(self.store, "Vega station owner is Mira", entities=["Vega", "Mira"])
        orion = remember_fixture(self.store, "Orion server owner is Mira", entities=["Orion", "Mira"])
        platform = remember_fixture(self.store, "Mira belongs to Platform team", entities=["Mira", "Platform"])
        query = "Who owns Mira and which team is Mira in?"

        unselected = self.store.search(query, limit=8, resolve=False)
        direct = {row['id'] for row in unselected if row['retrieval_path'] == 'direct'}
        self.assertTrue({atlas['id'], orion['id']} <= direct)
        self.assertNotIn(platform['id'], {row['id'] for row in unselected
                                          if row.get('retrieval_path') == 'entity-neighbor'})
        self.assertTrue(unselected[0]['subject_disambiguation']['selection_required'])
        self.assertIn(atlas['id'], unselected[0]['subject_disambiguation']['candidate_ids'])
        self.assertIn(orion['id'], unselected[0]['subject_disambiguation']['candidate_ids'])

        unselected_multihop = self.store.search(query, limit=8, resolve=False, relationship_policy={})
        self.assertNotIn(platform['id'], {row['id'] for row in unselected_multihop
                                          if row.get('retrieval_path') == 'entity-neighbor'})
        self.assertTrue(unselected_multihop.metadata['truncated'] is False)

        selected = self.store.search(query, limit=8, resolve=False, subject_id=atlas['id'])
        selected_ids = {row['id'] for row in selected}
        self.assertIn(atlas['id'], selected_ids)
        self.assertIn(platform['id'], selected_ids)
        self.assertNotIn(orion['id'], selected_ids)
        self.assertTrue(all(row['subject_disambiguation']['selected_id'] == atlas['id'] for row in selected))

        selected_multihop = self.store.search(query, limit=8, resolve=False,
                                               relationship_policy={}, subject_id=atlas['id'])
        self.assertNotIn(orion['id'], {row['id'] for row in selected_multihop})
        self.assertIn(atlas['id'], {row['id'] for row in selected_multihop})
        self.assertIn(platform['id'], {row['id'] for row in selected_multihop})

    def test_subject_selection_cannot_probe_or_widen_principal_scope(self):
        visible = remember_fixture(self.store, "Vega station owner is Mira", entities=["Vega", "Mira"])
        hidden = remember_fixture(self.store, "Vega station owner is Mira", entities=["Vega", "Mira"])
        with self.store._connection(write=True) as db:
            db.execute("UPDATE memories SET visibility='private',owner_agent='other',owner_deployment='d' WHERE id=?",
                       (hidden['id'],))
        query = "Who owns the Vega station?"
        rows = self.store.search(query, resolve=False, principal=Identity('caller', 'd', 'w'))
        self.assertIn(visible['id'], {row['id'] for row in rows})
        self.assertNotIn(hidden['id'], {row['id'] for row in rows})
        self.assertEqual(self.store.search(query, resolve=False, principal=Identity('caller', 'd', 'w'),
                                           subject_id=hidden['id']), [])

    def test_service_search_accepts_subject_selection(self):
        atlas = remember_fixture(self.store, "Vega station owner is Mira", entities=["Vega", "Mira"])
        remember_fixture(self.store, "Orion server owner is Mira", entities=["Orion", "Mira"])
        query = "Who owns Mira?"
        with patch.dict(os.environ, {
            "PALIMPSEST_EMBEDDING_ENABLED": "0",
            "PALIMPSEST_MEMORY_BACKEND": "deterministic",
        }):
            service = Service(self.store)
            for op in ('search', 'search_hybrid'):
                result = service.dispatch(op, {
                    'query': query, 'subject_id': atlas['id'], 'resolve': False})
                self.assertEqual(result['retrieval_status'], 'supported')
                self.assertTrue(all(row['subject_disambiguation']['selected_id'] == atlas['id']
                                    for row in result['results']))

    def test_store_hybrid_search_accepts_temporal_as_of(self):
        with tempfile.TemporaryDirectory() as td:
            store = Store(Path(td) / "hybrid-temporal.sqlite3", namespace="eval", workspace="w")
            remember_fixture(store, "Atlas gateway timeout is 45 seconds effective June 2026",
                             t_valid="2026-06-01T00:00:00Z")
            query = "Which Atlas gateway timeout was valid?"
            early = store.search_hybrid(query, limit=8, resolve=False,
                                        as_of="2026-05-01T00:00:00Z")
            late = store.search_hybrid(query, limit=8, resolve=False,
                                       as_of="2026-07-01T00:00:00Z")
            self.assertEqual(early, [])
            self.assertTrue(late)

    def test_service_hybrid_search_preserves_temporal_as_of(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {
            "PALIMPSEST_EMBEDDING_ENABLED": "0",
            "PALIMPSEST_MEMORY_BACKEND": "deterministic",
        }):
            store = Store(Path(td) / "service-temporal.sqlite3", namespace="eval", workspace="w")
            remember_fixture(store, "Atlas gateway timeout is 45 seconds effective June 2026",
                             t_valid="2026-06-01T00:00:00Z")
            service = Service(store)
            query = "Which Atlas gateway timeout was valid?"
            early = service.dispatch("search_hybrid", {
                "query": query, "limit": 8, "as_of": "2026-05-01T00:00:00Z",
            })["results"]
            late = service.dispatch("search_hybrid", {
                "query": query, "limit": 8, "as_of": "2026-07-01T00:00:00Z",
            })["results"]
            self.assertEqual(early, [])
            self.assertTrue(late)

    def test_service_embedding_search_preserves_principal_visibility(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {
            "PALIMPSEST_EMBEDDING_ENABLED": "0",
            "PALIMPSEST_MEMORY_BACKEND": "deterministic",
        }):
            store = Store(Path(td) / "embedding-scope.sqlite3", namespace="eval", workspace="w")
            own = remember_fixture(store, "Mira private preference is YAML",
                                 visibility="private", owner_agent="agent", owner_deployment="deploy")
            other = remember_fixture(store, "Mira private preference is XML",
                                   visibility="private", owner_agent="other", owner_deployment="other")
            service = Service(store)
            principal = Identity("agent", "deploy", "w")
            rows = service.dispatch("embedding_search", {
                "query": "Mira private preference", "limit": 5,
            }, principal=principal)["results"]
            ids = [row["id"] for row in rows]
            self.assertIn(own["id"], ids)
            self.assertNotIn(other["id"], ids)

    def test_service_embedding_search_accepts_as_of_and_prefetch(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {
            "PALIMPSEST_EMBEDDING_ENABLED": "0",
            "PALIMPSEST_MEMORY_BACKEND": "deterministic",
        }):
            store = Store(Path(td) / "embedding-temporal.sqlite3", namespace="eval", workspace="w")
            remember_fixture(store, "Atlas gateway timeout is 45 seconds effective June 2026",
                             t_valid="2026-06-01T00:00:00Z")
            service = Service(store)
            query = "Which Atlas gateway timeout was valid?"
            early = service.dispatch("embedding_search", {
                "query": query, "limit": 5, "as_of": "2026-05-01T00:00:00Z", "prefetch": True,
            })["results"]
            late = service.dispatch("embedding_search", {
                "query": query, "limit": 5, "as_of": "2026-07-01T00:00:00Z", "prefetch": True,
            })["results"]
            self.assertEqual(early, [])
            self.assertTrue(late)

    def test_entity_expansion_does_not_leak_private_neighbor(self):
        with self.store._connection(write=True) as db:
            private = self.store._insert(
                db, "Mira belongs to Secret Operations team", "evaluation:fixture", "general",
                visibility="private", owner_agent="other-agent", owner_deployment="other-deploy",
            )
        self.store.provenance_repair(private["id"], source_ref="tests/test_relationship_retrieval.py",
                                     user_confirmed=True)
        rows = self.store.search(
            "Who owns the Atlas gateway and which team is that owner in?",
            limit=8, resolve=False,
        )
        self.assertNotIn(private["id"], [row["id"] for row in rows])


if __name__ == "__main__":
    unittest.main()
