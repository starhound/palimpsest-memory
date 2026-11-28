import unittest
from tests.test_hermes_provider_isolation import load_provider

class RuntimeReliabilityTests(unittest.TestCase):
    def test_prefetch_recovers_after_initial_connection_failure(self):
        p = load_provider().PalimpsestProvider()
        p._initialized = True
        calls = []
        def rpc(method, params, **kwargs):
            calls.append(method)
            return {}
        p._rpc = rpc
        p._call = lambda *a, **k: [{"id":"f", "content":"recovered", "category":"general"}]
        self.assertIn("recovered", p.prefetch("recovery"))
        self.assertIn("initialize", calls)

    def test_native_remove_mirrors_remaining_document_not_empty(self):
        from unittest.mock import patch
        import base64
        m = load_provider(); p = m.PalimpsestProvider()
        calls = []
        def call(name, args, **kwargs):
            calls.append((name, args))
            return {"revision": 7}
        p._call = call
        with patch.object(m.Path, "read_text", return_value="remaining entry\n"):
            p.on_memory_write("remove", "memory", "removed entry")
        payload = calls[-1][1]
        self.assertEqual(base64.b64decode(payload["content_b64"]), b"remaining entry\n")
        self.assertEqual(payload["expected_revision"], 7)

    def test_prefetch_enforces_utf8_budget_and_deduplicates(self):
        p = load_provider().PalimpsestProvider({"prefetch_max_bytes": 512})
        p._ready = True
        p._call = lambda *a, **k: [{"id":"one","content":"small","category":"general"}]*3 + [{"id":"big","content":"界"*1000}]
        result = p.prefetch("query")
        self.assertLessEqual(len(result.encode("utf-8")), 512)
        self.assertEqual(result.count("[one]"), 1)
        self.assertEqual(p.recall_status()[1], 1)

    def test_mcp_tool_error_is_not_reported_as_success(self):
        p = load_provider().PalimpsestProvider()
        p._rpc = lambda *a, **k: {"isError": True, "content":[{"type":"text","text":"backend rejected write"}]}
        with self.assertRaises(RuntimeError):
            p._call("memory_remember", {"content":"x", "source":"test"})

    def test_subagent_does_not_capture_explicit_turn(self):
        p = load_provider().PalimpsestProvider()
        p._rpc = lambda *a, **k: {}
        p.initialize("child", hermes_home="/data", agent_context="subagent")
        calls=[]
        p._call=lambda *a, **k: calls.append(a)
        p.sync_turn("please remember test preference", "", session_id="child")
        self.assertEqual(calls, [])
