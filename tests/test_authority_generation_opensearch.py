"""Opt-in real disposable OpenSearch qualification (loopback only).

Set PALIMPSEST_TEST_OPENSEARCH_URL to a user-owned, disposable loopback cluster.
The test refuses non-loopback endpoints and non-fixture cluster names.
"""
import os
import unittest
import urllib.error
import uuid
from contextlib import contextmanager
from threading import Lock

from scripts.authority_upgrade_backup import Cluster
from scripts.authority_rollover import RolloverError, _read_all
from scripts.authority_generation import (
    activate_mutable_generation, plan_mutable_generation,
    rollback_mutable_generation,
)
from palimpsest.embedding_provider import EmbeddingBatch
from palimpsest.domains.vectors.native_search_backends import NativeOpenSearchVectorStore
from palimpsest.domains.opensearch.authority import OpenSearchAuthority


URL = os.environ.get("PALIMPSEST_TEST_OPENSEARCH_URL", "")
AUTHORITY = "palimpsest-authority"
_OPERATOR_LOCK = Lock()


@contextmanager
def local_operator_fence(_plan):
    """Disposable single-process operator fence for the owned fixture only."""
    with _OPERATOR_LOCK:
        yield


class Embedder:
    model_id = "rollover26-synthetic-embedder"
    def embed(self, texts):
        return EmbeddingBatch(self.model_id, 4, tuple((1.0, 0.0, 0.0, 0.0) for _ in texts))


@unittest.skipUnless(URL, "requires explicitly provisioned disposable OpenSearch")
class OpenSearchGenerationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from urllib.parse import urlsplit
        parsed = urlsplit(URL)
        if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "::1", "localhost"}:
            raise RuntimeError("integration endpoint must be plain HTTP on loopback only")
        if parsed.path not in ("", "/") or parsed.query or parsed.username or parsed.password:
            raise RuntimeError("integration endpoint must be a credential-free OpenSearch origin")
        cls.cluster = Cluster({"PALIMPSEST_OPENSEARCH_AUTHORITY_URL": URL})
        root = cls.cluster.call("GET", "/")
        if (root.get("cluster_name", "").startswith("palimpsest-rollout26-fixture-") is False
                or root.get("version", {}).get("distribution") != "opensearch"):
            raise RuntimeError("refusing cluster without expected disposable fixture identity")
        cls.cluster_uuid = root.get("cluster_uuid")
        if not isinstance(cls.cluster_uuid, str) or not cls.cluster_uuid or cls.cluster_uuid == "_na_":
            raise RuntimeError("missing fixture cluster UUID")

    def setUp(self):
        self._owned_names = []

    def names(self):
        suffix = uuid.uuid4().hex[:12]
        return f"p26-old-{suffix}", f"p26-new-{suffix}", f"p26-live-{suffix}"

    def create_authority_index(self, index):
        backend = NativeOpenSearchVectorStore(URL, index, 4)
        authority = OpenSearchAuthority(backend, Embedder(), "scope-fixture", "workspace-fixture")
        authority.initialize()
        reply = backend._request("PUT", "/_settings", {"index.number_of_replicas": 0})
        if reply.get("acknowledged") is not True:
            raise AssertionError("fixture replica override was not acknowledged")
        authority.verify()
        return authority

    def bind_single_write_alias(self, alias, index):
        self.cluster.call("POST", "/_aliases", {"actions": [{"add": {
            "index": index, "alias": alias, "is_write_index": True}}]})

    def copy_docs(self, source, target):
        page = self.cluster.call("POST", f"/{source}/_search?scroll=1m", {
            "size": 500, "track_total_hits": True, "sort": ["_doc"],
            "query": {"match_all": {}}})
        scroll_id = page.get("_scroll_id")
        try:
            while True:
                shards = page.get("_shards", {})
                self.assertEqual(shards.get("failed"), 0)
                self.assertEqual(shards.get("successful"), shards.get("total"))
                self.assertFalse(page.get("timed_out"))
                hits = page.get("hits", {}).get("hits", [])
                if not hits: break
                for hit in hits:
                    self.assertEqual(hit.get("_index"), source)
                    reply = self.cluster.call("PUT", f"/{target}/_doc/{hit['_id']}", hit["_source"])
                    self.assertEqual(reply.get("_id"), hit["_id"])
                    self.assertEqual(reply.get("_index"), target)
                page = self.cluster.call("POST", "/_search/scroll", {
                    "scroll": "1m", "scroll_id": scroll_id})
                scroll_id = page.get("_scroll_id", scroll_id)
        finally:
            if scroll_id:
                result = self.cluster.call("DELETE", "/_search/scroll", {"scroll_id": [scroll_id]})
                self.assertTrue(result.get("succeeded"))

    def create_pair(self):
        old, new, alias = self.names()
        self._owned_names.append(old)
        first = self.create_authority_index(old)
        record = first.remember("blue lantern continuity sentinel", "test", request_id="stable-id-" + old)
        foreign_id = "f" * 32
        foreign_source = dict(self.cluster.call("GET", f"/{old}/_doc/{record['id']}")["_source"])
        foreign_source["namespace"] = "other-synthetic-namespace"
        foreign_write = self.cluster.call("PUT", f"/{old}/_doc/{foreign_id}", foreign_source)
        self.assertEqual(foreign_write.get("_id"), foreign_id)
        source_settings = self.cluster.call("GET", f"/{old}/_settings?flat_settings=true")[old]["settings"]
        copied_settings = {key: source_settings[key] for key in (
            "index.number_of_shards", "index.number_of_routing_shards", "index.number_of_replicas",
            "index.knn", "index.knn.derived_source.enabled") if key in source_settings}
        mapping = self.cluster.call("GET", f"/{old}/_mapping")[old]["mappings"]
        self._owned_names.append(new)
        self.cluster.call("PUT", f"/{new}", {"settings": copied_settings, "mappings": mapping})
        # The direct synthetic foreign-scope fixture write may not yet be search-visible.
        self.cluster.call("POST", f"/{old}/_refresh")
        self.copy_docs(old, new)
        self.cluster.call("POST", f"/{old},{new}/_refresh")
        for index in (old, new):
            reply = self.cluster.call("PUT", f"/{index}/_settings", {"index.blocks.write": True})
            self.assertTrue(reply.get("acknowledged"))
        self.bind_single_write_alias(alias, old)
        self._owned_names.append(alias)
        settings = self.cluster.call("GET", f"/{old}/_settings?flat_settings=true")[old]["settings"]
        new_settings = self.cluster.call("GET", f"/{new}/_settings?flat_settings=true")[new]["settings"]
        return old, new, alias, settings["index.uuid"], new_settings["index.uuid"], record["id"]

    def tearDown(self):
        if not self._owned_names:
            return
        root = self.cluster.call("GET", "/")
        self.assertEqual(root.get("cluster_uuid"), self.cluster_uuid)
        indexes = [name for name in self._owned_names if name.startswith(("p26-old-", "p26-new-"))]
        aliases = [name for name in self._owned_names if name not in indexes]
        for alias in aliases:
            try:
                state = self.cluster.call("GET", f"/_alias/{alias}")
            except Exception:
                state = {}
            if state:
                self.cluster.call("POST", "/_aliases", {"actions": [
                    {"remove": {"index": next(iter(state)), "alias": alias, "must_exist": True}}]})
        for index in indexes:
            self.cluster.call("DELETE", f"/{index}")
        rows = self.cluster.call("GET", "/_cat/indices?format=json")
        remaining = {row.get("index") for row in rows}
        self.assertFalse(remaining.intersection(indexes), remaining)
        self._owned_names = []

    def test_activation_alias_stable_id_cas_forget_and_rollback_refusal(self):
        old, new, alias, old_uuid, new_uuid, ident = self.create_pair()
        self._owned_names = [old, new, alias]
        # Pin a client to the pre-swap generation. It must refuse after alias move;
        # callers must construct/restart against the new generation.
        old_client = OpenSearchAuthority(NativeOpenSearchVectorStore(URL, alias, 4), Embedder(),
                                         "scope-fixture", "workspace-fixture")
        old_client.verify()
        plan = plan_mutable_generation(self.cluster, alias, old, old_uuid, new, new_uuid,
            authority_id=AUTHORITY, expected_cluster_uuid=self.cluster_uuid,
            operator_authorizer=lambda _: True, operator_fence=local_operator_fence)
        receipt = activate_mutable_generation(self.cluster, plan,
            operator_authorizer=lambda _: True, operator_fence=local_operator_fence)
        self.assertTrue(receipt["activated"])
        with self.assertRaisesRegex(RuntimeError, "index or cluster changed"):
            old_client.verify()
        alias_backend = NativeOpenSearchVectorStore(URL, alias, 4)
        served = OpenSearchAuthority(alias_backend, Embedder(), "scope-fixture", "workspace-fixture")
        served.verify()
        results = served.search("blue lantern continuity", limit=3)
        self.assertTrue(any(row["id"] == ident for row in results))
        self.assertFalse(any(row["id"] == "f" * 32 for row in results))
        with self.assertRaisesRegex(RuntimeError, "invalid OpenSearch authority readback"):
            served._read("f" * 32)
        found = served._read(ident)
        self.assertEqual(found["_index"], new)
        self.assertEqual(found["_source"]["revision"], 1)
        corrected = served.correct(ident, "blue lantern revised sentinel", "test", 1)
        self.assertEqual(corrected["id"], ident)
        self.assertEqual(corrected["revision"], 2)
        from palimpsest.domains.vectors.native_search_backends import WriteConflict
        with self.assertRaises(WriteConflict):
            served.correct(ident, "stale CAS must not apply", "test", 1)
        revised = served._read(ident)
        self.assertEqual(revised["_id"], ident)
        self.assertEqual(revised["_source"]["revision"], 2)
        served.forget(ident, expected_revision=2, request_id="forget-" + ident)
        forgotten = served._read(ident)
        self.assertEqual(forgotten["_id"], ident)
        self.assertEqual(forgotten["_source"]["state"], "forgotten")
        with self.assertRaises(Exception):
            rollback_mutable_generation(self.cluster, plan,
                operator_authorizer=lambda _: True, operator_fence=local_operator_fence)
        alias_state = self.cluster.call("GET", f"/_alias/{alias}")
        self.assertEqual(set(alias_state), {new})

    def test_clean_rollback_and_stale_plan_refusal(self):
        old, new, alias, old_uuid, new_uuid, _ = self.create_pair()
        self._owned_names = [old, new, alias]
        plan = plan_mutable_generation(self.cluster, alias, old, old_uuid, new, new_uuid,
            authority_id=AUTHORITY, expected_cluster_uuid=self.cluster_uuid,
            operator_authorizer=lambda _: True, operator_fence=local_operator_fence)
        stale = dict(plan)
        activate_mutable_generation(self.cluster, plan,
            operator_authorizer=lambda _: True, operator_fence=local_operator_fence)
        with self.assertRaises(RolloverError):
            activate_mutable_generation(self.cluster, stale,
                operator_authorizer=lambda _: True, operator_fence=local_operator_fence)
        result = rollback_mutable_generation(self.cluster, plan,
            operator_authorizer=lambda _: True, operator_fence=local_operator_fence)
        self.assertTrue(result["rolled_back"])
        self.assertEqual(set(self.cluster.call("GET", f"/_alias/{alias}")), {old})
    def test_stale_content_plan_refused_before_alias_swap(self):
        old, new, alias, old_uuid, new_uuid, _ = self.create_pair()
        plan = plan_mutable_generation(self.cluster, alias, old, old_uuid, new, new_uuid,
            authority_id=AUTHORITY, expected_cluster_uuid=self.cluster_uuid,
            operator_authorizer=lambda _: True, operator_fence=local_operator_fence)
        self.cluster.call("PUT", f"/{new}/_settings", {"index.blocks.write": False})
        self.cluster.call("PUT", f"/{new}/_doc/injected-drift", {
            "namespace": "scope-fixture", "workspace": "workspace-fixture",
            "state": "synthetic", "revision": 1, "content": "drift"})
        self.cluster.call("PUT", f"/{new}/_settings", {"index.blocks.write": True})
        with self.assertRaisesRegex(RolloverError, "stale activation plan"):
            activate_mutable_generation(self.cluster, plan,
                operator_authorizer=lambda _: True, operator_fence=local_operator_fence)
        self.assertEqual(set(self.cluster.call("GET", f"/_alias/{alias}")), {old})

    def test_activation_requires_explicit_authorization_and_keeps_source_active(self):
        old, new, alias, old_uuid, new_uuid, _ = self.create_pair()
        self._owned_names = [old, new, alias]
        for index in (old, new):
            with self.assertRaises(urllib.error.HTTPError) as blocked:
                self.cluster.call("PUT", f"/{index}/_doc/concrete-block-probe", {
                    "namespace": "scope-fixture", "workspace": "workspace-fixture",
                    "state": "synthetic", "revision": 1, "content": "blocked"})
            self.assertEqual(blocked.exception.code, 403)
            blocked.exception.close()
        plan = plan_mutable_generation(self.cluster, alias, old, old_uuid, new, new_uuid,
            authority_id=AUTHORITY, expected_cluster_uuid=self.cluster_uuid,
            operator_authorizer=lambda _: True, operator_fence=local_operator_fence)
        with self.assertRaisesRegex(RolloverError, "explicit activation authorization"):
            activate_mutable_generation(self.cluster, plan,
                operator_authorizer=lambda _: False, operator_fence=local_operator_fence)
        self.assertEqual(set(self.cluster.call("GET", f"/_alias/{alias}")), {old})
        for index in (old, new):
            settings = self.cluster.call("GET", f"/{index}/_settings?flat_settings=true")[index]["settings"]
            self.assertEqual(str(settings.get("index.blocks.write", "false")).lower(), "true")

    def test_multi_index_alias_is_refused_without_mutation(self):
        old, new, alias, old_uuid, new_uuid, _ = self.create_pair()
        self.cluster.call("POST", "/_aliases", {"actions": [{"add": {
            "index": new, "alias": alias, "is_write_index": False}}]})
        with self.assertRaisesRegex(RolloverError, "exactly one"):
            plan_mutable_generation(self.cluster, alias, old, old_uuid, new, new_uuid,
                authority_id=AUTHORITY, expected_cluster_uuid=self.cluster_uuid,
                operator_authorizer=lambda _: True, operator_fence=local_operator_fence)
        self.assertEqual(set(self.cluster.call("GET", f"/_alias/{alias}")), {old, new})


if __name__ == "__main__":
    unittest.main()
