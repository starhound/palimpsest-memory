import unittest

from palimpsest.opensearch_authority import OpenSearchAuthority

from palimpsest.cognition import revalidate_selection
from scripts.benchmark_cognition_opensearch import BridgeTrace, bridge
from tests.test_opensearch_authority import Embeddings, OpenSearchFixture


class _FixedClock:
    def __init__(self, step_ns=2_000_000):
        self.value = 0
        self.step_ns = step_ns

    def __call__(self):
        value = self.value
        self.value += self.step_ns
        return value


class OpenSearchBenchmarkInstrumentationTests(unittest.TestCase):
    def test_matched_control_percentiles_keep_each_query_distribution_separate(self):
        from scripts.benchmark_cognition_opensearch import summarize_control_latencies

        result = summarize_control_latencies(
            {
                "absent": [1.0, 2.0, 3.0, 4.0],
                "beyond_prefix": [10.0, 20.0, 30.0, 40.0],
            }
        )
        self.assertEqual(
            result["absent"],
            {
                "sample_count": 4,
                "latency_ms": {"p50": 2.5, "p95": 4.0, "p99": 4.0},
            },
        )
        self.assertEqual(
            result["beyond_prefix"],
            {
                "sample_count": 4,
                "latency_ms": {"p50": 25.0, "p95": 40.0, "p99": 40.0},
            },
        )

    def test_separates_post_selection_reads_and_redacts_document_paths(self):
        backend = OpenSearchFixture()
        authority = OpenSearchAuthority(backend, Embeddings(), "bench", "scope-a")
        authority.initialize()
        item = authority.remember(
            "Synthetic orchard test control.", "synthetic-benchmark"
        )
        original = backend._request
        trace = BridgeTrace(clock_ns=_FixedClock())
        with (
            bridge(authority, "http://127.0.0.1:15301/mcp", trace=trace) as source,
            trace.backend_requests(backend),
        ):
            source.snapshot([item["id"]])
            trace.clear()
            selection = source.select("orchard test", {"max_ids": 8, "max_bytes": 4096})
            self.assertEqual([ref["id"] for ref in selection["refs"]], [item["id"]])
            with trace.post_selection():
                self.assertEqual(
                    revalidate_selection(source, selection)["status"], "ok"
                )
        self.assertEqual(backend._request, original)
        report = trace.report()
        self.assertNotIn(item["id"], str(report))
        self.assertNotIn("orchard", str(report))
        select, final = (
            report["phases"][key] for key in ("selection", "post_selection")
        )
        self.assertEqual(
            report["request_count"], select["request_count"] + final["request_count"]
        )
        self.assertEqual(select["stages"]["candidate_discovery"]["request_count"], 1)
        self.assertEqual(final["stages"]["candidate_discovery"]["request_count"], 0)
        self.assertGreater(select["backend"]["search"]["request_count"], 0)
        self.assertEqual(final["backend"]["search"]["request_count"], 0)
        for phase in (select, final):
            self.assertEqual(
                phase["stages"]["candidate_validation"]["request_count"], 2
            )
            reads = phase["backend"]["source_read"]
            self.assertGreater(reads["request_count"], 0)
            self.assertEqual(reads["latency_ms"]["total"], reads["request_count"] * 2.0)
            self.assertGreater(phase["backend"]["identity"]["request_count"], 0)
        trace.clear()
        self.assertEqual(
            trace.report()["phases"]["selection"]["backend"]["search"]["request_count"],
            0,
        )

    def test_bridge_trace_counts_real_rpc_calls_and_preserves_selection(self):
        authority = OpenSearchAuthority(
            OpenSearchFixture(), Embeddings(), "bench", "scope-a"
        )
        authority.initialize()
        authority.remember(
            "Synthetic cobalt-orbit benchmark control.", "synthetic-benchmark"
        )
        endpoint = "http://127.0.0.1:15301/mcp"
        read_token = "r" * 32
        write_token = "w" * 32
        query = "cobalt-orbit benchmark"
        budget = {"max_ids": 8, "max_bytes": 4096}

        with bridge(
            authority, endpoint, read_token=read_token, write_token=write_token
        ) as source:
            expected_selection = source.select(query, budget)
            expected_validation = revalidate_selection(source, expected_selection)

        trace = BridgeTrace(clock_ns=_FixedClock())
        with bridge(
            authority,
            endpoint,
            trace=trace,
            read_token=read_token,
            write_token=write_token,
        ) as source:
            observed_selection = source.select(query, budget)
            observed_validation = revalidate_selection(source, observed_selection)

        self.assertEqual(observed_selection, expected_selection)
        self.assertEqual(observed_validation, expected_validation)
        report = trace.report()
        self.assertEqual(report["request_count"], len(trace.events))
        self.assertGreater(report["stages"]["candidate_discovery"]["request_count"], 0)
        self.assertGreater(report["stages"]["candidate_validation"]["request_count"], 0)
        self.assertEqual(report["methods"]["memory_search_hybrid"]["request_count"], 1)
        self.assertEqual(report["methods"]["memory_inspect"]["request_count"], 2)
        self.assertEqual(
            report["methods"]["memory_select_retained_revision"]["request_count"], 2
        )
        for stage in ("candidate_discovery", "candidate_validation", "preflight"):
            self.assertEqual(
                report["stages"][stage]["latency_ms"],
                {
                    "total": report["stages"][stage]["request_count"] * 2.0,
                    "p50": 2.0,
                    "p95": 2.0,
                    "p99": 2.0,
                },
            )


if __name__ == "__main__":
    unittest.main()
