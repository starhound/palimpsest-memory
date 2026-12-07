"""Run held-out retrieval on the existing disposable OpenSearch 3.9.0 node.

Run from the repo: python -m benchmarks.bench_authority_retrieval_heldout --live
Uses the same fixed loopback endpoint, index settings and ownership checks as v1.
Ordinary live writes wait for refresh; this run does not demonstrate stale candidate delivery.
"""
import argparse
import hashlib
import json
import os
import subprocess

from benchmarks import bench_authority_retrieval as bench

FIXTURE = bench.FIXTURE.with_name('authority_retrieval_cases_heldout_v1.json')
K = 5
REPEATS = 2
OPENSEARCH_VERSION = '3.9.0'


def run_live():
    if 'PALIMPSEST_AUDIT_SIGNING_KEY' in os.environ:
        raise RuntimeError('refusing to use an operator audit signing key; run with a clean environment')
    frozen = FIXTURE.read_bytes()
    fixture = json.loads(frozen)
    by_content = {content: key for key, content in fixture['documents'].items()}
    revision = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=bench.ROOT, text=True).strip()
    with bench.disposable_authority(expected_version=OPENSEARCH_VERSION) as (store, identity):
        common = bench.evaluate_common(store, fixture, by_content, K, REPEATS, authority=True)
    return {
        'fixture': {'file': FIXTURE.name, 'version': fixture['version'],
                    'sha256': hashlib.sha256(frozen).hexdigest()},
        'base_revision': revision,
        'configuration': {'k': K, 'repeats': REPEATS, 'authority': 'OpenSearchAuthority.search'},
        'method': 'First ranking per case is scored; all rankings and search-call timings are retained.',
        'authority': {'status': 'live', **identity, 'index_cleanup_verified': True, 'common': common},
        'stale_candidate_delivery_verified': False,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--live', action='store_true', required=True,
                        help=f'opt in to {bench.CLUSTER} at {bench.ENDPOINT}')
    parser.parse_args()
    print(json.dumps(run_live(), indent=2))


if __name__ == '__main__':
    main()
