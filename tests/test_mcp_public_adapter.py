import unittest
from unittest.mock import patch

try:
    from adapters import palimpsest_mcp
except ModuleNotFoundError as exc:
    if exc.name != "mcp":
        raise
    palimpsest_mcp = None


@unittest.skipIf(palimpsest_mcp is None, "MCP extra is installed in the adapter job")
class PublicMcpAdapterTests(unittest.TestCase):
    def test_hybrid_search_forwards_as_of_to_service(self):
        class FakeService:
            def __init__(self): self.calls = []
            def dispatch(self, operation, arguments):
                self.calls.append((operation, arguments))
                return {"results": []}

        service = FakeService()
        with patch.object(palimpsest_mcp, "get_service", return_value=service):
            result = palimpsest_mcp.memory_search_hybrid(
                "time-bounded query", limit=4, prefetch=True,
                as_of="2026-07-01T00:00:00Z",
            )
        self.assertEqual(result, {"results": []})
        self.assertEqual(service.calls, [("search_hybrid", {
            "query": "time-bounded query", "limit": 4, "prefetch": True,
            "as_of": "2026-07-01T00:00:00Z",
        })])

    def test_source_policy_preview_is_listed_and_dispatches_canonical_read(self):
        class FakeService:
            def __init__(self):
                self.calls = []

            def dispatch(self, operation, arguments):
                self.calls.append((operation, arguments))
                return {"preview_sha256": "a" * 64}

        service = FakeService()
        policy = {"version": 1, "include_prefixes": [], "exclude_patterns": []}
        with patch.object(palimpsest_mcp, "get_service", return_value=service):
            result = palimpsest_mcp.memory_source_policy_preview("source-1", policy)
        self.assertEqual(result, {"preview_sha256": "a" * 64})
        self.assertEqual(
            service.calls,
            [("source_policy_preview", {"source_id": "source-1", "proposed_policy": policy})],
        )


if __name__ == "__main__":
    unittest.main()
