"""Hybrid history freshness through authenticated MCP and native handoff."""

import json
import time
import unittest

from tests import test_hermes_bsc_handoff as bsc
from tests import test_hermes_bsc_sequence as transport
from tests import test_hermes_context_completion as native


class HybridHistoryTests(unittest.TestCase):
    def setUp(self):
        self.native = native.NativeContextTests()
        self.addCleanup(self.native.doCleanups)
        self.native.setUp()
        self.native.rows = []
        self.native.prepare()
        self.native.hooks.max_bytes = 12000

    def messages(self, output, key, args=None, ident="hybrid-history"):
        messages = bsc.BscHandoffTests.messages(
            self, "memory_search_hybrid", output, key, ident
        )
        call = messages[0]
        if key == "messages":
            call = call["tool_calls"][0]["function"]
        call["arguments"] = json.dumps(
            {"query": "Cedar stage_smoke", "limit": 3, "prefetch": True}
            if args is None
            else args
        )
        return messages

    def test_actual_forget_omits_prior_hybrid_citation_at_native_boundary(self):
        from adapters.hermes_runtime_hooks import provider_tool_revalidator

        fixture = transport.HermesSequenceTransportTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        receipt = fixture.capture("hybrid", "Cedar next action stage_smoke")
        provider = fixture.provider("hybrid-reader")
        self.assertTrue(provider._ready)
        args = {"query": "Cedar stage_smoke", "limit": 3, "prefetch": True}
        pending = json.loads(provider.handle_tool_call("memory_search_hybrid", args))
        self.assertEqual(pending["results"], [])
        ident = fixture.approve(receipt)
        output = provider.handle_tool_call("memory_search_hybrid", args)
        result = json.loads(output)
        self.assertNotIn("error", result)
        self.assertTrue(result["results"])
        self.assertIn(ident, output)
        observations = []
        check = provider_tool_revalidator(provider)

        def measured(name, arguments, prior):
            start = time.monotonic()
            accepted = check(name, arguments, prior)
            observations.append(
                {
                    "accepted": accepted,
                    "recheck_ms": round((time.monotonic() - start) * 1000, 3),
                }
            )
            return accepted

        self.native.hooks.tool_revalidator = measured
        for key in ("messages", "input"):
            sent = self.native.actual_request(
                self.messages(output, key), key=key, request_id="current-" + key
            )
            self.assertIn(ident, json.dumps(sent))
        fixture.service.dispatch(
            "forget",
            {"id": ident, "request_id": "hybrid-forget"},
            principal=fixture.actor,
        )
        self.native.now[0] += 61
        for key in ("messages", "input"):
            with self.subTest(protocol=key):
                sent = self.native.actual_request(
                    self.messages(output, key), key=key, request_id="forgotten-" + key
                )
                text = sent[key][1].get("output", sent[key][1].get("content"))
                self.assertNotIn(
                    "stage_smoke",
                    text,
                    "forgotten hybrid history reached the native model boundary",
                )
                self.assertNotIn(ident, text)
                self.assertIn("[palimpsest omitted=true]", text)
        self.assertEqual(self.native.hooks.turns, {})
        self.assertEqual(self.native.ledger.records(), [])

        self.assertEqual(
            [row["accepted"] for row in observations], [True, True, False, False]
        )
        print(
            "HYBRID_HISTORY_OBSERVATION "
            + json.dumps(
                {
                    "version": "native-hybrid-history-v1",
                    "observations": observations,
                    "samples": 4,
                    "model_network": "fake",
                    "authenticated_mcp": True,
                    "installed_runtime_verified": False,
                    "task_gain_measured": False,
                },
                sort_keys=True,
            )
        )

    def test_changed_source_and_expiry_suppress_original_hybrid_history(self):
        from adapters.hermes_runtime_hooks import provider_tool_revalidator

        for mutation in ("stale", "expiry"):
            with self.subTest(mutation=mutation):
                fixture = transport.HermesSequenceTransportTests()
                self.addCleanup(fixture.doCleanups)
                fixture.setUp()
                ident = fixture.approve(
                    fixture.capture(mutation, "Cedar next action stage_smoke")
                )
                provider = fixture.provider("hybrid-" + mutation)
                args = {"query": "Cedar stage_smoke", "limit": 3, "prefetch": True}
                output = provider.handle_tool_call("memory_search_hybrid", args)
                self.assertIn(ident, output)
                self.native.hooks.tool_revalidator = provider_tool_revalidator(provider)
                for key in ("messages", "input"):
                    sent = self.native.actual_request(
                        self.messages(output, key),
                        key=key,
                        request_id="before-" + mutation + key,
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
                        request_id="after-" + mutation + key,
                    )
                    text = sent[key][1].get("output", sent[key][1].get("content"))
                    self.assertNotIn(ident, text)
                    self.assertNotIn("stage_smoke", text)
                    self.assertIn("[palimpsest omitted=true]", text)
                fixture.doCleanups()

    def test_hybrid_and_bsc_share_read_budget_and_argument_output_bounds(self):
        checked = []
        self.native.hooks.tool_revalidator = lambda *args: checked.append(args) or True
        self.native.hooks.max_bytes = 32768
        messages = []
        for n in range(22):
            pair = self.messages("value" + str(n), "input", ident="call-" + str(n))
            if n % 2:
                pair[0]["name"] = "memory_bsc_sequence_recall"
                pair[0]["arguments"] = '{"episode":"Cedar"}'
            messages += pair
        sent = self.native.actual_request(
            messages, key="input", request_id="shared-bound"
        )
        self.assertEqual(len(checked), 20)
        self.assertEqual(
            {row[0] for row in checked},
            {"memory_search_hybrid", "memory_bsc_sequence_recall"},
        )
        self.assertIn("[palimpsest omitted=true]", sent["input"][-1]["output"])
        checked.clear()
        for n, (args, output) in enumerate(
            (
                ([], "protected-value"),
                (None, "protected-value"),
                ({"query": "界" * 3000}, "protected-value"),
                ({}, "x" * 32769),
                ({}, {"protected-value": "not protocol text"}),
            )
        ):
            messages = self.messages(output, "input", args)
            messages[0]["arguments"] = json.dumps(args)
            sent = self.native.actual_request(
                messages,
                key="input",
                request_id="invalid-" + str(n),
            )
            self.assertIn("[palimpsest omitted=true]", sent["input"][1]["output"])
        self.assertEqual(checked, [])

    def test_refusal_preserves_unrelated_tools_and_does_not_retry_or_echo_errors(self):
        def fail(*args):
            raise RuntimeError("SENSITIVE_SYNTHETIC_ERROR")

        for n, check in enumerate((fail, lambda *args: 1, lambda *args: None)):
            self.native.hooks.tool_revalidator = check
            for key in ("messages", "input"):
                messages = self.messages("protected-value", key)
                messages += bsc.BscHandoffTests.messages(
                    self, "unrelated_tool", "leave-other-tool", key, "other"
                )
                sent = self.native.actual_request(
                    messages, key=key, request_id=f"failure-{n}-{key}"
                )
                self.assertNotIn("protected-value", json.dumps(sent))
                self.assertNotIn("SENSITIVE_SYNTHETIC_ERROR", json.dumps(sent))
                self.assertEqual(sent[key][3], messages[3])
                self.assertEqual(len(self.native.sent), 1)
                self.assertEqual(self.native.deliveries()[-1]["tool_omitted_count"], 1)

    def test_provider_factory_preserves_args_and_refuses_writes_auth_and_scope(self):
        from adapters.hermes_runtime_hooks import provider_tool_revalidator

        fixture = transport.HermesSequenceTransportTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        ident = fixture.approve(
            fixture.capture("auth", "Cedar next action stage_smoke")
        )
        provider = fixture.provider("auth-reader")
        args = {"query": "Cedar stage_smoke", "limit": 3, "prefetch": True}
        original = dict(args)
        prior = provider.handle_tool_call("memory_search_hybrid", args)
        self.assertIn(ident, prior)
        check = provider_tool_revalidator(provider)
        self.assertTrue(check("memory_search_hybrid", args, prior))
        self.assertEqual(args, original)
        self.assertFalse(
            check("memory_search_hybrid", {**args, "workspace": "foreign"}, prior)
        )
        wrong = fixture.provider("wrong-reader", token="fixture-wrong")
        self.assertFalse(wrong._ready)
        self.assertFalse(
            provider_tool_revalidator(wrong)("memory_search_hybrid", args, prior)
        )
        calls = []

        class NeverDispatch:
            def handle_tool_call(self, *args):
                calls.append(args)
                raise AssertionError("non-repeatable tool was dispatched")

        guarded = provider_tool_revalidator(NeverDispatch())
        for tool in (
            "memory_forget",
            "memory_candidate_approve",
            "memory_context_packet",
            "memory_search_page",
            "memory_retrieval_attribution",
            "unrelated_tool",
        ):
            self.assertFalse(guarded(tool, {"id": ident}, prior))
        self.assertEqual(calls, [])
