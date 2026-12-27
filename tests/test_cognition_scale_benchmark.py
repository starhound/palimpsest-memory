import unittest

from scripts import benchmark_cognition_scale as benchmark


class CognitionScaleBenchmarkTests(unittest.TestCase):
    def test_large_tier_requires_explicit_budget_and_headroom(self):
        for allow, ram, disk in ((False, 32, 100), (True, 8, 100), (True, 32, 20)):
            with self.subTest(allow=allow, ram=ram, disk=disk):
                with self.assertRaisesRegex(ValueError, "resource gate"):
                    benchmark.check_resource_gate(1_000_000, available_bytes=ram * 1024**3,
                                                  free_disk_bytes=disk * 1024**3, allow_large=allow)

    def test_large_tier_passes_only_with_opt_in_and_headroom(self):
        self.assertIsNone(benchmark.check_resource_gate(1_000_000, available_bytes=16 * 1024**3,
                                                        free_disk_bytes=50 * 1024**3, allow_large=True))

    def test_fixture_is_deterministic_and_contains_all_controls(self):
        rows = benchmark.make_fixture(30, seed=7)
        self.assertEqual(rows, benchmark.make_fixture(30, seed=7))
        self.assertEqual(len(benchmark.digest_fixture(rows)), 64)
        self.assertTrue(any("cobalt-orbit-7391" in row[0] for row in rows))
        self.assertTrue(any("amber-archive-1824" in row[0] for row in rows))
        self.assertTrue(any(scope == "scope-b" for _, scope, _ in rows))

    def test_percentiles_and_quality_are_reported(self):
        result = benchmark.summarize([1.0, 2.0, 3.0, 4.0], [True, False])
        self.assertEqual(result["latency_ms"]["p50"], 2.5)
        self.assertEqual(result["latency_ms"]["p95"], 4.0)
        self.assertEqual(result["retrieval_quality"]["hit_rate"], 0.5)

    def test_native_tier_measures_selector_and_all_scope_controls(self):
        result = benchmark.run_tier(40, seed=11, repeats=1)
        self.assertEqual(result["controls"], {"beyond_prefix": "pass", "absent": "pass",
                                               "stale_revision": "pass", "superseding_revision": "pass",
                                               "cross_scope": "pass"})
        self.assertEqual(result["retrieval_quality"]["hit_rate"], 1.0)
        self.assertEqual(result["concurrency"], 1)
        self.assertGreater(result["disk_bytes"], 0)


if __name__ == "__main__":
    unittest.main()
