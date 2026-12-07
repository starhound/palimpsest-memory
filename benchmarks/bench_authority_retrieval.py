#!/usr/bin/env python3
"""Run frozen synthetic retrieval cases offline, or add --live for native authority.

Run from the repository with `python -m benchmarks.bench_authority_retrieval`.
No credentials, remote endpoints, model APIs, or retrieval tuning are used.
"""
import argparse
import hashlib
import json
import math
import os
import re
import statistics
import tempfile
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from palimpsest.embedding_provider import EmbeddingBatch
from palimpsest.native_search_backends import NativeOpenSearchVectorStore
from palimpsest.opensearch_authority import OpenSearchAuthority
from palimpsest.store import Store

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = Path(__file__).with_name('authority_retrieval_cases_v1.json')
CLUSTER = 'palimpsest-authority-contract-test'
ENDPOINT = 'http://127.0.0.1:19273'
PREFIX = 'palimpsest-retrieval-eval-'
NAMESPACE = 'retrieval-eval'
SOURCE = 'synthetic:retrieval-eval'


class TokenHashEmbedder:
    """Unsigned bag of casefolded token counts; no access to labels or case IDs."""

    model_id = 'synthetic-sha256-token-count-v1'
    dimension = 256

    def embed(self, texts):
        vectors = []
        for text in texts:
            values = [0.0] * self.dimension
            for token in re.findall(r'[a-z0-9]+', text.casefold()):
                values[1 + int.from_bytes(hashlib.sha256(token.encode()).digest()[:4], 'big')
                       % (self.dimension - 1)] += 1
            if not any(values):
                values[0] = 1.0
            norm = math.sqrt(sum(value * value for value in values))
            vectors.append(tuple(value / norm for value in values))
        return EmbeddingBatch(self.model_id, self.dimension, tuple(vectors), provider='local-token-hash')


def score(rows, k):
    samples = {key: [] for key in (
        'recall_at_k', 'top1', 'no_answer_abstention', 'stale_negative_abstention', 'stale_leak_at_k')}
    for row in rows:
        ranked = row['ranked'][:k]
        relevant, forbidden = set(row['relevant']), set(row['forbidden'])
        if relevant:
            samples['recall_at_k'].append(len(relevant.intersection(ranked)) / len(relevant))
            samples['top1'].append(bool(ranked) and ranked[0] in relevant)
        if row['kind'] in ('no_answer', 'stale_negative'):
            samples[row['kind'] + '_abstention'].append(not ranked)
        if forbidden:
            samples['stale_leak_at_k'].append(bool(forbidden.intersection(ranked)))
    return {key: {'value': statistics.fmean(values) if values else None, 'cases': len(values)}
            for key, values in samples.items()}


def measure(search, cases, by_content, k, repeats):
    output = []
    for case in cases:
        timings, rankings = [], []
        for _ in range(repeats):
            start = time.perf_counter_ns()
            hits = search(case['query'], limit=k)
            timings.append((time.perf_counter_ns() - start) / 1_000_000)
            if len(hits) > k:
                raise RuntimeError('retriever exceeded its result budget')
            # Authority reuses a record ID on correction; score the returned revision text.
            rankings.append([by_content[hit['content']] for hit in hits])
        output.append({**case, 'ranked': rankings[0], 'rankings': rankings, 'latency_ms': timings})
    return output


def summarize(rows, k):
    samples = sorted(timing for row in rows for timing in row['latency_ms'])
    return {'metrics': score(rows, k), 'latency_ms': {
        'samples': len(samples), 'p50': round(statistics.median(samples), 3),
        'p95': round(samples[math.ceil(len(samples) * 0.95) - 1], 3), 'max': round(samples[-1], 3),
    }, 'cases_with_repeat_rank_changes': sum(any(r != row['ranked'] for r in row['rankings']) for row in rows),
        'cases': rows}


def verify_cluster(backend):
    root = backend._request('GET', '/', root=True)
    cluster_id = root.get('cluster_uuid', '')
    if (root.get('cluster_name') != CLUSTER or root.get('version', {}).get('distribution') != 'opensearch'
            or not isinstance(cluster_id, str) or not re.fullmatch(r'[\w-]+', cluster_id, re.ASCII)
            or cluster_id == '_na_'):
        raise RuntimeError('not the disposable native OpenSearch cluster')
    return root


def is_missing(response, index):
    return (response.get('status') == 404 and response.get('error', {}).get('index') == index
            and response['error'].get('type') == 'index_not_found_exception')


def owned_index_uuid(response, index, meta):
    entry = response.get(index, {})
    index_id = entry.get('settings', {}).get('index', {}).get('uuid')
    if (set(response) != {index} or entry.get('aliases') != {} or entry.get('mappings', {}).get('_meta') != meta
            or not isinstance(index_id, str) or not index_id or index_id == '_na_'):
        raise RuntimeError(f'could not prove index ownership: {index}')
    return index_id


def cleanup_index(backend, cluster_uuid, meta, index_uuid):
    if not re.fullmatch(PREFIX + r'[0-9a-f]{32}', backend.index):
        raise RuntimeError('refusing cleanup for non-benchmark index')
    if verify_cluster(backend)['cluster_uuid'] != cluster_uuid:
        raise RuntimeError('disposable cluster identity changed; cleanup refused')
    current = backend._request('GET', '', allow_not_found=True)
    if is_missing(current, backend.index):
        return
    observed = owned_index_uuid(current, backend.index, meta)
    if index_uuid is not None and observed != index_uuid:
        raise RuntimeError(f'index ownership changed; cleanup refused: {backend.index}')
    result = backend._request('DELETE', '')
    if result.get('acknowledged') is not True or not is_missing(
            backend._request('GET', '', allow_not_found=True), backend.index):
        raise RuntimeError(f'index cleanup not verified: {backend.index}')


@contextmanager
def disposable_authority(*, expected_version=None):
    index = PREFIX + uuid.uuid4().hex
    embedder = TokenHashEmbedder()
    backend = NativeOpenSearchVectorStore(ENDPOINT, index, embedder.dimension, auth_mode='none')
    # The native client's default transport already disables proxies and redirects.
    root = verify_cluster(backend)
    if expected_version is not None and root['version']['number'] != expected_version:
        raise RuntimeError(f'expected disposable OpenSearch {expected_version}')
    if not is_missing(backend._request('GET', '', allow_not_found=True), index):
        raise RuntimeError(f'expected unused index: {index}')
    authority = OpenSearchAuthority(backend, embedder, NAMESPACE, index)
    mapping = authority._mapping()
    meta = mapping['_meta']
    index_uuid = None
    try:
        # Explicit zero replicas for the single node. No shared templates or settings.
        created = backend._request('PUT', '', {'settings': {'index': {
            'number_of_replicas': 0, 'knn': True, 'knn.derived_source.enabled': False,
        }}, 'mappings': mapping})
        if created.get('acknowledged') is not True or created.get('index') != index:
            raise RuntimeError(f'index creation not acknowledged: {index}')
        index_uuid = owned_index_uuid(backend._request('GET', ''), index, meta)
        authority.initialize()
        identity = {'endpoint': ENDPOINT, 'cluster': CLUSTER, 'cluster_uuid': root['cluster_uuid'],
                    'version': root['version']['number'], 'index': index, 'index_uuid': index_uuid,
                    'embedding_model': embedder.model_id, 'embedding_dimension': embedder.dimension}
        if expected_version is not None:
            identity['build_hash'] = root['version']['build_hash']
        yield authority, identity
    finally:
        cleanup_index(backend, root['cluster_uuid'], meta, index_uuid)


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def sqlite_store(path, workspace):
    return Store(path, namespace=NAMESPACE, workspace=workspace, service_mode_path=path.with_suffix('.mode.json'))


def remember_sqlite(store, content):
    row = store.remember(content, SOURCE)
    repaired = store.provenance_repair(row['id'], source_ref=SOURCE, source_hash=digest(content), user_confirmed=True)
    if not repaired['repair_applied'] or not repaired['eligible']:
        raise RuntimeError('SQLite fixture provenance was not verified')
    return row


def evaluate_common(store, fixture, by_content, k, repeats, authority=False):
    documents = fixture['documents']
    search = store.search if authority else store.search_hybrid
    seeded = {key: (store.remember(documents[key], SOURCE) if authority
                    else remember_sqlite(store, documents[key])) for key in fixture['seed']}
    before = measure(search, [c for c in fixture['cases'] if c['phase'] == 'before'], by_content, k, repeats)
    old, new = fixture['correction']
    original = seeded[old]
    withdrawn = seeded[fixture['withdrawal']]
    if authority:
        store.correct(original['id'], documents[new], SOURCE, expected_revision=original['revision'])
        store.forget(withdrawn['id'], expected_revision=withdrawn['revision'])
    else:
        store.correct(original['id'], documents[new], SOURCE)
        store.forget(withdrawn['id'])
    after_cases = [{**case, 'forbidden': sorted(set(case['forbidden']) | set(fixture['after_forbidden']))}
                   for case in fixture['cases'] if case['phase'] == 'after']
    after = measure(search, after_cases, by_content, k, repeats)
    return summarize(before + after, k)


def evaluate_source_drift(store, fixture, by_content, k, repeats):
    drift = fixture['source_drift']
    original = fixture['documents'][drift['document']]
    row = remember_sqlite(store, original)
    checked = store.stale_revalidate(row['id'], source_ref=SOURCE, source_hash=digest(original))
    before = measure(store.search_hybrid, [c for c in fixture['cases'] if c['phase'] == 'source_before'],
                     by_content, k, repeats)
    changed = store.stale_revalidate(row['id'], source_ref=SOURCE, source_hash=digest(drift['changed_source']))
    after = measure(store.search_hybrid, [c for c in fixture['cases'] if c['phase'] == 'source_after'],
                    by_content, k, repeats)
    return {**summarize(before + after, k), 'events': [checked['outcome'], changed['outcome']]}


def run(*, live, k, repeats):
    if not 1 <= k <= 20 or not 1 <= repeats <= 30:
        raise ValueError('k must be 1-20 and repeats 1-30')
    if 'PALIMPSEST_AUDIT_SIGNING_KEY' in os.environ:
        raise RuntimeError('refusing to use an operator audit signing key; run with a clean environment')
    frozen = FIXTURE.read_bytes()
    fixture = json.loads(frozen)
    by_content = {content: key for key, content in fixture['documents'].items()}
    with tempfile.TemporaryDirectory(prefix='.retrieval-eval-', dir=ROOT) as tmp:
        path = Path(tmp)
        common = evaluate_common(sqlite_store(path / 'common.sqlite3', 'common'), fixture, by_content, k, repeats)
        drift = evaluate_source_drift(sqlite_store(path / 'source.sqlite3', 'source'), fixture, by_content, k, repeats)
    result = {
        'fixture': {'version': fixture['version'], 'sha256': hashlib.sha256(frozen).hexdigest()},
        'configuration': {'k': k, 'repeats': repeats, 'sqlite': 'Store.search_hybrid',
                          'authority': 'OpenSearchAuthority.search'},
        'method': 'First ranking per case is scored; all repeated rankings and sequential search-call '
                  'timings are retained (first calls included; setup and mutations excluded). No post-filter.',
        'sqlite': {'common': common, 'source_drift': drift}, 'authority': {'status': 'not_run'},
        'unverified': {'authority_live_source_evidence': {
            'case_ids': [c['id'] for c in fixture['cases'] if c['phase'].startswith('source_')],
            'reason': 'Ordinary authority search was not exercised with source-hash revalidation or optional '
                      'evidence tools; record corrections/withdrawals do not establish that gate.',
        }},
    }
    if live:
        with disposable_authority() as (store, identity):
            common = evaluate_common(store, fixture, by_content, k, repeats, authority=True)
        result['authority'] = {'status': 'live', **identity, 'index_cleanup_verified': True, 'common': common}
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--live', action='store_true', help=f'opt in to {CLUSTER} at {ENDPOINT}')
    parser.add_argument('--k', type=int, choices=range(1, 21), default=5)
    parser.add_argument('--repeats', type=int, choices=range(1, 31), default=5)
    parser.add_argument('--save-report', action='store_true', help='also save JSON inside evaluation/reports')
    args = parser.parse_args()
    report = run(live=args.live, k=args.k, repeats=args.repeats)
    text = json.dumps(report, indent=2)
    if args.save_report:
        folder = ROOT / 'evaluation' / 'reports'
        if not folder.resolve().is_relative_to(ROOT):
            raise RuntimeError('report directory must remain inside the repository')
        folder.mkdir(exist_ok=True)
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=folder, prefix='authority-retrieval-',
                                         suffix='.json', delete=False) as handle:
            handle.write(text + '\n')
        print(handle.name)
    else:
        print(text)


if __name__ == '__main__':
    main()
