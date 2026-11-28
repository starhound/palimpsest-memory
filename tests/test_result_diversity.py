"""Issue 26: actual isolated SQLite admission, not mocked usefulness."""
import json
import os
from pathlib import Path
import tempfile
import unittest
import uuid
from unittest.mock import patch

from palimpsest.identity import Identity
from palimpsest.service import Service
from palimpsest.store import Store
from tests import test_query_support


class ResultDiversityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = patch.dict(os.environ, {"PALIMPSEST_EMBEDDING_ENABLED": "0",
            "PALIMPSEST_MEMORY_BACKEND": "deterministic", "LANGFUSE_ENABLED": "0"})
        env.start()
        self.addCleanup(env.stop)
        self.store = Store(Path(self.tmp.name) / "memory.db", namespace="n", workspace="w",
                           freshness_policy={"version": "test", "rules": []})
        self.service = Service(self.store, require_principal=True)
        self.principal = Identity("reader", "test", "w")

    def fact(self, text, source="source:a", **kwargs):
        row = self.store.remember(text, source, t_valid="2000-01-01T00:00:00Z", **kwargs)
        # Synthetic evidence is explicitly admitted; legacy is now fail-closed.
        self.store.provenance_repair(row['id'], source_ref='test:synthetic:' + row['id'])
        return row

    def routes(self, query="Cedar backup", **kwargs):
        args = dict(query=query, diversity_policy={}, principal=self.principal, **kwargs)
        yield self.store.search(**args)
        yield self.store.search_hybrid(**args)
        args.pop("principal")
        for op in ("search", "search_hybrid"):
            yield self.service.dispatch(op, args, principal=self.principal)["results"]

    def test_duplicates_do_not_crowd_independent_evidence_and_distinct_fact(self):
        for i in range(8):
            self.fact("Cedar backup uses SQLite reliable durable local storage replica" + "." * (i + 1))
        independent = self.fact("Cedar backup uses SQLite reliable durable local storage replica", "source:b")
        distinct = self.fact("Cedar backup recovery requires offline checksum validation", "source:a")
        for rows in self.routes(limit=3):
            ids = {r["id"] for r in rows}
            self.assertIn(independent["id"], ids)
            self.assertIn(distinct["id"], ids)
            self.assertTrue(all(r["diversity"]["version"] == "result-diversity-v2" for r in rows))
            self.assertTrue(all(r["citation"] and r["query_support_evidence_ids"] for r in rows))

    def test_default_compatibility_and_deterministic_multibyte_ties(self):
        for i in range(5):
            self.fact("Cedar backup café 東京 état " + str(i))
        base = self.store.search("Cedar backup", limit=4)
        self.assertEqual(base, self.store.search("Cedar backup", limit=4, diversity_policy=None))
        self.assertNotIn("diversity", json.dumps(base))
        for query in ("Cedar backup", "café", "東京"):
            a = self.store.search(query, limit=4, diversity_policy={})
            self.assertTrue(a)
            self.assertEqual(a, self.store.search(query, limit=4, diversity_policy={}))
            self.assertEqual([r["id"] for r in a], sorted(r["id"] for r in a))

    def test_eligible_near_identical_alternative_is_not_deduplicated(self):
        for i in range(8):
            self.fact("Cedar backup uses SQLite reliable durable local storage replica" + "." * (i + 1))
        alternative = self.fact("Cedar backup uses PostgreSQL reliable durable local storage replica")
        for rows in self.routes(limit=2):
            self.assertIn(alternative["id"], {r["id"] for r in rows})

    def test_declared_alias_repetitions_do_not_crowd_evidence(self):
        fixtures = [(f'Cedar backup uses {engine} reliable durable local {database} replica',
                     'source:a', 'replica')
                    for engine in ('SQLite', 'sqlite3') for database in ('db', 'database')]
        fixtures += [(fixtures[0][0], 'source:b', 'separate-label'),
                     ('Cedar backup uses PostgreSQL reliable durable local database replica',
                      'source:a', 'alternative'),
                     ('Cedar backup recovery requires offline checksum validation',
                      'source:a', 'recovery')]
        labels = {}
        for index, (text, source, label) in enumerate(fixtures, 1):
            with patch('palimpsest.store.uuid.uuid4', return_value=uuid.UUID(int=index)):
                row = self.fact(text, source)
            labels[row['id']] = label
        for rows in self.routes(limit=4):
            self.assertEqual({labels[r['id']] for r in rows},
                             {'replica', 'separate-label', 'alternative', 'recovery'})
            self.assertTrue(all(r['diversity']['relative_relevance'] >= 0.5 for r in rows))
            self.assertTrue(all(r['diversity']['source_policy'] ==
                                'exact_label_not_verified_independence' for r in rows))
        legacy = self.store.search('Cedar backup', limit=4,
                                  diversity_policy={'version': 'result-diversity-v1'})
        self.assertLess(len({labels[r['id']] for r in legacy}), 4)

    def test_alias_rules_preserve_order_values_qualifiers_and_negation(self):
        texts = ('Cedar backup db retention is 30 days',
                 'Cedar backup database retention is 60 days',
                 'Cedar backup db retention is not 30 days',
                 'Cedar backup db retention is at least 30 days',
                 'Cedar backup Alice trusts Bob db',
                 'Cedar backup Bob trusts Alice database')
        for text in texts:
            self.fact(text)
        for rows in self.routes(limit=10):
            self.assertEqual(len(rows), len(texts))
            self.assertTrue(all(r['diversity']['same_source_near_duplicates'] == 0 for r in rows))

    def test_multiword_alias_and_complete_signature_bounds(self):
        for index, (left, right, duplicates) in enumerate((
                ('mcp endpoint', 'model context protocol endpoint', 1),
                (' '.join(['mcp'] * 42), ' '.join(['mcp'] * 42), 0),
                (' '.join(['word'] * 129), ' '.join(['word'] * 129), 0),
                ('é' * 2100, 'é' * 2100, 0))):
            query = f'Cedar backup boundary{index}'
            self.fact(query + ' ' + left + '.')
            self.fact(query + ' ' + right + '!!')
            for rows in self.routes(query=query, limit=2):
                self.assertEqual(len(rows), 2)
                self.assertEqual(rows[1]['diversity']['same_source_near_duplicates'], duplicates)

    def test_security_negative_queries_and_no_conflict_resurrection(self):
        good = self.fact("Cedar backup uses SQLite")
        for key, value in (("conflict_status", "unresolved"), ("conflict_status", "resolved_alternative"),
                           ("namespace", "foreign"), ("workspace", "foreign"),
                           ("provenance_complete", 0), ("support_score", 0),
                           ("provenance_status", "legacy"), ("provenance_status", "unverifiable"),
                           ("provenance_status", "superseded"), ("provenance_status", "unknown"),
                           ("category", "secret"), ("stale_status", "unverifiable"),
                           ("t_valid", "2999-01-01T00:00:00Z"), ("t_invalid", "2001-01-01T00:00:00Z")):
            bad = self.fact("Cedar backup EXCLUDED_SENTINEL " + key)
            with self.store._connection(write=True) as db:
                db.execute(f"UPDATE memories SET {key}=? WHERE id=?", (value, bad["id"]))
        self.fact("Cedar backup PRIVATE_SENTINEL", visibility="private", owner_agent="other", owner_deployment="test")
        for rows in self.routes(limit=10):
            self.assertEqual([r["id"] for r in rows], [good["id"]])
            self.assertNotIn("SENTINEL", json.dumps(rows))
        for query in ("Cedar backup launch approval", "the and who", '" OR NOT *', "unrelated azimuth"):
            for rows in self.routes(query=query):
                self.assertEqual(rows, [])

    def test_word_order_numbers_negation_and_bounded_candidate_window(self):
        texts = ('Cedar backup Alice trusts Bob', 'Cedar backup Bob trusts Alice',
                 'Cedar backup retention 30 days', 'Cedar backup retention 60 days',
                 'Cedar backup is encrypted', 'Cedar backup is not encrypted')
        for text in texts:
            self.fact(text)
        for rows in self.routes(limit=10):
            self.assertEqual(len(rows), len(texts))
            self.assertTrue(all(r['diversity']['same_source_near_duplicates'] == 0 for r in rows))
        for i in range(20):
            self.fact('Cedar backup repeated window ' + str(i))
        rows = self.store.search('Cedar backup', limit=8, diversity_policy={'candidate_limit': 8})
        self.assertEqual(len(rows), 8)
        self.assertTrue(all(r['diversity']['candidate_limit'] == 8 for r in rows))

    def test_one_hop_omitted_witness_citations_and_nonmutating_read(self):
        seed = self.fact("Atlas gateway owner is Mira")
        witness = self.fact("Mira belongs to Platform team")
        with self.store._connection() as db:
            before = list(db.iterdump())
        for rows in self.routes(query="Atlas gateway owner team", limit=1):
            self.assertEqual(len(rows), 1)
            self.assertEqual(set(rows[0]["query_support_evidence_ids"]), {seed["id"], witness["id"]})
            self.assertEqual({c["revision_id"] for c in rows[0]["diversity_evidence_citations"]},
                             {seed["id"], witness["id"]})
        with self.store._connection() as db:
            self.assertEqual(list(db.iterdump()), before)

    def test_validation_bounds_and_unsupported_combinations(self):
        self.fact("Cedar backup uses SQLite")
        bad_policies = (False, [], {"version": "future"}, {"candidate_limit": True},
                        {"candidate_limit": 257}, {"relevance_floor": float("nan")},
                        {"relevance_floor": 0.1}, {"oops": 1})
        for policy in bad_policies:
            for op in ("search", "search_hybrid"):
                with self.subTest(policy=policy, op=op), self.assertRaises(ValueError):
                    self.service.dispatch(op, {"query": "Cedar backup", "diversity_policy": policy}, principal=self.principal)
        for extra in ({"relationship_policy": {}}, {"overlap_start": "2020-01-01T00:00:00Z"}):
            with self.assertRaises(ValueError):
                self.store.search("Cedar backup", diversity_policy={}, **extra)
        with self.assertRaises(ValueError):
            self.store.search("Cedar backup", limit=5, diversity_policy={"candidate_limit": 4})
        with self.assertRaises(ValueError):
            self.service.dispatch("search_page", {"query": "Cedar backup", "diversity_policy": {}}, principal=self.principal)
        from palimpsest.search_pagination import search_page
        with self.assertRaises(ValueError):
            search_page(self.store, "Cedar backup", diversity_policy={})

    def test_relevance_floor_retains_top_and_does_not_invent_support(self):
        self.fact("Cedar backup Cedar backup Cedar backup")
        self.fact("Cedar backup " + " ".join("padding" + str(i) for i in range(200)))
        baseline = self.store.search("Cedar backup", limit=10)
        rows = self.store.search("Cedar backup", limit=10,
                                 diversity_policy={"relevance_floor": 1.0})
        self.assertTrue(rows)
        self.assertIn(baseline[0]["id"], {r["id"] for r in rows})
        self.assertTrue(all(r["diversity"]["relative_relevance"] >= 1.0 for r in rows))
        self.assertLess(len(rows), len(baseline))

    def test_work_budget_query_bytes_outer_transaction_and_provider_bypass(self):
        self.fact("Cedar backup café")
        with patch('palimpsest.result_diversity.MAX_SQL_STEPS', 0):
            with self.assertRaisesRegex(ValueError, 'work budget'):
                self.store.search('Cedar backup', diversity_policy={})
        self.assertTrue(self.store.search('Cedar backup', diversity_policy={}))
        with self.assertRaisesRegex(ValueError, '8192 bytes'):
            self.store.search('é' * 4097, diversity_policy={})
        with self.store.transaction():
            fresh = self.fact('Cedar backup outer transaction')
            with patch.object(self.service.research, 'configured_hybrid_search',
                              side_effect=AssertionError('provider route called')):
                rows = list(self.routes(limit=10))
            self.assertTrue(all(fresh['id'] in {r['id'] for r in result} for result in rows))
        self.assertIn(fresh['id'], {r['id'] for r in self.store.search('Cedar backup')})

    def test_real_conflict_abstention_then_confirmed_winner_only(self):
        left = self.fact('Cedar retention window is 30 days')
        right = self.fact('Cedar retention window is 60 days')
        with self.store._connection(write=True) as db:
            db.execute("UPDATE memories SET conflict_status='unresolved' WHERE id IN (?,?)",
                       (left['id'], right['id']))
        for rows in self.routes(query='Cedar retention window'):
            self.assertEqual(rows, [])
        review = self.service.dispatch('conflict_explain', {'left': left['id'], 'right': right['id']},
                                       principal=self.principal)
        self.service.dispatch('conflict_resolve', dict(left=left['id'], right=right['id'],
            winner=left['id'], authority='explicit-user-confirmation', confirmed=True,
            reason='Synthetic reviewer confirms the 30 day policy', citations=['test:policy'],
            source_hashes={k: v['evidence_hash'] for k, v in review['source_evidence'].items()},
            request_id='diversity-conflict-test'), principal=self.principal)
        for rows in self.routes(query='Cedar retention window'):
            self.assertEqual([r['id'] for r in rows], [left['id']])

    def test_versioned_evaluation_separates_metrics_and_retains_negative_controls(self):
        from palimpsest.diversity_evaluation import run_evaluation
        report = run_evaluation()
        self.assertEqual(report['version'], 'diversity-evaluation-v2')
        self.assertEqual(report['usefulness'], 'not_measured')
        self.assertTrue(report['unchanged_negative_corpus']['passed'])
        for observation in report['interfaces'].values():
            self.assertEqual(observation['diverse']['recall']['evidence_group_recall'], 1.0)
            self.assertEqual(observation['diverse']['diversity']['redundant_group_slots'], 0)
            self.assertEqual(observation['diverse']['unsupported_results']['returned'], 0)
            self.assertGreater(observation['delta']['recall'], 0)
            self.assertGreater(observation['legacy_delta']['recall'], 0)
            self.assertEqual(observation['legacy_delta']['unsupported_results'], 0)
            self.assertEqual(observation['delta']['unsupported_results'], 0)
        for observation in report['unchanged_negative_corpus']['interfaces'].values():
            self.assertEqual(observation['negative_metrics']['false_positives'], 0)
            self.assertEqual(observation['negative_metrics']['queries'], 36)
            self.assertEqual(observation['control_metrics']['recalled'], 8)


class DiversityWitnessGateTests(unittest.TestCase):
    """Run the established witness gate matrix with actual opt-in retrieval."""
    setUp = test_query_support.QuerySupportTests.setUp
    def remember(self, content, **kwargs):
        row = test_query_support.QuerySupportTests.remember(self, content, **kwargs)
        self.store.provenance_repair(row['id'], source_ref='test:synthetic-witness:' + row['id'])
        return row
    assert_abstains = test_query_support.QuerySupportTests.assert_abstains
    test_neighbor_witness_must_pass_every_existing_eligibility_gate = test_query_support.QuerySupportTests.test_neighbor_witness_must_pass_every_existing_eligibility_gate
    test_prefetch_and_age_suppression_remove_evidence_before_support = test_query_support.QuerySupportTests.test_prefetch_and_age_suppression_remove_evidence_before_support
    test_disconnected_candidates_cannot_manufacture_query_support = test_query_support.QuerySupportTests.test_disconnected_candidates_cannot_manufacture_query_support

    def routes(self):
        for search in test_query_support.QuerySupportTests.routes(self):
            yield lambda query, search=search, **kw: search(query, diversity_policy={}, **kw)


if __name__ == "__main__":
    unittest.main()
