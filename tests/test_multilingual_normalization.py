"""Issue 27: real isolated FTS/Store/Service regressions."""
import json
import unittest
from unittest.mock import patch
from tests import test_query_support


class MultilingualNormalizationTests(unittest.TestCase):
    setUp = test_query_support.QuerySupportTests.setUp
    remember = test_query_support.QuerySupportTests.remember

    def routes(self):
        for search in test_query_support.QuerySupportTests.routes(self):
            yield lambda query, search=search, **kw: search(query, normalization_policy={"language": "fr", "terms": ["café"]}, **kw)

    def test_mixed_language_scripts_and_composed_decomposed_accents(self):
        for text, query in (("東京 café backup", "東京 cafe backup"),
                            ("東京 cafe\u0301 backup", "東京 café backup"),
                            ("東京 café backup", "東京 cafe\u0301 backup"),
                            ("Москва café backup", "Москва cafe backup")):
            fact = self.remember(text)
            for search in self.routes():
                rows = search(query, limit=100)
                self.assertIn(fact["id"], [r["id"] for r in rows])
                row = next(r for r in rows if r["id"] == fact["id"])
                self.assertEqual(row["content"], text)
                self.assertEqual(row["normalization"]["version"], "multilingual-normalization-v1")
                self.assertEqual(row["citation"]["revision_id"], fact["id"])

    def test_default_unchanged_exact_priority_and_no_writes(self):
        source = "source:/srv/Café_ABC123/東京 — quoted evidence"
        exact = self.remember("Cedar cafe backup", source)
        self.remember("Cedar café backup café backup café")
        baseline = self.store.search("Cedar cafe backup")
        self.assertEqual(baseline, self.store.search("Cedar cafe backup", normalization_policy=None))
        with self.store._connection() as db:
            before = list(db.iterdump())
        for search in self.routes():
            rows = search("Cedar cafe backup", limit=1)
            self.assertEqual([r["id"] for r in rows], [exact["id"]])
            self.assertTrue(rows[0]["normalization"]["exact_support"])
            self.assertEqual(rows[0]["source"], source)
        with self.store._connection() as db:
            self.assertEqual(before, list(db.iterdump()))

    def test_identifiers_paths_names_and_quotes_are_exact(self):
        for query, wrong in (("café ID-123", "café ID-124"),
                             ("café /srv/café.db", "café /srv/cafe.db"),
                             ("café Alpha_ID", "café alpha_id"),
                             ("café José", "café Jose"),
                             ('café "café evidence"', 'café cafe evidence'),
                             ("café ABC123", "café abc123"),
                             ("café Αlpha", "café Alpha")):
            bad = self.remember(wrong)
            for search in self.routes():
                self.assertNotIn(bad["id"], [r["id"] for r in search(query, limit=100)])
            good = self.remember(query.replace('"', ''))
            for search in self.routes():
                self.assertIn(good["id"], [r["id"] for r in search(query, limit=100)])

    def test_no_translation_transliteration_or_missing_predicate(self):
        self.remember("Cedar café backup 東京 Москва")
        for query in ("Cedar café encryption key", "Cedar coffee backup", "Cedar kafe backup",
                      "Cedar café Tokyo", "Cedar café Moskva", "Cedar café bаckup"):
            for search in self.routes():
                self.assertEqual(search(query), [])
        self.remember("Cedar résumé backup")
        for search in self.routes():
            self.assertEqual(search("Cedar resume backup"), [])

    def test_scope_private_stale_negative_and_temporal_gates(self):
        good = self.remember("Cedar café backup")
        for field, value in (("namespace", "other"), ("workspace", "other"),
                             ("stale_status", "unverifiable"), ("category", "query_negative"),
                             ("category", "secret"), ("provenance_complete", 0),
                             ("support_score", 0), ("conflict_status", "unresolved"),
                             ("t_valid", "2999-01-01T00:00:00Z")):
            bad = self.remember("Cedar café backup SENTINEL")
            with self.store._connection(write=True) as db:
                db.execute(f"UPDATE memories SET {field}=? WHERE id=?", (value, bad["id"]))
        self.remember("Cedar café backup PRIVATE_SENTINEL", visibility="private", owner_agent="other", owner_deployment="other")
        for search in self.routes():
            rows = search("Cedar cafe backup")
            self.assertEqual([r["id"] for r in rows], [good["id"]])
            self.assertNotIn("SENTINEL", json.dumps(rows))

    def test_validation_bounds_combinations_and_cursor_refusal_without_writes(self):
        self.remember("Cedar café backup")
        policies = (False, [], {}, {"language": "xx"}, {"language": "fr", "terms": ["José"]},
                    {"language": "fr", "terms": ["résumé"]}, {"language": "fr", "terms": ["café"], "version": "future"},
                    {"language": "fr", "terms": ["café"], "unknown": 1})
        for policy in policies:
            for op in ("search", "search_hybrid"):
                with self.subTest(policy=policy, op=op), self.assertRaises(ValueError):
                    self.service.dispatch(op, {"query": "cafe", "normalization_policy": policy}, principal=self.principal)
        for extra in ({"diversity_policy": {}}, {"relationship_policy": {}}, {"overlap_start": "2000-01-01T00:00:00Z"}):
            with self.assertRaises(ValueError):
                self.store.search("cafe", normalization_policy={"language": "fr", "terms": ["café"]}, **extra)
        with self.assertRaisesRegex(ValueError, "8192"):
            self.store.search("é" * 4097, normalization_policy={"language": "fr", "terms": ["café"]})
        from palimpsest.search_pagination import search_page
        self.remember("Cedar backup second page")
        page = self.service.dispatch("search_page", {"query": "Cedar", "limit": 1}, principal=self.principal)
        self.assertIsNotNone(page["next_cursor"])
        def persisted_memory_and_cursor():
            with self.store._connection() as db:
                return [line for line in db.iterdump() if not any(
                    table in line for table in ("audit_chain", "audit_events"))]
        before = persisted_memory_and_cursor()
        for extra in ({}, {"cursor": page["next_cursor"]}):
            with self.assertRaises(ValueError):
                self.service.dispatch("search_page", dict(query="Cedar", normalization_policy={"language": "fr", "terms": ["café"]}, **extra), principal=self.principal)
            with self.assertRaises(ValueError):
                search_page(self.store, "Cedar", normalization_policy={"language": "fr", "terms": ["café"]}, **extra)
        self.assertEqual(before, persisted_memory_and_cursor())

    def test_selected_words_used_as_names_and_explicit_entity_names_remain_exact(self):
        for text, query, entities in (("Café backup", "cafe backup", None),
                                      ("Cafe backup", "café backup", None),
                                      ("café backup", "cafe backup", ["café"]),
                                      ("cafe backup", "café backup", ["cafe"])):
            fact = self.remember(text, entities=entities)
            for search in self.routes():
                self.assertNotIn(fact["id"], [r["id"] for r in search(query, limit=100)])
                self.assertIn(fact["id"], [r["id"] for r in search(text, limit=100)])

    def test_punctuation_single_names_and_parent_paths(self):
        for text, query in (("café.", "cafe"), ("cafe!", "café"),
                            ("Café", "Café"), ("Cafe", "Cafe"),
                            ("café /srv/../café.db", "cafe /srv/../café.db")):
            fact = self.remember(text)
            for search in self.routes():
                self.assertIn(fact["id"], [r["id"] for r in search(query, limit=100)])
        wrong = self.remember("café /srv/café.db")
        for search in self.routes():
            self.assertNotIn(wrong["id"], [r["id"] for r in search("cafe /srv/../café.db", limit=100)])

    def test_normalized_one_hop_requires_the_authorized_witness(self):
        seed = self.remember("Atlas café owner is Mira")
        witness = self.remember("Mira belongs to Platform team")
        for search in self.routes():
            rows = search("Atlas cafe owner team", limit=10)
            self.assertEqual({r["id"] for r in rows}, {seed["id"], witness["id"]})
            self.assertTrue(all(set(r["query_support_evidence_ids"]) == {seed["id"], witness["id"]} for r in rows))
        with self.store._connection(write=True) as db:
            db.execute("UPDATE memories SET stale_status='unverifiable' WHERE id=?", (witness["id"],))
        for search in self.routes():
            self.assertEqual(search("Atlas cafe owner team"), [])

    def test_work_budget_recovery_outer_transaction_and_strict_bounds(self):
        self.remember("Cedar café backup")
        with patch("palimpsest.multilingual_normalization.MAX_SQL_STEPS", 0):
            with self.assertRaisesRegex(ValueError, "work budget"):
                self.store.search("Cedar cafe backup", normalization_policy={"language": "fr", "terms": ["café"]})
        self.assertTrue(self.store.search("Cedar cafe backup", normalization_policy={"language": "fr", "terms": ["café"]}))
        with self.store.transaction():
            fact = self.remember("Cedar café backup transaction")
            for search in self.routes():
                self.assertIn(fact["id"], [r["id"] for r in search("Cedar cafe backup transaction")])
        for value in (True, 0, 101):
            with self.assertRaises(ValueError):
                self.store.search("cafe", limit=value, normalization_policy={"language": "fr", "terms": ["café"]})

    def test_unchanged_negative_corpus_with_policy_enabled(self):
        from palimpsest.negative_query_evaluation import run_negative_query_evaluation
        from palimpsest.store import Store
        search, hybrid = Store.search, Store.search_hybrid
        def normalized_search(store, *args, **kwargs):
            kwargs.setdefault("normalization_policy", {"language": "fr", "terms": ["café"]})
            return search(store, *args, **kwargs)
        def normalized_hybrid(store, *args, **kwargs):
            kwargs.setdefault("normalization_policy", {"language": "fr", "terms": ["café"]})
            return hybrid(store, *args, **kwargs)
        with patch.object(Store, "search", normalized_search), patch.object(Store, "search_hybrid", normalized_hybrid):
            report = run_negative_query_evaluation()
        self.assertTrue(report["passed"], report)
        self.assertEqual(report["dataset_sha256"], "4d1ce5a373c6963dffeefae5b7c9473a90c2ca65c7ce57023048f8decb7ff20f")
        for result in report["interfaces"].values():
            self.assertEqual(result["negative_metrics"]["false_positives"], 0)
            self.assertEqual(result["negative_metrics"]["queries"], 36)
            self.assertEqual(result["control_metrics"]["recalled"], 8)

    def test_spanish_spelling_and_provider_bypass(self):
        fact = self.remember("東京 configuración backup")
        with patch.object(self.service.research, "configured_hybrid_search", side_effect=AssertionError("provider called")):
            for op in ("search", "search_hybrid"):
                rows = self.service.dispatch(op, dict(query="東京 configuracion backup",
                    normalization_policy={"language": "es", "terms": ["configuración"]}), principal=self.principal)["results"]
                self.assertEqual([r["id"] for r in rows], [fact["id"]])


if __name__ == "__main__":
    unittest.main()
