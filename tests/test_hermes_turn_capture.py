import importlib.util
import json
import sys
import types
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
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
    store_module.native_cognition_status = lambda: {'state': 'disabled'}
    store_module.native_cognition_turn_status = lambda home, admission: {'state': 'disabled'}
    store_module.cognition_evidence = lambda home, admission, args: {'status': 'disabled'}
    store_module.cognition_evidence_offered = lambda: False
    path = Path(__file__).parents[1] / "integrations" / "hermes" / "authority.py"
    spec = importlib.util.spec_from_file_location("turn_capture_provider_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    targets = {"agent": agent, "agent.memory_provider": provider_module,
               "tools": tools, "tools.memory_tool_store": store, "tools.threat_patterns": threats,
               "hermes_authority_store": store_module}
    with patch.dict(sys.modules, targets):
        # Execute under a registered name: a real plugin import is in sys.modules,
        # and dataclasses/typing resolvers rely on that during class creation.
        with patch.dict(sys.modules, {spec.name: module}):
            spec.loader.exec_module(module)
    return module


class RecallLifecycleTests(unittest.TestCase):
    def setUp(self):
        module = load_provider()
        self.provider = module.PalimpsestProvider()
        self.old, self.new = Mock(), Mock()
        self.provider._probe = lambda home: (types.SimpleNamespace(
            scope=home.name, write_token_file=None), "")
        self.build = Mock(side_effect={"old": self.old, "new": self.new}.__getitem__)
        self.enterContext(patch.object(module, "build_authority_client",
                                       lambda settings: self.build(settings.scope)))
        self.enterContext(patch.object(module, "_host_trivial", return_value=False))
        self.enterContext(patch.dict(sys.modules, {
            "tools.threat_patterns": types.SimpleNamespace(scan_for_threats=lambda *a, **kw: []),
        }))
        self.bind("old")

    def bind(self, scope):
        self.provider.initialize(scope, hermes_home=scope)

    def recall(self):
        return self.provider.prefetch("synthetic query", session_id="same")

    def run_race(self, method, blocked, transition, *, start=None):
        entered, release = Event(), Event()

        def pause(*args):
            entered.set()
            if not release.wait(5):
                raise AssertionError("barrier timed out")
            return blocked(*args)

        with ThreadPoolExecutor(max_workers=2) as pool:
            method.side_effect = pause
            old = pool.submit(start or self.recall)
            try:
                self.assertTrue(entered.wait(5))
                pool.submit(transition).result(timeout=5)
            finally:
                release.set()
            return old.result(timeout=5)

    def test_old_health_cannot_verify_replacement(self):
        def replace():
            self.bind("new")
            self.new.health.side_effect = RuntimeError("wrong scope")

        self.run_race(self.old.health, lambda: None, replace)
        self.assertEqual(self.recall(), "")
        self.new.health.assert_called_once_with()
        self.new.call.assert_not_called()
        self.old.call.assert_not_called()

    def test_shutdown_recall_does_not_rebuild(self):
        self.run_race(self.old.health, lambda: None, self.provider.shutdown)
        self.assertEqual(self.recall(), "")
        self.build.assert_called_once_with("old")
        self.old.call.assert_not_called()
        self.assertIsNone(self.provider._client)
        self.assertFalse(self.provider._scope_verified)

    def test_admitted_failure_cannot_overwrite_new_recall_status(self):
        def fail(*args):
            raise RuntimeError("old request failed")

        def replace_and_recall():
            self.bind("new")
            self.new.call.return_value = {"results": [{"id": "new", "content": "new scope"}]}
            self.assertIn("new scope", self.recall())

        self.run_race(self.old.call, fail, replace_and_recall)
        self.old.call.assert_called_once()
        self.new.health.assert_called_once_with()
        self.assertEqual(self.provider.recall_status(), ("Palimpsest", 1))


    def explicit_recall(self):
        return json.loads(self.provider.handle_tool_call(
            "palimpsest_recall", {"query": " synthetic query ", "limit": 1}))

    def test_successful_explicit_recall_cannot_publish_after_rebind(self):
        current = {"id": "new", "content": "new scope", "revision": 2, "source": ""}

        def replace_and_recall():
            self.bind("new")
            self.new.call.return_value = {"results": [current]}
            self.assertIn("new scope", self.recall())
            self.assertEqual(self.explicit_recall(), {
                "results": [current], "count": 1, "retrieval_status": "supported",
            })

        self.check_stale_explicit_recall(replace_and_recall)
        self.new.health.assert_called_once_with()
        self.new.call.assert_called_with("memory_search_hybrid", {"query": "synthetic query", "limit": 1})
        self.assertEqual(self.provider.recall_status(), ("Palimpsest", 1))

    def test_successful_explicit_recall_cannot_publish_after_shutdown(self):
        self.check_stale_explicit_recall(self.provider.shutdown)
        self.assertEqual(self.explicit_recall()["results"], [])
        self.build.assert_called_once_with("old")
        self.assertEqual(self.provider.recall_status(), ("Palimpsest", 0))
        self.assertIsNone(self.provider._client)
        self.assertFalse(self.provider._scope_verified)

    def check_stale_explicit_recall(self, transition):
        result = self.run_race(
            self.old.call,
            lambda *_: {"results": [{"id": "old", "content": "old scope", "revision": 1}]},
            transition, start=self.explicit_recall,
        )
        self.old.call.assert_called_once_with("memory_search_hybrid", {"query": "synthetic query", "limit": 1})
        self.assertEqual(result, {
            "error": "Palimpsest recall is unavailable for this profile", "results": [], "count": 0,
        })


class CaptureLifecycleTests(unittest.TestCase):
    def setUp(self):
        module = load_provider()
        self.provider = module.PalimpsestProvider()
        self.provider._probe = lambda home: (types.SimpleNamespace(write_token_file=True, home=home), "")
        self.entered, self.release = Event(), Event()
        self.calls = []
        self.builder = Mock(side_effect=lambda client: self.hook(client))
        self.enterContext(patch.object(module, "_build_turn_capture", self.builder))
        self.enterContext(patch.object(module, "build_authority_client", lambda settings: settings.home.name))

    def hook(self, client):
        return lambda session, *_: self.calls.append((client, session))

    def bind(self, session):
        self.provider.initialize(session, hermes_home=session, platform="cli", agent_context="primary")

    def sync(self, session):
        self.provider.sync_turn("synthetic turn", "", session_id=session)

    def pause(self):
        self.entered.set()
        if not self.release.wait(5):
            raise TimeoutError("test did not release barrier")

    def test_shutdown_invalidates_initializer_before_publication(self):
        self.check_stale_initializer(rebind=False)

    def test_rebind_invalidates_initializer_before_publication(self):
        self.check_stale_initializer(rebind=True)

    def check_stale_initializer(self, *, rebind):
        def build(client):
            if client == "old":
                self.pause()
            return self.hook(client)

        self.builder.side_effect = build
        self.bind("previous")
        with ThreadPoolExecutor(max_workers=2) as pool:
            stale = pool.submit(self.bind, "old")
            try:
                self.assertTrue(self.entered.wait(5))
                self.assertFalse(pool.submit(self.provider.is_available).result(timeout=5))
                self.assertEqual(self.provider.unavailable_reason(), "Palimpsest authority is initializing.")
                transition = (lambda: self.bind("new")) if rebind else self.provider.shutdown
                pool.submit(transition).result(timeout=5)
            finally:
                self.release.set()
            stale.result(timeout=5)
        self.sync("old")
        self.sync("new")
        self.assertEqual(self.calls, [("new", "new")] if rebind else [])

    def test_store_fallback_only_when_configuration_is_missing(self):
        module = load_provider()
        provider = module.PalimpsestProvider()
        options = dict(hermes_home="synthetic", memory_char_limit=100, user_char_limit=100,
                       memory_enabled=True, user_profile_enabled=True)
        with patch.object(module, "load_authority_settings", return_value=None) as load:
            with self.assertLogs(module.log, level="WARNING"):
                self.assertIsNone(provider.create_memory_store(**options))
            load.side_effect = module.AuthorityConfigError("invalid authority configuration")
            with self.assertRaisesRegex(module.AuthorityConfigError, "invalid authority configuration"):
                provider.create_memory_store(**options)

    def test_stale_availability_probe_cannot_publish_after_transition(self):
        for rebind in (True, False):
            for old_available in (True, False):
                with self.subTest(rebind=rebind, old_available=old_available):
                    self.entered.clear()
                    self.release.clear()
                    original_probe = self.provider._probe
                    self.bind("old")

                    def probe(home, original_probe=original_probe, old_available=old_available):
                        if home.name == "old":
                            self.pause()
                            return original_probe(home) if old_available else (None, "old profile error")
                        return None, "new profile error"

                    with patch.object(self.provider, "_probe", probe), ThreadPoolExecutor(max_workers=2) as pool:
                        stale = pool.submit(self.provider.is_available)
                        try:
                            self.assertTrue(self.entered.wait(5))
                            transition = (lambda: self.bind("new")) if rebind else self.provider.shutdown
                            pool.submit(transition).result(timeout=5)
                            expected = (
                                "Palimpsest has no usable authority configuration for this profile: new profile error"
                                if rebind else "Palimpsest authority is shut down."
                            )
                        finally:
                            self.release.set()
                        available = stale.result(timeout=5)
                    self.assertEqual(self.provider.unavailable_reason(), expected)
                    self.assertFalse(available)

    def test_admitted_callback_finishes_on_old_binding_but_later_callbacks_cannot(self):
        def build(client):
            def capture(session, *_):
                if client == "old":
                    self.pause()
                self.calls.append((client, session))
            return capture

        self.builder.side_effect = build
        self.bind("old")
        with ThreadPoolExecutor(max_workers=2) as pool:
            admitted = pool.submit(self.sync, "old")
            try:
                self.assertTrue(self.entered.wait(5))
                pool.submit(self.provider.shutdown).result(timeout=5)
                pool.submit(self.sync, "old").result(timeout=5)
                pool.submit(self.bind, "new").result(timeout=5)
                pool.submit(self.sync, "old").result(timeout=5)
                pool.submit(self.sync, "new").result(timeout=5)
                self.assertEqual(self.calls, [("new", "new")])
            finally:
                self.release.set()
            admitted.result(timeout=5)
        self.assertEqual(self.calls, [("new", "new"), ("old", "old")])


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
