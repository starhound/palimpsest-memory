"""Dedicated trace metadata boundary tests for the native tracer (palimpsest.tracing).

Originally written against the Langfuse exporter; Langfuse was retired in 0.6.0
and the same boundary now applies to the native content-free tracer.

Covers search and search_hybrid limit sanitization:
- Valid bounded integers within each operation's actual runtime bounds pass through
- bool, out-of-bound int, NaN (float), arbitrary str, None, sys.maxsize are omitted
- Bounds: both search and search_hybrid admit 1..1000 at the service dispatch layer
  (search: store._search enforces 1..1000; search_hybrid: research._configured_hybrid_search
   enforces 1..1000 — the service always routes search_hybrid through the research layer)
- Error identity and aggregate metrics behavior are preserved in all cases
- Records are captured in process; no SDK, no cloud telemetry, no network calls.
"""
import json
import math
import sys
import unittest
from unittest.mock import patch

from evaluation.offline import ACTOR, fixture_service, isolated_environment
from palimpsest.tracing import TRACE_SCHEMA, NativeTracer

CONTENT_KEYS = ('query', 'args', 'principal', 'request_id', 'results', 'content', 'error', 'message')


def _make_sink(service):
    """Install a capturing native tracer; return the list of emitted records."""
    captured = []
    tracer = NativeTracer(enabled=True)
    original = tracer.record

    def record(*args, **kwargs):
        emitted = original(*args, **kwargs)
        if emitted is not None:
            captured.append(emitted)
        return emitted

    tracer.record = record
    service.tracer = tracer
    return captured


class TraceLimitSanitizationTests(unittest.TestCase):
    """Verify the trace record's limit is omitted for any value outside the actual operation bounds."""

    def setUp(self):
        from contextlib import ExitStack
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(isolated_environment())
        self.service = self.stack.enter_context(fixture_service())

    # ------------------------------------------------------------------
    # Helper
    # ------------------------------------------------------------------

    def _dispatch_search(self, operation, limit, expect_error=False):
        """Dispatch search/search_hybrid with given limit; return (captured, raised)."""
        captured = _make_sink(self.service)
        raised = None
        try:
            self.service.dispatch(operation, {'query': 'probe', 'limit': limit}, principal=ACTOR)
        except Exception as exc:
            raised = exc
        if expect_error:
            self.assertIsNotNone(raised, f"Expected an error for limit={limit!r}")
        return captured, raised

    def _assert_content_free(self, record, label):
        self.assertEqual(record['schema'], TRACE_SCHEMA, f"{label}: record must carry the native trace schema")
        for key in CONTENT_KEYS:
            self.assertNotIn(key, record, f"{label}: {key!r} must never appear in a trace record")

    def _assert_limit_absent(self, captured, label):
        self.assertEqual(len(captured), 1, f"{label}: expected exactly one trace observation")
        meta = captured[0]
        self.assertNotIn('limit', meta, f"{label}: 'limit' must not appear in trace metadata")
        self._assert_content_free(meta, label)

    def _assert_limit_present(self, captured, expected_value, label):
        self.assertEqual(len(captured), 1, f"{label}: expected exactly one trace observation")
        meta = captured[0]
        self.assertIn('limit', meta, f"{label}: 'limit' should appear in trace metadata")
        self.assertEqual(meta['limit'], expected_value, f"{label}: limit value mismatch")
        self._assert_content_free(meta, label)

    def _assert_no_leak(self, captured, marker, label):
        self.assertNotIn(marker, json.dumps(captured),
                         f"{label}: marker leaked into trace: {marker!r}")

    # ------------------------------------------------------------------
    # Arbitrary string limit — the original defect
    # ------------------------------------------------------------------

    def test_search_hybrid_arbitrary_str_limit_omitted_on_error(self):
        marker = 'SYNTHETIC_SECRET_LIMIT_IDENTIFIER'
        for op in ('search', 'search_hybrid'):
            captured, exc = self._dispatch_search(op, marker, expect_error=True)
            self.assertIsInstance(exc, ValueError, f"{op}: should refuse non-integer limit")
            self._assert_limit_absent(captured, f"{op}/str_limit")
            self._assert_no_leak(captured, marker, f"{op}/str_limit")
            self.assertEqual(captured[0]['outcome'], 'error')

    def test_search_hybrid_empty_str_limit_omitted_on_error(self):
        for op in ('search', 'search_hybrid'):
            captured, exc = self._dispatch_search(op, '', expect_error=True)
            self.assertIsInstance(exc, ValueError)
            self._assert_limit_absent(captured, f"{op}/empty_str")

    # ------------------------------------------------------------------
    # Bool — subclass of int, must be excluded
    # ------------------------------------------------------------------

    def test_search_bool_true_limit_omitted(self):
        for op in ('search', 'search_hybrid'):
            captured, exc = self._dispatch_search(op, True, expect_error=True)
            # Service validates limit type before search; should refuse bool
            self._assert_limit_absent(captured, f"{op}/bool_true")
            self._assert_no_leak(captured, 'True', f"{op}/bool_true_leak")

    def test_search_bool_false_limit_omitted(self):
        for op in ('search', 'search_hybrid'):
            captured, exc = self._dispatch_search(op, False, expect_error=True)
            self._assert_limit_absent(captured, f"{op}/bool_false")

    # ------------------------------------------------------------------
    # NaN and infinity (float) — must be omitted
    # ------------------------------------------------------------------

    def test_search_nan_limit_omitted(self):
        for op in ('search', 'search_hybrid'):
            captured, exc = self._dispatch_search(op, float('nan'), expect_error=True)
            self._assert_limit_absent(captured, f"{op}/nan")
            # Make sure serialized trace is clean (NaN would be invalid JSON)
            safe = json.dumps(captured, allow_nan=False)  # must not raise
            self.assertNotIn('NaN', safe)

    def test_search_inf_limit_omitted(self):
        for op in ('search', 'search_hybrid'):
            captured, exc = self._dispatch_search(op, float('inf'), expect_error=True)
            self._assert_limit_absent(captured, f"{op}/inf")

    def test_search_float_limit_omitted(self):
        for op in ('search', 'search_hybrid'):
            captured, exc = self._dispatch_search(op, 5.0, expect_error=True)
            self._assert_limit_absent(captured, f"{op}/float")

    # ------------------------------------------------------------------
    # Negative integer — must be omitted (refusal + no limit in trace)
    # ------------------------------------------------------------------

    def test_search_negative_limit_omitted(self):
        for op in ('search', 'search_hybrid'):
            captured, exc = self._dispatch_search(op, -1, expect_error=True)
            self.assertIsInstance(exc, ValueError, f"{op}: negative limit should raise ValueError")
            self._assert_limit_absent(captured, f"{op}/negative_-1")

    def test_search_very_negative_limit_omitted(self):
        for op in ('search', 'search_hybrid'):
            captured, exc = self._dispatch_search(op, -999999, expect_error=True)
            self._assert_limit_absent(captured, f"{op}/negative_large")

    # ------------------------------------------------------------------
    # None — must be omitted (defaults handled by service, not tracer)
    # ------------------------------------------------------------------

    def test_search_none_limit_omitted_or_default(self):
        # None limit: service applies its own default; tracer should not emit None.
        for op in ('search', 'search_hybrid'):
            captured, exc = self._dispatch_search(op, None)
            # Either service succeeds or errors; either way limit must not be None in trace
            self.assertEqual(len(captured), 1)
            meta = captured[0]
            if 'limit' in meta:
                self.assertIsInstance(meta['limit'], int,
                                      f"{op}/none: if limit is present it must be int, got {meta['limit']!r}")
                self.assertNotIsInstance(meta['limit'], bool)

    # ------------------------------------------------------------------
    # Zero — below the minimum bound (1) for both operations: must be omitted
    # ------------------------------------------------------------------

    def test_search_zero_limit_omitted(self):
        # limit=0 is below the minimum bound (1) for both search and search_hybrid;
        # the operation refuses it and the tracer must omit it from trace metadata.
        for op in ('search', 'search_hybrid'):
            captured, exc = self._dispatch_search(op, 0, expect_error=True)
            self._assert_limit_absent(captured, f"{op}/zero")

    # ------------------------------------------------------------------
    # Just-above-maximum — must be omitted and cause operation refusal
    # ------------------------------------------------------------------

    def test_search_just_above_max_bound_omitted(self):
        # Both operations enforce max=1000; 1001 is just outside -> must be omitted
        for op in ('search', 'search_hybrid'):
            captured, exc = self._dispatch_search(op, 1001, expect_error=True)
            self.assertIsInstance(exc, ValueError, f"{op}: 1001 should raise ValueError")
            self._assert_limit_absent(captured, f"{op}/1001")

    # ------------------------------------------------------------------
    # sys.maxsize — far above any operation's max bound: must be omitted
    # ------------------------------------------------------------------

    def test_search_maxsize_limit_omitted(self):
        # sys.maxsize far exceeds the max bound (1000) for both operations;
        # the operation refuses it and the tracer must omit it from trace metadata.
        for op in ('search', 'search_hybrid'):
            captured, exc = self._dispatch_search(op, sys.maxsize, expect_error=True)
            self.assertIsInstance(exc, ValueError, f"{op}: sys.maxsize should raise ValueError")
            self._assert_limit_absent(captured, f"{op}/maxsize")

    # ------------------------------------------------------------------
    # Valid bounded integers — must pass through (within each op's actual bounds)
    # ------------------------------------------------------------------

    def test_search_valid_small_limit(self):
        for op in ('search', 'search_hybrid'):
            captured, exc = self._dispatch_search(op, 5)
            self.assertEqual(len(captured), 1)
            # On success, limit must be present and correct
            if exc is None:
                self._assert_limit_present(captured, 5, f"{op}/valid_5")

    def test_search_valid_limit_at_lower_bound(self):
        # limit=1 is the minimum for both search and search_hybrid
        for op in ('search', 'search_hybrid'):
            captured, exc = self._dispatch_search(op, 1)
            self.assertEqual(len(captured), 1)
            if exc is None:
                self._assert_limit_present(captured, 1, f"{op}/valid_1")

    def test_search_valid_limit_mid_range(self):
        # limit=100 is well within 1..1000 for both operations
        for op in ('search', 'search_hybrid'):
            captured, exc = self._dispatch_search(op, 100)
            self.assertEqual(len(captured), 1)
            if exc is None:
                self._assert_limit_present(captured, 100, f"{op}/valid_100")

    def test_search_valid_max_limit_for_both_ops(self):
        # limit=1000 is the maximum for both search and search_hybrid;
        # must be present in trace when the operation succeeds.
        for op in ('search', 'search_hybrid'):
            captured, exc = self._dispatch_search(op, 1000)
            self.assertEqual(len(captured), 1)
            if exc is None:
                self._assert_limit_present(captured, 1000, f"{op}/max_1000")

    # ------------------------------------------------------------------
    # Error identity: ValueError from invalid limit is re-raised unchanged
    # ------------------------------------------------------------------

    def test_original_error_identity_preserved(self):
        """The tracer must not swallow or replace the original ValueError."""
        captured = _make_sink(self.service)
        with self.assertRaises(ValueError) as ctx:
            self.service.dispatch('search_hybrid',
                                  {'query': 'probe', 'limit': 'INJECTED_TEXT'},
                                  principal=ACTOR)
        # The raised exception must be a real ValueError (not a tracing artifact)
        self.assertIsInstance(ctx.exception, ValueError)
        # Trace must have been attempted (error path) with the type only, never the message.
        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0].get('error_type'), 'ValueError')
        self.assertNotIn('INJECTED_TEXT', json.dumps(captured))

    def test_tracer_failure_never_replaces_result_or_refusal(self):
        """A broken sink must not turn a result into a failure or hide a refusal."""
        captured = _make_sink(self.service)
        self.service.tracer.path = '/nonexistent/palimpsest-trace-sink/trace.jsonl'
        response = self.service.dispatch('search', {'query': 'probe', 'limit': 3}, principal=ACTOR)
        self.assertIn('results', response)
        with self.assertRaises(ValueError):
            self.service.dispatch('search', {'query': 'probe', 'limit': 'BAD_LIMIT'}, principal=ACTOR)
        self.assertEqual([record['outcome'] == 'error' for record in captured], [False, True])
        self.assertEqual(self.service.tracer.snapshot()['dropped_writes'], 2)

    # ------------------------------------------------------------------
    # Aggregate metrics error count increments even when limit is bad
    # ------------------------------------------------------------------

    def test_aggregate_error_count_increments_on_invalid_limit(self):
        from evaluation.metrics_contract import validate_metrics

        def count(payload, outcome):
            return next(row['value'] for row in payload['series']
                        if row['name'] == 'retrieval_total' and row['labels'] == {'outcome': outcome})

        research = self.service.research
        before = validate_metrics(research._metrics.snapshot())
        captured = _make_sink(self.service)

        with self.assertRaises(ValueError):
            self.service.dispatch('search_hybrid',
                                  {'query': 'probe', 'limit': 'SYNTHETIC_SECRET_TEXT'},
                                  principal=ACTOR)

        after = validate_metrics(research._metrics.snapshot())
        delta_error = count(after, 'error') - count(before, 'error')
        self.assertEqual(delta_error, 1, "error counter must increment on invalid limit")
        # Success/abstained counters must not move
        self.assertEqual(count(after, 'supported') - count(before, 'supported'), 0)
        self.assertEqual(count(after, 'abstained') - count(before, 'abstained'), 0)
        self.assertEqual(self.service.tracer.snapshot()['operations']['search_hybrid']['error_types'], {'ValueError': 1})

    # ------------------------------------------------------------------
    # Records stay content-free regardless of limit validity
    # ------------------------------------------------------------------

    def test_records_are_content_free_in_every_error_trace(self):
        bad_limits = ['MARKER_STR', True, False, -1, float('nan'), float('inf'), 5.0]
        for lim in bad_limits:
            captured = _make_sink(self.service)
            try:
                self.service.dispatch('search_hybrid',
                                      {'query': 'probe', 'limit': lim},
                                      principal=ACTOR)
            except Exception:
                pass
            if captured:
                self._assert_content_free(captured[0], f"limit={lim!r}")
                self.assertNotIn('MARKER_STR', json.dumps(captured))
        status = self.service.dispatch('trace_status', {}, principal=ACTOR)
        self.assertTrue(status['content_free'])
        self.assertIsNone(status['external_exporter'])

    # ------------------------------------------------------------------
    # search (not search_hybrid) — same boundary applies
    # ------------------------------------------------------------------

    def test_search_operation_also_sanitizes_limit(self):
        marker = 'SYNTHETIC_SEARCH_LIMIT_MARKER'
        captured = _make_sink(self.service)
        try:
            self.service.dispatch('search', {'query': 'probe', 'limit': marker},
                                  principal=ACTOR)
        except ValueError:
            pass
        self.assertEqual(len(captured), 1)
        meta = captured[0]
        self.assertNotIn('limit', meta)
        self.assertNotIn(marker, json.dumps(captured))


if __name__ == '__main__':
    unittest.main()
