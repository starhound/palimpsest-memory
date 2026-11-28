"""Issue 29 acceptance gaps: real predicate admission and finite rule controls."""
import unittest
from unittest.mock import patch

from tests import test_query_support

POLICY = {"version": "query-expansion-v1", "aliases": ["postgres-engine"]}
QUERY = "Cedar postgres database"


class ExpansionAcceptanceTests(unittest.TestCase):
    setUp = test_query_support.QuerySupportTests.setUp
    remember = test_query_support.QuerySupportTests.remember
    routes = test_query_support.QuerySupportTests.routes

    def test_paths_and_multilingual_quotes_cannot_supply_alias_evidence(self):
        for text in ("Cedar database /srv/engine:postgresql",
                     "Cedar database ./engine:postgresql",
                     "Cedar database ../engine:postgresql",
                     "Cedar database 「postgresql」",
                     "Cedar database 『postgresql』",
                     "Cedar database «postgresql»"):
            fact = self.remember(text)
            for route in self.routes():
                with self.subTest(text=text):
                    rows = route(QUERY, expansion_policy=POLICY)
                    self.assertNotIn(fact["id"], [r["id"] for r in rows])
        for query in ("Cedar database /srv/engine:postgres",
                      "Cedar database 「postgres」", "Cedar database «postgres»"):
            for route in self.routes():
                with self.assertRaises(ValueError):
                    route(query, expansion_policy=POLICY)

    def test_original_predicates_are_checked_not_only_alias_or_shared_entity(self):
        good = self.remember("Cedar postgresql database without replication")
        self.remember("Cedar postgresql database")
        self.remember("Cedar encryption key voltage")
        for route in self.routes():
            rows = route(QUERY + " without replication", expansion_policy=POLICY)
            self.assertEqual([r["id"] for r in rows], [good["id"]])
            self.assertEqual(rows[0]["expansion_retrieval"]["original_query"], QUERY + " without replication")
            self.assertEqual(route(QUERY + " encryption key", expansion_policy=POLICY), [])
            self.assertEqual(route(QUERY + " voltage", expansion_policy=POLICY), [])
            self.assertEqual(route(QUERY + " not encrypted", expansion_policy=POLICY), [])
            self.assertEqual(route("Birch postgres database", expansion_policy=POLICY), [])
        with patch.object(self.store, "_search", wraps=self.store._search) as engine:
            self.store.search(QUERY + " without replication", expansion_policy=POLICY)
        self.assertEqual([call.args[0] for call in engine.call_args_list],
                         [QUERY + " without replication", QUERY + " without replication"])
        self.assertFalse(engine.call_args_list[0].kwargs["_typo_view"].fallback)
        self.assertTrue(engine.call_args_list[1].kwargs["_typo_view"].fallback)

    def test_actual_negative_list_api_composes_policy_instead_of_ignoring_it(self):
        fact = self.remember("Cedar postgresql database")
        for operation in ("retrieval_attribution", "context_packet"):
            # Only packet content fixtures need a full serialized-byte budget.
            budget = {"budget": 20000} if operation == "context_packet" else {}
            blocked = self.service.dispatch(operation, {"query": QUERY, "negative": ["postgresql database"],
                "expansion_policy": POLICY, **budget}, principal=self.principal)
            self.assertTrue(blocked["abstained"])
            allowed = self.service.dispatch(operation, {"query": QUERY, "negative": ["replication"],
                "expansion_policy": POLICY, **budget}, principal=self.principal)
            rows = allowed["attributions" if operation == "retrieval_attribution" else "items"]
            self.assertEqual([r["id"] for r in rows], [fact["id"]])
        # This is the REAL existing downstream negative-filter path, not a
        # standalone negative_match assertion. Legacy omission remains supported.
        response = self.service.dispatch("context_packet", {
            "query": "Cedar postgresql database", "negative": ["postgresql database"]}, principal=self.principal)
        self.assertEqual(response["primary_evidence"], [])
        self.assertEqual(response["supporting_evidence"], [])
        self.assertTrue(response["abstained"])

    def test_reviewed_rule_db_context_positive_and_exact_priority_no_topup(self):
        alias = self.remember("Cedar postgresql database")
        for route in self.routes():
            rows = route("Cedar postgres db", expansion_policy=POLICY)
            self.assertEqual([r["id"] for r in rows], [alias["id"]])
            self.assertEqual(rows[0]["expansion_retrieval"]["rules"],
                             {"postgres-engine": ["postgres", "postgresql"]})
        exact = self.remember("Cedar postgres database")
        for route in self.routes():
            rows = route(QUERY, expansion_policy=POLICY, limit=100)
            self.assertEqual([r["id"] for r in rows], [exact["id"]])
            self.assertFalse(rows[0]["expansion_retrieval"]["fallback_attempted"])
            self.assertEqual(rows[0]["retrieval_method"], "exact")


if __name__ == "__main__":
    unittest.main()
