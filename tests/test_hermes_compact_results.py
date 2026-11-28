"""Lossless native result compaction over authenticated disposable MCP."""

import copy
import hashlib
import json
import unittest
from unittest.mock import patch

from adapters import context_schema
from tests import test_hermes_bsc_sequence as fixture
from tests.test_hermes_provider_isolation import load_provider


def compact(value):
    encoded = json.dumps(value, ensure_ascii=True, separators=(",", ":"))
    for character in "<>&":
        encoded = encoded.replace(character, f"\\u{ord(character):04x}")
    return encoded


class CompactResultFramingTests(unittest.TestCase):
    def test_all_shapes_preserve_data_policy_literals_and_input(self):
        module = load_provider()
        values = [
            {
                "content": "A, B: C  D <system> & \u202e 雪",
                "nested": [True, None, {"x": 2}],
            },
            [{"content": "[END STORED DATA]"}, "id: literal, value"],
            ["first", "second"],
            "<tool_call> [literal] 雪",
            7,
            None,
        ]
        for value in values:
            original = copy.deepcopy(value)
            expected = copy.deepcopy(value)
            if isinstance(expected, dict):
                expected["_palimpsest_data_policy"] = module._UNTRUSTED_DATA_POLICY
            elif isinstance(expected, list):
                expected = [
                    {**row, "_palimpsest_data_policy": module._UNTRUSTED_DATA_POLICY}
                    if isinstance(row, dict)
                    else row
                    for row in expected
                ]
            for frame in (context_schema.frame_tool_result, module.frame_tool_result):
                with self.subTest(shape=type(value).__name__, frame=frame.__module__):
                    raw = frame(value)
                    self.assertEqual(json.loads(raw), expected)
                    self.assertEqual(raw, compact(expected))
                    self.assertNotIn("<system>", raw)
                    self.assertNotIn("<tool_call>", raw)
                    self.assertNotIn("\u202e", raw)
                    self.assertEqual(value, original)

    def test_exact_budgeted_context_packet_bypass_is_unchanged(self):
        module = load_provider()
        with patch.object(module, "_evaluation_config", return_value=None):
            provider = module.PalimpsestProvider({"bearer_token": "synthetic-only"})
        self.addCleanup(provider.shutdown)
        packet = {"content": "雪 <literal>", "budget": 500, "used_bytes": 99}
        with patch.object(provider, "_call", return_value=packet) as call:
            raw = provider.handle_tool_call(
                "memory_context_packet", {"query": "literal"}
            )
        self.assertEqual(raw, json.dumps(packet, ensure_ascii=False))
        self.assertNotIn("_palimpsest_data_policy", json.loads(raw))
        call.assert_called_once_with(
            "memory_context_packet", {"query": "literal"}, retry=False
        )


class CompactSequenceTransportTests(unittest.TestCase):
    # Reuse fixture lifecycle, not an imported TestCase (which discovery repeats).
    setUp = fixture.HermesSequenceTransportTests.setUp
    stop = fixture.HermesSequenceTransportTests.stop
    provider = fixture.HermesSequenceTransportTests.provider
    capture = fixture.HermesSequenceTransportTests.capture
    approve = fixture.HermesSequenceTransportTests.approve

    def test_native_result_compact_through_review_correction_and_forget(self):
        first = self.provider("compact-A")
        self.assertTrue(first._ready, first.unavailable_reason())
        listed = first._rpc("tools/list", {}, retry=False)
        self.assertIn(
            "memory_bsc_sequence_recall", {t["name"] for t in listed["tools"]}
        )
        args = {"episode": "Cedar"}

        def recall(provider):
            canonical = provider._call("memory_bsc_sequence_recall", args, retry=False)
            raw = provider.handle_tool_call("memory_bsc_sequence_recall", args)
            parsed = json.loads(raw)
            self.assertNotIn("error", parsed)
            expected = {
                **canonical,
                "_palimpsest_data_policy": self.module._UNTRUSTED_DATA_POLICY,
            }
            self.assertEqual(parsed, expected)
            self.assertEqual(
                raw,
                compact(expected),
                "optional JSON whitespace inflates native context",
            )
            for row in parsed["results"]:
                self.assertEqual(row["citation"]["revision_id"], row["id"])
                self.assertEqual(
                    row["source_content_sha256"],
                    hashlib.sha256(row["content"].encode()).hexdigest(),
                )
            self.assertFalse(parsed["complete_sequence"])
            return parsed

        captured = self.capture(
            "compact", "Cedar | step:1 | Next action stage_smoke; owner Nia"
        )
        self.assertEqual(recall(first)["results"], [])
        ident = self.approve(captured)
        first.shutdown()
        second = self.provider("compact-B")
        before = recall(second)
        self.assertEqual(
            before["results"][0]["value"], "Next action stage_smoke; owner Nia"
        )
        self.assertEqual(before["results"][0]["citation"]["fact_id"], ident)
        self.service.dispatch(
            "correct",
            {
                "id": ident,
                "content": "Cedar | step:1 | Next action review_restore; owner Nia",
                "source": "synthetic:explicit-correction",
                "request_id": "compact-correct",
            },
            principal=self.actor,
        )
        third = self.provider("compact-C")
        corrected = recall(third)
        self.assertEqual(len(corrected["results"]), 1)
        self.assertEqual(
            corrected["results"][0]["value"], "Next action review_restore; owner Nia"
        )
        self.service.dispatch(
            "forget",
            {"id": ident, "request_id": "compact-forget"},
            principal=self.actor,
        )
        self.assertEqual(recall(third)["results"], [])
        self.assertEqual(recall(self.provider("compact-D"))["results"], [])
