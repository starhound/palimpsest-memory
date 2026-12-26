import unittest
from scripts.authority_rollover import RolloverError, rollover_concrete_generation


class Cluster:
    def __init__(self, changed=False, changed_setting=False, primary_sizes=None, primaries=1, routing_shards=16):
        self.docs = {"old": {"a": {"scope": "s", "text": "vector payload"}}}
        self.settings = {"old": {"index.uuid": "uuid-old", "index.blocks.write": "true", "index.number_of_shards": str(primaries), "index.number_of_routing_shards": str(routing_shards), "index.knn": "true"}}
        self.primary_sizes = primary_sizes or [11 * 1024**3] * primaries
        self.scroll_cleared = False
        self.mappings = {"old": {"properties": {"v": {"type": "knn_vector", "dimension": 2}}}}
        self.calls = []
        self.changed = changed
        self.changed_setting = changed_setting
        self.stats_override = None
        self.page_override = {}
        self.clear_fails = False

    def call(self, method, path, body=None):
        self.calls.append((method, path, body))
        if path.endswith("/_settings?flat_settings=true"):
            name = path.split("/")[1]
            if name not in self.settings: raise KeyError(name)
            return {name: {"settings": self.settings[name]}}
        if path.startswith("/_cluster/health/"):
            return {"status": "green", "relocating_shards": 0}
        if path.startswith("/_cat/shards/"):
            return [{"prirep": "p", "node": "node-1"} for _ in range(int(self.settings["old"]["index.number_of_shards"]))]
        if path.endswith("/_stats/store?level=shards"):
            name = path.split("/")[1].split("/")[0]
            if self.stats_override is not None:
                return self.stats_override
            entries = [{"routing": {"primary": True, "node": "node-1", "state": "STARTED"}, "store": {"size_in_bytes": size}} for size in self.primary_sizes]
            return {"_shards": {"total": len(entries), "successful": len(entries), "failed": 0, "skipped": 0}, "indices": {name: {"shards": {str(i): [entry] for i, entry in enumerate(entries)}}}}
        if path == "/_nodes/stats/fs":
            return {"nodes": {"n": {"name": "node-1", "fs": {"total": {"available_in_bytes": 100 * 1024**3}}}}}
        if path.startswith("/_cat/indices/"):
            name = path.split("/")[3].split("?")[0]
            return [{"index": name}] if name in self.docs else []
        if path.endswith("/_mapping"):
            name = path.split("/")[1]
            return {name: {"mappings": self.mappings[name]}}
        if path.endswith("/_count"):
            return {"count": len(self.docs[path.split("/")[1]])}
        if method == "POST" and path == "/_search/scroll":
            return self.page_override.get("later", {"_shards": {"total": 1, "successful": 1, "failed": 0, "skipped": 0}, "timed_out": False, "hits": {"hits": []}})
        if "/_search?scroll=2m" in path:
            name = path.split("/")[1].split("?")[0]
            if name == "old" and "first" in self.page_override:
                return self.page_override["first"]
            docs = self.docs[name]
            if name == "new" and self.changed:
                docs = {"a": {"scope": "s", "text": "tampered"}}
            hits = [{"_index": name, "_id": key, "_source": value} for key, value in docs.items()]
            return {"_shards": {"total": 1, "successful": 1, "failed": 0, "skipped": 0},
                    "timed_out": False, "terminated_early": False,
                    "hits": {"hits": hits}, "_scroll_id": "scroll"}
        if method == "DELETE" and path == "/_search/scroll":
            if self.clear_fails:
                return {"succeeded": False}
            self.scroll_cleared = True
            return {"succeeded": True}
        if path.endswith("/_split/new?wait_for_active_shards=all"):
            self.docs["new"] = dict(self.docs["old"])
            self.settings["new"] = dict(self.settings["old"], **{"index.uuid": "uuid-new", "index.number_of_shards": "8", "index.knn": "false" if self.changed_setting else "true"})
            self.mappings["new"] = self.mappings["old"]
            return {"acknowledged": True}
        if path == "/new/_refresh": return {"_shards": {"successful": 8}}
        raise AssertionError((method, path))


class RolloverTests(unittest.TestCase):
    def test_split_preserves_docs_vector_mapping_and_never_activates(self):
        cluster = Cluster()
        receipt = rollover_concrete_generation(cluster, "old", "new", authority_id="auth-1", expected_uuid="uuid-old", target_shards=8, trigger_bytes=10 * 1024**3, operator_authorizer=lambda: True, warning_sink=lambda message: None)
        self.assertEqual(receipt["successor_count"], 1)
        self.assertFalse(receipt["activated"])
        self.assertTrue(any("/_split/new" in path for _, path, _ in cluster.calls))
        self.assertEqual(cluster.mappings["new"], cluster.mappings["old"])
        self.assertTrue(cluster.scroll_cleared)

    def test_rejects_changed_successor_content(self):
        cluster = Cluster(changed=True)
        with self.assertRaisesRegex(RolloverError, "reconciliation"):
            rollover_concrete_generation(cluster, "old", "new", authority_id="auth-1", expected_uuid="uuid-old", target_shards=8, trigger_bytes=1, operator_authorizer=lambda: True, warning_sink=lambda message: None)

    def test_rejects_changed_required_settings(self):
        cluster = Cluster(changed_setting=True)
        with self.assertRaisesRegex(RolloverError, "settings"):
            rollover_concrete_generation(cluster, "old", "new", authority_id="auth-1", expected_uuid="uuid-old", target_shards=8, trigger_bytes=1, operator_authorizer=lambda: True, warning_sink=lambda message: None)

    def test_complete_distinct_started_replica_rows_reach_split(self):
        cluster = Cluster(primaries=2, routing_shards=12)
        cluster.settings["old"]["index.number_of_replicas"] = "1"
        rows = {}
        for shard, size in (("0", 11 * 1024**3), ("1", 1 * 1024**3)):
            rows[shard] = [
                {"routing": {"primary": True, "node": f"primary-{shard}", "state": "STARTED"}, "store": {"size_in_bytes": size}},
                {"routing": {"primary": False, "node": f"replica-{shard}", "state": "STARTED"}, "store": {"size_in_bytes": size}},
            ]
        cluster.stats_override = {"_shards": {"total": 4, "successful": 4, "failed": 0, "skipped": 0}, "indices": {"old": {"shards": rows}}}
        with self.assertRaises(RolloverError):
            rollover_concrete_generation(cluster, "old", "new", authority_id="auth-1", expected_uuid="uuid-old", target_shards=4, operator_authorizer=lambda: True)
        self.assertTrue(any("/_split/" in path for _, path, _ in cluster.calls))

    def test_duplicate_replica_node_never_attempts_split(self):
        cluster = Cluster(primaries=2, routing_shards=12)
        cluster.settings["old"]["index.number_of_replicas"] = "1"
        rows = {}
        for shard, size in (("0", 11 * 1024**3), ("1", 1 * 1024**3)):
            rows[shard] = [
                {"routing": {"primary": True, "node": f"node-{shard}", "state": "STARTED"}, "store": {"size_in_bytes": size}},
                {"routing": {"primary": False, "node": f"node-{shard}", "state": "STARTED"}, "store": {"size_in_bytes": size}},
            ]
        cluster.stats_override = {"_shards": {"total": 4, "successful": 4, "failed": 0, "skipped": 0}, "indices": {"old": {"shards": rows}}}
        with self.assertRaisesRegex(RolloverError, "node"):
            rollover_concrete_generation(cluster, "old", "new", authority_id="auth-1", expected_uuid="uuid-old", target_shards=4, operator_authorizer=lambda: True)
        self.assertFalse(any("/_split/" in path for _, path, _ in cluster.calls))

    def test_missing_replica_state_never_attempts_split(self):
        cluster = Cluster(primaries=2, routing_shards=12)
        cluster.settings["old"]["index.number_of_replicas"] = "1"
        rows = {}
        for shard, size in (("0", 11 * 1024**3), ("1", 1 * 1024**3)):
            rows[shard] = [
                {"routing": {"primary": True, "node": f"primary-{shard}", "state": "STARTED"}, "store": {"size_in_bytes": size}},
                {"routing": {"primary": False, "node": f"replica-{shard}"}, "store": {"size_in_bytes": size}},
            ]
        cluster.stats_override = {"_shards": {"total": 4, "successful": 4, "failed": 0, "skipped": 0}, "indices": {"old": {"shards": rows}}}
        with self.assertRaisesRegex(RolloverError, "state"):
            rollover_concrete_generation(cluster, "old", "new", authority_id="auth-1", expected_uuid="uuid-old", target_shards=4, operator_authorizer=lambda: True)
        self.assertFalse(any("/_split/" in path for _, path, _ in cluster.calls))

    def test_missing_replica_rows_never_attempt_split(self):
        cluster = Cluster(primaries=2, routing_shards=12)
        cluster.settings["old"]["index.number_of_replicas"] = "1"
        cluster.stats_override = {"_shards": {"total": 4, "successful": 4, "failed": 0, "skipped": 0}, "indices": {"old": {"shards": {"0": [{"routing": {"primary": True, "node": "node-1"}, "store": {"size_in_bytes": 11 * 1024**3}}], "1": [{"routing": {"primary": True, "node": "node-1"}, "store": {"size_in_bytes": 1 * 1024**3}}]}}}}
        with self.assertRaisesRegex(RolloverError, "copy accounting"):
            rollover_concrete_generation(cluster, "old", "new", authority_id="auth-1", expected_uuid="uuid-old", target_shards=4, operator_authorizer=lambda: True)
        self.assertFalse(any("/_split/" in path for _, path, _ in cluster.calls))

    def test_missing_stats_counters_never_attempt_split(self):
        cluster = Cluster(primary_sizes=[11 * 1024**3, 1 * 1024**3], primaries=2, routing_shards=12)
        cluster.stats_override = dict(_shards={"failed": 0}, indices={"old": {"shards": {"0": [{"routing": {"primary": True}, "store": {"size_in_bytes": 11 * 1024**3}}], "1": [{"routing": {"primary": True}, "store": {"size_in_bytes": 1 * 1024**3}}]}}})
        with self.assertRaisesRegex(RolloverError, "stats"):
            rollover_concrete_generation(cluster, "old", "new", authority_id="auth-1", expected_uuid="uuid-old", target_shards=4, operator_authorizer=lambda: True)
        self.assertFalse(any("/_split/" in path for _, path, _ in cluster.calls))

    def test_skipped_stats_never_attempt_split(self):
        cluster = Cluster(primary_sizes=[11 * 1024**3, 1 * 1024**3], primaries=2, routing_shards=12)
        cluster.stats_override = dict(_shards={"total": 4, "successful": 4, "failed": 0, "skipped": 1}, indices={"old": {"shards": {"0": [{"routing": {"primary": True}, "store": {"size_in_bytes": 11 * 1024**3}}], "1": [{"routing": {"primary": True}, "store": {"size_in_bytes": 1 * 1024**3}}]}}})
        with self.assertRaisesRegex(RolloverError, "stats"):
            rollover_concrete_generation(cluster, "old", "new", authority_id="auth-1", expected_uuid="uuid-old", target_shards=4, operator_authorizer=lambda: True)
        self.assertFalse(any("/_split/" in path for _, path, _ in cluster.calls))

    def test_target_not_multiple_of_source_shards_never_attempt_split(self):
        cluster = Cluster(primaries=2, routing_shards=12)
        with self.assertRaisesRegex(RolloverError, "multiple"):
            rollover_concrete_generation(cluster, "old", "new", authority_id="auth-1", expected_uuid="uuid-old", target_shards=3, operator_authorizer=lambda: True)
        self.assertFalse(any("/_split/" in path for _, path, _ in cluster.calls))

    def test_scroll_requires_explicit_complete_response_envelope(self):
        for field in ("timed_out", "skipped"):
            with self.subTest(field=field):
                cluster = Cluster()
                response = {"_shards": {"total": 1, "successful": 1, "failed": 0, "skipped": 0},
                            "timed_out": False,
                            "hits": {"hits": [{"_index": "old", "_id": "a",
                                               "_source": {"scope": "s", "text": "vector payload"}}]},
                            "_scroll_id": "scroll"}
                if field == "timed_out":
                    response.pop("timed_out")
                else:
                    response["_shards"]["skipped"] = 1
                cluster.page_override["first"] = response
                with self.assertRaisesRegex(RolloverError, "reconciliation search incomplete"):
                    rollover_concrete_generation(cluster, "old", "new", authority_id="auth-1",
                        expected_uuid="uuid-old", target_shards=8, operator_authorizer=lambda: True)
                self.assertFalse(any("/_split/" in path for _, path, _ in cluster.calls))

    def test_missing_later_scroll_accounting_refuses_handoff(self):
        cluster = Cluster()
        cluster.page_override["first"] = {"_shards": {"total": 1, "successful": 1, "failed": 0, "skipped": 0}, "timed_out": False, "hits": {"hits": [{"_index": "old", "_id": "a", "_source": {"scope": "s", "text": "vector payload"}}]}, "_scroll_id": "scroll"}
        cluster.page_override["later"] = {"hits": {"hits": []}}
        with self.assertRaisesRegex(RolloverError, "incomplete"):
            rollover_concrete_generation(cluster, "old", "new", authority_id="auth-1", expected_uuid="uuid-old", target_shards=8, operator_authorizer=lambda: True)
        self.assertFalse(any("/_split/" in path for _, path, _ in cluster.calls))

    def test_unconfirmed_scroll_cleanup_refuses_handoff(self):
        cluster = Cluster()
        cluster.clear_fails = True
        with self.assertRaisesRegex(RolloverError, "scroll cleanup"):
            rollover_concrete_generation(cluster, "old", "new", authority_id="auth-1", expected_uuid="uuid-old", target_shards=8, operator_authorizer=lambda: True)
        self.assertFalse(any("/_split/" in path for _, path, _ in cluster.calls))

    def test_operator_authorization_required(self):
        with self.assertRaisesRegex(RolloverError, "operator"):
            rollover_concrete_generation(Cluster(), "old", "new", authority_id="auth-1", expected_uuid="uuid-old", target_shards=8, trigger_bytes=1)

    def test_warns_at_largest_primary_size_and_does_not_split_below_trigger(self):
        warnings = []
        cluster = Cluster(primary_sizes=[8 * 1024**3, 2 * 1024**3], primaries=2, routing_shards=8)
        with self.assertRaisesRegex(RolloverError, "trigger"):
            rollover_concrete_generation(cluster, "old", "new", authority_id="auth-1", expected_uuid="uuid-old", target_shards=8, trigger_bytes=10 * 1024**3, operator_authorizer=lambda: True, warning_sink=warnings.append)
        self.assertEqual(len(warnings), 1)
        self.assertFalse(any("/_split/" in path for _, path, _ in cluster.calls))

    def test_rejects_incomplete_shard_stats(self):
        cluster = Cluster(primary_sizes=[11 * 1024**3, 11 * 1024**3], primaries=2, routing_shards=8)
        original = cluster.call
        def incomplete(method, path, body=None):
            response = original(method, path, body)
            if "_stats/store?level=shards" in path:
                response["_shards"]["failed"] = 1
            return response
        cluster.call = incomplete
        with self.assertRaisesRegex(RolloverError, "stats"):
            rollover_concrete_generation(cluster, "old", "new", authority_id="auth-1", expected_uuid="uuid-old", target_shards=8, operator_authorizer=lambda: True)

    def test_rejects_target_shards_not_supported_by_routing_factor(self):
        cluster = Cluster(primaries=2, routing_shards=8)
        with self.assertRaisesRegex(RolloverError, "routing"):
            rollover_concrete_generation(cluster, "old", "new", authority_id="auth-1", expected_uuid="uuid-old", target_shards=16, operator_authorizer=lambda: True)

    def test_warns_at_eighty_percent(self):
        warnings = []
        cluster = Cluster()
        with self.assertRaisesRegex(RolloverError, "trigger"):
            rollover_concrete_generation(cluster, "old", "new", authority_id="auth-1", expected_uuid="uuid-old", target_shards=8, trigger_bytes=12 * 1024**3, operator_authorizer=lambda: True, warning_sink=warnings.append)
        self.assertEqual(len(warnings), 1)

    def test_rejects_unsafe_names_and_uuid_mismatch(self):
        with self.assertRaises(RolloverError):
            rollover_concrete_generation(Cluster(), "old*", "new", authority_id="auth-1", expected_uuid="uuid-old", target_shards=8, trigger_bytes=1, operator_authorizer=lambda: True)
        with self.assertRaisesRegex(RolloverError, "UUID"):
            rollover_concrete_generation(Cluster(), "old", "new", authority_id="auth-1", expected_uuid="missing", target_shards=8, trigger_bytes=1, operator_authorizer=lambda: True)

    def test_rejects_below_trigger(self):
        with self.assertRaisesRegex(RolloverError, "trigger"):
            rollover_concrete_generation(Cluster(), "old", "new", authority_id="auth-1", expected_uuid="uuid-old", target_shards=8, trigger_bytes=20 * 1024**3, operator_authorizer=lambda: True)


if __name__ == "__main__": unittest.main()
