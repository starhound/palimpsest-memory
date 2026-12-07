import importlib.util
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import Mock

from integrations.hermes.turn_capture import OpenSearchTurnCapture


def load_provider():
    provider_module = types.ModuleType("agent.memory_provider")
    provider_module.MemoryProvider = type("MemoryProvider", (), {})
    provider_module.RecallStatus = lambda provider, count: (provider, count)
    agent = types.ModuleType("agent")
    agent.memory_provider = provider_module
    sys.modules["agent"] = agent
    sys.modules["agent.memory_provider"] = provider_module
    tools = types.ModuleType("tools")
    store = types.ModuleType("tools.memory_tool_store")
    store.MemoryStore = type("MemoryStore", (), {})
    store.ENTRY_DELIMITER = "\\n"
    store.FAILURE_CLASS = object()
    threats = types.ModuleType("tools.threat_patterns")
    threats.scan_for_threats = lambda text, scope=None: []
    tools.memory_tool_store = store
    tools.threat_patterns = threats
    sys.modules.update({"tools": tools, "tools.memory_tool_store": store,
                        "tools.threat_patterns": threats})
    store_module = types.ModuleType("hermes_authority_store")
    store_module.AuthorityConfigError = type("AuthorityConfigError", (RuntimeError,), {})
    store_module.AuthoritySettings = type("AuthoritySettings", (), {})
    store_module.PalimpsestMemoryStore = type("PalimpsestMemoryStore", (), {})
    store_module.authority_config_path = lambda home: home
    store_module.build_authority_client = lambda settings: None
    store_module.load_authority_settings = lambda home: None
    sys.modules["hermes_authority_store"] = store_module
    path = Path(__file__).parents[1] / "integrations" / "hermes" / "authority.py"
    spec = importlib.util.spec_from_file_location("turn_capture_provider_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TurnCaptureTests(unittest.TestCase):
    def setUp(self):
        self.service = Mock()
        self.service.aggregates = Mock(scope={"namespace": "synthetic", "workspace": "profile"})
        self.service.capture.return_value = {"turn_id": "s:1", "candidates": [{"status": "pending"}]}
        self.consent = Mock(return_value={
            "explicit": True, "state": "active", "retention": "durable",
            "denied_categories": [], "version": 1,
            "namespace": "synthetic", "workspace": "profile",
        })
        self.extract = Mock(return_value=["The user prefers synthetic tea."])
        self.capture = OpenSearchTurnCapture(self.service, self.consent, self.extract)

    def test_disabled_provider_does_not_capture_turn(self):
        provider = load_provider().PalimpsestProvider()
        provider.sync_turn("synthetic user turn", "synthetic assistant", session_id="s")
        self.service.capture.assert_not_called()

    def test_explicit_opt_in_routes_turn_to_native_pending_candidates(self):
        provider = load_provider().PalimpsestProvider(turn_capture_hook=self.capture)
        provider.sync_turn("synthetic user turn", "synthetic assistant", session_id="s")
        self.consent.assert_called_once_with("s")
        self.extract.assert_called_once_with("synthetic user turn", "synthetic assistant")
        self.service.capture.assert_called_once()
        args, kwargs = self.service.capture.call_args
        self.assertTrue(args[0].startswith("session-"))
        self.assertEqual(args[1], "synthetic user turn\nsynthetic assistant")
        self.assertEqual(args[2], ["The user prefers synthetic tea."])
        self.assertTrue(kwargs["request_id"].startswith("hermes-turn:"))

    def test_hook_is_optional_in_existing_provider_constructor(self):
        self.assertIsNotNone(load_provider().PalimpsestProvider())

    def test_missing_or_non_explicit_consent_fails_closed(self):
        for policy in (None, {"explicit": False, "state": "active", "retention": "durable", "denied_categories": []},
                       {"explicit": True, "state": "paused", "retention": "durable", "denied_categories": []},
                       {"explicit": True, "state": "active", "retention": "no_capture", "denied_categories": []},
                       {"explicit": True, "state": "active", "retention": "durable", "denied_categories": ["preference"]}):
            with self.subTest(policy=policy):
                self.service.reset_mock()
                self.consent.return_value = policy
                self.assertIsNone(self.capture("s", "user", "assistant"))
                self.service.capture.assert_not_called()

    def test_wrong_or_missing_scope_consent_fails_closed(self):
        for scope in ({}, {"namespace": "other", "workspace": "profile"},
                      {"namespace": "synthetic", "workspace": "other"}):
            with self.subTest(scope=scope):
                self.service.reset_mock()
                self.consent.return_value = {
                    "explicit": True, "state": "active", "retention": "durable",
                    "denied_categories": [], "version": 1, **scope,
                }
                self.assertIsNone(self.capture("s", "user", "assistant"))
                self.extract.assert_not_called()
                self.service.capture.assert_not_called()

    def test_malformed_extraction_and_consent_errors_fail_closed(self):
        self.consent.side_effect = RuntimeError("unavailable")
        self.assertIsNone(self.capture("s", "user", "assistant"))
        self.service.capture.assert_not_called()
        self.consent.side_effect = None
        self.consent.return_value = {
            "explicit": True, "state": "active", "retention": "durable",
            "denied_categories": [], "version": 1,
            "namespace": "synthetic", "workspace": "profile",
        }
        self.extract.return_value = ["", 17]
        self.assertIsNone(self.capture("s", "user", "assistant"))
        self.service.capture.assert_not_called()

    def test_sensitive_source_is_rejected_before_extraction(self):
        self.assertIsNone(self.capture("s", "password=synthetic-value", "assistant"))
        self.extract.assert_not_called()
        self.service.capture.assert_not_called()

    def test_sensitive_extracted_fact_is_rejected_before_native_write(self):
        self.extract.return_value = ["password=synthetic-value"]
        self.assertIsNone(self.capture("s", "ordinary user text", "assistant"))
        self.service.capture.assert_not_called()

    def test_capture_backend_error_is_swallowed_without_promotion(self):
        self.service.capture.side_effect = RuntimeError("unavailable")
        self.consent.return_value = {
            "explicit": True, "state": "active", "retention": "durable",
            "denied_categories": [], "version": 1,
            "namespace": "synthetic", "workspace": "profile",
        }
        self.assertIsNone(self.capture("s", "user", "assistant"))


if __name__ == "__main__":
    unittest.main()
