"""Bounded offline CPU/SQL attribution on the actual mixed-v2 retrieval path."""
import argparse
import cProfile
from collections import Counter
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import pstats
import re
import subprocess
import time
import types

from evaluation.load import MIXED_QUERIES, _mixed_content
from evaluation.numeric_provider import NumericFixtureProvider, materialize_fixture_vectors
from evaluation.offline import ACTOR, fixture_service, isolated_environment, remember


def profile_size(size, repeats, rerank_only=False):
    with isolated_environment(), fixture_service() as service:
        for index in range(size):
            remember(service, _mixed_content(index, 2048), visibility='workspace')
        vectors = materialize_fixture_vectors(service, size, ACTOR)
        candidates = ({query: service.store.search(query, limit=50, resolve=False, principal=ACTOR)
                       for query in MIXED_QUERIES} if rerank_only else {})
        original_connection = service.store._connection
        counts = Counter()

        @contextmanager
        def traced_connection(*args, **kwargs):
            with original_connection(*args, **kwargs) as db:
                counts['connections'] += 1
                db.set_trace_callback(lambda sql: counts.update([sql.split()[0].upper()]))
                try:
                    yield db
                finally:
                    db.set_trace_callback(None)

        service.store._connection = traced_connection
        observations = []
        modes = ('vector-fixture', 'provider-outage') if rerank_only else ('deterministic', 'vector-fixture', 'provider-outage')
        for mode in modes:
            provider = NumericFixtureProvider('outage' if mode == 'provider-outage' else 'vector-fixture')
            provider_seconds = [0.0]
            embed = provider.embed

            def timed_embed(texts):
                started = time.perf_counter()
                try:
                    return embed(texts)
                finally:
                    provider_seconds[0] += time.perf_counter() - started

            provider.embed = timed_embed
            for repeat in range(repeats):
                for query in MIXED_QUERIES:
                    service.research._embedding_cache.clear()
                    service.research._query_embedding_cache.clear()
                    counts.clear()
                    provider_seconds[0] = 0
                    profiler = cProfile.Profile()
                    started = time.perf_counter()
                    cpu = time.process_time()
                    profiler.enable()
                    if rerank_only:
                        try:
                            hits = service.research._vector_rerank_candidates(
                                query, candidates[query], provider, vectors, 5)
                        except RuntimeError:
                            if mode != 'provider-outage':
                                raise
                            hits = candidates[query][:5]
                    elif mode == 'deterministic':
                        hits = service.store.search(query, limit=50, resolve=False, principal=ACTOR)[:5]
                    else:
                        hits = service.research.hybrid_search(query, provider, vectors, limit=5,
                                                             candidate_limit=50, principal=ACTOR)
                    profiler.disable()
                    cpu_ms = (time.process_time() - cpu) * 1000
                    elapsed_ms = (time.perf_counter() - started) * 1000
                    stats = pstats.Stats(profiler)
                    functions = []
                    for (filename, line, name), (primitive, calls, own, cumulative, _) in stats.stats.items():
                        functions.append({'file': filename.rsplit('/', 1)[-1], 'line': line,
                                          'function': name, 'calls': calls,
                                          'own_ms': own * 1000, 'cumulative_ms': cumulative * 1000})
                    assert len(hits) == (0 if query == MIXED_QUERIES[-1] else 5)
                    assert all(row['content'].startswith(query + ' is Mira') for row in hits)
                    observations.append({'mode': mode, 'repeat': repeat, 'query': query,
                                         'wall_ms': elapsed_ms, 'cpu_ms': cpu_ms,
                                         'provider_ms': provider_seconds[0] * 1000,
                                         'sql': dict(counts), 'hits': len(hits),
                                         'top_cumulative': sorted(functions, key=lambda r: -r['cumulative_ms'])[:20],
                                         'top_own': sorted(functions, key=lambda r: -r['own_ms'])[:20]})
        return {'size': size, 'observations': observations}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--sizes', nargs='+', type=int, default=[250, 1000])
    parser.add_argument('--repeats', type=int, default=1)
    parser.add_argument('--rerank-only', action='store_true')
    parser.add_argument('--compare-revision', help='same-DB rerank timings against an exact local Git SHA')
    args = parser.parse_args()
    if not 1 <= args.repeats <= 3 or not args.sizes or any(s not in (40, 250, 1000) for s in args.sizes):
        parser.error('bounded sizes 40/250/1000 and repeats 1..3 only')
    if len(args.sizes) > 3 or len(set(args.sizes)) != len(args.sizes):
        parser.error('at most three distinct sizes')
    if args.compare_revision:
        if not re.fullmatch('[0-9a-f]{40}', args.compare_revision):
            parser.error('comparison requires an exact lowercase 40-character SHA')
        print(json.dumps(compare_same_fixture(args.sizes, args.compare_revision), indent=2, sort_keys=True))
        return
    print(json.dumps({'kind': 'synthetic-offline-cprofile', 'row_bytes': 2048,
                      'component': 'rerank' if args.rerank_only else 'retrieval',
                      'cache': 'application-cold; OS cache uncontrolled',
                      'note': 'cProfile/tracing overhead included; sequential, not load percentiles',
                      'source_sha256': {p: hashlib.sha256(Path(p).read_bytes()).hexdigest()
                                        for p in ('palimpsest/domains/knowledge/research.py', 'palimpsest/store.py', 'evaluation/load.py')},
                      'profiles': [profile_size(size, args.repeats, args.rerank_only) for size in args.sizes]}, indent=2, sort_keys=True))


def compare_same_fixture(sizes, revision):
    """Alternating uninstrumented baseline/current calls on exactly the same DB.

    Only local repository code is loaded; no remote providers or vector reuse
    across source revisions. Candidate admission is the unchanged real Store.
    """
    from palimpsest.research import ResearchLayer
    source = subprocess.check_output(['git', 'show', revision + ':palimpsest/domains/knowledge/research.py'], text=True)
    baseline_module = types.ModuleType('palimpsest._profile_baseline')
    baseline_module.__package__ = 'palimpsest'
    exec(compile(source, 'baseline_research.py', 'exec'), baseline_module.__dict__)
    observations = []
    with isolated_environment():
        for size in sizes:
            with fixture_service() as service:
                corpus = hashlib.sha256()
                for index in range(size):
                    content = _mixed_content(index, 2048)
                    corpus.update((content + '\n').encode())
                    remember(service, content, visibility='workspace')
                vectors = materialize_fixture_vectors(service, size, ACTOR)
                candidates = {q: service.store.search(q, limit=50, resolve=False, principal=ACTOR)
                              for q in MIXED_QUERIES}
                layers = {'baseline': baseline_module.ResearchLayer(service.store),
                          'current': ResearchLayer(service.store)}
                for mode in ('vector-fixture', 'provider-outage'):
                    for cache in ('cold', 'warm'):
                        for layer in layers.values():
                            layer._embedding_cache.clear()
                            layer._query_embedding_cache.clear()
                        providers = {name: NumericFixtureProvider('outage' if mode == 'provider-outage'
                                                                 else 'vector-fixture') for name in layers}
                        for repeat in range(20):
                            for query in MIXED_QUERIES:
                                # Alternate order to avoid always measuring one version first.
                                names = ('baseline', 'current') if repeat % 2 == 0 else ('current', 'baseline')
                                for name in names:
                                    layer, provider = layers[name], providers[name]
                                    if cache == 'cold':
                                        layer._embedding_cache.clear()
                                        layer._query_embedding_cache.clear()
                                    failures_before, calls_before = provider.failures, provider.calls
                                    started = time.perf_counter()
                                    try:
                                        rows = layer._vector_rerank_candidates(query, candidates[query], provider, vectors, 5)
                                    except RuntimeError:
                                        if mode != 'provider-outage':
                                            raise
                                        rows = candidates[query][:5]
                                    elapsed = (time.perf_counter() - started) * 1000
                                    assert len(rows) == (0 if query == MIXED_QUERIES[-1] else 5)
                                    if query == MIXED_QUERIES[-1]:
                                        assert provider.calls == calls_before
                                    elif mode == 'provider-outage':
                                        assert provider.failures == failures_before + 1
                                    else:
                                        assert all(row['retrieval_method'] == 'deterministic+vector-rerank' for row in rows)
                                    assert [row['id'] for row in rows] == [row['id'] for row in candidates[query][:5]]
                                    observations.append({'size': size, 'version': name, 'mode': mode,
                                                         'cache': cache, 'repeat': repeat, 'query': query,
                                                         'wall_ms': elapsed, 'hits': len(rows),
                                                         'corpus_sha256': corpus.hexdigest()})
    return {'kind': 'same-db-offline-rerank-comparison', 'baseline_revision': revision,
            'current_research_sha256': hashlib.sha256(Path('palimpsest/domains/knowledge/research.py').read_bytes()).hexdigest(),
            'instrumentation': 'none; retrieval admission/setup excluded; not full-load latency',
            'cache': 'warm includes first miss; application caches only, OS uncontrolled',
            'observations': observations}


if __name__ == '__main__':
    main()
