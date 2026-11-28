"""Matched bounded ranking experiment; default provider is a numerical fixture (#35)."""
import argparse
import hashlib
import json
import time
from pathlib import Path

from evaluation.benchmark_provenance import attach_provenance
from evaluation.measurements import bounded_int, context_bytes, distribution
from evaluation.numeric_provider import (
    NumericFixtureProvider,
    materialize_fixture_vectors,
)
from evaluation.offline import ACTOR, fixture_service, isolated_environment, remember

DEFAULT_CORPUS = Path(__file__).with_name('matched_vector_v1.json')


def _quality(rows, relevant, labels, latency):
    returned = [labels[r['id']] for r in rows]
    rank = returned.index(relevant) + 1 if relevant in returned else None
    return {'returned_ids': returned, 'reciprocal_rank': 1 / rank if rank else 0.0,
            'recall_at_k': int(rank is not None), 'latency_ms': latency,
            'context_bytes': context_bytes(rows)}


def run_matched(candidate_limit=50, limit=5, provider_mode='vector-fixture', corpus_path=DEFAULT_CORPUS):
    bounded_int(candidate_limit, 1, 200, 'candidate_limit')
    bounded_int(limit, 1, candidate_limit, 'limit')
    provider = NumericFixtureProvider(provider_mode)
    raw = Path(corpus_path).read_bytes()
    corpus = json.loads(raw)
    if (set(corpus) != {'schema_version', 'baseline_version', 'owners', 'queries'}
            or corpus['schema_version'] != 'matched-vector-corpus-v1'
            or corpus['baseline_version'] != 'matched-vector-baseline-v1'
            or corpus['owners'] != ['Nora', 'Mira', 'Sol'] or len(corpus['queries']) != 6
            or len({q['id'] for q in corpus['queries']}) != 6):
        raise ValueError('invalid matched corpus')
    rows = []
    no_signal = 0
    failures = 0
    with isolated_environment(), fixture_service() as service:
        labels = {}
        for case in corpus['queries']:
            if (set(case) != {'id', 'query', 'relevant_owner'} or case['relevant_owner'] not in corpus['owners']
                    or not isinstance(case['query'], str) or not case['query'].endswith('owner')):
                raise ValueError('invalid matched case')
            for owner in corpus['owners']:
                row = remember(service, case['query'] + ' is ' + owner, visibility='workspace')
                labels[row['id']] = case['id'] + ':' + owner
        vectors = materialize_fixture_vectors(service, len(labels), ACTOR)
        for case in corpus['queries']:
            service.research._embedding_cache.clear()
            service.research._query_embedding_cache.clear()
            started = time.perf_counter()
            candidates = service.store.search(case['query'], limit=candidate_limit, resolve=False, principal=ACTOR)
            candidate_ms = (time.perf_counter() - started) * 1000
            deterministic = candidates[:limit]
            vector_started = time.perf_counter()
            provider_error = None
            calls_before = provider.calls
            try:
                # Actual production reranker, exactly the same eligible candidate packet.
                vector = service.research._vector_rerank_candidates(case['query'], candidates, provider, vectors, limit)
            except Exception as exc:
                provider_error = type(exc).__name__
                failures += 1
                vector = deterministic
            vector_ms = candidate_ms + (time.perf_counter() - vector_started) * 1000
            signal_absent = bool(vector) and all(r.get('embedding_status') == 'no-positive-signal' for r in vector)
            no_signal += signal_absent
            relevant = case['id'] + ':' + case['relevant_owner']
            baseline = _quality(deterministic, relevant, labels, candidate_ms)
            treatment = _quality(vector, relevant, labels, vector_ms)
            for arm in (baseline, treatment):
                arm['candidate_ids'] = [labels[r['id']] for r in candidates]
            rows.append({'case_id': case['id'], 'candidate_count': len(candidates),
                         'provider_attempted': bool(candidates),
                         'provider_calls': provider.calls - calls_before,
                         'vector_methods': sorted({r.get('retrieval_method', 'unannotated') for r in vector}),
                         'embedding_statuses': sorted({r['embedding_status'] for r in vector if 'embedding_status' in r}),
                         'deterministic': baseline, 'vector': treatment,
                         'provider_error': provider_error,
                         'no_signal': None if provider_error or not candidates else signal_absent})
    summary = {}
    for arm in ('deterministic', 'vector'):
        summary[arm] = {'mean_reciprocal_rank': sum(r[arm]['reciprocal_rank'] for r in rows) / len(rows),
                        'recall_at_k': sum(r[arm]['recall_at_k'] for r in rows) / len(rows),
                        'latency_ms': distribution([r[arm]['latency_ms'] for r in rows]),
                        'context_bytes': distribution([r[arm]['context_bytes'] for r in rows])}
    attempted = sum(r['provider_attempted'] for r in rows)
    report = {'schema_version': 'matched-vector-report-v1', 'benchmark_id': 'matched-vector-v1',
            'configuration': {'candidate_limit': candidate_limit, 'limit': limit,
                              'provider_mode': provider_mode, 'baseline_version': corpus['baseline_version']},
            'baseline_version': corpus['baseline_version'],
            'dataset_sha256': hashlib.sha256(raw).hexdigest(), 'candidate_limit': candidate_limit, 'limit': limit,
            'provider_kind': 'synthetic-numeric-fixture-not-semantic-model', 'provider_mode': provider_mode,
            'sample_size': len(rows), 'rows': rows, 'arms': summary, 'provider_failures': failures,
            'empty_candidate_queries': len(rows) - attempted,
            'no_signal': {'count': no_signal, 'denominator': attempted,
                          'rate': None if failures or not attempted else no_signal / attempted},
            'semantic_model_uplift': None, 'user_usefulness': None,
            'latency_definition': 'shared measured candidate selection plus arm reranking; cold application caches, not OS cache',
            'semantic_outcomes': [
                {'case_id': row['case_id'], 'candidate_ids': row['deterministic']['candidate_ids'],
                 'deterministic_ids': row['deterministic']['returned_ids'],
                 'vector_ids': row['vector']['returned_ids'], 'provider_error': row['provider_error']}
                for row in rows
            ],
            'performance_metrics': {
                f'{arm}.p95_ms': summary[arm]['latency_ms']['p95']
                for arm in ('deterministic', 'vector')
            }}
    return attach_provenance(report, {'matched_vector_corpus.json': raw})


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--candidate-limit', type=int, default=50)
    parser.add_argument('--limit', type=int, default=5)
    parser.add_argument('--provider-mode', choices=('vector-fixture', 'outage'), default='vector-fixture')
    args = parser.parse_args(argv)
    try:
        print(json.dumps(run_matched(args.candidate_limit, args.limit, args.provider_mode), indent=2, sort_keys=True))
    except Exception:
        print(json.dumps({'error': 'matched evaluation failed', 'semantic_model_uplift': None}))
        return 2
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
