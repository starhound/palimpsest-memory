"""Bounded, content-free counters for the native memory service."""
import time
from collections import Counter
from datetime import datetime, timezone
from threading import Lock

_OPERATIONS = frozenset({'prefetch', 'search', 'browse', 'inspect', 'remember', 'correct', 'forget',
                         'forget_receipt', 'bsc_project_source', 'candidate_capture', 'candidate_inspect',
                         'candidate_approve', 'candidate_reject', 'candidate_recover',
                         'candidate_review_preview', 'candidate_review_approve', 'candidate_list',
                         'proposal_submit', 'proposal_inspect', 'proposal_list',
                         'proposal_preview', 'proposal_decide', 'proposal_receipt', 'proposal_confirm',
                         'evidence_append', 'evidence_list',
                         'evidence_read', 'evidence_revalidate', 'evidence_verify', 'evidence_close', 'evidence_review',
                         'set_retention', 'retention_preview', 'retention_execute', 'retention_receipt',
                         'retrieve_attribution', 'attribution_feedback', 'capture_consent_set',
                         'document', 'doc_sync', 'conflict_explain', 'conflict_review',
                         'bsc_put_association', 'bsc_put_sequence', 'bsc_set_source_policy',
                         'temporal_normalize', 'conflict_history', 'conflict_resolve'})
_BUCKET_SECONDS = 300
_BUCKETS = 288


class AuthorityUsage:
    def __init__(self):
        self._started = datetime.now(timezone.utc).isoformat()
        self._origin = time.monotonic()
        self._total = Counter()
        self._buckets = {}
        self._lock = Lock()

    def _tick(self):
        return int((time.monotonic() - self._origin) // _BUCKET_SECONDS)

    def _prune(self, tick):
        for old in list(self._buckets):
            if old <= tick - _BUCKETS:
                del self._buckets[old]

    def record(self, operation, outcome, elapsed_ms):
        if operation not in _OPERATIONS or outcome not in ('ok', 'empty', 'error'):
            raise ValueError('unknown usage dimension')
        with self._lock:
            tick = self._tick()
            self._prune(tick)
            for counts in (self._total, self._buckets.setdefault(tick, Counter())):
                counts[operation, outcome] += 1
                counts[operation, 'ms'] += max(0, elapsed_ms)

    @staticmethod
    def _summarize(counts):
        rows = {}
        for op in sorted(_OPERATIONS):
            ok, empty, error = (counts[op,name] for name in ('ok','empty','error'))
            calls = ok + empty + error
            rows[op] = {'calls':calls, 'ok':ok, 'empty':empty, 'errors':error,
                        'mean_ms':round(counts[op,'ms']/calls) if calls else None}
        return rows

    def report(self):
        with self._lock:
            tick = self._tick()
            self._prune(tick)
            day, hour = Counter(), Counter()
            for t, counts in self._buckets.items():
                day.update(counts)
                if t > tick - 12:
                    hour.update(counts)
            return {'schema':'palimpsest-usage-v1', 'started_at':self._started, 'bucket_seconds':_BUCKET_SECONDS,
                    'windows':{'last_hour':self._summarize(hour), 'last_24h':self._summarize(day),
                               'since_start':self._summarize(self._total)}}
