"""Native content-free tracing: bounded, local, structured operation statistics.

This replaces the former Langfuse exporter.  There is no SDK, no network sink
and no cloud UI.  The tracer keeps per-operation latency reservoirs and outcome
counters in process memory and can optionally append one JSON line per
observation to a local file.  Records never contain queries, memory content,
identifiers, request IDs or principal names: only operation, duration, outcome,
result count and the error *type* name.
"""
import json
import math
import os
import threading
import time
from typing import Any, Dict, Optional

TRACE_SCHEMA = 'native-trace-v1'
TRACED_OPERATIONS = frozenset({'search', 'search_hybrid', 'search_page', 'embedding_search', 'code_task_context', 'context_packet'})
_SAFE_ERROR_TYPES = frozenset({'ValueError', 'TypeError', 'KeyError', 'PermissionError', 'RuntimeError', 'TimeoutError',
                               'ConnectionError', 'OSError', 'ContractError', 'UnknownOperation', 'UnsupportedArgument',
                               'MissingArgument', 'ContractPermissionError', 'AuthorizationError', 'IdempotencyConflict',
                               'RetiredIntegration', 'RetiredOperation', 'RoleError'})
# Runtime limits actually enforced at the dispatch boundary (Store/Research 1..1000).
_LIMIT_BOUNDS = {'search': (1, 1000), 'search_hybrid': (1, 1000), 'search_page': (1, 1000), 'embedding_search': (1, 1000)}


def _percentile(sorted_values, fraction):
    if not sorted_values:
        return None
    index = max(0, min(len(sorted_values) - 1, math.ceil(fraction * len(sorted_values)) - 1))
    return sorted_values[index]


class _Series:
    """Bounded latency reservoir: the first `capacity` samples are exact, later
    samples replace uniformly at random (Vitter's algorithm R) so quantiles
    stay representative without unbounded growth.  Counts are exact."""
    __slots__ = ('count', 'errors', 'total_ms', 'max_ms', 'samples', 'capacity', 'result_counts', 'error_types', 'empty', '_rng')

    def __init__(self, capacity):
        import random
        self.count = 0
        self.errors = 0
        self.total_ms = 0.0
        self.max_ms = 0.0
        self.samples = []
        self.capacity = capacity
        self.result_counts = 0
        self.empty = 0
        self.error_types = {}
        self._rng = random.Random(0x5a1e)

    def add(self, duration_ms, result_count, error_type):
        self.count += 1
        self.total_ms += duration_ms
        self.max_ms = max(self.max_ms, duration_ms)
        if len(self.samples) < self.capacity:
            self.samples.append(duration_ms)
        else:
            slot = self._rng.randrange(self.count)
            if slot < self.capacity:
                self.samples[slot] = duration_ms
        if error_type is not None:
            self.errors += 1
            if len(self.error_types) < 32 or error_type in self.error_types:
                self.error_types[error_type] = self.error_types.get(error_type, 0) + 1
        elif result_count is not None:
            self.result_counts += result_count
            if result_count == 0:
                self.empty += 1

    def snapshot(self):
        ordered = sorted(self.samples)
        ok = self.count - self.errors
        return {'count': self.count, 'errors': self.errors, 'ok': ok, 'empty_results': self.empty,
                'mean_results': round(self.result_counts / ok, 3) if ok else None,
                'latency_ms': {'p50': _percentile(ordered, 0.5), 'p95': _percentile(ordered, 0.95),
                               'p99': _percentile(ordered, 0.99), 'max': round(self.max_ms, 3) if self.count else None,
                               'mean': round(self.total_ms / self.count, 3) if self.count else None,
                               'samples': len(ordered)},
                'error_types': dict(sorted(self.error_types.items()))}


class NativeTracer:
    """Process-local, scope-agnostic observation statistics.

    `enabled` defaults to on: the tracer has no external effect, so it is safe
    to run everywhere.  PALIMPSEST_TRACE_ENABLED=0 disables observation,
    PALIMPSEST_TRACE_PATH appends content-free JSON lines to a local file.
    """
    schema = TRACE_SCHEMA
    redacted_default = True

    def __init__(self, enabled: Optional[bool] = None, path: Optional[str] = None, capacity: int = 2048):
        env = os.environ.get('PALIMPSEST_TRACE_ENABLED', '1').strip().lower()
        self.enabled = (env not in {'0', 'false', 'no', 'off'}) if enabled is None else bool(enabled)
        self.path = path if path is not None else os.environ.get('PALIMPSEST_TRACE_PATH') or None
        self.capacity = max(16, min(int(capacity), 65536))
        self._lock = threading.Lock()
        self._series: Dict[str, _Series] = {}
        self._started = time.time()
        self._dropped_writes = 0

    # ---- recording -------------------------------------------------------
    @staticmethod
    def _safe_error_type(error):
        name = type(error).__name__
        return name if name in _SAFE_ERROR_TYPES else 'Error'

    def record(self, operation: str, duration_ms: float, *, result: Any = None, error: Optional[BaseException] = None, args: Optional[dict] = None) -> Optional[dict]:
        """Observe one operation.  Returns the content-free record or None.

        Never raises: tracing must not turn a result into a failure or replace
        a refusal, so every exception is swallowed here.
        """
        try:
            if not self.enabled or not isinstance(operation, str):
                return None
            try:
                duration = float(duration_ms)
            except (TypeError, ValueError):
                duration = 0.0
            if not math.isfinite(duration) or duration < 0:
                duration = 0.0
            duration = round(duration, 3)
            error_type = self._safe_error_type(error) if error is not None else None
            result_count = None
            if error is None and isinstance(result, dict) and isinstance(result.get('results'), list):
                result_count = len(result['results'])
            elif error is None and isinstance(result, dict) and isinstance(result.get('evidence'), list):
                result_count = len(result['evidence'])
            record = {'schema': TRACE_SCHEMA, 'operation': operation, 'duration_ms': duration,
                      'outcome': 'error' if error is not None else ('supported' if result_count else 'abstained' if result_count == 0 else 'ok')}
            if result_count is not None:
                record['result_count'] = result_count
            if error_type is not None:
                record['error_type'] = error_type
            # Only a plain int inside the operation's enforced bounds is kept;
            # the query, cursor, as_of and every other argument are omitted.
            if isinstance(args, dict):
                raw_limit = args.get('limit')
                bounds = _LIMIT_BOUNDS.get(operation)
                if bounds and type(raw_limit) is int and bounds[0] <= raw_limit <= bounds[1]:
                    record['limit'] = raw_limit
                if isinstance(args.get('query'), str):
                    record['query_length'] = len(args['query'])
                if isinstance(args.get('task'), str):
                    record['task_length'] = len(args['task'])
            with self._lock:
                series = self._series.get(operation)
                if series is None:
                    if len(self._series) >= 256:
                        return record
                    series = self._series[operation] = _Series(self.capacity)
                series.add(duration, result_count, error_type)
            if self.path:
                self._append(record)
            return record
        except Exception:
            return None

    def _append(self, record):
        try:
            line = json.dumps(record, sort_keys=True, separators=(',', ':'))
            with self._lock:
                with open(self.path, 'a', encoding='utf-8') as handle:
                    handle.write(line + '\n')
        except Exception:
            with self._lock:
                self._dropped_writes += 1

    # ---- reporting -------------------------------------------------------
    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            operations = {name: series.snapshot() for name, series in sorted(self._series.items())}
            dropped = self._dropped_writes
        return {'schema': TRACE_SCHEMA, 'enabled': self.enabled, 'redacted': True, 'content_free': True,
                'sink': 'local_file' if self.path else 'memory', 'external_exporter': None,
                'uptime_s': round(time.time() - self._started, 3), 'dropped_writes': dropped,
                'operations': operations}

    def status(self) -> Dict[str, Any]:
        snap = self.snapshot()
        return {'schema': TRACE_SCHEMA, 'enabled': self.enabled, 'redacted_default': True, 'content_free': True,
                'sink': snap['sink'], 'external_exporter': None, 'traced_operations': sorted(TRACED_OPERATIONS),
                'observed_operations': sorted(snap['operations']), 'dropped_writes': snap['dropped_writes'],
                'retired': {'langfuse': 'replaced by native tracing in 0.6.0'}}

    def reset(self):
        with self._lock:
            self._series.clear()
            self._dropped_writes = 0

    # Langfuse-era no-ops kept so shutdown hooks stay harmless.
    def flush(self):
        return None

    def shutdown(self):
        return None


_GLOBAL_TRACER: Optional[NativeTracer] = None
_GLOBAL_LOCK = threading.Lock()


def get_tracer() -> NativeTracer:
    global _GLOBAL_TRACER
    with _GLOBAL_LOCK:
        if _GLOBAL_TRACER is None:
            _GLOBAL_TRACER = NativeTracer()
        return _GLOBAL_TRACER
