"""Issue 28: isolated real FTS/Store/Service, never production fixtures."""
import json
import unittest
from unittest.mock import patch
from tests import test_query_support


class TypoFallbackTests(unittest.TestCase):
    setUp = test_query_support.QuerySupportTests.setUp
    remember = test_query_support.QuerySupportTests.remember

    def routes(self):
        return test_query_support.QuerySupportTests.routes(self)

    def test_single_edit_positives_and_exact_first(self):
        fact = self.remember("Cedar backup uses SQLite")
        for typo in ("bakcup", "bakup", "backkup", "backap"):
            for search in self.routes():
                self.assertEqual(search("Cedar " + typo), [])
                rows = search("Cedar " + typo, typo_policy={"terms": [typo]})
                self.assertEqual([r["id"] for r in rows], [fact["id"]])
                self.assertEqual(rows[0]["content"], fact["content"])
                self.assertEqual(rows[0]["citation"]["revision_id"], fact["id"])
                self.assertEqual(rows[0]["retrieval_method"], "bounded-typo-fallback")
                self.assertEqual(rows[0]["typo_retrieval"]["version"], "typo-fallback-v1")
        exact = self.remember("Cedar bakcup")
        for search in self.routes():
            rows = search("Cedar bakcup", typo_policy={"terms": ["bakcup"]}, limit=10)
            self.assertEqual([r["id"] for r in rows], [exact["id"]])
            self.assertEqual(rows[0]["retrieval_method"], "exact")

    def test_identifiers_names_paths_quotes_and_missing_predicates(self):
        for query, wrong in (("Cedar bakcup ID-123", "Cedar backup ID-124"),
                             ("Cedar bakcup /srv/a.db", "Cedar backup /srv/b.db"),
                             ("Cedar bakcup José", "Cedar backup Jose"),
                             ("Cedar bakcup ABC123", "Cedar backup abc123"),
                             ('Cedar bakcup "literal quote"', "Cedar backup literal quotes"),
                             ("Cedar bakcup Alpha_ID", "Cedar backup alpha_id"),
                             ("Cedar bakcup", "cedar backup"),
                             ("Cedar bakcup encryption key", "Cedar backup")):
            bad = self.remember(wrong)
            for search in self.routes():
                self.assertNotIn(bad["id"], [r["id"] for r in search(query, typo_policy={"terms": ["bakcup"]})])
        name = self.remember("Cedar backup", entities=["backup"])
        for search in self.routes():
            self.assertNotIn(name["id"], [r["id"] for r in search("Cedar bakcup", typo_policy={"terms": ["bakcup"]})])
        for term in ("ABC123", "Alpha_ID", "Cedar", "/srv/bakcup", "abc", "bаkcup"):
            with self.assertRaises(ValueError):
                self.store.search(term, typo_policy={"terms": [term]})

    def test_no_signal_unrelated_and_two_edit_negatives(self):
        self.remember("Cedar backup uses SQLite")
        for query, term in (("weather", "weather"), ("Cedar bxxkup", "bxxkup"),
                            ("Cedar bakcup voltage", "bakcup"), ("who is the", "backup")):
            for search in self.routes():
                if term not in query:
                    with self.assertRaises(ValueError):
                        search(query, typo_policy={"terms": [term]})
                else:
                    self.assertEqual(search(query, typo_policy={"terms": [term]}), [])

    def test_every_candidate_gate_and_prefetch(self):
        good = self.remember("Cedar backup")
        for field, value in (("namespace", "other"), ("workspace", "other"),
                             ("stale_status", "unverifiable"), ("category", "query_negative"),
                             ("category", "secret"), ("provenance_complete", 0),
                             ("support_score", 0), ("conflict_status", "unresolved"),
                             ("t_valid", "2999-01-01T00:00:00Z")):
            bad = self.remember("Cedar backup SENTINEL")
            with self.store._connection(write=True) as db:
                db.execute(f"UPDATE memories SET {field}=? WHERE id=?", (value, bad["id"]))
        self.remember("Cedar backup PRIVATE_SENTINEL", visibility="private", owner_agent="other", owner_deployment="other")
        for search in self.routes():
            rows = search("Cedar bakcup", typo_policy={"terms": ["bakcup"]})
            self.assertEqual([r["id"] for r in rows], [good["id"]])
            self.assertNotIn("SENTINEL", json.dumps(rows))

    def test_bounds_validation_provider_bypass_and_no_writes(self):
        fact = self.remember("Cedar backup")
        with self.store._connection() as db:
            before = list(db.iterdump())
        with patch.object(self.service.research, "configured_hybrid_search", side_effect=AssertionError("provider")):
            for search in self.routes():
                self.assertEqual([r["id"] for r in search("Cedar bakcup", typo_policy={"terms": ["bakcup"]})], [fact["id"]])
        with self.store._connection() as db:
            self.assertEqual(before, list(db.iterdump()))
        for policy in (False, {}, {"terms": ["bakcup"], "unknown": 1}, {"terms": ["bakcup"], "version": "v2"},
                       {"terms": ["bakcup"], "candidate_limit": True}, {"terms": ["bakcup"], "candidate_limit": 65},
                       {"terms": ["bakcup"], "max_work": 0}):
            with self.assertRaises(ValueError):
                self.store.search("Cedar bakcup", typo_policy=policy)
        for extra in ({"normalization_policy": {}}, {"relationship_policy": {}}, {"diversity_policy": {}},
                      {"overlap_start": "2000-01-01T00:00:00Z"}):
            with self.assertRaises(ValueError):
                self.store.search("Cedar bakcup", typo_policy={"terms": ["bakcup"]}, **extra)
        for op in ("search_page", "embedding_search"):  # temporal_graph_query retired in 0.6.0
            with self.assertRaises(ValueError):
                self.service.dispatch(op, {"query": "Cedar bakcup", "typo_policy": {"terms": ["bakcup"]}}, principal=self.principal)
        for key in ("max_work", "max_sql_steps"):
            with self.assertRaisesRegex(ValueError, "work budget"):
                self.store.search("Cedar bakcup", typo_policy={"terms": ["bakcup"], key: 1})
        with self.store.transaction():
            self.assertTrue(self.store.search("Cedar bakcup", typo_policy={"terms": ["bakcup"]}))

    def test_dense_bounded_window_determinism_and_single_word_recall(self):
        for i in range(80):
            self.remember("Cedar backup fixture" + str(i))
        for search in self.routes():
            rows = search("Cedar bakcup", limit=10, typo_policy={"terms": ["bakcup"], "candidate_limit": 3})
            self.assertEqual(len(rows), 3)
            self.assertTrue(rows[0]["typo_retrieval"]["candidate_limit_reached"])
            self.assertEqual(rows, search("Cedar bakcup", limit=10, typo_policy={"terms": ["bakcup"], "candidate_limit": 3}))
            self.assertTrue(search("bakcup", typo_policy={"terms": ["bakcup"]}))

    def test_unchanged_negative_labels_and_recall_controls_exact_and_perturbed(self):
        import re
        from palimpsest import retrieval
        from palimpsest.negative_query_evaluation import run_negative_query_evaluation
        from palimpsest.store import Store
        original_search, original_hybrid = Store.search, Store.search_hybrid

        def wrapped(method, perturb):
            def call(store, query, *args, **kwargs):
                if kwargs.get('typo_policy') is None:
                    match = next(m for m in re.finditer(r'\b[a-z]{5,24}\b', query)
                                 if len(retrieval.query_support_tokens(m.group())) == 1)
                    word = match.group()
                    if perturb:
                        # Deterministic adjacent transposition, not relabeling.
                        index = next(i for i in range(len(word) - 1) if word[i] != word[i + 1])
                        word = word[:index] + word[index + 1] + word[index] + word[index + 2:]
                        query = query[:match.start()] + word + query[match.end():]
                    kwargs['typo_policy'] = {'terms': [word]}
                return method(store, query, *args, **kwargs)
            return call

        for perturb in (False, True):
            with patch.object(Store, 'search', wrapped(original_search, perturb)), \
                    patch.object(Store, 'search_hybrid', wrapped(original_hybrid, perturb)):
                # Evaluation data belongs to the test checkout, not the installed runtime.
                from pathlib import Path
                corpus = Path(__file__).resolve().parents[1] / "evaluation/negative_queries_v1.json"
                report = run_negative_query_evaluation(corpus_path=corpus)
            self.assertTrue(report['passed'], report)
            self.assertEqual(report['dataset_sha256'], '4d1ce5a373c6963dffeefae5b7c9473a90c2ca65c7ce57023048f8decb7ff20f')
            for result in report['interfaces'].values():
                self.assertEqual(result['negative_metrics']['false_positives'], 0)
                self.assertEqual(result['negative_metrics']['queries'], 36)
                self.assertEqual(result['control_metrics']['recalled'], 8)

    def test_prefetch_retention_and_default_unchanged(self):
        ordinary = self.remember('Cedar backup', category='operational')
        expired = self.remember('Cedar backup expired')
        with self.store._connection(write=True) as db:
            db.execute('INSERT INTO retention(fact_id,expires_at,policy) VALUES(?,?,?)',
                       (expired['id'], '2001-01-01T00:00:00Z', 'suppress'))
        for search in self.routes():
            self.assertEqual(search('Cedar backup'), search('Cedar backup', typo_policy=None))
            self.assertEqual(search('Cedar bakcup', typo_policy={'terms': ['bakcup']}, prefetch=True), [])
            self.assertEqual([r['id'] for r in search('Cedar bakcup', typo_policy={'terms': ['bakcup']})], [ordinary['id']])
        response = self.service.dispatch('search', {'query': 'Cedar bakcup voltage', 'typo_policy': {'terms': ['bakcup']}}, principal=self.principal)
        self.assertEqual(response['retrieval_status'], 'insufficient_evidence')
        self.assertTrue(response['typo_retrieval']['fallback_attempted'])

    def test_fallback_does_not_pool_relationship_or_disconnected_predicates(self):
        self.remember('Atlas gateway owner is Mira')
        self.remember('Mira belongs to Platform team')
        for search in self.routes():
            self.assertTrue(search('Atlas gateway owner team', typo_policy={'terms': ['gateway']}))
            self.assertEqual(search('Atlas gatweay owner team', typo_policy={'terms': ['gatweay']}), [])
        self.remember('Cedar backup. ' + 'x' * 16400)
        for search in self.routes():
            self.assertEqual(search('Cedar bakcup', typo_policy={'terms': ['bakcup']}), [])

    def test_ineligible_exact_does_not_suppress_fallback_and_historical_gates(self):
        good = self.remember('Cedar backup')
        exact = self.remember('Cedar bakcup')
        with self.store._connection(write=True) as db:
            db.execute("UPDATE memories SET stale_status='unverifiable' WHERE id=?", (exact['id'],))
            db.execute("UPDATE memories SET t_invalid='2002-01-01T00:00:00Z' WHERE id=?", (good['id'],))
        for search in self.routes():
            self.assertEqual(search('Cedar bakcup', typo_policy={'terms': ['bakcup']}), [])
            rows = search('Cedar bakcup', typo_policy={'terms': ['bakcup']}, as_of='2001-01-01T00:00:00Z')
            self.assertEqual([r['id'] for r in rows], [good['id']])
            self.assertEqual(rows[0]['retrieval_method'], 'bounded-typo-fallback')

    def test_cursor_refusal_preserves_snapshot_and_maximum_variant_bound(self):
        self.remember('Cedar backup')
        self.remember('Cedar backup second')
        page = self.service.dispatch('search_page', {'query': 'Cedar', 'limit': 1}, principal=self.principal)
        self.assertIsNotNone(page['next_cursor'])
        from palimpsest.search_pagination import search_page
        def persisted():
            with self.store._connection() as db:
                return [line for line in db.iterdump() if not any(table in line for table in ('audit_chain', 'audit_events'))]
        before = persisted()
        for extra in ({}, {'cursor': page['next_cursor']}):
            with self.assertRaises(ValueError):
                self.service.dispatch('search_page', dict(query='Cedar', typo_policy={'terms': ['bakcup']}, **extra), principal=self.principal)
            with self.assertRaises(ValueError):
                search_page(self.store, 'Cedar', typo_policy={'terms': ['bakcup']}, **extra)
        self.assertEqual(before, persisted())
        word = 'abcdefghijklmnopqrstuvwx'
        self.remember(word[:-1] + 'z')
        for search in self.routes():
            rows = search(word, typo_policy={'terms': [word]})
            self.assertTrue(rows)
            self.assertLessEqual(rows[0]['typo_retrieval']['variant_count'], 2048)
            self.assertLessEqual(rows[0]['typo_retrieval']['total_direct_candidates'], 128)


if __name__ == "__main__":
    unittest.main()
