import json
import unittest

from scripts import authority_capacity


class CapacityTests(unittest.TestCase):
    def test_shard_thresholds_and_partial_data(self):
        response = {"idx": {"shards": {"0": [{"routing": {"primary": True}, "store": {"size_in_bytes": 8 * 1024**3}}, {"routing": {"primary": False}, "store": {"size_in_bytes": 999}}], "1": [{"routing": {"primary": True}, "store": {"size_in_bytes": 2 * 1024**3}}]}}}
        report = authority_capacity.evaluate_stats(response, "authority", "idx", 10 * 1024**3)
        self.assertEqual(report["primary_bytes"], 10 * 1024**3)
        self.assertEqual(report["largest_primary_bytes"], 8 * 1024**3)
        self.assertEqual(report["status"], "warning")
        partial = authority_capacity.evaluate_stats({"idx": {"shards": {"0": []}}}, "authority", "idx", 10 * 1024**3)
        self.assertEqual(partial["status"], "alert")
        self.assertIn("partial_shards", partial["alerts"])

    def test_warning_at_eighty_percent(self):
        result = authority_capacity.evaluate_stats({"idx": {"shards": {"0": [{"routing": {"primary": True}, "store": {"size_in_bytes": 8 * 1024**3}}]}}}, "candidate", "idx", 10 * 1024**3)
        self.assertEqual(result["status"], "warning")

    def test_outage_content_free_and_shard_level(self):
        class FakeCluster:
            path = None
            def call(self, method, path):
                self.path = path
                raise OSError("secret-path-and-token")
        fake = FakeCluster()
        result = authority_capacity.fetch_stats(fake, "safe-index", 10 * 1024**3, "authority")
        self.assertEqual(fake.path, "/safe-index/_stats/store?level=shards")
        self.assertEqual(result["status"], "alert")
        self.assertNotIn("secret-path-and-token", json.dumps(result))

    def test_missing_store_on_one_primary_invalidates_entire_byte_total(self):
        response = {"idx": {"_shards": {"total": 2, "successful": 2, "failed": 0, "skipped": 0}, "shards": {
            "0": [{"routing": {"primary": True}, "store": {"size_in_bytes": 123}}],
            "1": [{"routing": {"primary": True}}],
        }}}
        report = authority_capacity.evaluate_stats(response, "authority", "idx", 10 * 1024**3)
        self.assertIsNone(report["primary_bytes"])
        self.assertIn("partial_shards", report["alerts"])

    def test_skipped_or_unaccounted_shards_are_partial(self):
        for metadata in (
            {"total": 2, "successful": 1, "failed": 0, "skipped": 1},
            {"total": 3, "successful": 1, "failed": 0, "skipped": 0},
        ):
            response = {"idx": {"_shards": metadata, "shards": {
                "0": [{"routing": {"primary": True}, "store": {"size_in_bytes": 123}}],
            }}}
            report = authority_capacity.evaluate_stats(response, "authority", "idx", 10 * 1024**3)
            self.assertIsNone(report["primary_bytes"])
            self.assertIn("partial_shards", report["alerts"])

    def test_unassigned_replica_does_not_make_primary_payload_partial(self):
        payload = {"idx": {"_shards": {"total": 2, "successful": 2, "failed": 0, "skipped": 0}, "shards": {
            "0": [{"routing": {"primary": True}, "store": {"size_in_bytes": 2}},
                  {"routing": {"primary": False, "state": "UNASSIGNED"}}],
        }}}
        result = authority_capacity.evaluate_stats(payload, "authority", "idx", 10)
        self.assertEqual(result["primary_bytes"], 2)
        self.assertEqual(result["status"], "ok")

    def test_fetch_stats_accepts_real_cluster_response_envelope(self):
        class FakeCluster:
            def call(self, method, path):
                self.request = (method, path)
                return {"_shards": {"total": 1, "successful": 1, "failed": 0},
                        "indices": {"idx": {"shards": {"0": [
                            {"routing": {"primary": True}, "store": {"size_in_bytes": 123}}
                        ]}}}}
        cluster = FakeCluster()
        report = authority_capacity.fetch_stats(cluster, "idx", 10**9, "authority")
        self.assertEqual(cluster.request, ("GET", "/idx/_stats/store?level=shards"))
        self.assertEqual(report["primary_bytes"], 123)
        self.assertEqual(report["status"], "ok")

    def test_fetch_stats_fails_closed_for_missing_or_duplicate_primary(self):
        class FakeCluster:
            def __init__(self, response):
                self.response = response
            def call(self, method, path):
                return self.response
        for copies in ([], [
            {"routing": {"primary": True}, "store": {"size_in_bytes": 1}},
            {"routing": {"primary": True}, "store": {"size_in_bytes": 2}},
        ]):
            envelope = {"_shards": {"total": 1, "successful": 1, "failed": 0, "skipped": 0},
                        "indices": {"idx": {"shards": {"0": copies}}}}
            report = authority_capacity.fetch_stats(FakeCluster(envelope), "idx", 10, "authority")
            self.assertIsNone(report["primary_bytes"])
            self.assertIn("partial_shards", report["alerts"])

    def test_fetch_stats_counts_assigned_copies_not_logical_shard_groups(self):
        class FakeCluster:
            def call(self, method, path):
                gib = 1024 ** 3
                return {"_shards": {"total": 4, "successful": 4, "failed": 0, "skipped": 0},
                        "indices": {"idx": {"shards": {
                            "0": [
                                {"routing": {"primary": True, "state": "STARTED"}, "store": {"size_in_bytes": 8 * gib}},
                                {"routing": {"primary": False, "state": "STARTED"}, "store": {"size_in_bytes": 8 * gib}},
                            ],
                            "1": [
                                {"routing": {"primary": True, "state": "STARTED"}, "store": {"size_in_bytes": 2 * gib}},
                                {"routing": {"primary": False, "state": "STARTED"}, "store": {"size_in_bytes": 2 * gib}},
                            ],
                        }}}}
        report = authority_capacity.fetch_stats(FakeCluster(), "idx", 10 * 1024**3, "authority")
        self.assertEqual(report["largest_primary_bytes"], 8 * 1024**3)
        self.assertEqual(report["primary_bytes"], 10 * 1024**3)
        self.assertEqual(report["status"], "warning")

    def test_fetch_stats_rejects_copy_count_mismatch_and_non_integer_bytes(self):
        class FakeCluster:
            def __init__(self, response):
                self.response = response
            def call(self, method, path):
                return self.response
        primary = {"routing": {"primary": True, "state": "STARTED"}, "store": {"size_in_bytes": 8}}
        replica = {"routing": {"primary": False, "state": "STARTED"}, "store": {"size_in_bytes": 8}}
        cases = (
            ({"total": 3, "successful": 3, "failed": 0, "skipped": 0}, {"0": [primary, replica]}),
            ({"total": 1, "successful": 1, "failed": 0, "skipped": 0}, {"0": [dict(primary, store={"size_in_bytes": True})]}),
        )
        for metadata, shards in cases:
            envelope = {"_shards": metadata, "indices": {"idx": {"shards": shards}}}
            report = authority_capacity.fetch_stats(FakeCluster(envelope), "idx", 10, "authority")
            self.assertIsNone(report["primary_bytes"])
            self.assertIn("partial_shards", report["alerts"])

    def test_fetch_stats_missing_metadata_is_partial_not_inaccessible(self):
        class FakeCluster:
            def call(self, method, path):
                return {"indices": {"idx": {"shards": {}}}}
        report = authority_capacity.fetch_stats(FakeCluster(), "idx", 10, "authority")
        self.assertEqual(report["alerts"], ["partial_shards"])
        self.assertIsNone(report["primary_bytes"])

    def test_fetch_stats_unassigned_replica_is_not_failed_primary_data(self):
        class FakeCluster:
            def call(self, method, path):
                return {"_shards": {"total": 1, "successful": 1, "failed": 0, "skipped": 0},
                        "indices": {"idx": {"shards": {"0": [
                            {"routing": {"primary": True}, "store": {"size_in_bytes": 5}},
                            {"routing": {"primary": False, "state": "UNASSIGNED"}},
                        ]}}}}
        report = authority_capacity.fetch_stats(FakeCluster(), "idx", 10, "authority")
        self.assertEqual(report["primary_bytes"], 5)
        self.assertEqual(report["status"], "ok")

    def test_candidate_derives_only_from_exact_profile_authority_name(self):
        self.assertEqual(authority_capacity.derive_candidate_index("palimpsest-vm-foo-authority-v1"),
                         "palimpsest-vm-foo-candidates-v1")
        for index in ("palimpsest-vm-foo-authority-v1-copy", "palimpsest-vm-foo-authority-v1,other", "authority"):
            with self.assertRaises(ValueError):
                authority_capacity.derive_candidate_index(index)

    def test_invalid_candidate_does_not_make_authority_or_allocation_unavailable(self):
        class FakeCluster:
            def call(self, method, path):
                raise AssertionError("invalid candidate must not issue a request")
        report = authority_capacity.candidate_report(FakeCluster(), "authority", "../bad", 10)
        self.assertEqual(report["alerts"], ["candidate_scope_invalid"])
        self.assertEqual(report["status"], "alert")

    def test_invalid_thresholds_are_rejected_before_env_file_access(self):
        for threshold in ("0", "-1", "nan", "inf"):
            with self.subTest(threshold=threshold), self.assertRaises(SystemExit):
                authority_capacity.main(["--env-file", "/does/not/exist", "--threshold-gib", threshold])

    def test_candidate_must_be_exact_safe_index(self):
        self.assertEqual(authority_capacity.safe_index("candidate-9"), "candidate-9")
        for value in ("../bad", "bad,index", "*", "x/y"):
            with self.assertRaises(ValueError):
                authority_capacity.safe_index(value)


if __name__ == "__main__":
    unittest.main()
