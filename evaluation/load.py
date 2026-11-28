"""Bounded synthetic retrieval load harness (#47), no provider endpoints or models."""
import argparse
import hashlib
import json
import math
import platform
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

from evaluation.benchmark_provenance import attach_provenance, compare_benchmark_reports
from evaluation.measurements import (
    bounded_int,
    context_bytes,
    distribution,
    positive_number,
)
from evaluation.numeric_provider import (
    NumericFixtureProvider,
    materialize_fixture_vectors,
)
from evaluation.offline import ACTOR, fixture_service, isolated_environment, remember
from palimpsest.service import Service
from palimpsest.store import Store

MODES = ('deterministic', 'vector-fixture', 'provider-outage')
PROFILES = ('smoke-v1', 'mixed-v2')
MIXED_QUERIES = ('Cedar gateway owner', 'Aspen router owner', 'Maple archive owner',
                 'quantum banana telescope')


def _mixed_content(index, row_bytes):
    topic = MIXED_QUERIES[index % 4] if index % 4 < 3 else 'Birch ledger schedule'
    prefix = f'{topic} is Mira for shard {index}. Synthetic runbook notes: '
    # Four fixed row lengths, exact ASCII byte counts; no unbounded payloads.
    length = max(128, row_bytes // (1, 2, 4, 8)[index % 4])
    padding = 'maintenance checklist routing archive inventory rotation '
    return (prefix + padding * (length // len(padding) + 1))[:length]


def _key(row):
    return (row['store_size'], row['mode'], row['cache'])


def _complete_measurement(row, requested):
    latency = row['latency_ms']
    values = (latency['p50'], latency['p95'])
    return (row['budget_passed'] is True
            and type(row['requested']) is int and row['requested'] == requested
            and type(row['completed']) is int and row['completed'] == requested
            and row.get('errors', 0) == 0
            and latency['samples'] == requested
            and row['context_bytes']['samples'] == requested
            and all(type(v) in (int, float) and math.isfinite(v) and v >= 0 for v in values)
            and values[0] <= values[1])


def _compare_baseline_rows(current, baseline, max_ratio):
    positive_number(max_ratio, 'max_ratio')
    if (current['schema_version'] != 'bounded-load-v1' or baseline['schema_version'] != 'bounded-load-v1'
            or current['configuration'] != baseline['configuration']
            or current['dataset_sha256'] != baseline['dataset_sha256']):
        raise ValueError('baseline configuration/corpus mismatch')
    old = {_key(r): r for r in baseline['scenarios']}
    new = {_key(r): r for r in current['scenarios']}
    config = current['configuration']
    expected_scenarios = {(size, mode, cache) for size in config['sizes']
                          for mode in MODES for cache in ('cold', 'warm')}
    if (len(old) != len(baseline['scenarios']) or len(new) != len(current['scenarios'])
            or set(old) != expected_scenarios or set(new) != expected_scenarios):
        raise ValueError('baseline scenarios mismatch')
    rows = []
    for key, now in new.items():
        before = old[key]
        old_p95, new_p95 = before['latency_ms']['p95'], now['latency_ms']['p95']
        measured = (_complete_measurement(before, config['requests'])
                    and _complete_measurement(now, config['requests']) and old_p95 > 0)
        ratio = new_p95 / old_p95 if measured else None
        workload_rows = []
        if current['configuration'].get('profile') == 'mixed-v2' or 'workload' in now or 'workload' in before:
            prior = {r['query']: r for r in before.get('workload', [])}
            present = {r['query']: r for r in now.get('workload', [])}
            expected = set(current['configuration'].get('queries', []))
            if (not expected or set(prior) != expected or set(present) != expected
                    or len(prior) != len(before['workload']) or len(present) != len(now['workload'])):
                raise ValueError('baseline workload mismatch')
            for query, group in present.items():
                previous = prior[query]
                old_group_p95, new_group_p95 = previous['latency_ms']['p95'], group['latency_ms']['p95']
                requested = sum(config['queries'][i % len(config['queries'])] == query
                                for i in range(config['requests']))
                valid = (_complete_measurement(previous, requested)
                         and _complete_measurement(group, requested) and old_group_p95 > 0)
                group_ratio = new_group_p95 / old_group_p95 if valid else None
                workload_rows.append({'query': query, 'p95_ratio': group_ratio,
                                      'passed': group_ratio is not None and group_ratio <= max_ratio})
        rows.append({'store_size': key[0], 'mode': key[1], 'cache': key[2],
                     'p95_ratio': ratio, 'passed': ratio is not None and ratio <= max_ratio
                     and all(r['passed'] for r in workload_rows)})
        if workload_rows:
            rows[-1]['workload'] = workload_rows
    return {'threshold_version': ('synthetic-mixed-load-ratio-v2' if current['configuration'].get('profile') == 'mixed-v2'
                                  else 'synthetic-load-ratio-v1'), 'max_p95_ratio': max_ratio,
            'rows': rows, 'passed': bool(rows) and all(r['passed'] for r in rows)}


def compare_legacy_baseline(current, baseline, max_ratio=1.5):
    """Replay the frozen comparator for pre-provenance archives only."""
    legacy_only = ('reproducibility', 'benchmark_id', 'semantic_outcomes', 'performance_metrics')
    if any(field in report for report in (current, baseline) for field in legacy_only):
        raise ValueError('legacy comparator accepts only pre-provenance bounded-load-v1 archives')
    return _compare_baseline_rows(current, baseline, max_ratio)


def compare_baseline(current, baseline, max_ratio=1.5):
    """Compare new load reports semantically first, then gate timing by env."""
    positive_number(max_ratio, 'max_ratio')
    if (current['schema_version'] != 'bounded-load-v1' or baseline['schema_version'] != 'bounded-load-v1'
            or current['configuration'] != baseline['configuration']
            or current['dataset_sha256'] != baseline['dataset_sha256']):
        raise ValueError('baseline configuration/corpus mismatch')
    comparison = compare_benchmark_reports(baseline, current)
    if not comparison['semantic']['passed'] or comparison['performance']['status'] != 'comparable':
        return {
            'threshold_version': ('synthetic-mixed-load-ratio-v2' if current['configuration'].get('profile') == 'mixed-v2'
                                  else 'synthetic-load-ratio-v1'),
            'max_p95_ratio': max_ratio,
            'semantic': comparison['semantic'],
            'performance': comparison['performance'],
            'rows': [],
            'passed': False,
        }
    legacy = _compare_baseline_rows(current, baseline, max_ratio)
    return {
        **legacy,
        'semantic': comparison['semantic'],
        'performance': comparison['performance'],
    }


def run_load(sizes=(20, 100), requests=20, workers=2, p95_budget_ms=1000.0, max_seconds=60.0,
             *, profile='smoke-v1', row_bytes=1024):
    if not isinstance(sizes, (tuple, list)) or not 1 <= len(sizes) <= 3 or len(set(sizes)) != len(sizes):
        raise ValueError('invalid sizes')
    for size in sizes:
        bounded_int(size, 1, 10000, 'size')
    if sum(sizes) > 10000:
        raise ValueError('total seed budget exceeded')
    bounded_int(requests, 1, 200, 'requests')
    bounded_int(workers, 1, 8, 'workers')
    positive_number(p95_budget_ms, 'p95_budget_ms')
    positive_number(max_seconds, 'max_seconds')
    if max_seconds > 120:
        raise ValueError('wall budget exceeds 120 seconds')
    if profile not in PROFILES:
        raise ValueError('invalid profile')
    bounded_int(row_bytes, 128, 8192, 'row_bytes')
    if profile == 'smoke-v1' and row_bytes != 1024:
        raise ValueError('row_bytes applies only to mixed-v2')
    if profile == 'mixed-v2' and (min(sizes) < 4 or requests < 4):
        raise ValueError('mixed-v2 requires all four seed and query cohorts')
    if profile == 'mixed-v2' and sum(sizes) * row_bytes > 16 * 1024 * 1024:
        raise ValueError('synthetic content byte budget exceeded')
    queries = MIXED_QUERIES if profile == 'mixed-v2' else ('Cedar gateway owner',)
    config = {'sizes': list(sizes), 'requests': requests, 'workers': workers,
              'candidate_limit': 50, 'limit': 5, 'p95_budget_ms': p95_budget_ms,
              'max_seconds': max_seconds, 'fixture_version': 'load-seed-v1'}
    dataset_hash = hashlib.sha256(json.dumps({'version': 'load-seed-v1', 'sizes': list(sizes)}, sort_keys=True).encode()).hexdigest()
    if profile == 'mixed-v2':
        config.update(profile=profile, row_bytes_max=row_bytes, fixture_version='load-mixed-v2',
                      queries=list(queries), seed_content_byte_budget=16 * 1024 * 1024)
        corpus = hashlib.sha256(json.dumps({'version': 'load-mixed-v2', 'sizes': list(sizes),
                                           'row_bytes_max': row_bytes, 'queries': list(queries)}, sort_keys=True).encode())
        for size in sizes:
            for index in range(size):
                corpus.update((_mixed_content(index, row_bytes) + '\n').encode())
        dataset_hash = corpus.hexdigest()
    scenarios = []
    fixtures = []
    deadline = time.monotonic() + max_seconds
    with isolated_environment():
        for size in sizes:
            with fixture_service() as seed:
                seed_started = time.perf_counter()
                content_sizes = []
                for index in range(size):
                    if time.monotonic() >= deadline:
                        raise TimeoutError('synthetic seed deadline exceeded')
                    content = (_mixed_content(index, row_bytes) if profile == 'mixed-v2'
                               else f'Cedar gateway owner is Mira for shard {index}')
                    content_sizes.append(len(content.encode()))
                    remember(seed, content, visibility='workspace')
                seeded_ms = (time.perf_counter() - seed_started) * 1000
                materialize_started = time.perf_counter()
                vectors = materialize_fixture_vectors(seed, size, ACTOR)
                if time.monotonic() >= deadline:
                    raise TimeoutError('synthetic materialization deadline exceeded')
                fixtures.append({'store_size': size, 'content_bytes': distribution(content_sizes),
                                 'total_content_bytes': sum(content_sizes), 'seed_wall_ms': seeded_ms,
                                 'materialization_wall_ms': (time.perf_counter() - materialize_started) * 1000,
                                 'sqlite_bytes': Path(seed.store._path).stat().st_size})
                for mode in MODES:
                    for cache in ('cold', 'warm'):
                        local = threading.local()
                        inflight_lock = threading.Lock()
                        active = 0
                        peak = 0
                        worker_setup = []
                        retrievals = []
                        worker_count = min(workers, requests)
                        ready = threading.Barrier(worker_count)

                        def retrieve(service, query):
                            if mode == 'deterministic':
                                return service.store.search(query, limit=50,
                                                            resolve=False, principal=ACTOR)[:5]
                            return service.research.hybrid_search(query, service.research.vector_provider,
                                                                 service.research.vector_store, limit=5,
                                                                 candidate_limit=50, principal=ACTOR)

                        def prepare_worker(index):
                            # Force every participating thread through setup before
                            # submitting timed work. Excluded warmup must not run
                            # concurrently with another worker's measured query.
                            setup_start = time.perf_counter()
                            local.setup_error = None
                            try:
                                if time.monotonic() >= deadline:
                                    local.setup_error = 'DeadlineExceeded'
                                else:
                                    local.service = Service(Store(seed.store._path, namespace=seed.store.namespace,
                                                                  workspace=ACTOR.workspace, initialize=False,
                                                                  freshness_policy={'version': 'evaluation-no-age-policy-v1', 'rules': []}),
                                                            require_principal=True, tracer=SimpleNamespace(enabled=False))
                                    local.service.research.vector_provider = NumericFixtureProvider('outage' if mode == 'provider-outage' else 'vector-fixture')
                                    local.service.research.vector_store = vectors
                                    if cache == 'warm':
                                        for warm_query in queries:
                                            if time.monotonic() >= deadline:
                                                local.setup_error = 'DeadlineExceeded'
                                                break
                                            retrieve(local.service, warm_query)
                            except Exception as exc:
                                local.setup_error = type(exc).__name__
                            finally:
                                setup_end = time.perf_counter()
                                readiness_error = None
                                try:
                                    ready.wait(timeout=max(.001, deadline - time.monotonic()))
                                except threading.BrokenBarrierError:
                                    readiness_error = 'DeadlineExceeded'
                                    # Readiness failure must not hide the original
                                    # setup exception on this worker.
                                    local.setup_error = local.setup_error or readiness_error
                                with inflight_lock:
                                    worker_setup.append({'worker': threading.get_ident(),
                                                         'start_ms': (setup_start - batch_started) * 1000,
                                                         'end_ms': (setup_end - batch_started) * 1000,
                                                         'error': local.setup_error,
                                                         'readiness_error': readiness_error})
                            return local.setup_error

                        def observe(index):
                            nonlocal active, peak
                            query = queries[index % len(queries)]
                            negative = profile == 'mixed-v2' and query == MIXED_QUERIES[-1]
                            if time.monotonic() >= deadline:
                                return {'error': 'DeadlineExceeded'}
                            if local.setup_error:
                                return {'error': local.setup_error}
                            try:
                                service = local.service
                                if time.monotonic() >= deadline:
                                    return {'error': 'DeadlineExceeded'}
                                if cache == 'cold':
                                    service.research._embedding_cache.clear()
                                    service.research._query_embedding_cache.clear()
                                with inflight_lock:
                                    active += 1
                                    peak = max(peak, active)
                                try:
                                    failures_before = service.research.vector_provider.failures
                                    cpu_start = time.thread_time()
                                    start = time.perf_counter()
                                    try:
                                        hits = retrieve(service, query)
                                    finally:
                                        end = time.perf_counter()
                                        cpu_ms = (time.thread_time() - cpu_start) * 1000
                                        elapsed = (end - start) * 1000
                                        with inflight_lock:
                                            retrievals.append({'index': index, 'query': query,
                                                               'worker': threading.get_ident(),
                                                               'start_ms': (start - batch_started) * 1000,
                                                               'end_ms': (end - batch_started) * 1000,
                                                               'latency_ms': elapsed, 'thread_cpu_ms': cpu_ms})
                                finally:
                                    with inflight_lock:
                                        active -= 1
                                if time.monotonic() >= deadline:
                                    return {'error': 'DeadlineExceeded'}
                                if negative:
                                    if hits or service.research.vector_provider.failures != failures_before:
                                        return {'error': 'NegativeControlFailed'}
                                elif not hits:
                                    return {'error': 'EmptyPositiveControl'}
                                elif profile == 'mixed-v2' and any(not r['content'].startswith(query + ' is Mira') for r in hits):
                                    return {'error': 'WrongTopicPositiveControl'}
                                if profile == 'mixed-v2' and not negative:
                                    cohort = queries.index(query)
                                    expected_hits = min(5, len(range(cohort, size, 4)))
                                    if len(hits) != expected_hits or len({r['id'] for r in hits}) != expected_hits:
                                        return {'error': 'IncompletePositiveControl'}
                                if mode == 'vector-fixture' and any(
                                        r.get('retrieval_method') != 'deterministic+vector-rerank' for r in hits):
                                    return {'error': 'UnexpectedVectorFallback'}
                                if mode == 'provider-outage' and not negative and (
                                        service.research.vector_provider.failures != failures_before + 1
                                        or any(r.get('retrieval_method') != 'deterministic-fallback' for r in hits)):
                                    return {'error': 'ProviderOutageNotObserved'}
                                return {'latency_ms': elapsed, 'context_bytes': context_bytes(hits),
                                        'query': query,
                                        'fallback': any(r.get('retrieval_method') == 'deterministic-fallback' for r in hits),
                                        'query_cache_hit': any(r.get('embedding_query_cache_hit') is True for r in hits)}
                            except Exception as exc:
                                return {'error': type(exc).__name__}

                        batch_started = time.perf_counter()
                        with ThreadPoolExecutor(max_workers=worker_count) as pool:
                            setup_errors = {error for error in pool.map(prepare_worker, range(worker_count))
                                            if error is not None}
                            # A partially prepared pool is not the configured workload.
                            # Fail every request closed, even if the scheduler would
                            # give all timed work to healthy threads. Do not manufacture
                            # latency samples or assign setup errors to arbitrary requests.
                            observations = ([] if setup_errors else
                                            list(pool.map(observe, range(requests))))
                        batch_ms = (time.perf_counter() - batch_started) * 1000
                        errors = requests if setup_errors else sum('error' in r for r in observations)
                        successful = [r for r in observations if 'error' not in r]
                        latency = distribution([r['latency_ms'] for r in successful])
                        if errors:
                            latency.update(p50=None, p95=None)
                        scenarios.append({'store_size': size, 'mode': mode, 'cache': cache,
                                          'requested': requests, 'completed': len(successful), 'errors': errors,
                                          'peak_inflight': peak, 'batch_wall_ms': batch_ms,
                                          'diagnostics': {'worker_setup': worker_setup,
                                                          'retrievals': sorted(retrievals, key=lambda r: r['index'])},
                                          'error_types': sorted(setup_errors |
                                                                {r['error'] for r in observations if 'error' in r}),
                                          'latency_ms': latency,
                                          'context_bytes': distribution([r['context_bytes'] for r in successful]),
                                          'fallback_count': sum(r['fallback'] for r in successful),
                                          'query_cache_hits': sum(r['query_cache_hit'] for r in successful),
                                          'budget_passed': not errors and latency['p95'] <= p95_budget_ms})
                        if profile == 'mixed-v2':
                            groups = []
                            for query in queries:
                                samples = [r for r in successful if r['query'] == query]
                                requested = sum(queries[i % len(queries)] == query for i in range(requests))
                                group_latency = distribution([r['latency_ms'] for r in samples])
                                complete = len(samples) == requested
                                if not complete:
                                    group_latency.update(p50=None, p95=None)
                                groups.append({'query': query, 'expected': 'empty' if query == queries[-1] else 'matching-topic',
                                               'requested': requested, 'completed': len(samples),
                                               'latency_ms': group_latency,
                                               'context_bytes': distribution([r['context_bytes'] for r in samples]),
                                               'budget_passed': complete and group_latency['p95'] <= p95_budget_ms})
                            scenarios[-1]['workload'] = groups
                            scenarios[-1]['budget_passed'] &= all(g['budget_passed'] for g in groups)
    semantic_outcomes = [
        {
            key: row.get(key)
            for key in (
                'store_size', 'mode', 'cache', 'requested', 'completed', 'errors',
                'fallback_count', 'query_cache_hits', 'context_bytes',
            )
        }
        for row in scenarios
    ]
    report = {'schema_version': 'bounded-load-v1', 'benchmark_id': 'bounded-load-v1',
            'evidence_kind': 'synthetic-offline-load',
            'configuration': config, 'dataset_sha256': dataset_hash, 'scenarios': scenarios,
            'semantic_outcomes': semantic_outcomes,
            'performance_metrics': {
                f"{row['store_size']}.{row['mode']}.{row['cache']}.p95_ms": row['latency_ms']['p95']
                for row in scenarios
            },
            'fixtures': fixtures,
            'runtime': {'python': platform.python_version(), 'sqlite': sqlite3.sqlite_version},
            'cache_definition': 'per-worker application embedding caches; OS/page caches uncontrolled; warmup excluded',
            'context_definition': 'sum retrieved content UTF-8 bytes, excludes formatting; not model tokens',
            'latency_definition': 'retrieval wall time; excludes seed, Service initialization and warmup',
            'diagnostic_definition': 'per-retrieval thread CPU and wall clocks; batch-relative setup/retrieval spans; not comparator inputs; wall minus CPU includes scheduling, GIL and I/O waits, not a scheduler attribution',
            'runner_setup_version': 'all-workers-ready-v1',
            'budget_version': 'synthetic-mixed-load-budget-v2' if profile == 'mixed-v2' else 'synthetic-load-budget-v1',
            'real_task_latency_ms': None,
            'passed': all(r['budget_passed'] for r in scenarios)}
    return attach_provenance(report, {'load_dataset_sha256': dataset_hash})


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--sizes', type=int, nargs='+', default=[20, 100])
    parser.add_argument('--requests', type=int, default=20)
    parser.add_argument('--workers', type=int, default=2)
    parser.add_argument('--p95-budget-ms', type=float, default=1000.0)
    parser.add_argument('--max-seconds', type=float, default=60.0)
    parser.add_argument('--baseline', type=Path)
    parser.add_argument('--profile', choices=PROFILES, default='smoke-v1')
    parser.add_argument('--row-bytes', type=int, default=1024)
    args = parser.parse_args(argv)
    try:
        report = run_load(args.sizes, args.requests, args.workers, args.p95_budget_ms, args.max_seconds,
                          profile=args.profile, row_bytes=args.row_bytes)
        if args.baseline:
            report['comparison'] = compare_baseline(report, json.loads(args.baseline.read_text()))
            report['passed'] &= report['comparison']['passed']
    except Exception:
        print(json.dumps({'passed': False, 'error': 'bounded load failed'}))
        return 2
    print(json.dumps(report, sort_keys=True, indent=2))
    return 0 if report['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
