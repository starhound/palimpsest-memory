"""Opt-in BSC history freshness through real MCP and pinned native handoff."""

import json
import unittest

from tests import test_hermes_bsc_handoff as bsc
from tests import test_hermes_bsc_sequence as transport
from tests import test_hermes_context_completion as native


class HistoryRecheckTests(unittest.TestCase):
    def setUp(self):
        self.native = native.NativeContextTests()
        self.addCleanup(self.native.doCleanups)
        self.native.setUp()
        self.native.rows = []
        self.native.prepare()
        self.native.hooks.max_bytes = 12000

    def messages(self, output, key, args=None, ident="history-call"):
        messages = bsc.BscHandoffTests.messages(
            self, "memory_bsc_sequence_recall", output, key, ident
        )
        call = messages[0]
        if key == "messages":
            call = call["tool_calls"][0]["function"]
        call["arguments"] = json.dumps({"episode": "Cedar"} if args is None else args)
        return messages

    def test_real_forget_removes_previously_recalled_history_before_native_network(
        self,
    ):
        fixture = transport.HermesSequenceTransportTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        ident = fixture.approve(
            fixture.capture("history", "Cedar | step:1 | Next action stage_smoke")
        )
        provider = fixture.provider("fresh-history-reader")
        self.assertTrue(provider._ready)
        output = json.dumps(fixture.call(provider))
        self.assertIn(ident, output)
        checked = []
        from adapters.hermes_runtime_hooks import provider_tool_revalidator

        provider_check = provider_tool_revalidator(provider)
        observations = []

        def revalidate(name, arguments, prior):
            checked.append((name, arguments))
            import time

            start = time.monotonic()
            valid = provider_check(name, arguments, prior)
            observations.append(
                {
                    "accepted": valid,
                    "recheck_ms": round((time.monotonic() - start) * 1000, 3),
                }
            )
            return valid

        self.native.hooks.tool_revalidator = revalidate
        for key in ("messages", "input"):
            sent = self.native.actual_request(
                self.messages(output, key), key=key, request_id="current-" + key
            )
            self.assertIn(ident, json.dumps(sent))
        fixture.service.dispatch(
            "forget",
            {"id": ident, "request_id": "forget-history"},
            principal=fixture.actor,
        )
        self.native.now[0] += 61
        for key in ("messages", "input"):
            sent = self.native.actual_request(
                self.messages(output, key), key=key, request_id="forgotten-" + key
            )
            text = sent[key][1].get("output", sent[key][1].get("content"))
            self.assertNotIn(
                "stage_smoke",
                text,
                "forgotten BSC history reached native model boundary",
            )
            self.assertNotIn(ident, text)
            self.assertIn("[palimpsest omitted=true]", text)
            self.assertEqual(self.native.hooks.turns, {})
            self.assertEqual(self.native.ledger.records(), [])
        self.assertEqual(len(checked), 4)
        self.assertTrue(all(args == {"episode": "Cedar"} for _, args in checked))
        self.assertEqual(
            [row["accepted"] for row in observations], [True, True, False, False]
        )
        print(
            "HISTORY_RECHECK_OBSERVATION "
            + json.dumps(
                {
                    "version": "native-bsc-history-recheck-v1",
                    "samples": 4,
                    "observations": observations,
                    "model_network": "fake",
                    "authenticated_mcp": True,
                    "forget_suppressed_at_native_handoff": True,
                    "installed_runtime_verified": False,
                    "task_gain_measured": False,
                },
                sort_keys=True,
            )
        )

    def test_revalidation_refuses_non_object_or_oversize_arguments_before_callback(
        self,
    ):
        checked = []
        self.native.hooks.tool_revalidator = lambda *args: checked.append(args) or True
        for args in ([], None, {"episode": "x" * 8192}):
            with self.subTest(args_type=type(args).__name__):
                messages = self.messages("protected-value", "input")
                messages[0]["arguments"] = json.dumps(args)
                sent = self.native.actual_request(
                    messages, key="input", request_id="invalid-" + type(args).__name__
                )
                self.assertNotIn("protected-value", sent["input"][1]["output"])
        self.assertEqual(checked, [])

    def test_revalidation_caps_read_count_and_payload_before_provider(self):
        checked = []
        self.native.hooks.tool_revalidator = lambda *args: checked.append(args) or True
        self.native.hooks.max_bytes = 32768
        messages = []
        for n in range(22):
            messages += self.messages("value" + str(n), "input", ident="call-" + str(n))
        sent = self.native.actual_request(messages, key="input", request_id="bounded")
        self.assertEqual(len(checked), 20)
        self.assertIn("[palimpsest omitted=true]", sent["input"][-1]["output"])
        checked.clear()
        self.native.actual_request(
            self.messages("x" * 32769, "input"), key="input", request_id="large"
        )
        self.assertEqual(checked, [])

    def test_provider_bound_revalidator_uses_actual_readonly_transport(self):
        from adapters import hermes_runtime_hooks as runtime

        factory = getattr(runtime, "provider_tool_revalidator", None)
        self.assertTrue(callable(factory), "missing provider-bound history recheck")
        fixture = transport.HermesSequenceTransportTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        ident = fixture.approve(
            fixture.capture(
                "provider-check", "Cedar | step:1 | Next action stage_smoke"
            )
        )
        provider = fixture.provider("revalidator-reader")
        prior = json.dumps(fixture.call(provider))
        check = factory(provider)
        self.assertTrue(
            check("memory_bsc_sequence_recall", {"episode": "Cedar"}, prior)
        )
        fixture.service.dispatch(
            "forget",
            {"id": ident, "request_id": "factory-forget"},
            principal=fixture.actor,
        )
        self.assertFalse(
            check("memory_bsc_sequence_recall", {"episode": "Cedar"}, prior)
        )
        self.assertFalse(check("memory_forget", {"id": ident}, prior))

    def test_provider_composition_is_explicit_constructor_option(self):
        import inspect

        from adapters.hermes_runtime_hooks import RuntimeHooks

        self.assertIn("tool_revalidator", inspect.signature(RuntimeHooks).parameters)

        def check(*args):
            return True

        hooks = RuntimeHooks(
            lambda query: [], self.native.ledger, tool_revalidator=check
        )
        self.assertIs(hooks.tool_revalidator, check)

    def test_non_string_bsc_history_refuses_without_serializing_or_rechecking(self):
        checked = []
        self.native.hooks.tool_revalidator = lambda *args: checked.append(args) or True
        messages = self.messages({"protected-value": "not protocol text"}, "input")
        sent = self.native.actual_request(messages, key="input", request_id="non-text")
        self.assertNotIn("protected-value", sent["input"][1]["output"])
        self.assertEqual(checked, [])

    def test_provider_failure_and_non_boolean_confirmation_omit_without_leaking(self):
        def fail(*args):
            raise RuntimeError("SENSITIVE_SYNTHETIC_ERROR")

        for index, check in enumerate((fail, lambda *args: 1, lambda *args: None)):
            self.native.hooks.tool_revalidator = check
            for key in ("messages", "input"):
                messages = self.messages("protected-value", key)
                messages += bsc.BscHandoffTests.messages(
                    self, "unrelated_tool", "leave-other-tool", key, "other"
                )
                sent = self.native.actual_request(
                    messages, key=key, request_id=f"failure-{index}-{key}"
                )
                text = sent[key][1].get("output", sent[key][1].get("content"))
                self.assertIn("[palimpsest omitted=true]", text)
                self.assertNotIn("protected-value", json.dumps(sent))
                self.assertNotIn("SENSITIVE_SYNTHETIC_ERROR", json.dumps(sent))
                self.assertEqual(sent[key][3], messages[3])
                event = self.native.deliveries()[-1]
                self.assertEqual(event["tool_context_count"], 0)
                self.assertEqual(event["tool_omitted_count"], 1)
                self.assertFalse(event["prompt_included"])

    def test_real_stale_evidence_and_expiry_omit_original_history(self):
        from adapters.hermes_runtime_hooks import provider_tool_revalidator

        for mutation in ("stale", "expiry"):
            with self.subTest(mutation=mutation):
                fixture = transport.HermesSequenceTransportTests()
                self.addCleanup(fixture.doCleanups)
                fixture.setUp()
                ident = fixture.approve(
                    fixture.capture(
                        "change-" + mutation, "Cedar | step:1 | Next action stage_smoke"
                    )
                )
                provider = fixture.provider("history-" + mutation)
                output = json.dumps(fixture.call(provider))
                self.assertIn(ident, output)
                self.native.hooks.tool_revalidator = provider_tool_revalidator(provider)
                for key in ("messages", "input"):
                    sent = self.native.actual_request(
                        self.messages(output, key),
                        key=key,
                        request_id="positive-" + mutation + key,
                    )
                    self.assertIn(ident, json.dumps(sent))
                if mutation == "stale":
                    changed = fixture.service.dispatch(
                        "stale_revalidate",
                        {
                            "id": ident,
                            "source_hash": "changed-evidence",
                            "request_id": "change-source",
                        },
                        principal=fixture.actor,
                    )
                    self.assertEqual(changed["outcome"], "superseded")
                else:
                    fixture.service.research.set_retention(
                        ident, "2000-01-01T00:00:00Z"
                    )
                for key in ("messages", "input"):
                    sent = self.native.actual_request(
                        self.messages(output, key),
                        key=key,
                        request_id="negative-" + mutation + key,
                    )
                    self.assertNotIn("stage_smoke", json.dumps(sent))
                    self.assertNotIn(ident, json.dumps(sent))
                    self.assertIn("[palimpsest omitted=true]", json.dumps(sent))
                fixture.doCleanups()

    def test_attribution_failure_cannot_restore_refused_history_or_retry_network(self):
        from unittest.mock import patch

        self.native.hooks.tool_revalidator = lambda *args: False
        for key in ("messages", "input"):
            with self.subTest(protocol=key):
                with patch.object(
                    self.native.ledger,
                    "record",
                    side_effect=RuntimeError("SENSITIVE_SINK_ERROR"),
                ):
                    sent = self.native.actual_request(
                        self.messages("forgotten-history-value", key),
                        key=key,
                        request_id="failed-attribution-" + key,
                    )
                self.assertNotIn("forgotten-history-value", json.dumps(sent))
                self.assertNotIn("SENSITIVE_SINK_ERROR", json.dumps(sent))
                self.assertIn("[palimpsest omitted=true]", json.dumps(sent))
                self.assertEqual(len(self.native.sent), 1)
        self.assertEqual(self.native.deliveries(), [])
