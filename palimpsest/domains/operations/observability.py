"""Bounded in-process aggregate metrics; no content, identity or network sink.

One collector belongs to one server-selected Store/ResearchLayer scope. It is not
process-global and must never be shared between scopes. Snapshot authorization
belongs to the owning boundary, not to caller-supplied metric labels.
"""
from collections import Counter
from contextlib import contextmanager
from functools import wraps
import threading

SCHEMA = 'privacy-safe-metrics-v2'
COMPONENTS = ('core_store', 'vector')  # 'upstream' retired in 0.6.0: no external engine component exists
OUTCOMES = ('supported', 'abstained', 'error')
MUTATIONS = ('remember', 'correct', 'forget', 'retention_execute')
STATES = ('unknown', 'disabled', 'available', 'unavailable')
STALE_SUPPRESSION_REASONS = ('stale_or_inactive', 'stale_superseded', 'stale_unverifiable')


class AggregateMetrics:
    """Finite series cardinality, coherent copies and thread-local nesting.

    These are process-lifetime observations, not persisted data or active network
    probes. A zero availability gauge means not observed available; health()
    distinguishes disabled/unknown from an observed failure.
    """
    def __init__(self):
        self._lock = threading.Lock()
        self._local = threading.local()
        self._retrieval = Counter({outcome: 0 for outcome in OUTCOMES})
        self._mutations = Counter({(operation, outcome): 0
                                   for operation in MUTATIONS for outcome in ('ok', 'error')})
        self._health = dict.fromkeys(COMPONENTS, 'unknown')
        self._stale = Counter({reason: 0 for reason in STALE_SUPPRESSION_REASONS})
        self._lifecycle = {operation: dict.fromkeys(('ok', 'error', 'committed_new', 'replayed'), 0)
                           for operation in MUTATIONS}

    def lifecycle_attempt(self, operation, outcome, commit=None):
        """Internal Service accounting, deliberately separate from the v1 wire.

        ok/error count call outcomes; committed_new/replayed only cover calls
        whose transaction completes at Service. Caller-owned transactions are
        not certified here. No identifiers or durable deduplication cache.
        """
        if operation not in MUTATIONS or outcome not in ('ok', 'error') or commit not in (None, 'committed_new', 'replayed'):
            raise ValueError('invalid lifecycle observation')
        if outcome == 'error' and commit is not None:
            raise ValueError('failed call cannot certify a commit')
        with self._lock:
            self._lifecycle[operation][outcome] += 1
            if commit is not None:
                self._lifecycle[operation][commit] += 1

    def lifecycle_snapshot(self):
        """Internal detached aggregate copy, not an authenticated exporter."""
        with self._lock:
            return {operation: dict(counts) for operation, counts in self._lifecycle.items()}

    def component(self, component, state):
        if component not in COMPONENTS or state not in STATES:
            raise ValueError('invalid component observation')
        with self._lock:
            self._health[component] = state

    def mutation(self, operation, outcome):
        """ok = unique new committed execution; error = failed call attempt.

        Replays never increment ok. Counts are Service-instance lifetime only,
        not record counts, direct Store coverage, or durable exactly-once totals.
        """
        if operation not in MUTATIONS or outcome not in ('ok', 'error'):
            raise ValueError('invalid mutation observation')
        with self._lock:
            self._mutations[operation, outcome] += 1

    def stale_suppressed(self, reasons):
        """Increment suppression counts from the authoritative support_decision boundary.

        reasons contains only fixed stale reason strings from a rejected candidate.
        Each eligible reason increments once; overlapping reasons on one row are
        each counted once. No record IDs, content, or request metadata cross here.
        Counts are per-collector-lifetime; they are NOT a durable ledger.
        """
        reasons = frozenset(reasons)
        if not reasons <= frozenset(STALE_SUPPRESSION_REASONS):
            raise ValueError('invalid stale suppression reason')
        with self._lock:
            for reason in reasons:
                self._stale[reason] += 1

    @contextmanager
    def retrieval(self):
        """Count one outermost retrieval, including nested hybrid fallback calls."""
        depth = getattr(self._local, 'depth', 0)
        self._local.depth = depth + 1
        observation = {'outcome': 'error'}
        try:
            yield observation
        finally:
            self._local.depth = depth
            if depth == 0:
                outcome = observation['outcome']
                if outcome not in OUTCOMES:
                    outcome = 'error'
                with self._lock:
                    self._retrieval[outcome] += 1

    def health(self):
        with self._lock:
            return dict(self._health)

    def snapshot(self):
        """Fresh, detached payload compatible with evaluation.metrics_contract."""
        with self._lock:
            return {'schema_version': SCHEMA, 'series': [
                *[{'name': 'retrieval_total', 'labels': {'outcome': outcome},
                   'value': self._retrieval[outcome]} for outcome in OUTCOMES],
                *[{'name': 'lifecycle_mutations_total',
                   'labels': {'operation': operation, 'outcome': outcome},
                   'value': self._mutations[operation, outcome]}
                  for operation in MUTATIONS for outcome in ('ok', 'error')],
                *[{'name': 'component_available', 'labels': {'component': component},
                   'value': int(self._health[component] == 'available')}
                  for component in COMPONENTS],
                *[{'name': 'stale_suppressed_total', 'labels': {'reason': reason},
                   'value': self._stale[reason]}
                  for reason in STALE_SUPPRESSION_REASONS]]}


def observe_safely(metrics, method, *labels):
    """Best-effort telemetry only; never wrap or retry the business operation."""
    try:
        if metrics is not None:
            getattr(metrics, method)(*labels)
    except Exception:
        pass


@contextmanager
def stale_suppression_observer(metrics, scope=None):
    """Observe candidate rejections once per row/reason in one retrieval request.

    Nested routes using the same collector share transient deduplication. Only
    fixed reasons reach the collector; row keys exist only in this context and
    are discarded on exit. None masks an enclosing observer for unobserved calls.
    """
    from palimpsest import retrieval as _retrieval_mod
    slot = _retrieval_mod._stale_observer
    previous = slot.get()
    if metrics is not None and previous is not None and previous.metrics is metrics and previous.scope == scope:
        yield
        return
    seen = set()

    def _observe(row, reasons):
        if scope is not None and (row.get('namespace'), row.get('workspace')) not in scope:
            return
        key = (row.get('namespace'), row.get('workspace'), row.get('id'))
        # Authoritative stored candidates have IDs; do not retain row contents.
        if key[-1] is None:
            return
        fresh = tuple(reason for reason in dict.fromkeys(reasons) if (key, reason) not in seen)
        seen.update((key, reason) for reason in fresh)
        if fresh:
            observe_safely(metrics, 'stale_suppressed', fresh)

    _observe.metrics = metrics
    _observe.scope = scope
    token = slot.set(_observe if metrics is not None else None)
    try:
        yield
    finally:
        slot.reset(token)
        seen.clear()


@contextmanager
def safe_retrieval(metrics):
    """Isolate both collector entry and exit, preserving operation exceptions.

    The collector sees only a fixed outcome, never the operation exception.
    A broken collector can lose observations, but cannot retry dispatch, mask a
    refusal, suppress its exception, or turn a successful result into failure.
    """
    context = None
    observation = {'outcome': 'error'}
    try:
        if metrics is not None:
            candidate = metrics.retrieval()
            entered = candidate.__enter__()
            context = candidate
            if isinstance(entered, dict):
                observation = entered
    except Exception:
        pass
    try:
        yield observation
    finally:
        if context is not None:
            try:
                context.__exit__(None, None, None)
            except Exception:
                pass


def observed_retrieval(method):
    """Instrument ResearchLayer routes without retaining arguments or results."""
    @wraps(method)
    def wrapped(self, *args, **kwargs):
        self._check_observability_scope()
        scope = frozenset(((self.store.namespace, self.store.workspace), (self.store.namespace, 'global')))
        with stale_suppression_observer(self._metrics, scope), safe_retrieval(self._metrics) as observation:
            result = method(self, *args, **kwargs)
            observation['outcome'] = 'supported' if result else 'abstained'
            return result
    return wrapped
