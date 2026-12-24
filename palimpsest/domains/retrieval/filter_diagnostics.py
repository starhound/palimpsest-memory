"""Content-free instrumentation of Store's canonical candidate policy gates.

The legacy inventory is not a search replay. Query diagnostics require a
canonical Store hook; they never fall back to inventory or a second retriever.
Neither path exposes rejected IDs or content. Scope precedes every count.
"""
import sqlite3

from .freshness import FreshnessPolicy
from palimpsest.retrieval import support_decision
from palimpsest.domains.storage.security import CredentialRegistry, RoleError

MAX_SQL_STEPS = 200000
SUPPORT_REASONS = ('support_below_threshold', 'provenance_incomplete',
                   'provenance_legacy', 'provenance_unverifiable', 'provenance_superseded',
                   'stale_or_inactive', 'stale_superseded', 'stale_unverifiable',
                   'permanently_ineligible', 'unresolved_conflict', 'conflict_alternative')
SQL_REASONS = ('inactive_state', 'temporal_ineligible', 'permanently_ineligible',
               'inactive_preference', 'canary', 'prefetch_operational')


class DiagnosticError(ValueError):
    """Safe, fixed diagnostic failure, distinct from an audit backend failure."""


def actor(principal):
    return '/'.join(str(getattr(principal, key, 'unknown')) for key in ('agent', 'deployment')) if principal else 'trusted-local'


def _authorize(store, principal, trusted_local):
    # This capability is explicit even on Service(require_principal=False).
    try:
        if principal is None:
            if trusted_local is not True:
                raise RoleError('diagnostic capability required')
        elif getattr(principal, 'role', None) != 'admin':
            raise RoleError('diagnostic capability required')
        else:
            CredentialRegistry.require(principal, 'admin', store.workspace)
    except PermissionError:
        store.audit_event(None, actor(principal), 'retrieval_diagnostics',
                          'retrieval_diagnostics', 'denied', details={})
        raise


def diagnose(store, scan_limit=200, prefetch=False, as_of=None, *, principal=None, trusted_local=False):
    _authorize(store, principal, trusted_local)
    audit_started = False
    try:
        with store.transaction():
            result = _inventory(store, scan_limit, prefetch, as_of, principal)
            audit_started = True
            store.audit_event(None, actor(principal), 'retrieval_diagnostics',
                              'retrieval_diagnostics', 'ok', details={'version': 'filter-diagnostics-v1'})
            return result
    except DiagnosticError:
        if audit_started:
            raise
        # Roll back the failed scan before recording a payload-free failure.
        # Audit backend exceptions are not caught/retried here.
        store.audit_event(None, actor(principal), 'retrieval_diagnostics',
                          'retrieval_diagnostics', 'error', details={})
        raise


def _inventory(store, scan_limit, prefetch, as_of, principal):
    from palimpsest.store import validate_time
    if type(scan_limit) is not int or not 1 <= scan_limit <= 1000:
        raise DiagnosticError('scan_limit must be an integer between 1 and 1000')
    if type(prefetch) is not bool:
        raise DiagnosticError('prefetch must be a boolean')
    try:
        validate_time(as_of, 'as_of')
    except ValueError:
        raise DiagnosticError('as_of must be a valid ISO 8601 timestamp') from None
    with store.transaction() as db:
        instant = FreshnessPolicy._timestamp(as_of or store._now(db))
        if instant is None:
            raise DiagnosticError('as_of must be a valid ISO 8601 timestamp')
        temporal = store._temporal_eligibility_sql()
        gates = store._candidate_policy_stages(store._candidate_state_sql(), temporal)
        scope, scope_params = store._candidate_scope_sql(principal)
        flags = ', '.join(f'(({expression}) IS TRUE) AS gate_{name}' for name, expression in gates)
        # Never select content, source locators, provenance payloads, IDs, entity
        # names, stored rejection strings or arbitrary diagnostic labels.
        statement = f'''SELECT {flags},
            CASE WHEN length(m.support_score)>128 THEN 'invalid'
                 ELSE m.support_score END AS support_score,
            CASE WHEN m.provenance_complete IN ('1','true','TRUE') THEN 'true'
                 ELSE 'false' END AS provenance_complete,
            CASE WHEN m.provenance_status IN ('legacy','verified','imported','superseded')
                 THEN m.provenance_status ELSE 'unverifiable' END AS provenance_status,
            CASE WHEN m.status IN ('active','superseded') THEN m.status
                 ELSE 'inactive' END AS status,
            CASE WHEN m.stale_status IN ('current','revalidated','superseded')
                 THEN m.stale_status ELSE 'unverifiable' END AS stale_status,
            CASE WHEN m.conflict_status IN ('unresolved','conflict','resolved_alternative')
                 THEN m.conflict_status END AS conflict_status
            FROM memories m WHERE {scope} ORDER BY m.rowid LIMIT ?'''
        steps = 0
        def progress():
            nonlocal steps
            steps += 100
            return int(steps >= MAX_SQL_STEPS)
        db.set_progress_handler(progress, 100)
        try:
            rows = db.execute(statement, [*(instant.isoformat(),) * 3, int(prefetch),
                                          *scope_params, scan_limit + 1]).fetchall()
        except sqlite3.OperationalError as exc:
            if str(exc) == 'interrupted':
                # No partial aggregates or VM-work counters: they could describe
                # time spent rejecting invisible rows rather than scoped facts.
                raise DiagnosticError('diagnostic work limit exceeded; no counts available') from None
            raise
        finally:
            db.set_progress_handler(None, 0)
        truncated = len(rows) > scan_limit
        rows = rows[:scan_limit]
        stages = {name: {'input': 0, 'rejected': 0, 'passed': 0, 'reasons': {reason: 0}}
                  for (name, _), reason in zip(gates, SQL_REASONS)}
        stages['support'] = {'input': 0, 'rejected': 0, 'passed': 0,
                             'reasons': {reason: 0 for reason in SUPPORT_REASONS}}
        for raw in rows:
            row = dict(raw)
            for (name, _), reason in zip(gates, SQL_REASONS):
                stage = stages[name]
                stage['input'] += 1
                if not row['gate_' + name]:
                    stage['rejected'] += 1
                    stage['reasons'][reason] += 1
                    break
                stage['passed'] += 1
            else:
                stage = stages['support']
                stage['input'] += 1
                try:
                    decision = support_decision(row, threshold=store.support_threshold,
                                                threshold_version=store.threshold_version,
                                                applicable_revision=True)
                except (ValueError, TypeError, OverflowError):
                    raise DiagnosticError('invalid diagnostic policy metadata') from None
                stage['passed' if decision.supported else 'rejected'] += 1
                for reason in decision.rejection_reasons:
                    stage['reasons'][reason] += 1
        result = {'version': 'filter-diagnostics-v1',
                  'coverage': 'scoped_policy_inventory_not_query_replay',
                  'scoped_scanned': len(rows), 'scan_limit': scan_limit,
                  'stages': stages, 'policy_eligible': stages['support']['passed'],
                  'reason_counts_overlap_within_stage': True,
                  'truncated': truncated,
                  'truncation_reasons': ['scan_limit'] if truncated else [],
                  'not_evaluated': ['fts_candidates', 'lexical_match', 'query_support',
                                    'negative_query', 'relationship_expansion',
                                    'freshness_resolution', 'ranking', 'external_backends'],
                  'content_included': False}
        return result


QUERY_VERSION = 'filter-diagnostics-query-v1'
QUERY_STAGES = (
    *zip(('state', 'temporal', 'category', 'preference', 'source', 'prefetch'),
         ((reason,) for reason in SQL_REASONS)),
    ('lexical', ('lexical_mismatch',)),
    ('support', SUPPORT_REASONS),
    ('freshness', ('freshness_expired', 'freshness_superseded')),
    ('query_support', ('query_predicate_unsupported', 'no_query_signal')),
    ('result_limit', ('result_limit',)),
)


class QueryFilterCounts:
    """Bounded counts-only protocol for a trusted canonical search producer.

    No row objects, IDs, query tokens or arbitrary labels cross this interface.
    Malformed/incomplete event streams are poisoned, never partially released.
    This validates count arithmetic, NOT the producer's policy correctness.
    """

    def __init__(self, scan_limit=200, limit=5):
        if (type(scan_limit) is not int or not 1 <= scan_limit <= 1000 or
                type(limit) is not int or not 1 <= limit <= scan_limit):
            raise DiagnosticError('invalid diagnostic count bounds')
        self.scan_limit = scan_limit
        self.limit = limit
        self._stages = {}
        self._count = None
        self._remaining = None
        self._truncated = False
        self._failed = False

    @property
    def stages(self):
        return tuple(self._stages)

    def _invalid(self):
        self._failed = True
        raise DiagnosticError('invalid diagnostic count event')

    def begin(self, count, *, truncated):
        if (self._failed or self._count is not None or type(count) is not int or
                not 0 <= count <= self.scan_limit or type(truncated) is not bool or
                (truncated and count != self.scan_limit)):
            self._invalid()
        self._count = self._remaining = count
        self._truncated = truncated

    def stage(self, name, rejected, reasons):
        if self._failed or self._count is None or len(self._stages) >= len(QUERY_STAGES):
            self._invalid()
        expected, codes = QUERY_STAGES[len(self._stages)]
        if (type(name) is not str or name != expected or type(rejected) is not int or
                not 0 <= rejected <= self._remaining or type(reasons) is not dict or
                len(reasons) > len(codes)):
            self._invalid()
        for code, count in reasons.items():
            if (type(code) is not str or code not in codes or type(count) is not int or
                    not 0 <= count <= rejected):
                self._invalid()
        total = sum(reasons.values())
        if total < rejected or (name != 'support' and total != rejected):
            self._invalid()
        passed = self._remaining - rejected
        if name == 'result_limit' and passed > self.limit:
            self._invalid()
        self._stages[name] = {'input': self._remaining, 'rejected': rejected,
                              'passed': passed,
                              'reasons': {code: reasons.get(code, 0) for code in codes}}
        self._remaining = passed

    def result(self):
        if self._failed or len(self._stages) != len(QUERY_STAGES):
            self._invalid()
        return {'version': QUERY_VERSION, 'coverage': 'query_direct_fts_policy_sample',
                'scoped_scanned': self._count, 'scan_limit': self.scan_limit,
                'limit': self.limit, 'returned_count': self._remaining,
                'stages': {name: dict(stage, reasons=dict(stage['reasons']))
                           for name, stage in self._stages.items()},
                'overlapping_reason_stages': ['support'],
                'truncated': self._truncated,
                'truncation_reasons': ['scan_limit'] if self._truncated else [],
                'not_evaluated': ['relationship_expansion', 'external_backends',
                                  'alternate_retrieval_policies'],
                'content_included': False}


def diagnose_query(store, query, scan_limit=200, limit=5, prefetch=False, as_of=None,
                   *, principal=None, trusted_local=False):
    """Audit and release only a complete canonical counts-only hook execution.

    Current Store has no such hook and safely refuses. See the issue-25 docs
    for the exact parent-owned hook contract; this function does no retrieval.
    """
    _authorize(store, principal, trusted_local)
    audit_started = False
    try:
        observer = QueryFilterCounts(scan_limit, limit)
        try:
            valid_query = (type(query) is str and len(query) <= 8192 and
                           bool(query.strip()) and len(query.encode('utf-8')) <= 8192)
        except UnicodeError:
            valid_query = False
        if not valid_query:
            raise DiagnosticError('query must be a nonblank UTF-8 string of at most 8192 bytes')
        if type(prefetch) is not bool:
            raise DiagnosticError('prefetch must be a boolean')
        from palimpsest.store import validate_time
        try:
            if as_of is not None and (type(as_of) is not str or len(as_of) > 64):
                raise ValueError
            validate_time(as_of, 'as_of')
            if as_of is not None and FreshnessPolicy._timestamp(as_of) is None:
                raise ValueError
        except (ValueError, TypeError, OverflowError):
            raise DiagnosticError('as_of must be a valid ISO 8601 timestamp') from None
        hook = getattr(store, '_search_with_filter_diagnostics', None)
        if not callable(hook):
            raise DiagnosticError('canonical query diagnostic hook unavailable')
        with store.transaction() as db:
            steps = 0

            def progress():
                nonlocal steps
                steps += 100
                return int(steps >= MAX_SQL_STEPS)

            db.set_progress_handler(progress, 100)
            try:
                payload = hook(query, observer=observer, scan_limit=scan_limit, limit=limit,
                               prefetch=prefetch, as_of=as_of, principal=principal,
                               version=QUERY_VERSION)
                if steps >= MAX_SQL_STEPS:
                    raise sqlite3.OperationalError('interrupted')
                if payload is not None:
                    raise DiagnosticError('canonical diagnostic hook returned a payload')
                result = observer.result()
            except sqlite3.OperationalError:
                if steps >= MAX_SQL_STEPS:
                    raise DiagnosticError('diagnostic work limit exceeded; no counts available') from None
                raise DiagnosticError('canonical query diagnostic failed; no counts available') from None
            except DiagnosticError:
                raise DiagnosticError('invalid canonical diagnostic event stream; no counts available') from None
            except Exception:
                # Never echo query text, record metadata or backend error payloads.
                raise DiagnosticError('canonical query diagnostic failed; no counts available') from None
            finally:
                db.set_progress_handler(None, 0)
            # Outside the hook exception handler: audit backend errors must not
            # trigger a second append or become a misleading diagnostic error.
            audit_started = True
            store.audit_event(None, actor(principal), 'retrieval_diagnostics',
                              'retrieval_diagnostics', 'ok', details={'version': QUERY_VERSION})
            return result
    except DiagnosticError:
        if audit_started:
            raise
        store.audit_event(None, actor(principal), 'retrieval_diagnostics',
                          'retrieval_diagnostics', 'error', details={})
        raise
