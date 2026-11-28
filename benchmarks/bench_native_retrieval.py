#!/usr/bin/env python3
"""Before/after retrieval latency benchmark for the native-engine refactor.

Identical synthetic corpus and identical query list on every run (seeded), so
two runs on different revisions are directly comparable.  Reports P50/P95/max
for cold (fresh Store+Service per query, new connection) and warm (one shared
Service) paths, and whether any subprocess was spawned during the run.  No
model API, no network, synthetic database only.
"""
import argparse
import hashlib
import json
import os
import platform
import random
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from evaluation.benchmark_provenance import attach_provenance

WORDS = ('atlas', 'orion', 'cedar', 'gateway', 'rollout', 'certificate', 'queue', 'backlog', 'region', 'east', 'west',
         'staging', 'canary', 'database', 'port', 'hostname', 'release', 'yaml', 'incident', 'drain', 'restart', 'owner',
         'mira', 'lisbon', 'tea', 'deployment', 'target', 'budget', 'schema', 'index')


def corpus(size, seed=7):
    rng = random.Random(seed)
    rows = []
    for i in range(size):
        words = rng.sample(WORDS, 6)
        rows.append(f'Synthetic fact {i}: {words[0]} {words[1]} uses {words[2]} {words[3]} with {words[4]} {words[5]} value {rng.randint(1, 999)}')
    return rows


def queries(count, seed=11):
    rng = random.Random(seed)
    return [' '.join(rng.sample(WORDS, 2)) for _ in range(count)]


def percentiles(samples):
    ordered = sorted(samples)
    def pct(p):
        if not ordered:
            return None
        index = max(0, min(len(ordered) - 1, round(p * (len(ordered) - 1))))
        return round(ordered[index], 3)
    return {'p50': pct(0.5), 'p95': pct(0.95), 'max': round(ordered[-1], 3) if ordered else None,
            'mean': round(statistics.fmean(ordered), 3) if ordered else None, 'n': len(ordered)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--size', type=int, default=500)
    parser.add_argument('--queries', type=int, default=60)
    parser.add_argument('--output', required=True)
    parser.add_argument('--label', default='')
    args = parser.parse_args()

    from palimpsest.service import Service
    from palimpsest.store import Store
    from tests.retention_fixtures import remember_verified

    spawned = []
    real_popen = subprocess.Popen

    class TrackingPopen(real_popen):
        def __init__(self, cmd, *a, **k):
            spawned.append(str(cmd)[:120])
            super().__init__(cmd, *a, **k)
    subprocess.Popen = TrackingPopen

    corpus_rows = corpus(args.size)
    query_list = queries(args.queries)
    ops = [('search', {'query': q, 'limit': 5}) for q in query_list] + [('search_hybrid', {'query': q, 'limit': 5}) for q in query_list]
    semantic_outcomes = {'cold': [], 'warm': []}
    with tempfile.TemporaryDirectory(prefix='bench-native-') as td:
        path = Path(td) / 'bench.sqlite3'
        store = Store(path, namespace='bench', workspace='native')
        t0 = time.perf_counter()
        for text in corpus_rows:
            remember_verified(store, text, 'bench:synthetic')
        ingest_ms = (time.perf_counter() - t0) * 1000
        warm_service = Service(store)
        results = {}
        methods = {}
        for mode in ('cold', 'warm'):
            per_op = {'search': [], 'search_hybrid': []}
            supported = 0
            for op, payload in ops:
                if mode == 'cold':
                    service = Service(Store(path, namespace='bench', workspace='native'))
                else:
                    service = warm_service
                tick = time.perf_counter()
                out = service.dispatch(op, dict(payload))
                per_op[op].append((time.perf_counter() - tick) * 1000)
                semantic_outcomes[mode].append({
                    'operation': op,
                    'query_sha256': hashlib.sha256(payload['query'].encode('utf-8')).hexdigest(),
                    'result_content_sha256': [
                        hashlib.sha256(row['content'].encode('utf-8')).hexdigest()
                        for row in out['results']
                    ],
                })
                supported += bool(out['results'])
                for row in out['results'][:1]:
                    key = str(row.get('retrieval_method'))
                    methods[key] = methods.get(key, 0) + 1
            results[mode] = {op: percentiles(samples) for op, samples in per_op.items()}
            results[mode]['all'] = percentiles(per_op['search'] + per_op['search_hybrid'])
            results[mode]['supported_queries'] = supported
        spawned_during_queries = list(spawned)
        revision = subprocess.run(['git', 'rev-parse', '--short', 'HEAD'], capture_output=True, text=True, cwd=os.getcwd()).stdout.strip()
        report = {'label': args.label, 'revision': revision, 'python': platform.python_version(), 'host': platform.node(),
                  'benchmark_id': 'native-retrieval-v1',
                  'configuration': {'corpus_size': args.size, 'query_count': len(query_list),
                                    'corpus_seed': 7, 'query_seed': 11},
                  'semantic_outcomes': semantic_outcomes,
                  'performance_metrics': {
                      **{f'{mode}.{name}.p95_ms': results[mode][name]['p95']
                         for mode in ('cold', 'warm') for name in ('search', 'search_hybrid')},
                      'ingest_ms': round(ingest_ms, 1),
                  },
                  'corpus_size': args.size, 'query_count': len(ops), 'ingest_ms': round(ingest_ms, 1),
                  'queries_sha_input': {'corpus_seed': 7, 'query_seed': 11},
                  'subprocesses_spawned_during_queries': spawned_during_queries,
                  'retrieval_methods': methods,
                  'environment': {k: os.environ.get(k) for k in ('PALIMPSEST_MEMORY_BACKEND', 'PALIMPSEST_CODE_BACKEND', 'PALIMPSEST_UPSTREAM_WORKER')},
                  'latency_ms': results}
        report = attach_provenance(report, {
            'synthetic_corpus.json': json.dumps(corpus_rows, ensure_ascii=False, separators=(',', ':')),
            'synthetic_queries.json': json.dumps(query_list, ensure_ascii=False, separators=(',', ':')),
        })
    Path(args.output).parent.mkdir(parents=True, exist_ok=True)
    Path(args.output).write_text(json.dumps(report, indent=2) + '\n')
    print(json.dumps({'revision': revision, 'cold': results['cold']['all'], 'warm': results['warm']['all'], 'spawned': len(spawned_during_queries)}))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
