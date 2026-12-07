import importlib.util
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch


def load_provider():
    provider_module = types.ModuleType("agent.memory_provider")
    provider_module.MemoryProvider = type("MemoryProvider", (), {})
    provider_module.RecallStatus = lambda provider, count: (provider, count)
    agent = types.ModuleType("agent")
    agent.memory_provider = provider_module
    tools = types.ModuleType("tools")
    store = types.ModuleType("tools.memory_tool_store")
    store.MemoryStore = type("MemoryStore", (), {})
    store.ENTRY_DELIMITER = "\\n"
    store.FAILURE_CLASS = object()
    threats = types.ModuleType("tools.threat_patterns")
    threats.scan_for_threats = lambda text, scope=None: []
    tools.memory_tool_store = store
    tools.threat_patterns = threats
    store_module = types.ModuleType("hermes_authority_store")
    store_module.AuthorityConfigError = type("AuthorityConfigError", (RuntimeError,), {})
    store_module.AuthoritySettings = type("AuthoritySettings", (), {})
    store_module.PalimpsestMemoryStore = type("PalimpsestMemoryStore", (), {})
    store_module.authority_config_path = lambda home: home
    store_module.build_authority_client = lambda settings: None
    store_module.load_authority_settings = lambda home: None
    path = Path(__file__).parents[1] / "integrations" / "hermes" / "authority.py"
    spec = importlib.util.spec_from_file_location("turn_capture_provider_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    targets = {"agent": agent, "agent.memory_provider": provider_module,
               "tools": tools, "tools.memory_tool_store": store, "tools.threat_patterns": threats,
               "hermes_authority_store": store_module}
    with patch.dict(sys.modules, targets):
        spec.loader.exec_module(module)
    return module


class TurnCaptureTests(unittest.TestCase):
    def setUp(self):
        self.service = Mock()
        self.service.aggregates = Mock(scope={"namespace": "synthetic", "workspace": "profile"})
        self.service.capture_automatic.return_value = {"turn_id": "s:1", "candidates": [{"status": "pending"}]}
        self.consent = Mock(return_value={
            "policy_version": "capture-consent-v1", "explicit": True, "state": "active", "retention": "durable",
            "denied_categories": [], "actor": "synthetic-writer", "version": 1,
            "namespace": "synthetic", "workspace": "profile",
        })
        self.extract = Mock(return_value=["The user prefers synthetic tea."])
        self.provider_module = load_provider()
        self.capture = self.provider_module.OpenSearchTurnCapture(self.service, self.consent, self.extract)

    def test_disabled_provider_does_not_capture_turn(self):
        provider = self.provider_module.PalimpsestProvider()
        provider.sync_turn("synthetic user turn", "synthetic assistant", session_id="s")
        self.service.capture_automatic.assert_not_called()

    def test_explicit_opt_in_routes_turn_to_native_pending_candidates(self):
        provider = self.provider_module.PalimpsestProvider(turn_capture_hook=self.capture)
        provider.sync_turn("synthetic user turn", "synthetic assistant", session_id="s")
        self.consent.assert_called_once_with("s")
        self.extract.assert_called_once_with("synthetic user turn", "synthetic assistant")
        self.service.capture_automatic.assert_called_once()
        args, kwargs = self.service.capture_automatic.call_args
        self.assertTrue(args[0].startswith("session-"))
        self.assertRegex(args[1], r"^hermes-turn-sha256:[0-9a-f]{64}$")
        self.assertEqual(args[2], ["The user prefers synthetic tea."])
        self.assertTrue(kwargs["request_id"].startswith("hermes-turn:"))
        self.assertEqual(kwargs["expected_consent_actor"], "synthetic-writer")
        self.assertEqual(kwargs["expected_consent_version"], 1)
        self.service.capture.assert_not_called()

    def test_hook_is_optional_in_existing_provider_constructor(self):
        self.assertIsNotNone(load_provider().PalimpsestProvider())

    def test_missing_or_non_explicit_consent_fails_closed(self):
        grant = self.consent.return_value
        for policy in (None, {**grant, "explicit": False}, {**grant, "state": "paused"},
                       {**grant, "retention": "no_capture"}, {**grant, "denied_categories": ["preference"]}):
            with self.subTest(policy=policy):
                self.consent.return_value = policy
                self.assertIsNone(self.capture("s", "user", "assistant"))
        self.extract.assert_not_called()
        self.service.capture_automatic.assert_not_called()

    def test_wrong_or_missing_consent_binding_fails_before_extraction(self):
        grant = self.consent.return_value
        for key, value in (("namespace", "other"), ("workspace", "other"),
                           ("actor", " "), ("version", True), ("version", "1"),
                           ("version", 0), ("policy_version", "unknown")):
            with self.subTest(key=key, value=value):
                for policy in ({**grant, key: value}, {name: val for name, val in grant.items() if name != key}):
                    self.consent.return_value = policy
                    self.assertIsNone(self.capture("s", "user", "assistant"))
        self.extract.assert_not_called()
        self.service.capture_automatic.assert_not_called()
        self.service.capture.assert_not_called()

    def test_malformed_extraction_and_consent_errors_fail_closed(self):
        self.consent.side_effect = RuntimeError("unavailable")
        self.assertIsNone(self.capture("s", "user", "assistant"))
        self.service.capture_automatic.assert_not_called()
        self.consent.side_effect = None
        self.extract.return_value = ["", 17]
        self.assertIsNone(self.capture("s", "user", "assistant"))
        self.extract.assert_called_once()
        self.service.capture_automatic.assert_not_called()

    def test_sensitive_source_is_rejected_before_extraction(self):
        self.assertIsNone(self.capture("s", "password=synthetic-value", "assistant"))
        self.extract.assert_not_called()
        self.service.capture_automatic.assert_not_called()

    def test_sensitive_extracted_fact_is_rejected_before_native_write(self):
        self.extract.return_value = ["password=synthetic-value"]
        self.assertIsNone(self.capture("s", "ordinary user text", "assistant"))
        self.service.capture_automatic.assert_not_called()

    def test_mcp_route_verifies_write_role_before_consent_and_capture(self):
        client = Mock(namespace="synthetic", workspace="profile")
        client._rpc.return_value = self.consent.return_value
        hook = self.provider_module._build_turn_capture(client)
        statement = "Remember that I prefer synthetic tea."
        hook("s", "Not a designated memory", "assistant")
        client.health.assert_not_called()
        client._rpc.assert_not_called()

        client.health.side_effect = [None, RuntimeError("unavailable")]
        hook("s", statement, "assistant")
        client._rpc.assert_called_once_with("capture_consent_inspect", {}, client._write_token)
        self.assertEqual(client.health.call_count, 2)

    def test_host_redaction_markers_block_capture(self):
        for marker in ("***", "[redacted]", "«redacted-secret»"):
            with self.subTest(marker=marker):
                self.assertIsNone(self.capture("s", f"ordinary input {marker}", "assistant"))
        self.extract.assert_not_called()
        self.service.capture_automatic.assert_not_called()

    def test_capture_backend_error_is_swallowed_without_promotion(self):
        self.service.capture_automatic.side_effect = RuntimeError("unavailable")
        self.assertIsNone(self.capture("s", "user", "assistant"))
        self.service.capture_automatic.assert_called_once()
        self.service.capture.assert_not_called()


if __name__ == "__main__":
    unittest.main()
