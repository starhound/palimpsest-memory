"""Read-only Hermes/Palimpsest compatibility and quality probe. Never emits memory text.

Use with python -I evaluation/memory_guard.py --host-root /path/to/hermes-agent.
A missing quality sample is unknown, never a passing score. No automatic repairs.
"""
import argparse
import hashlib
import json
import math
import statistics
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any


TARGETS = {'store_ms': 250, 'search_ms': 150, 'exact': 1, 'paraphrase': .95,
           'abstain': .98, 'current': .99, 'isolation': 1, 'restart': 1, 'restore': 1}


def evaluate(samples):
    scores = {}
    if set(samples) - TARGETS.keys():
        raise ValueError('unknown metric')
    for key, goal in TARGETS.items():
        values = samples.get(key, [])
        row = scores[key] = {'n': len(values), 'pass': None, 'target': goal}
        if not values:
            continue
        if key.endswith('_ms'):
            if any(type(v) not in (int, float) or not math.isfinite(v) or v < 0 for v in values):
                raise ValueError('invalid latency')
            p95 = sorted(values)[math.ceil(.95 * len(values)) - 1]
            row.update(median=round(statistics.median(values), 2), p95=round(p95, 2))
            row['pass'] = p95 < goal
        else:
            if not all(type(v) is bool for v in values):
                raise ValueError('invalid outcome')
            ratio = sum(values) / len(values)
            row.update(rate=ratio)
            row['pass'] = ratio > goal if key == 'current' else ratio >= goal
    return scores


def receipt_version(root):
    data = json.loads((root / '.palimpsest-ownership.json').read_text())
    paths = data['files']
    required = {'__init__.py', 'authority_client.py', 'hermes_authority_store.py',
                'authority.json', 'plugin.yaml'}
    if not required.issubset(paths):
        raise RuntimeError('incomplete native provider')
    for name, digest in paths.items():
        path = root / name
        if path.is_symlink() or not path.resolve().is_relative_to(root.resolve()) or not path.is_file():
            raise RuntimeError('invalid provider path')
        if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            raise RuntimeError('provider drift')
    return data['version']


def check_isolation(provider):
    with tempfile.TemporaryDirectory() as empty:
        store = provider.create_memory_store(hermes_home=empty, memory_char_limit=100,
                                             user_char_limit=100, memory_enabled=True,
                                             user_profile_enabled=True)
        if store is not None:
            raise RuntimeError('unconfigured profile inherited an authority')


def measure(load, repetitions, *, observations=None):
    samples = {k: [] for k in ('store_ms', 'search_ms', 'exact', 'abstain')}
    for _ in range(repetitions):
        t = time.perf_counter()
        store = load()
        samples['store_ms'].append((time.perf_counter() - t) * 1000)
    client = store._authority()
    for role in (False, True):
        h = client.health(write=role)
        if h['status'] != 'ok' or h['memory_backend'] != 'opensearch' or h['authoritative'] is not True:
            raise RuntimeError('invalid authority')
    # Query only this store's own memory entries; never replay user-profile entries.
    def search(q):
        start = time.perf_counter()
        results = client.search_hybrid(q, limit=5, prefetch=True)['results']
        samples['search_ms'].append((time.perf_counter() - start) * 1000)
        if not isinstance(results, list):
            raise ValueError('invalid search response')
        return results
    for entry in store.memory_entries[:repetitions]:
        samples['exact'].append(any(row['content'] == entry for row in search(entry)))
    for _ in range(repetitions):
        samples['abstain'].append(not search(uuid.uuid4().hex))
    if observations is not None:
        observations.update(samples)
    return {'scores': evaluate(samples), 'entries': {'memory': len(store.memory_entries),
                                                    'user': len(store.user_entries)}}


def probe(args):
    sys.path.insert(0, str(args.host_root.resolve(strict=True)))
    import hermes_bootstrap  # noqa: F401
    from hermes_constants import get_hermes_home
    from hermes_cli.config import load_config_readonly
    from agent import secret_scope
    from plugins.memory import load_memory_provider, find_provider_dir
    from tools.memory_tool import load_on_disk_store
    home = get_hermes_home().resolve()
    root = home / 'plugins/palimpsest'
    config = load_config_readonly()['memory']
    if config.get('provider') != 'palimpsest' or config.get('provider_store') is not True:
        raise RuntimeError('native provider disabled')
    version = receipt_version(root)
    if args.expect_version and version != args.expect_version:
        raise RuntimeError('version mismatch')
    installed = find_provider_dir('palimpsest')
    if not installed or installed.resolve() != root.resolve():
        raise RuntimeError('provider shadowed')
    provider = load_memory_provider('palimpsest', register_skills=False)
    if not provider or not provider.is_available():
        raise RuntimeError('provider unavailable')
    def load():
        store: Any = load_on_disk_store()
        if type(store).__name__ != 'PalimpsestMemoryStore' or not store._scope_verified:
            raise RuntimeError('native memory wiring failed')
        return store
    store = load()
    if args.require_memory and not store.memory_entries:
        raise RuntimeError('empty managed store')
    for write in (False, True):
        store._authority().health(write=write)
    # Run in an empty scope with synthetic ambient values. This is an isolated probe process.
    import os
    from unittest.mock import patch
    ambient = {'PALIMPSEST_AUTHORITY_ENDPOINT':'http://127.0.0.1:15302/mcp',
               'PALIMPSEST_AUTHORITY_NAMESPACE':'synthetic', 'PALIMPSEST_AUTHORITY_WORKSPACE':'guard',
               'PALIMPSEST_READ_TOKEN':'synthetic-only', 'PALIMPSEST_WRITE_TOKEN':'synthetic-write'}
    with tempfile.TemporaryDirectory() as empty, patch.dict(os.environ, ambient):
        context = secret_scope.set_multiplex_context(True)
        token = secret_scope.set_secret_scope({}, profile_home=empty)
        try:
            check_isolation(provider)
        finally:
            secret_scope.reset_secret_scope(token)
            secret_scope.reset_multiplex_context(context)
    result: dict[str, Any] = {'ok': True, 'version': version, 'backend':'opensearch', 'isolation':True,
              'read_health':True, 'write_role_health':True,
              'capacity': {k: {'used':store._char_count(k), 'limit':store._char_limit(k)}
                           for k in ('memory', 'user')}}
    if args.samples:
        observations = {'isolation': [True]}
        result.update(measure(load, args.samples, observations=observations))
        result['scores']['isolation'] = evaluate({'isolation':[True]})['isolation']
        if args.observations:
            with args.observations.open('x') as out:
                json.dump(observations, out)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--host-root', type=Path, required=True)
    parser.add_argument('--expect-version')
    parser.add_argument('--require-memory', action='store_true')
    parser.add_argument('--samples', type=int, default=0)
    parser.add_argument('--observations', type=Path, help='Create a new file with only latencies and booleans')
    parser.add_argument('--enforce-measured', action='store_true')
    args = parser.parse_args()
    if not 0 <= args.samples <= 100 or ((args.enforce_measured or args.observations) and not args.samples):
        parser.error('choose 1–100 samples for measured gates')
    try:
        result = probe(args)
    except Exception as exc:
        print(json.dumps({'ok': False, 'failure_type':type(exc).__name__}))
        return 1
    failed = args.enforce_measured and any(v['pass'] is False for v in result['scores'].values())
    if failed:
        result['ok'] = False
    print(json.dumps(result, sort_keys=True))
    return 2 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
