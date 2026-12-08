import unittest
from unittest.mock import Mock

from palimpsest.opensearch_credentials import (
    CredentialRegistryUnavailable,
    OpenSearchCredentialRegistry,
)
from palimpsest.security import AuthenticationError


class CredentialAuthenticationTests(unittest.TestCase):
    def setUp(self):
        self.backend = Mock(index="synthetic-credentials")
        self.registry = OpenSearchCredentialRegistry(self.backend, "synthetic", "workspace")
        self.registry.verify = Mock()
        self.token = "synthetic-bearer"
        self.docs = {}
        self.response = {"timed_out": False, "_shards": {"total": 1, "successful": 1, "skipped": 0, "failed": 0},
                         "hits": {"total": {"value": 0, "relation": "eq"}, "hits": []}}
        self.backend._request.side_effect = self.request
        self.add_principal("one")

    def add_principal(self, agent):
        ident = self.registry._principal_doc_id(agent, "deployment")
        source = {**self.registry.scope, "agent": agent, "deployment": "deployment",
                  "schema": self.registry._mapping()["_meta"]["schema"], "principal_id": agent,
                  "role": "agent", "revoked_at": None, "credentials": [
                      {"id": agent, "token_hash": self.registry._token_hash(self.token),
                       "revoked_at": None}]}
        hit = {"_id": ident, "_index": self.backend.index, "_source": dict(source)}
        self.response["hits"]["hits"].append(hit)
        self.response["hits"]["total"]["value"] += 1
        self.docs[ident] = {**hit, "_source": source, "found": True, "_seq_no": 0, "_primary_term": 1}
        return source

    def request(self, method, path, *args, **kwargs):
        if method == "POST" and path.startswith("/_search"):
            return self.response
        if method == "GET" and path.startswith("/_doc/"):
            return self.docs[path.split("/")[2].split("?")[0]]
        raise AssertionError((method, path))

    def test_requests_do_not_include_bearer_or_digest(self):
        self.assertEqual(self.registry.authenticate(self.token).agent, "one")
        search, read = self.backend._request.call_args_list
        self.assertEqual(search.args[1], "/_search?allow_partial_search_results=false")
        self.assertIs(search.args[2]["track_total_hits"], True)
        self.assertEqual(set(search.args[2]["_source"]), {"namespace", "workspace", "agent", "deployment"})
        self.assertTrue(read.args[1].endswith("?realtime=true"))
        for sensitive in (self.token, self.registry._token_hash(self.token)):
            self.assertNotIn(sensitive, repr(self.backend._request.call_args_list))

    def test_disappearing_hit_is_not_ignored(self):
        self.add_principal("two")
        ident = self.registry._principal_doc_id("two", "deployment")
        self.docs[ident] = {"_id": ident, "_index": self.backend.index, "found": False}
        with self.assertRaises(CredentialRegistryUnavailable):
            self.registry.authenticate(self.token)

    def test_default_selects_first_active_match_in_legacy_document_order(self):
        other = self.add_principal("two")
        order = sorted(self.docs)
        self.response["hits"]["hits"].sort(key=lambda hit: hit["_id"], reverse=True)
        expected = self.docs[order[0]]["_source"]["agent"]
        self.assertEqual(self.registry.authenticate(self.token).agent, expected)
        other["credentials"][0]["revoked_at"] = "revoked"
        self.assertEqual(self.registry.authenticate(self.token).agent, "one")

    def test_opt_in_denies_ambiguity_even_with_revoked_copy(self):
        strict = OpenSearchCredentialRegistry(self.backend, "synthetic", "workspace",
                                              reject_ambiguous_tokens=True)
        strict.verify = Mock()
        other = self.add_principal("two")
        for revoked in (None, "revoked"):
            other["credentials"][0]["revoked_at"] = revoked
            with self.assertRaises(AuthenticationError):
                strict.authenticate(self.token)

    def test_backend_failure_is_unavailable(self):
        self.backend._request.side_effect = RuntimeError("backend detail")
        with self.assertRaisesRegex(CredentialRegistryUnavailable, "^credential registry unavailable$"):
            self.registry.authenticate(self.token)

    def test_invalid_input_does_not_query_registry(self):
        for token in (None, "", "\ud800"):
            with self.assertRaises(AuthenticationError):
                self.registry.authenticate(token)
        with self.assertRaises(AuthenticationError):
            self.registry.authenticate(self.token, workspace="other")
        self.backend._request.assert_not_called()

    def test_incomplete_search_is_denied_before_document_read(self):
        for change in ({"timed_out": True}, {"terminated_early": True},
                       {"error": {"type": "fixture-search-error"}},
                       {"_shards": {"total": 2, "successful": 1, "failed": 1}},
                       {"hits": {**self.response["hits"], "total": {"value": 2, "relation": "eq"}}}):
            with self.subTest(change=change):
                original = self.response
                self.response = {**original, **change}
                self.backend._request.reset_mock()
                try:
                    with self.assertRaises(CredentialRegistryUnavailable):
                        self.registry.authenticate(self.token)
                    self.assertEqual(self.backend._request.call_count, 1)
                finally:
                    self.response = original

    def test_realtime_revocation_overrides_search_snapshot(self):
        self.registry.authenticate(self.token)
        next(iter(self.docs.values()))["_source"]["revoked_at"] = "revoked"
        with self.assertRaises(AuthenticationError):
            self.registry.authenticate(self.token)

    def test_missing_revocation_state_is_denied(self):
        del next(iter(self.docs.values()))["_source"]["credentials"][0]["revoked_at"]
        with self.assertRaises(CredentialRegistryUnavailable):
            self.registry.authenticate(self.token)
