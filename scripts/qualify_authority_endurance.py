"""Bounded synthetic concurrent load for native SQLite and OpenSearch authorities.

This runner measures ordinary remember/search operations only. It does not
claim process recovery, snapshot restore, or a distributed writer fence.
"""
from __future__ import annotations

import argparse
import json
import math
import threading
import time
import tracemalloc
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from palimpsest.embedding_provider import EmbeddingBatch
from palimpsest.native_search_backends import NativeOpenSearchVectorStore
from palimpsest.opensearch_authority import OpenSearchAuthority

from palimpsest.store import Store


class SyntheticEmbeddings:
    model_id = 'endurance-synthetic-v1'

    def embed(self, texts):
        return EmbeddingBatch(self.model_id, 2, tuple((1.0, 0.0) for _ in texts))


def percentile(values: list[float], fraction: float) -> float:
    if not values:
        raise ValueError('latency sample is empty')
    if not 0 <= fraction <= 1:
        raise ValueError('fraction must be in [0, 1]')
    ordered = sorted(values)
    # Nearest-rank percentile: rank = ceil(p * n), with one-based rank.
    return ordered[max(0, math.ceil(fraction * len(ordered)) - 1)]


def _storage_bytes(authority, data_dir: Path | None = None) -> int | None:
    """Return authoritative primary store bytes or SQLite files, not Python heap."""
    backend = getattr(authority, 'backend', None)
    if backend is not None:
        stats = backend._request('GET', '/_stats/store')
        try:
            return int(stats['indices'][backend.index]['primaries']['store']['size_in_bytes'])
        except (KeyError, TypeError, ValueError) as exc:
            raise RuntimeError('OpenSearch primary store size unavailable') from exc
    if data_dir is None:
        return None
    return sum(p.stat().st_size for p in data_dir.glob('authority.sqlite3*') if p.is_file())


def run(authority, *, seconds: float, workers: int, data_dir: Path | None = None) -> dict:
    if not math.isfinite(seconds) or seconds <= 0 or not 1 <= workers <= 8:
        raise ValueError('seconds must be finite and positive; workers must be in [1, 8]')
    storage_before = _storage_bytes(authority, data_dir)
    stop = threading.Event()
    lock = threading.Lock()
    latencies: list[float] = []
    write_acks = 0
    completed_pairs = 0
    failures: list[str] = []
    worker_counts = [0] * workers
    started = time.monotonic()

    def worker(worker_id: int) -> None:
        nonlocal write_acks, completed_pairs
        serial = 0
        while not stop.is_set():
            serial += 1
            request_id = f'endurance-{worker_id}-{serial}'
            begin = time.perf_counter()
            stage = 'remember'
            try:
                authority.remember(f'Synthetic endurance row {worker_id}-{serial}', 'fixture',
                                   request_id=request_id)
                with lock:
                    write_acks += 1
                stage = 'search'
                authority.search('synthetic endurance', limit=1)
                elapsed = (time.perf_counter() - begin) * 1000
                with lock:
                    completed_pairs += 1
                    worker_counts[worker_id] += 1
                    latencies.append(elapsed)
            except Exception as exc:  # preserve bounded, sanitized failure evidence
                with lock:
                    failures.append(f'{stage}: {type(exc).__name__}')
                time.sleep(0.01)

    tracemalloc.start()
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(worker, number) for number in range(workers)]
        time.sleep(seconds)
        stop.set()
        for future in futures:
            future.result()
    current, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    storage_after = _storage_bytes(authority, data_dir)
    elapsed = time.monotonic() - started
    latency = ({'p50': round(percentile(latencies, .50), 3),
                'p95': round(percentile(latencies, .95), 3),
                'p99': round(percentile(latencies, .99), 3)} if latencies else None)
    fairness = (round(min(worker_counts) / max(worker_counts), 4) if worker_counts and max(worker_counts) else 0.0)
    return {
        'duration_seconds': round(elapsed, 3), 'workers': workers,
        'write_acknowledgments': write_acks,
        'completed_write_query_pairs': completed_pairs,
        'worker_completed_pairs': worker_counts,
        'backlogged_worker_fairness_min_max_ratio': fairness,
        'failures': failures[:20], 'failure_count': len(failures),
        'throughput_pairs_per_second': round(completed_pairs / elapsed, 3),
        'latency_ms': latency,
        'python_tracemalloc_current_bytes': current,
        'python_tracemalloc_peak_bytes': peak,
        'authoritative_storage_before_bytes': storage_before,
        'authoritative_storage_after_bytes': storage_after,
        'authoritative_storage_growth_bytes': (storage_after - storage_before
                                                if storage_before is not None and storage_after is not None else None),
    }


def safety_probes(authority, data_dir):
    from palimpsest.domains.cognition.orchestration import coordinate

    remote = isinstance(authority, OpenSearchAuthority)
    original = authority.remember('Synthetic canary moonjade', 'fixture')['id']
    if not remote:
        authority.provenance_repair(original, source_ref='synthetic://canary')
    if authority.inspect(original)['content'] != 'Synthetic canary moonjade':
        raise RuntimeError('missing positive control')
    if remote:
        foreign = OpenSearchAuthority(authority.backend, SyntheticEmbeddings(), authority.namespace, 'foreign')
    else:
        foreign = Store(data_dir / 'authority.sqlite3', authority.namespace, 'foreign', initialize=False)
    try:
        foreign.inspect(original)
    except ValueError:
        pass
    else:
        raise RuntimeError('foreign canary visible')
    corrected = authority.correct(original, 'Synthetic canary amberquill', 'fixture',
                                  **({'expected_revision': 1, 'request_id': 'fix-canary'} if remote else {}))
    start = time.perf_counter()
    ident = corrected['id']
    if authority.inspect(ident)['content'] != 'Synthetic canary amberquill':
        raise RuntimeError('correction missing')
    if not remote and authority.inspect(original)['status'] == 'active':
        raise RuntimeError('old revision active')
    proof = {'foreign_denied': True, 'correction_readback_ms': (time.perf_counter() - start) * 1000}

    class Provider:
        def select(self, query, budget):
            if query == 'broken':
                raise OSError('injected route failure')
            if query == 'slow':
                time.sleep(.025)
            row = authority.inspect(ident)
            return {'refs': [{'id': row['id'], 'revision': 'observed'}], 'truncation': 'none'}

    for label, query in [('slow', 'slow'), ('partial_failure', 'broken')]:
        result = coordinate(Provider(), [{'name': 'current', 'query': 'ok'}, {'name': 'history', 'query': query}],
                            graph={}, scope='s', revisions={ident: 'observed'}, recheck=lambda _: None,
                            budget=2, opted_in=True, deadline=time.monotonic() + (.02 if label == 'slow' else 5))
        if result['status'] != 'unavailable' or result['evidence']:
            raise RuntimeError('partial evidence escaped')
        proof[label] = result['status']
    authority.forget(ident, **({'expected_revision': 2, 'request_id': 'forget-canary'} if remote else {}))
    start = time.perf_counter()
    try:
        row = authority.inspect(ident)
    except ValueError:
        pass
    else:
        # Native inspect is an owner history API; recall must exclude forgotten rows.
        if row.get('status') == 'active' or authority.search('amberquill', limit=1):
            raise RuntimeError('forgotten canary visible')
    proof['forget_readback_ms'] = (time.perf_counter() - start) * 1000
    return proof


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument('--authority', choices=('native', 'opensearch'), required=True)
    parser.add_argument('--seconds', type=float, default=10)
    parser.add_argument('--workers', type=int, default=2)
    parser.add_argument('--data-dir', type=Path, required=True)
    parser.add_argument('--opensearch-port', type=int)
    parser.add_argument('--opensearch-cluster-name')
    parser.add_argument('--opensearch-cluster-uuid')
    args = parser.parse_args()
    if not math.isfinite(args.seconds) or args.seconds <= 0 or args.seconds > 120 or not 1 <= args.workers <= 8:
        parser.error('seconds must be in (0, 120] and workers in [1, 8]')
    if args.authority == 'opensearch' and (args.opensearch_port is None
                                               or not args.opensearch_cluster_name
                                               or not args.opensearch_cluster_uuid):
        parser.error('OpenSearch requires port, owned cluster name, and observed cluster UUID')
    if args.authority == 'opensearch' and args.opensearch_cluster_name != 'palimpsest-authority-contract-test':
        parser.error('refusing unrecognized disposable cluster name')
    args.data_dir.mkdir(mode=0o700, parents=True, exist_ok=False)
    scope = ('endurance-synthetic', 'isolated-run-' + uuid.uuid4().hex)
    if args.authority == 'native':
        authority = Store(args.data_dir / 'authority.sqlite3', namespace=scope[0], workspace=scope[1])
    else:
        if args.opensearch_port is None or not args.opensearch_cluster_name or not args.opensearch_cluster_uuid:
            parser.error('OpenSearch requires port, owned cluster name, and observed cluster UUID')
        if args.opensearch_cluster_name != 'palimpsest-authority-contract-test':
            parser.error('refusing unrecognized disposable cluster name')
        backend = NativeOpenSearchVectorStore(f'http://127.0.0.1:{args.opensearch_port}',
                                              'palimpsest-endurance-' + uuid.uuid4().hex, 2,
                                              auth_mode='none', timeout=10)
        try:
            identity = backend._request('GET', '/', root=True)
        except Exception:
            raise SystemExit('refusing OpenSearch: identity unavailable') from None
        if (identity.get('cluster_name') != args.opensearch_cluster_name
                or identity.get('cluster_uuid') != args.opensearch_cluster_uuid
                or identity.get('version', {}).get('distribution') != 'opensearch'
                or identity.get('version', {}).get('number') != '3.9.0'):
            raise SystemExit('refusing OpenSearch: disposable identity/version mismatch')
        authority = OpenSearchAuthority(backend, SyntheticEmbeddings(), *scope)
        authority.initialize()
        # The isolated qualification node is single-node; disabling replicas
        # avoids waiting forever for a second active shard copy.
        settings = backend._request('PUT', '/_settings', {'index': {'number_of_replicas': 0}})
        if settings.get('acknowledged') is not True:
            raise RuntimeError('isolated single-node OpenSearch did not acknowledge zero replicas')
    report = {'authority': args.authority, 'safety': safety_probes(authority, args.data_dir), **run(
        authority, seconds=args.seconds, workers=args.workers,
        data_dir=args.data_dir if args.authority == 'native' else None)}
    if args.authority == 'opensearch':
        current = backend._request('GET', '/', root=True)
        if (current.get('cluster_name') != args.opensearch_cluster_name
                or current.get('cluster_uuid') != args.opensearch_cluster_uuid
                or current.get('version', {}).get('number') != '3.9.0'):
            raise SystemExit('refusing cleanup: disposable identity changed')
        backend._request('DELETE', '')
        absent = backend._request('GET', '', allow_not_found=True)
        if not isinstance(absent, dict) or absent.get('error', {}).get('type') != 'index_not_found_exception':
            raise SystemExit('cleanup not verified')
        report['opensearch_index_cleanup_verified'] = True
    report['sqlite_bytes'] = (sum(path.stat().st_size for path in args.data_dir.glob('authority.sqlite3*'))
                              if args.authority == 'native' else None)
    print(json.dumps(report, sort_keys=True))
    return 1 if report['failure_count'] else 0


if __name__ == '__main__':
    raise SystemExit(main())
