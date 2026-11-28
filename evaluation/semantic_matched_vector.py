"""Semantic matched bounded ranking experiment for issue #35.

Uses the authorized LAN embedding endpoint (LM Studio / nomic-embed-text)
against the same versioned corpus, queries, candidate bounds, and fixture
harness as the numeric-fixture baseline.

Three studies share one provider path and one production reranker:

  v1        matched_vector_v1.json, owner-level relevance (baseline contract
            of evaluation/matched_vector.py). The six queries carry no owner
            signal, so owner-level rank differences are tie-order artefacts.
  v1-repeat runs v1 several times and reports whether the owner-level uplift
            and the within-topic orders reproduce. It is the evidence for the
            statement above; it is not a rank-quality claim.
  v2        semantic_matched_v2.json, topic-group relevance. Same 18 facts as
            v1; eighteen queries in three slices run through both arms:
              lexical-exact            the six v1 queries (topic word present)
              paraphrase               topic word absent; only "Cedar"/"owner"
                                       overlap; candidate packet selected by
                                       the paraphrase itself (production gate)
              paraphrase-broad-packet  same paraphrases rank a packet that
                                       both arms select with the broad query
                                       "Cedar owner" (all facts admitted)
            This is the slice design that can say where semantic enrichment
            improves ranking and where it only adds latency.

Every study measures per arm: rank quality, latency, context bytes, and the
no-signal rate, separately. No production backfill, model switch, or
user-data writes occur. Negative or no uplift is a valid and honest finding.
If the endpoint is unreachable or misconfigured, the study records an honest
blocker in the report and does not fabricate numeric metrics.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from evaluation.measurements import bounded_int, context_bytes, distribution
from evaluation.offline import ACTOR, remember
from evaluation.semantic_provider import build_semantic_provider, discover_endpoint_config
from palimpsest.retrieval import query_candidate_tokens
from palimpsest.service import Service
from palimpsest.store import Store
from palimpsest.vector_store import SQLiteVectorStore

DEFAULT_CORPUS = Path(__file__).with_name('matched_vector_v1.json')
DEFAULT_CORPUS_V2 = Path(__file__).with_name('semantic_matched_v2.json')
V2_SLICES = ('lexical-exact', 'paraphrase', 'paraphrase-broad-packet')
LATENCY_DEFINITION = (
    'shared measured candidate selection plus arm reranking; '
    'cold application caches, not OS cache'
)

_BLOCKER_BASE = {
    'schema_version': 'semantic-matched-vector-report-v1',
    'provider_kind': 'none',
    'provider_model_id': None,
    'provider_dimension': None,
    'sample_size': 0,
    'rows': [],
    'arms': {},
    'provider_failures': 0,
    'empty_candidate_queries': 0,
    'no_signal': {'count': 0, 'denominator': 0, 'rate': None},
    'semantic_model_uplift': None,
    'user_usefulness': None,
    'latency_definition': LATENCY_DEFINITION,
}


@contextmanager
def _semantic_env():
    """Strip palimpsest/langfuse/GPU env vars but do NOT block sockets.

    The semantic study needs real network for the embedding provider.
    Isolation is env-var stripping only; the DB fixture has no ambient
    PALIMPSEST_EMBEDDING_ENABLED so the service constructor won't try to
    auto-configure a remote provider.
    """
    clean = {k: v for k, v in os.environ.items()
             if not k.startswith(('PALIMPSEST_', 'REMOTE_GPU_', 'LANGFUSE_'))}
    clean.update(
        PALIMPSEST_EMBEDDING_ENABLED='0',
        PALIMPSEST_MEMORY_BACKEND='deterministic',
        PALIMPSEST_LANGFUSE_ENABLED='0',
        LANGFUSE_ENABLED='0',
    )
    with patch.dict(os.environ, clean, clear=True):
        yield


@contextmanager
def _semantic_fixture_service():
    """Disposable isolated SQLite service with its own vector store."""
    with tempfile.TemporaryDirectory(prefix='palimpsest-semantic-eval-') as directory:
        store = Store(
            Path(directory) / 'synthetic.sqlite3',
            namespace='evaluation/semantic-v1',
            workspace=ACTOR.workspace,
            freshness_policy={'version': 'evaluation-no-age-policy-v1', 'rules': []},
        )
        service = Service(store, require_principal=True,
                          tracer=SimpleNamespace(enabled=False))
        backend = SQLiteVectorStore(str(Path(directory) / 'vectors.sqlite3'))
        service.research.vector_store = backend
        try:
            yield service
        finally:
            backend.close()


def _quality(rows, relevant, labels, latency):
    returned = [labels[r['id']] for r in rows]
    rank = returned.index(relevant) + 1 if relevant in returned else None
    return {
        'returned_ids': returned,
        'reciprocal_rank': 1 / rank if rank else 0.0,
        'recall_at_k': int(rank is not None),
        'latency_ms': latency,
        'context_bytes': context_bytes(rows),
    }


def _group_quality(rows, relevant, labels, latency):
    """Topic-group relevance: several returned rows may be relevant."""
    returned = [labels[r['id']] for r in rows]
    ranks = [index + 1 for index, label in enumerate(returned) if label in relevant]
    first = ranks[0] if ranks else None
    return {
        'returned_ids': returned,
        'reciprocal_rank': 1 / first if first else 0.0,
        'precision_at_3': sum(1 for label in returned[:3] if label in relevant) / 3,
        'recall_at_k': len(ranks) / len(relevant),
        'latency_ms': latency,
        'context_bytes': context_bytes(rows),
    }


def _uplift(semantic_arm, deterministic_arm):
    """Delta from deterministic to semantic; negative = regression."""
    return {
        'mrr_delta': round(
            semantic_arm['mean_reciprocal_rank'] - deterministic_arm['mean_reciprocal_rank'], 6),
        'recall_delta': round(
            semantic_arm['recall_at_k'] - deterministic_arm['recall_at_k'], 6),
    }


def _load_corpus_v1(corpus_path):
    raw = Path(corpus_path).read_bytes()
    corpus = json.loads(raw)
    if (set(corpus) != {'schema_version', 'baseline_version', 'owners', 'queries'}
            or corpus['schema_version'] != 'matched-vector-corpus-v1'
            or corpus['baseline_version'] != 'matched-vector-baseline-v1'
            or corpus['owners'] != ['Nora', 'Mira', 'Sol']
            or len(corpus['queries']) != 6
            or len({q['id'] for q in corpus['queries']}) != 6):
        raise ValueError('invalid matched corpus')
    for case in corpus['queries']:
        if (set(case) != {'id', 'query', 'relevant_owner'}
                or case['relevant_owner'] not in corpus['owners']
                or not isinstance(case['query'], str)
                or not case['query'].endswith('owner')):
            raise ValueError('invalid matched case')
    return raw, corpus


def _lexically_isolated(query, topics):
    """True when no FTS token of the query can match any topic word.

    Mirrors Store.search: tokens are OR-joined and tokens of four or more
    characters are prefix matches. Paraphrase queries must satisfy this so
    the only lexical overlap with the facts is "Cedar" and "owner".
    """
    for token in query_candidate_tokens(query):
        for topic in topics:
            if token == topic or (len(token) >= 4 and topic.startswith(token)):
                return False
    return True


def _load_corpus_v2(corpus_path):
    raw = Path(corpus_path).read_bytes()
    corpus = json.loads(raw)
    expected_keys = {'schema_version', 'baseline_version', 'owners', 'topics',
                     'fact_template', 'broad_candidate_query', 'relevance', 'queries'}
    if (set(corpus) != expected_keys
            or corpus['schema_version'] != 'semantic-matched-corpus-v2'
            or corpus['baseline_version'] != 'semantic-matched-baseline-v2'
            or corpus['owners'] != ['Nora', 'Mira', 'Sol']
            or corpus['fact_template'] != 'Cedar {topic} owner is {owner}'
            or corpus['broad_candidate_query'] != 'Cedar owner'
            or len(corpus['topics']) != 6
            or len(set(corpus['topics'])) != 6
            or len(corpus['queries']) != 18
            or len({q['id'] for q in corpus['queries']}) != 18):
        raise ValueError('invalid semantic matched corpus v2')
    seen = set()
    paraphrases = {}
    for case in corpus['queries']:
        if (set(case) != {'id', 'topic', 'slice', 'query'}
                or case['topic'] not in corpus['topics']
                or case['slice'] not in V2_SLICES
                or not isinstance(case['query'], str) or not case['query'].strip()
                or (case['topic'], case['slice']) in seen):
            raise ValueError('invalid semantic matched case')
        seen.add((case['topic'], case['slice']))
        if case['slice'] == 'lexical-exact':
            # Exactly the v1 query for this topic: same wording as the baseline.
            if case['query'] != f'Cedar {case["topic"]} owner':
                raise ValueError('lexical-exact query must equal the v1 query')
        elif not _lexically_isolated(case['query'], corpus['topics']):
            raise ValueError('paraphrase query leaks a topic token')
        elif case['slice'] == 'paraphrase':
            paraphrases[case['topic']] = case['query']
    for case in corpus['queries']:
        # The broad-packet slice ranks with exactly the paraphrase of its topic.
        if (case['slice'] == 'paraphrase-broad-packet'
                and case['query'] != paraphrases.get(case['topic'])):
            raise ValueError('broad-packet query must equal the paraphrase of its topic')
    if len(seen) != 18:
        raise ValueError('invalid semantic matched corpus v2')
    return raw, corpus


def _connect_provider(base, env, timeout):
    """Return (provider, endpoint_meta, None) or (None, None, blocker_report)."""
    try:
        endpoint_meta = discover_endpoint_config(env)
    except ValueError as exc:
        return None, None, dict(base, endpoint_config={'url_configured': False},
                                provider_blocker=str(exc))
    try:
        provider = build_semantic_provider(environ=env, timeout=timeout)
    except Exception as exc:
        return None, None, dict(
            base, endpoint_config=endpoint_meta,
            provider_blocker=f'provider construction failed: {type(exc).__name__}: {exc}')
    # Probe endpoint with one harmless doc to confirm reachability.
    try:
        provider.embed(['endpoint probe'])
    except Exception as exc:
        return None, None, dict(
            base, endpoint_config=endpoint_meta, provider_model_id=provider.model_id,
            provider_blocker=f'endpoint probe failed: {type(exc).__name__}: {exc}')
    return provider, endpoint_meta, None


def _materialize(service, provider, expected):
    """Write semantic vectors for every fixture fact into the disposable store.

    Uses the production materializer; returns None on success or a blocker
    string. No production DB is touched.
    """
    service.research.vector_provider = provider
    mat = service.research.embed_current_memories(limit=expected, principal=ACTOR)
    if mat.get('embedded', 0) != expected:
        return (f'semantic vector materialization incomplete: '
                f'{mat.get("embedded", 0)}/{expected} embedded. '
                f'status={mat.get("status")} unchanged={mat.get("unchanged", 0)}')
    return None


def _run_arms(service, provider, query, candidate_limit, limit, candidate_query=None):
    """One matched observation: same candidate packet, both arms.

    candidate_query, when given, selects the packet for both arms; query then
    only ranks it. Default: the same query selects and ranks.
    """
    service.research._embedding_cache.clear()
    service.research._query_embedding_cache.clear()
    started = time.perf_counter()
    candidates = service.store.search(
        candidate_query or query, limit=candidate_limit, resolve=False, principal=ACTOR)
    candidate_ms = (time.perf_counter() - started) * 1000
    deterministic = candidates[:limit]
    vector_started = time.perf_counter()
    provider_error = None
    calls_before = provider.calls
    try:
        vector = service.research._vector_rerank_candidates(
            query, candidates, provider, service.research.vector_store, limit)
    except Exception as exc:
        provider_error = type(exc).__name__
        vector = deterministic
    vector_ms = candidate_ms + (time.perf_counter() - vector_started) * 1000
    signal_absent = (
        bool(vector)
        and all(r.get('embedding_status') == 'no-positive-signal' for r in vector)
    )
    return {
        'candidates': candidates,
        'deterministic': deterministic,
        'vector': vector,
        'candidate_ms': candidate_ms,
        'vector_ms': vector_ms,
        'provider_error': provider_error,
        'provider_calls': provider.calls - calls_before,
        'signal_absent': signal_absent,
    }


def _row(case_id, arms, labels, baseline, treatment):
    for arm in (baseline, treatment):
        arm['candidate_ids'] = [labels[r['id']] for r in arms['candidates']]
    return {
        'case_id': case_id,
        'candidate_count': len(arms['candidates']),
        'provider_attempted': bool(arms['candidates']),
        'provider_calls': arms['provider_calls'],
        'vector_methods': sorted(
            {r.get('retrieval_method', 'unannotated') for r in arms['vector']}),
        'embedding_statuses': sorted(
            {r['embedding_status'] for r in arms['vector'] if 'embedding_status' in r}),
        'deterministic': baseline,
        'vector': treatment,
        'provider_error': arms['provider_error'],
        'no_signal': (None if arms['provider_error'] or not arms['candidates']
                      else arms['signal_absent']),
    }


def _summarize(rows, metrics):
    summary = {}
    for arm in ('deterministic', 'vector'):
        summary[arm] = {
            'mean_reciprocal_rank': sum(r[arm]['reciprocal_rank'] for r in rows) / len(rows),
            'recall_at_k': sum(r[arm]['recall_at_k'] for r in rows) / len(rows),
            'latency_ms': distribution([r[arm]['latency_ms'] for r in rows]),
            'context_bytes': distribution([r[arm]['context_bytes'] for r in rows]),
        }
        for metric in metrics:
            summary[arm][metric] = sum(r[arm][metric] for r in rows) / len(rows)
    return summary


def run_matched_semantic(
        candidate_limit=50,
        limit=5,
        corpus_path=DEFAULT_CORPUS,
        environ=None,
        timeout=30.0,
):
    """Run the v1 semantic matched vector study (owner-level relevance).

    Returns a report dict. On endpoint blocker, returns a report with
    provider_blocker key and honest null metrics; does not raise.
    """
    bounded_int(candidate_limit, 1, 200, 'candidate_limit')
    bounded_int(limit, 1, candidate_limit, 'limit')
    env = os.environ if environ is None else environ

    raw, corpus = _load_corpus_v1(corpus_path)
    dataset_sha = hashlib.sha256(raw).hexdigest()
    base = dict(
        _BLOCKER_BASE,
        baseline_version=corpus['baseline_version'],
        dataset_sha256=dataset_sha,
        candidate_limit=candidate_limit,
        limit=limit,
    )

    provider, endpoint_meta, blocker = _connect_provider(base, env, timeout)
    if blocker is not None:
        return blocker

    rows_out = []
    no_signal = 0
    failures = 0

    # _semantic_env strips vars but leaves sockets open so urllib can reach LAN.
    with _semantic_env(), _semantic_fixture_service() as service:
        labels = {}
        for case in corpus['queries']:
            for owner in corpus['owners']:
                row = remember(service, case['query'] + ' is ' + owner,
                               visibility='workspace')
                labels[row['id']] = case['id'] + ':' + owner
        materialization_blocker = _materialize(service, provider, len(labels))
        if materialization_blocker:
            return dict(base, endpoint_config=endpoint_meta,
                        provider_model_id=provider.model_id,
                        provider_blocker=materialization_blocker)

        for case in corpus['queries']:
            arms = _run_arms(service, provider, case['query'], candidate_limit, limit)
            failures += arms['provider_error'] is not None
            no_signal += arms['signal_absent']
            relevant = case['id'] + ':' + case['relevant_owner']
            baseline = _quality(arms['deterministic'], relevant, labels, arms['candidate_ms'])
            treatment = _quality(arms['vector'], relevant, labels, arms['vector_ms'])
            rows_out.append(_row(case['id'], arms, labels, baseline, treatment))

    summary = _summarize(rows_out, ())
    attempted = sum(r['provider_attempted'] for r in rows_out)
    semantic_uplift = (
        _uplift(summary['vector'], summary['deterministic'])
        if failures == 0 and attempted > 0
        else None
    )

    return {
        'schema_version': 'semantic-matched-vector-report-v1',
        'baseline_version': corpus['baseline_version'],
        'dataset_sha256': dataset_sha,
        'candidate_limit': candidate_limit,
        'limit': limit,
        'provider_kind': 'semantic-remote-gpu',
        'provider_model_id': provider.model_id,
        'provider_dimension': provider.dimension,
        'endpoint_config': endpoint_meta,
        'provider_blocker': None,
        'sample_size': len(rows_out),
        'rows': rows_out,
        'arms': summary,
        'provider_failures': failures,
        'empty_candidate_queries': len(rows_out) - attempted,
        'no_signal': {
            'count': no_signal,
            'denominator': attempted,
            'rate': (None if failures or not attempted
                     else no_signal / attempted),
        },
        'semantic_model_uplift': semantic_uplift,
        'user_usefulness': None,
        'latency_definition': LATENCY_DEFINITION,
    }


def _topic_order(returned_ids, topic):
    """Owners of the topic group in returned order, e.g. ['Sol', 'Mira', 'Nora']."""
    return [label.split(':', 1)[1] for label in returned_ids if label.split(':', 1)[0] == topic]


def run_v1_repeat(runs=3, candidate_limit=18, limit=5, corpus_path=DEFAULT_CORPUS,
                  environ=None, timeout=30.0):
    """Repeat the v1 study and report whether its owner-level uplift reproduces.

    The v1 queries name a topic but never an owner, so the three facts of a
    topic are equally relevant to the query text. This study records, per
    run, the owner-level uplift and the within-topic order of each arm, and
    the topic-level rank of each arm. It makes no rank-quality claim.
    """
    bounded_int(runs, 2, 10, 'runs')
    reports = []
    for _ in range(runs):
        report = run_matched_semantic(candidate_limit, limit, corpus_path, environ, timeout)
        if report.get('provider_blocker'):
            return {
                'schema_version': 'semantic-matched-v1-repeat-report-v1',
                'runs_requested': runs,
                'runs_completed': len(reports),
                'provider_blocker': report['provider_blocker'],
                'endpoint_config': report['endpoint_config'],
                'owner_level_mrr_delta_per_run': [
                    (r['semantic_model_uplift'] or {}).get('mrr_delta') for r in reports],
                'topics': {},
            }
        reports.append(report)

    topics = {}
    for case_index, row in enumerate(reports[0]['rows']):
        topic = row['case_id']
        det_orders = []
        vec_orders = []
        det_topic_rr = []
        vec_topic_rr = []
        for report in reports:
            current = report['rows'][case_index]
            assert current['case_id'] == topic
            for arm, orders, ranks in (('deterministic', det_orders, det_topic_rr),
                                       ('vector', vec_orders, vec_topic_rr)):
                returned = current[arm]['returned_ids']
                orders.append(_topic_order(returned, topic))
                first = next((i + 1 for i, label in enumerate(returned)
                              if label.split(':', 1)[0] == topic), None)
                ranks.append(1 / first if first else 0.0)
        topics[topic] = {
            'deterministic_within_topic_orders': det_orders,
            'deterministic_distinct_orders': len({tuple(o) for o in det_orders}),
            'vector_within_topic_orders': vec_orders,
            'vector_distinct_orders': len({tuple(o) for o in vec_orders}),
            'deterministic_topic_reciprocal_rank_per_run': det_topic_rr,
            'vector_topic_reciprocal_rank_per_run': vec_topic_rr,
        }
    deltas = [(r['semantic_model_uplift'] or {}).get('mrr_delta') for r in reports]
    numeric = [d for d in deltas if d is not None]
    return {
        'schema_version': 'semantic-matched-v1-repeat-report-v1',
        'baseline_version': reports[0]['baseline_version'],
        'dataset_sha256': reports[0]['dataset_sha256'],
        'candidate_limit': candidate_limit,
        'limit': limit,
        'provider_kind': reports[0]['provider_kind'],
        'provider_model_id': reports[0]['provider_model_id'],
        'provider_dimension': reports[0]['provider_dimension'],
        'endpoint_config': reports[0]['endpoint_config'],
        'provider_blocker': None,
        'runs_requested': runs,
        'runs_completed': len(reports),
        'provider_failures': sum(r['provider_failures'] for r in reports),
        'owner_level_mrr_delta_per_run': deltas,
        'owner_level_mrr_delta_distinct_values': len(set(deltas)),
        'owner_level_mrr_delta_range': [min(numeric), max(numeric)] if numeric else None,
        'deterministic_within_topic_order_stable': all(
            t['deterministic_distinct_orders'] == 1 for t in topics.values()),
        'vector_within_topic_order_stable': all(
            t['vector_distinct_orders'] == 1 for t in topics.values()),
        'topic_level_mean_reciprocal_rank': {
            arm: sum(sum(t[f'{arm}_topic_reciprocal_rank_per_run']) for t in topics.values())
            / (len(topics) * len(reports))
            for arm in ('deterministic', 'vector')
        },
        'topics': topics,
        'interpretation': (
            'v1 queries carry no owner signal; owner-level uplift varies with the '
            'deterministic arm tie order and is not a rank-quality measurement. '
            'Topic-level reciprocal rank is the only decidable quality on this corpus.'
        ),
    }


def run_matched_semantic_v2(
        candidate_limit=18,
        limit=5,
        corpus_path=DEFAULT_CORPUS_V2,
        environ=None,
        timeout=30.0,
):
    """Run the v2 semantic matched study with topic-group relevance.

    Same 18 facts and candidate packet for both arms; twelve queries in two
    slices (lexical-exact, paraphrase). Reports rank quality, latency, context
    bytes, and no-signal rate per arm and per slice, and the per-slice uplift.
    On endpoint blocker, returns an honest blocker report; does not raise.
    """
    bounded_int(candidate_limit, 1, 200, 'candidate_limit')
    bounded_int(limit, 1, candidate_limit, 'limit')
    env = os.environ if environ is None else environ

    raw, corpus = _load_corpus_v2(corpus_path)
    dataset_sha = hashlib.sha256(raw).hexdigest()
    base = dict(
        _BLOCKER_BASE,
        schema_version='semantic-matched-vector-report-v2',
        baseline_version=corpus['baseline_version'],
        dataset_sha256=dataset_sha,
        candidate_limit=candidate_limit,
        limit=limit,
        slices={},
        relevance_definition=corpus['relevance'],
    )

    provider, endpoint_meta, blocker = _connect_provider(base, env, timeout)
    if blocker is not None:
        return blocker

    rows_out = []
    failures = 0
    no_signal = 0

    with _semantic_env(), _semantic_fixture_service() as service:
        labels = {}
        for topic in corpus['topics']:
            for owner in corpus['owners']:
                row = remember(service, corpus['fact_template'].format(topic=topic, owner=owner),
                               visibility='workspace')
                labels[row['id']] = topic + ':' + owner
        materialization_blocker = _materialize(service, provider, len(labels))
        if materialization_blocker:
            return dict(base, endpoint_config=endpoint_meta,
                        provider_model_id=provider.model_id,
                        provider_blocker=materialization_blocker)

        for case in corpus['queries']:
            candidate_query = (corpus['broad_candidate_query']
                               if case['slice'] == 'paraphrase-broad-packet' else None)
            arms = _run_arms(service, provider, case['query'], candidate_limit, limit,
                             candidate_query=candidate_query)
            failures += arms['provider_error'] is not None
            no_signal += arms['signal_absent']
            relevant = {case['topic'] + ':' + owner for owner in corpus['owners']}
            baseline = _group_quality(arms['deterministic'], relevant, labels, arms['candidate_ms'])
            treatment = _group_quality(arms['vector'], relevant, labels, arms['vector_ms'])
            row = _row(case['id'], arms, labels, baseline, treatment)
            row['topic'] = case['topic']
            row['slice'] = case['slice']
            row['candidate_query_id'] = 'broad' if candidate_query else 'self'
            rows_out.append(row)

    metrics = ('precision_at_3',)

    def _uplift_v2(summary):
        uplift = _uplift(summary['vector'], summary['deterministic'])
        uplift['precision_at_3_delta'] = round(
            summary['vector']['precision_at_3'] - summary['deterministic']['precision_at_3'], 6)
        uplift['latency_p50_delta_ms'] = round(
            summary['vector']['latency_ms']['p50'] - summary['deterministic']['latency_ms']['p50'], 3)
        uplift['context_bytes_p50_delta'] = (
            summary['vector']['context_bytes']['p50'] - summary['deterministic']['context_bytes']['p50'])
        return uplift

    def _no_signal(rows):
        attempted = sum(r['provider_attempted'] for r in rows)
        errors = sum(r['provider_error'] is not None for r in rows)
        count = sum(bool(r['no_signal']) for r in rows)
        return {'count': count, 'denominator': attempted,
                'rate': None if errors or not attempted else count / attempted}

    slices = {}
    for name in V2_SLICES:
        slice_rows = [r for r in rows_out if r['slice'] == name]
        summary = _summarize(slice_rows, metrics)
        slice_failures = sum(r['provider_error'] is not None for r in slice_rows)
        attempted = sum(r['provider_attempted'] for r in slice_rows)
        slices[name] = {
            'sample_size': len(slice_rows),
            'arms': summary,
            'provider_failures': slice_failures,
            'empty_candidate_queries': len(slice_rows) - attempted,
            'no_signal': _no_signal(slice_rows),
            'semantic_model_uplift': (
                _uplift_v2(summary) if slice_failures == 0 and attempted > 0 else None),
        }

    summary = _summarize(rows_out, metrics)
    attempted = sum(r['provider_attempted'] for r in rows_out)
    return {
        'schema_version': 'semantic-matched-vector-report-v2',
        'baseline_version': corpus['baseline_version'],
        'dataset_sha256': dataset_sha,
        'candidate_limit': candidate_limit,
        'limit': limit,
        'provider_kind': 'semantic-remote-gpu',
        'provider_model_id': provider.model_id,
        'provider_dimension': provider.dimension,
        'endpoint_config': endpoint_meta,
        'provider_blocker': None,
        'sample_size': len(rows_out),
        'rows': rows_out,
        'arms': summary,
        'slices': slices,
        'provider_failures': failures,
        'empty_candidate_queries': len(rows_out) - attempted,
        'no_signal': _no_signal(rows_out),
        'semantic_model_uplift': (
            _uplift_v2(summary) if failures == 0 and attempted > 0 else None),
        'user_usefulness': None,
        'relevance_definition': corpus['relevance'],
        'latency_definition': LATENCY_DEFINITION,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--study', choices=('v1', 'v1-repeat', 'v2'), default='v1')
    parser.add_argument('--candidate-limit', type=int, default=50)
    parser.add_argument('--limit', type=int, default=5)
    parser.add_argument('--runs', type=int, default=3,
                        help='Number of repeated v1 runs for --study v1-repeat')
    parser.add_argument('--output', type=str, default=None,
                        help='Write JSON report to this file path')
    args = parser.parse_args(argv)
    try:
        if args.study == 'v1':
            report = run_matched_semantic(args.candidate_limit, args.limit)
        elif args.study == 'v1-repeat':
            report = run_v1_repeat(args.runs, args.candidate_limit, args.limit)
        else:
            report = run_matched_semantic_v2(args.candidate_limit, args.limit)
    except Exception as exc:
        print(json.dumps({
            'error': f'semantic matched evaluation failed: {exc}',
            'semantic_model_uplift': None,
        }))
        return 2
    output = json.dumps(report, indent=2, sort_keys=True)
    print(output)
    if args.output:
        Path(args.output).parent.mkdir(parents=True, exist_ok=True)
        Path(args.output).write_text(output)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
