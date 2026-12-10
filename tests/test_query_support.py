"""Query predicate support over authorized one-hop evidence, not overlap scores."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from palimpsest.identity import Identity
from palimpsest.retrieval import query_support_decision
from palimpsest.service import Service
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified


class QuerySupportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = patch.dict(os.environ, {"PALIMPSEST_EMBEDDING_ENABLED": "0",
                                     "PALIMPSEST_MEMORY_BACKEND": "deterministic"})
        env.start()
        self.addCleanup(env.stop)
        self.store = Store(Path(self.tmp.name) / "memory.sqlite3", namespace="n", workspace="w",
                           freshness_policy={"version": "disabled-test", "rules": []})
        self.service = Service(self.store, require_principal=True)
        self.principal = Identity("agent", "deploy", "w")

    def remember(self, content, source="test:query-support", **kwargs):
        # Store.remember persists explicit legacy provenance; the shared gate
        # (retrieval.provenance_decision) refuses it until a real repair, so
        # admit synthetic fixtures through that lifecycle, not around it.
        kwargs.setdefault("t_valid", "2000-01-01T00:00:00Z")
        return remember_verified(self.store, content, source, **kwargs)

    def routes(self):
        yield lambda q, **kw: self.store.search(q, **kw)
        yield lambda q, **kw: self.store.search_hybrid(q, **kw)
        for operation in ("search", "search_hybrid"):
            yield lambda q, operation=operation, **kw: self.service.dispatch(
                operation, dict(query=q, **kw), principal=self.principal)["results"]

    def assert_abstains(self, query, **kwargs):
        for index, search in enumerate(self.routes()):
            with self.subTest(route=index, query=query):
                self.assertEqual(search(query, **kwargs), [])

    def test_typed_no_signal_and_missing_predicate(self):
        empty = query_support_decision("what is the?", ["Atlas gateway owner is Mira"])
        self.assertFalse(empty.supported)
        self.assertEqual(empty.rejection_reasons, ("no_query_signal",))
        missing = query_support_decision("Atlas owner azimuth", ["Atlas gateway owner is Mira"])
        self.assertFalse(missing.supported)
        self.assertEqual(missing.missing_tokens, ("azimuth",))
        self.assertEqual(missing.threshold_version, "query-support-v1")

    def test_arbitrary_missing_modifiers_are_not_query_blacklisted(self):
        self.remember("Cedar backup uses SQLite")
        for predicate in ("azimuth", "checksum", "habitat", "encryption key", "and encryption key"):
            self.assert_abstains("Cedar backup " + predicate)
        self.remember("Cedar backup encryption key is stored offline")
        for search in self.routes():
            self.assertTrue(search("Cedar backup encryption key"))

    def test_declared_aliases_and_relation_forms_work_in_both_directions(self):
        for query, content in (("sqlite3", "SQLite"), ("SQLite", "sqlite3"),
                               ("db", "database"), ("database", "db"),
                               ("MCP", "model context protocol"),
                               ("model context protocol", "MCP"),
                               ("Who owns Cedar?", "Cedar owner is Mira"),
                               ("Cedar owner", "Mira owns Cedar"),
                               ("Mira member", "Mira belongs to Platform")):
            with self.subTest(query=query, content=content):
                fact = self.remember(content)
                for search in self.routes():
                    self.assertIn(fact["id"], [row["id"] for row in search(query)])

    def test_prefix_coincidence_is_not_predicate_support(self):
        self.remember("Cedar backup encryption keynote is tomorrow")
        self.assert_abstains("Cedar backup encryption key")

    def test_exact_verb_inflection_does_not_admit_related_nouns_or_missing_predicates(self):
        self.remember('The Cedar probe entrance is marked on the left edge.')
        query = 'From which edge does the Cedar probe enter?'
        self.assert_abstains(query)
        fact = self.remember('The Cedar probe enters from the left edge.')
        for search in self.routes():
            self.assertEqual([row['id'] for row in search(query)], [fact['id']])
        self.assert_abstains('How high above the deck does the Cedar probe enter?')

    def test_current_record_is_not_proof_of_current_approval(self):
        self.remember('The formerly approved valve for Cedar pump was V-3.')
        query = 'Which valve is currently approved for Cedar pump?'
        self.assert_abstains(query)
        current = self.remember('The currently approved valve for Cedar pump is V-7.')
        for search in self.routes():
            self.assertEqual([row['id'] for row in search(query)], [current['id']])

    def test_one_hop_packet_can_cover_a_single_relational_request(self):
        seed = self.remember("Atlas gateway owner is Mira")
        neighbor = self.remember("Mira belongs to Platform team")
        for search in self.routes():
            rows = search("Atlas gateway owner team", limit=8)
            self.assertEqual({row["id"] for row in rows}, {seed["id"], neighbor["id"]})
            self.assertTrue(all(row["query_support_version"] == "query-support-v3" for row in rows))
            self.assertTrue(all(set(row["query_support_evidence_ids"]) == {seed["id"], neighbor["id"]}
                                for row in rows))
        # One missing requested predicate is not repaired by an entity bridge.
        self.assert_abstains("Atlas gateway owner team birthday")

    def test_disconnected_candidates_cannot_manufacture_query_support(self):
        self.remember("Atlas gateway owner is Mira")
        self.remember("Nora belongs to Platform team")
        self.assert_abstains("Atlas gateway owner team")

    def test_two_hop_evidence_cannot_manufacture_query_support(self):
        self.remember("Atlas gateway owner is Mira")
        self.remember("Mira belongs to Platform team")
        self.remember("Platform team currency is EUR")
        self.assert_abstains("Atlas gateway owner team currency")

    def test_declared_entity_metadata_without_textual_bridge_is_not_evidence(self):
        self.remember("Atlas gateway owner is Mira")
        self.remember("Nora belongs to Platform team", entities=["Mira", "Nora", "Platform"])
        self.assert_abstains("Atlas gateway owner team")

    def test_support_reads_do_not_change_persisted_memory(self):
        self.remember("Atlas gateway owner is Mira")
        self.remember("Mira belongs to Platform team")
        with self.store._connection() as db:
            before = list(db.iterdump())
        self.store.search("Atlas gateway owner team")
        self.store.search_hybrid("Atlas gateway owner birthday")
        with self.store._connection() as db:
            self.assertEqual(list(db.iterdump()), before)

    def test_anaphoric_second_clause_requires_first_subject_and_bridge(self):
        owner = self.remember("Atlas gateway owner is Mira")
        self.remember("Nora belongs to Secret team")
        query = "Who owns Atlas gateway and which team is that owner in?"
        for search in self.routes():
            self.assertEqual([row["id"] for row in search(query)], [owner["id"]])

    def test_neighbor_witness_must_pass_every_existing_eligibility_gate(self):
        self.remember("Atlas gateway owner is Mira")
        neighbor = self.remember("Mira belongs to Platform team")
        query = "Atlas gateway owner team"
        mutations = (
            {"visibility": "private", "owner_agent": "other", "owner_deployment": "other"},
            {"workspace": "other"}, {"namespace": "other"},
            {"provenance_complete": 0}, {"support_score": 0.1},
            {"stale_status": "superseded"}, {"stale_status": "unverifiable"},
            {"conflict_status": "unresolved"}, {"category": "secret"},
            {"category": "query_negative"}, {"status": "tombstoned"},
            {"t_valid": "2999-01-01T00:00:00Z"},
            {"t_invalid": "2001-01-01T00:00:00Z"},
        )
        with self.store._connection() as db:
            original = dict(db.execute("SELECT * FROM memories WHERE id=?", (neighbor["id"],)).fetchone())
        for values in mutations:
            with self.subTest(values=values):
                with self.store._connection(write=True) as db:
                    db.execute("UPDATE memories SET " + ",".join(key + "=?" for key in values) + " WHERE id=?",
                               (*values.values(), neighbor["id"]))
                self.assert_abstains(query)
                with self.store._connection(write=True) as db:
                    db.execute("UPDATE memories SET " + ",".join(key + "=?" for key in values) + " WHERE id=?",
                               (*(original[key] for key in values), neighbor["id"]))
        with self.store._connection(write=True) as db:
            db.execute("INSERT INTO retention VALUES(?,?,?)", (neighbor["id"], "2001-01-01T00:00:00Z", "suppress"))
        self.assert_abstains(query)

    def test_prefetch_and_age_suppression_remove_evidence_before_support(self):
        self.remember("Atlas gateway owner is Mira")
        neighbor = self.remember("Mira belongs to Platform team", category="operational")
        query = "Atlas gateway owner team"
        self.assert_abstains(query, prefetch=True)
        from palimpsest.freshness import FreshnessPolicy
        self.store.freshness_policy = FreshnessPolicy({"version": "query-age-v1", "rules": [
            {"category": "operational", "suppress_after_days": 1}]})
        with self.store._connection(write=True) as db:
            db.execute("UPDATE memories SET created_at=? WHERE id=?", ("2000-01-01T00:00:00Z", neighbor["id"]))
        self.assert_abstains(query)

    def test_supported_hit_is_selected_after_rejecting_overlap_decoys(self):
        wanted = self.remember("Cedar backup encryption key is offline")
        for _ in range(8):
            self.remember("Cedar backup Cedar backup encryption keynote")
        for search in self.routes():
            self.assertEqual([row["id"] for row in search("Cedar backup encryption key", limit=1)], [wanted["id"]])

    def test_service_uses_existing_typed_abstention_on_all_ranked_routes(self):
        self.remember("Cedar backup uses SQLite")
        for operation in ("search", "search_hybrid", "embedding_search"):
            result = self.service.dispatch(operation, {"query": "Cedar backup azimuth"}, principal=self.principal)
            self.assertEqual(result["results"], [])
            self.assertEqual(result["retrieval_status"], "insufficient_evidence")
            self.assertEqual(result["abstention_reason"], "no_eligible_evidence")


if __name__ == "__main__":
    unittest.main()
