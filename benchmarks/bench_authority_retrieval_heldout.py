"""Run held-out retrieval on the existing disposable OpenSearch 3.9.0 node.

Run from the repo: python -m benchmarks.bench_authority_retrieval_heldout --live
Uses the same fixed loopback endpoint, index settings and ownership checks as v1.
Default scoring compares SQLite with OpenSearch after refresh; it does not
demonstrate stale delivery.
Use --stale-probe to measure real search/readback divergence separately.
Use --fixture and --fixture-sha256 together to score an independently frozen set.
Reports identify HEAD and the tracked worktree delta (not untracked files).
"""
import argparse
import hashlib
import json
import os
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from benchmarks import bench_authority_retrieval as bench
from palimpsest.sqlite_authority_import import _refresh

FIXTURE = bench.FIXTURE.with_name('authority_retrieval_cases_heldout_v1.json')
K = 5
REPEATS = 2
OPENSEARCH_VERSION = '3.9.0'


def classify_candidate_source(query):
    """Identify the shipped _search_chunk candidate query family."""
    if not isinstance(query, dict):
        return None
    if 'knn' in query:
        return 'vector'
    if 'match' in query or 'match_phrase' in query:
        return 'lexical'
    if 'terms' in query and 'entity_keys' in query['terms']:
        return 'entity'
    for value in query.values():
        if isinstance(value, dict):
            found = classify_candidate_source(value)
            if found:
                return found
        elif isinstance(value, list):
            for item in value:
                found = classify_candidate_source(item)
                if found:
                    return found
    return None


def with_candidate_sources(store, enabled):
    """Test-only source ablation at the existing _hits candidate seam."""
    original = store._hits
    contributions = {'lexical': 0, 'vector': 0, 'entity': 0}

    def instrumented(query, size, **kwargs):
        source = classify_candidate_source(query)
        if source in contributions:
            if source not in enabled:
                return {}
            hits = original(query, size, **kwargs)
            contributions[source] += len(hits)
            return hits
        return original(query, size, **kwargs)

    store._hits = instrumented
    return original, contributions


def verify_stale_delivery(store, fixture):
    """Exercise the labelled cases on a fresh, disposable index only."""
    request = store.backend._request
    documents = fixture['documents']
    cases = {case['id']: case for case in fixture['cases']}
    old, new = fixture['correction']
    withdrawn = fixture['withdrawal']
    seeded = {key: store.remember(documents[key], bench.SOURCE) for key in fixture['seed']}
    targets = [seeded[key]['id'] for key in (old, withdrawn)]
    snapshots = store._recall_docs(targets)

    def require(condition, message):
        if not condition:
            raise RuntimeError(message)

    def version(doc):
        return doc['_seq_no'], doc['_primary_term']

    require(request('PUT', '/_settings', {'index': {'refresh_interval': '-1'}})
            .get('acknowledged') is True, 'could not disable automatic refresh')
    _refresh(store)

    def unrefreshed_write(method, path, body=None, **kwargs):
        route = urlsplit(path)
        if method == 'PUT' and route.path.startswith('/_doc/'):
            require(route.path.removeprefix('/_doc/') in targets
                    and parse_qs(route.query).get('refresh') == ['wait_for'],
                    'unexpected document write in stale probe')
            path = path.replace('refresh=wait_for', 'refresh=false', 1)
        return request(method, path, body, **kwargs)

    # Preserve the actual correction/forget CAS and payloads; change only refresh timing.
    with patch.object(store.backend, '_request', side_effect=unrefreshed_write):
        corrected = store.correct(targets[0], documents[new], bench.SOURCE, seeded[old]['revision'])
        forgotten = store.forget(targets[1], seeded[withdrawn]['revision'])
    current = store._recall_docs(targets)
    for before, after, result, state in zip(snapshots, current, (corrected, forgotten),
                                             ('active', 'forgotten'), strict=True):
        require(after.get('found') is True and after['_seq_no'] > before['_seq_no']
                and after['_source']['revision'] == result['revision']
                and after['_source']['state'] == state, 'unexpected realtime mutation readback')
    require(current[0]['_source']['content'] == documents[new]
            and 'content' not in current[1]['_source'], 'unexpected current payloads')

    evidence = {}
    for case_id, position in (('old-setpoint-retired', 0), ('diameter-retired', 1),
                              ('replacement-live', 0)):
        target = targets[position]
        delivered, readbacks = [], []

        def observe(method, path, body=None, *, target=target, delivered=delivered, readbacks=readbacks, **kwargs):
            response = request(method, path, body, **kwargs)
            route = urlsplit(path)
            if method == 'POST' and route.path == '/_search':
                delivered.extend(version(hit) for hit in response['hits']['hits']
                                 if hit['_id'] == target)
            if method == 'POST' and route.path == '/_mget':
                require(parse_qs(route.query).get('realtime') == ['true'], 'non-realtime readback')
                readbacks.extend(doc for doc in response['docs'] if doc['_id'] == target)
            return response

        with patch.object(store.backend, '_request', side_effect=observe):
            rows = store.search(cases[case_id]['query'], limit=K)
        require(set(delivered) == {version(snapshots[position])},
                f'{case_id}: expected real delivery of the pre-write hit version')
        require(readbacks == [current[position]], f'{case_id}: expected current realtime readback')
        require(not rows, f'{case_id}: expected abstention during refresh lag')
        evidence[case_id] = {'search_hit_version': delivered[0],
                             'readback_version': version(readbacks[0]),
                             'readback_state': readbacks[0]['_source']['state'], 'returned_ids': []}

    _refresh(store)
    rows = store.search(cases['replacement-live']['query'], limit=K)
    require([(row['id'], row['revision'], row['content']) for row in rows]
            == [(targets[0], corrected['revision'], documents[new])],
            'refreshed replacement positive control failed')
    return {'cases': evidence, 'refreshed_replacement_id': targets[0]}


def _tracked_source():
    def git(*args):
        return subprocess.check_output(['git', *args], cwd=bench.ROOT)

    revision = git('rev-parse', 'HEAD').decode('ascii').strip()
    delta = git('diff', '--binary', '--full-index', '--no-color', '--no-ext-diff',
                '--no-textconv', '--no-renames', '--src-prefix=a/', '--dst-prefix=b/', revision, '--')
    return {
        'head': revision,
        'tracked_patch_sha256': hashlib.sha256(delta).hexdigest() if delta else None,
    }


def run_source_ablations(fixture, by_content):
    """Run diagnostic source masks; no production ranking or admission changes."""
    modes = {
        'fused': {'lexical', 'vector', 'entity'},
        'lexical_only': {'lexical'},
        'vector_only': {'vector'},
        'entity_only': {'entity'},
        'leave_lexical_out': {'vector', 'entity'},
        'leave_vector_out': {'lexical', 'entity'},
        'leave_entity_out': {'lexical', 'vector'},
    }
    reports = {}
    for name, enabled in modes.items():
        with bench.disposable_authority(expected_version=OPENSEARCH_VERSION) as (store, identity):
            original, contributions = with_candidate_sources(store, enabled)
            try:
                result = bench.evaluate_common(store, fixture, by_content, K, REPEATS, authority=True)
            finally:
                store._hits = original
            reports[name] = {
                'enabled_candidate_sources': sorted(enabled),
                'candidate_contributions': contributions,
                'metrics': result['metrics'],
                'latency_ms': result['latency_ms'],
                'cases_with_repeat_rank_changes': result['cases_with_repeat_rank_changes'],
                'cluster_uuid': identity['cluster_uuid'],
            }
    reports['bsc_only'] = {
        'status': 'not_independently_selectable',
        'evidence': 'OpenSearch _search_chunk first forms the lexical/vector/entity candidate union; score_candidates computes bsc_similarity only on those rows, with no independent BSC candidate query.',
    }
    return reports


def run_live(*, stale_probe=False, source_ablations=False, fixture_path: Path | None = None, fixture_sha256: str | None = None):
    if 'PALIMPSEST_AUDIT_SIGNING_KEY' in os.environ:
        raise RuntimeError('refusing to use an operator audit signing key; run with a clean environment')
    if stale_probe and source_ablations:
        raise ValueError('stale probe and source ablations are separate runs')
    if stale_probe and (fixture_path is not None or fixture_sha256 is not None):
        raise ValueError('custom fixtures are unavailable for the stale probe')
    if (fixture_path is None) != (fixture_sha256 is None):
        raise ValueError('custom fixtures require both --fixture and --fixture-sha256')
    path = FIXTURE if fixture_path is None else fixture_path
    frozen = path.read_bytes()
    digest = hashlib.sha256(frozen).hexdigest()
    if fixture_sha256 is not None and fixture_sha256 != digest:
        raise ValueError('fixture SHA-256 mismatch')
    fixture = json.loads(frozen)
    by_content = {content: key for key, content in fixture['documents'].items()}
    source = _tracked_source()
    with bench.disposable_authority(expected_version=OPENSEARCH_VERSION) as (store, identity):
        if stale_probe:
            evidence = {'stale_probe': verify_stale_delivery(store, fixture)}
            authority_result = {}
        else:
            evidence = {}
            authority_result = {'common': bench.evaluate_common(store, fixture, by_content, K, REPEATS,
                                                                 authority=True)}
    report = {
        'fixture': {'file': path.name, 'version': fixture['version'], 'sha256': digest},
        'base_revision': source['head'],
        'source': source,

        'authority': {'status': 'live', **identity, 'index_cleanup_verified': True, **authority_result},
        'stale_candidate_delivery_verified': stale_probe,
        **evidence,
    }
    if not stale_probe:
        with tempfile.TemporaryDirectory(prefix='.heldout-live-', dir=bench.ROOT) as tmp:
            sqlite_store = bench.sqlite_store(Path(tmp) / 'heldout.sqlite3', 'heldout')
            sqlite = bench.evaluate_common(sqlite_store, fixture, by_content, K, REPEATS)
        report['sqlite'] = {'common': sqlite}
        report['configuration'] = {'k': K, 'repeats': REPEATS, 'sqlite': 'Store.search_hybrid',
                                   'authority': 'OpenSearchAuthority.search'}
        report['method'] = 'First ranking per case is scored; all rankings and search-call timings are retained.'
        if source_ablations:
            report['source_ablations'] = run_source_ablations(fixture, by_content)
    if _tracked_source() != source:
        raise RuntimeError('tracked benchmark source changed during measurement')
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--live', action='store_true', required=True,
                        help=f'opt in to {bench.CLUSTER} at {bench.ENDPOINT}')
    parser.add_argument('--stale-probe', action='store_true',
                        help='run the isolated refresh-lag acceptance probe instead of scoring')
    parser.add_argument('--source-ablations', action='store_true',
                        help='run test-only lexical/vector/entity candidate-source masks on the same frozen fixture')
    parser.add_argument('--fixture', type=Path, help='independently frozen scoring fixture in the bundled format')
    parser.add_argument('--fixture-sha256', help='expected lowercase SHA-256 of the exact fixture bytes')
    args = parser.parse_args()
    try:
        report = run_live(stale_probe=args.stale_probe, source_ablations=args.source_ablations,
                          fixture_path=args.fixture, fixture_sha256=args.fixture_sha256)
    except ValueError as exc:
        parser.error(str(exc))
    print(json.dumps(report, indent=2))


if __name__ == '__main__':
    main()
