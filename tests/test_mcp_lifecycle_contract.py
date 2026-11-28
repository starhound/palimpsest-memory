import inspect
import unittest
import importlib.util
if importlib.util.find_spec("mcp") is None:
    raise unittest.SkipTest("optional MCP extra is not installed")
from adapters import palimpsest_mcp

class McpLifecycleContractTests(unittest.TestCase):
    def test_provenance_tools_preserve_inspection_and_idempotency_fields(self):
        repair=inspect.signature(palimpsest_mcp.memory_provenance_repair)
        inspect_tool=inspect.signature(palimpsest_mcp.memory_provenance_inspect)
        self.assertIn("request_id", repair.parameters)
        self.assertIn("id", inspect_tool.parameters)

    def test_rehearse_exposes_request_id(self):
        sig = inspect.signature(palimpsest_mcp.memory_rehearse)
        self.assertIn("request_id", sig.parameters)

    def test_stale_inspection_is_exposed(self):
        sig = inspect.signature(palimpsest_mcp.memory_stale_inspect)
        self.assertIn("id", sig.parameters)

    def test_stale_revalidate_exposes_request_id(self):
        sig = inspect.signature(palimpsest_mcp.memory_stale_revalidate)
        self.assertIn("request_id", sig.parameters)

    def test_conflict_resolve_exposes_request_id(self):
        sig = inspect.signature(palimpsest_mcp.memory_conflict_resolve)
        self.assertIn("request_id", sig.parameters)

if __name__ == "__main__":
    unittest.main()
