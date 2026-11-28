"""Opt-in native recall-frame freshness; real authenticated synthetic MCP."""

import copy
import json
import time
import unittest

from tests import test_hermes_bsc_sequence as transport
from tests import test_hermes_context_completion as native


class RecallFrameFreshnessTests(unittest.TestCase):
    def setUp(self):
        self.native = native.NativeContextTests()
        self.addCleanup(self.native.doCleanups)
        self.native.setUp()
        self.native.hooks.revalidate_recall = True

    def test_actual_forget_retires_cached_native_recall_before_model_handoff(self):
        from adapters.hermes_runtime_hooks import provider_retriever

        fixture = transport.HermesSequenceTransportTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        receipt = fixture.capture("frame", "Cedar next action stage_smoke")
        provider = fixture.provider("frame-reader")
        self.assertTrue(provider._ready)
        retrieve = provider_retriever(provider)
        self.assertEqual(retrieve("Cedar stage_smoke"), [])
        ident = fixture.approve(receipt)
        self.native.hooks.retrieve = retrieve
        self.native.prepare("Cedar stage_smoke")
        cached = self.native.hooks.turns[("session", "turn")]
        self.assertIn(ident, str(cached.frames))
        observations = []
        for key in ("messages", "input"):
            started = time.monotonic()
            sent = self.native.actual_request(
                [{"role": "user", "content": "Cedar stage_smoke"}],
                key=key,
                request_id="frame-current-" + key,
            )
            observations.append(round((time.monotonic() - started) * 1000, 3))
            self.assertIn(ident, json.dumps(sent))
        fixture.service.dispatch(
            "forget",
            {"id": ident, "request_id": "frame-forget"},
            principal=fixture.actor,
        )
        for key in ("messages", "input"):
            started = time.monotonic()
            sent = self.native.actual_request(
                [{"role": "user", "content": "Cedar stage_smoke"}],
                key=key,
                request_id="frame-forgotten-" + key,
            )
            observations.append(round((time.monotonic() - started) * 1000, 3))
            self.assertNotIn(
                ident,
                json.dumps(sent),
                "forgotten cached prefetch citation reached model handoff",
            )
            self.assertNotIn("stage_smoke", json.dumps(sent[key][1:]))
            self.assertIn("[palimpsest omitted=true]", json.dumps(sent))
            event = self.native.deliveries()[-1]
            self.assertEqual(event["included_count"], 0)
            self.assertFalse(event["prompt_included"])
        self.assertEqual(
            len(cached.frames), 1, "historical cache is not fresh substitution"
        )
        print(
            "RECALL_FRAME_OBSERVATION "
            + json.dumps(
                {
                    "version": "native-recall-frame-freshness-v1",
                    "samples": 4,
                    "handoff_ms": observations,
                    "authenticated_mcp": True,
                    "model_network": "fake",
                    "active_runtime_installed": False,
                    "task_gain_measured": False,
                },
                sort_keys=True,
            )
        )

    def test_actual_stale_and_retention_expiry_remove_original_frames(self):
        from adapters.hermes_runtime_hooks import provider_retriever

        for mutation in ("stale", "expiry"):
            with self.subTest(mutation=mutation):
                fixture = transport.HermesSequenceTransportTests()
                self.addCleanup(fixture.doCleanups)
                fixture.setUp()
                ident = fixture.approve(fixture.capture(mutation, "Cedar stage_smoke"))
                provider = fixture.provider("frame-" + mutation)
                self.native.hooks.retrieve = provider_retriever(provider)
                # A separate real native turn, not a refreshed historical frame.
                self.native.hooks.purge(all_scoped=True)
                turn = "turn"
                self.native.prepare("Cedar stage_smoke", turn=turn)
                original = self.native.hooks.turns[("session", turn)]
                self.assertIn(ident, str(original.frames))
                for key in ("messages", "input"):
                    sent = self.native.actual_request(
                        [{"role": "user", "content": "Cedar stage_smoke"}],
                        key=key,
                        request_id="before-" + mutation + key,
                    )
                    self.assertIn(ident, json.dumps(sent))
                if mutation == "stale":
                    result = fixture.service.dispatch(
                        "stale_revalidate",
                        {
                            "id": ident,
                            "source_hash": "changed",
                            "request_id": "stale-frame",
                        },
                        principal=fixture.actor,
                    )
                    self.assertEqual(result["outcome"], "superseded")
                else:
                    fixture.service.research.set_retention(
                        ident, "2000-01-01T00:00:00Z"
                    )
                for key in ("messages", "input"):
                    sent = self.native.actual_request(
                        [{"role": "user", "content": "Cedar stage_smoke"}],
                        key=key,
                        request_id="after-" + mutation + key,
                    )
                    self.assertNotIn(ident, json.dumps(sent))
                    self.assertIn("[palimpsest omitted=true]", json.dumps(sent))
                fixture.doCleanups()

    def test_original_queries_share_two_reads_and_bounded_candidate_population(self):
        calls = []
        consumed = []
        initial = {"id": "initial", "content": "original content"}
        followup = {"id": "followup", "content": "followup content"}

        def retrieve(query):
            calls.append(query)
            row = followup if "component" in query else initial
            if len(calls) <= 2:
                return [row]

            def rows():
                yield row
                for n in range(100):
                    consumed.append(n)
                    yield {"id": str(n), "content": "not a replacement"}

            return rows()

        self.native.hooks.retrieve = retrieve
        self.native.prepare("Cedar")
        self.native.actual_request(
            [
                {"role": "user", "content": "Cedar"},
                {"role": "tool", "content": '{"entity":"component"}'},
            ]
        )
        self.assertEqual(
            calls, ["Cedar", "Cedar component", "Cedar", "Cedar component"]
        )
        self.assertEqual(len(consumed), 40)
        self.assertIn("original content", json.dumps(self.native.sent))
        self.assertIn("followup content", json.dumps(self.native.sent))
        self.assertNotIn("not a replacement", json.dumps(self.native.sent))

    def test_failure_discards_partial_read_and_keeps_unrelated_prompt_unchanged(self):
        self.native.prepare()
        frame = next(iter(self.native.hooks.turns[("session", "turn")].frames.values()))
        calls = []

        def fail(query):
            calls.append(query)
            yield self.native.rows[0]
            raise RuntimeError("SENSITIVE_SYNTHETIC_ERROR")

        self.native.hooks.retrieve = fail
        for key in ("messages", "input"):
            original = [
                {"role": "user", "content": "unaltered user text"},
                {"role": "user", "content": "keep prefix " + frame + " keep suffix"},
            ]
            saved = copy.deepcopy(original)
            sent = self.native.actual_request(
                original, key=key, request_id="partial-" + key
            )
            self.assertEqual(original, saved)
            self.assertEqual(sent[key][0], original[0])
            text = json.dumps(sent)
            self.assertNotIn("synthetic initial context", text)
            self.assertNotIn("SENSITIVE_SYNTHETIC_ERROR", text)
            self.assertIn("keep prefix", text)
            self.assertIn("keep suffix", text)
            self.assertEqual(len(self.native.sent), 1)
            self.assertEqual(self.native.deliveries()[-1]["skipped_boundary"], 1)
        self.assertEqual(calls, ["locate project", "locate project"])

    def test_removed_frames_do_not_trigger_retrieval_and_default_is_unchanged(self):
        from adapters.hermes_runtime_hooks import RuntimeHooks

        self.native.prepare()
        original = self.native.hooks.turns[("session", "turn")]
        calls = []
        self.native.hooks.retrieve = lambda query: calls.append(query) or []
        result = self.native.hooks._bound_handoff(
            {"messages": [{"role": "user", "content": "other"}]}, original
        )
        self.assertEqual(calls, [])
        self.assertEqual(result[1], 0)
        default = RuntimeHooks(
            lambda query: self.fail("default must not reread"), self.native.ledger
        )
        self.assertFalse(default.revalidate_recall)
        frame = next(iter(original.frames.values()))
        request = {"messages": [{"role": "user", "content": frame}]}
        kept = default._bound_handoff(request, original)[0]
        self.assertIn(frame, kept["messages"][0]["content"])
        with self.assertRaisesRegex(ValueError, "boolean"):
            RuntimeHooks(lambda q: [], self.native.ledger, revalidate_recall="yes")

    def test_changed_row_or_missing_snapshot_never_substitutes_new_content(self):
        self.native.prepare()
        original = self.native.hooks.turns[("session", "turn")]
        self.native.rows = [{"id": "memory-one", "content": "replacement content"}]
        for key in ("messages", "input"):
            sent = self.native.actual_request(
                [{"role": "user", "content": "locate project"}],
                key=key,
                request_id="changed-" + key,
            )
            self.assertNotIn("synthetic initial context", json.dumps(sent))
            self.assertNotIn("replacement content", json.dumps(sent))
            self.assertIn("[palimpsest omitted=true]", json.dumps(sent))
        self.native.rows = [
            {"id": "memory-one", "content": "synthetic initial context"}
        ]
        original.frame_sources.clear()
        sent = self.native.actual_request(
            [{"role": "user", "content": "locate project"}],
            request_id="missing-snapshot",
        )
        self.assertNotIn("synthetic initial context", json.dumps(sent))

    def test_top_level_fields_and_mixed_units_keep_full_budget_and_no_reinsertion(self):
        self.native.prepare()
        original = self.native.hooks.turns[("session", "turn")]
        frame = next(iter(original.frames.values()))
        self.native.rows = []
        request = {
            "messages": [{"role": "user", "content": "keep user"}],
            "system": "keep system " + frame,
            "instructions": [{"type": "text", "text": "keep instructions " + frame}],
        }
        bound, used, omissions, count, _ = self.native.hooks._bound_handoff(
            request, original
        )
        self.assertNotIn("synthetic initial context", json.dumps(bound))
        self.assertEqual(request["system"], "keep system " + frame)
        self.assertEqual(bound["messages"][0], request["messages"][0])
        self.assertIn("keep system", bound["system"])
        self.assertEqual(
            omissions, 0
        )  # unique retired frame counted by included difference
        self.assertEqual(count, 0)
        units = [{name: bound[name]} for name in ("system", "instructions")]
        units += bound["messages"][1:]
        actual = sum(
            len(json.dumps(unit, ensure_ascii=True, separators=(",", ":")).encode()) + 1
            for unit in units
        )
        self.assertEqual(used, actual)
        self.assertLessEqual(actual, self.native.hooks.max_bytes)
