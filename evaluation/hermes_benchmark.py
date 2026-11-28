"""Paired real-Hermes CLI runner and separate, hash-bound judgment importer (#42).

No model process is launched without explicit authorization. Supplying a fake
runner only tests plumbing, never establishes real harness integration or value.
"""
import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import time
from urllib.parse import urlparse

from evaluation.measurements import bounded_int, positive_number

SAFE = re.compile(r'[A-Za-z0-9._-]{1,100}')
REPO = Path(__file__).resolve().parents[1]


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate JSON key')
        result[key] = value
    return result


def load_json(path):
    return json.loads(Path(path).read_text(), object_pairs_hook=_pairs,
                      parse_constant=lambda _: (_ for _ in ()).throw(ValueError('nonfinite JSON')))


def validate_study(study):
    fields = {'schema_version', 'study_id', 'model', 'provider', 'timeout_seconds', 'tools',
              'fixture_attestation', 'arms', 'tasks'}
    if set(study) != fields or study['schema_version'] != 'paired-hermes-study-v1':
        raise ValueError('invalid study schema')
    if not isinstance(study['study_id'], str) or not SAFE.fullmatch(study['study_id']):
        raise ValueError('invalid study id')
    for key in ('model', 'provider'):
        if not isinstance(study[key], str) or not study[key].strip() or len(study[key]) > 200:
            raise ValueError('missing model/provider')
    positive_number(study['timeout_seconds'], 'timeout_seconds')
    if study['timeout_seconds'] > 120 or study['tools'] != ['memory']:
        raise ValueError('only bounded read-only memory evaluation is supported')
    if study['fixture_attestation'] != 'synthetic-disposable-only' or set(study['arms']) != {'baseline', 'palimpsest'}:
        raise ValueError('synthetic fixture attestation and both arms required')
    for arm in study['arms'].values():
        if set(arm) != {'endpoint', 'database'}:
            raise ValueError('invalid arm fields')
        endpoint = urlparse(arm['endpoint'])
        if (endpoint.scheme != 'http' or endpoint.hostname != '127.0.0.1' or endpoint.port in {None, 15300}
                or endpoint.path != '/mcp' or endpoint.username or endpoint.password or endpoint.query or endpoint.fragment):
            raise ValueError('dedicated loopback fixture endpoint required')
        if not isinstance(arm['database'], str) or not SAFE.fullmatch(arm['database']) or not arm['database'].endswith('.sqlite3'):
            raise ValueError('database must be a fixture basename')
    if (study['arms']['baseline']['endpoint'] == study['arms']['palimpsest']['endpoint']
            or study['arms']['baseline']['database'] == study['arms']['palimpsest']['database']):
        raise ValueError('arms require separate fixture endpoints/databases')
    if not isinstance(study['tasks'], list) or not 1 <= len(study['tasks']) <= 20:
        raise ValueError('invalid task count')
    seen = set()
    for task in study['tasks']:
        if set(task) != {'id', 'prompt', 'kind'} or not isinstance(task['id'], str) or not SAFE.fullmatch(task['id']) or task['id'] in seen:
            raise ValueError('invalid/duplicate task')
        seen.add(task['id'])
        if (task['kind'] not in {'recall', 'stale_conflict', 'privacy', 'task'}
                or not isinstance(task['prompt'], str) or not task['prompt'].strip() or len(task['prompt'].encode()) > 16000):
            raise ValueError('invalid task prompt/kind')
    return study


def _no_symlink(path):
    path = Path(os.path.abspath(path))
    if any(p.is_symlink() for p in (path, *path.parents)):
        raise ValueError('symlink paths forbidden')
    return path


def _usage(path, study):
    raw = load_json(_no_symlink(path))
    if (raw.get('model') != study['model'] or raw.get('provider') != study['provider']
            or raw.get('completed') is not True or raw.get('failed') is not False):
        raise ValueError('usage controls/status mismatch')
    for key in ('input_tokens', 'output_tokens', 'total_tokens', 'api_calls'):
        bounded_int(raw.get(key), 0, 10**9, key)
    if raw['total_tokens'] < raw['input_tokens'] + raw['output_tokens']:
        raise ValueError('inconsistent usage')
    return {k: raw[k] for k in ('input_tokens', 'output_tokens', 'total_tokens', 'api_calls')}


def run_pair(study, fixture_root, hermes, *, authorize_model_calls=False, runner=subprocess.run):
    validate_study(study)
    root = _no_symlink(fixture_root)
    # Managed entrypoints commonly live below /bin or venv symlinks. Resolve
    # and pin the executable, while all writable artifact paths reject links.
    executable = Path(hermes).resolve()
    blockers = []
    if not authorize_model_calls:
        blockers.append('model calls not authorized')
    if not executable.is_file() or not os.access(executable, os.X_OK):
        blockers.append('Hermes executable unavailable')
    databases = {}
    for arm, config in study['arms'].items():
        path = _no_symlink(root / config['database'])
        if not path.is_file():
            blockers.append('synthetic fixture databases unavailable')
        else:
            databases[arm] = hashlib.sha256(path.read_bytes()).hexdigest()
    report = {'schema_version': 'paired-hermes-report-v1', 'study_id': study['study_id'],
              'study_sha256': hashlib.sha256(json.dumps(study, sort_keys=True).encode()).hexdigest(),
              'requested_controls': {k: study[k] for k in ('model', 'provider', 'tools', 'timeout_seconds')},
              'tool_surface_verified': False,
              'fixture_sha256': databases, 'completed': 0, 'observations': [], 'task_scores': None,
              'status': 'blocked', 'blockers': blockers,
              'runtime_gaps': ['prefetch receipt does not prove delivery into model context',
                               'effective runtime tool schema has no captured attestation',
                               'no content-free context-delivery hook in current adapter',
                               'total input tokens are not memory-only context cost',
                               'fixture endpoint-to-database binding requires parent attestation',
                               'wall timeout is enforced; no per-run dollar/token hard cap'],
              'user_usefulness': None, 'uplift_claim': False}
    if blockers:
        return report
    output = root / 'paired-run'
    output.mkdir(mode=0o700)  # Exclusive; never overwrite a prior study or resume a live profile.
    adapter = (REPO / 'adapters' / 'hermes.py').read_bytes()
    report['adapter_sha256'] = hashlib.sha256(adapter).hexdigest()
    report['hermes_sha256'] = hashlib.sha256(executable.read_bytes()).hexdigest()
    for index, task in enumerate(study['tasks']):
        # Counterbalance arm order, while each task/arm gets a fresh empty home.
        order = ('baseline', 'palimpsest') if index % 2 == 0 else ('palimpsest', 'baseline')
        for arm in order:
            sandbox = output / f'{task["id"]}-{arm}'
            sandbox.mkdir(mode=0o700)
            home = sandbox / 'hermes-home'; home.mkdir(mode=0o700)
            auth_home = sandbox / 'home'; auth_home.mkdir(mode=0o700)
            plugin = home / 'plugins' / 'palimpsest'; plugin.mkdir(parents=True)
            (plugin / '__init__.py').write_bytes(adapter)
            config = {'model': {'default': study['model'], 'provider': study['provider']},
                      'memory': {'provider': 'palimpsest', 'memory_enabled': False, 'user_profile_enabled': False},
                      'compression': {'enabled': False}, 'fallback_model': None}
            (home / 'config.yaml').write_text(json.dumps(config))  # JSON is a YAML subset.
            env = {k: v for k, v in os.environ.items()
                   if not k.startswith(('PALIMPSEST_', 'REMOTE_GPU_', 'LANGFUSE_', 'HERMES_'))
                   and k not in {'HOME', 'PYTHONPATH'}}
            env.update(HOME=str(auth_home), HERMES_HOME=str(home),
                       PALIMPSEST_EMBEDDING_ENABLED='0', PALIMPSEST_LANGFUSE_ENABLED='0')
            # Hermes profiles.get_active_profile_name() calls an isolated,
            # non-profile HERMES_HOME "custom"; provider initialization must match.
            values = {'HERMES_HOME': str(home), 'AGENT_IDENTITY': 'custom', 'NAMESPACE': 'paired-evaluation-v1',
                      'WORKSPACE': 'paired-fixture', 'BASE_URL': study['arms'][arm]['endpoint'],
                      'DATABASE': str(root / study['arms'][arm]['database']),
                      'MODE': 'baseline' if arm == 'baseline' else 'canary', 'READ_ONLY': '1'}
            env.update({'PALIMPSEST_EVAL_' + k: v for k, v in values.items()})
            usage_path = sandbox / 'usage.json'
            command = [str(executable), '--model', study['model'], '--provider', study['provider'],
                       '-t', 'memory', '-z', task['prompt'], '--usage-file', str(usage_path)]
            observation = {'task_id': task['id'], 'kind': task['kind'], 'arm': arm,
                           'status': 'failed', 'context_delivery': None, 'input_tokens': None,
                           'latency_ms': None, 'output_sha256': None}
            start = time.perf_counter()
            try:
                result = runner(command, timeout=study['timeout_seconds'], cwd=str(sandbox), env=env,
                                text=True, capture_output=True, check=False)
                observation['latency_ms'] = (time.perf_counter() - start) * 1000
                if result.returncode != 0:
                    raise ValueError('Hermes returned failure')
                usage = _usage(usage_path, study)
                if not result.stdout.strip():
                    raise ValueError('empty output')
                observation.update(usage, status='completed',
                                   output_sha256=hashlib.sha256(result.stdout.encode()).hexdigest())
                report['completed'] += 1
            except Exception as exc:
                observation['error_type'] = type(exc).__name__
                observation['latency_ms'] = (time.perf_counter() - start) * 1000
            report['observations'].append(observation)
    report['status'] = 'runtime-observed-unscored' if report['completed'] == len(study['tasks']) * 2 else 'incomplete'
    with (output / 'report.json').open('x') as stream:
        json.dump(report, stream, indent=2, sort_keys=True)
        stream.write('\n')
    return report


def score_pairs(observations, grades):
    """Import actual reviewed judgments, never derive correctness from retrieval."""
    observed = {}
    for row in observations:
        key = (row['task_id'], row['arm'])
        if key in observed or row['arm'] not in {'baseline', 'palimpsest'}:
            raise ValueError('invalid/duplicate observation')
        observed[key] = row
    judged = {}
    required = {'task_id', 'arm', 'output_sha256', 'task_success', 'unsupported_claims', 'stale_conflict_safe', 'source'}
    for grade in grades:
        if set(grade) != required:
            raise ValueError('invalid judgment fields')
        key = (grade['task_id'], grade['arm'])
        if key in judged or key not in observed:
            raise ValueError('duplicate/unmatched judgment')
        row = observed[key]
        if (row['status'] != 'completed' or grade['output_sha256'] != row['output_sha256']
                or not isinstance(grade['output_sha256'], str) or not re.fullmatch('[0-9a-f]{64}', grade['output_sha256'])):
            raise ValueError('judgment must bind a completed output hash')
        for field in ('task_success', 'stale_conflict_safe'):
            if grade[field] is not None and type(grade[field]) is not bool:
                raise ValueError('judgment must be boolean or unknown')
        if grade['unsupported_claims'] is not None:
            bounded_int(grade['unsupported_claims'], 0, 10000, 'unsupported_claims')
        if not isinstance(grade['source'], str) or not grade['source'].strip():
            raise ValueError('judgment evidence required')
        judged[key] = grade
    result = {'schema_version': 'paired-hermes-scores-v1', 'user_usefulness': None, 'uplift_claim': False,
              'uncertainty': '95% distribution-free Hoeffding interval for independent paired bounded units; no causal claim'}
    tasks = {key[0] for key in observed}
    for axis in ('task_success', 'stale_conflict_safe', 'unsupported_claims'):
        pairs = [(judged[(task, 'baseline')][axis], judged[(task, 'palimpsest')][axis]) for task in sorted(tasks)
                 if all((task, arm) in judged and judged[(task, arm)][axis] is not None for arm in ('baseline', 'palimpsest'))]
        n = len(pairs)
        delta = sum(float(b) - float(a) for a, b in pairs) / n if n else None
        bound = 10000 if axis == 'unsupported_claims' else 1
        epsilon = bound * math.sqrt(2 * math.log(40) / n) if n else None
        result[axis] = {'paired_n': n, 'eligible_pairs': len(tasks), 'missing_pairs': len(tasks) - n,
                        'baseline_mean': sum(a for a, b in pairs) / n if n else None,
                        'palimpsest_mean': sum(b for a, b in pairs) / n if n else None,
                        'mean_difference': delta,
                        'ci95': [max(-bound, delta - epsilon), min(bound, delta + epsilon)] if n else None}
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--study', type=Path)
    parser.add_argument('--fixture-root', type=Path)
    parser.add_argument('--hermes')
    parser.add_argument('--authorize-model-calls', action='store_true')
    parser.add_argument('--observations', type=Path)
    parser.add_argument('--judgments', type=Path)
    args = parser.parse_args(argv)
    try:
        if args.observations and args.judgments and not args.authorize_model_calls:
            report = score_pairs(load_json(args.observations)['observations'], load_json(args.judgments))
        elif args.study and args.fixture_root and args.hermes:
            report = run_pair(load_json(args.study), args.fixture_root, args.hermes,
                              authorize_model_calls=args.authorize_model_calls)
        else:
            raise ValueError('provide study/fixture-root/hermes or observations/judgments')
    except Exception:
        print(json.dumps({'status': 'blocked', 'error': 'invalid or unavailable paired benchmark inputs'}))
        return 2
    print(json.dumps(report, indent=2, sort_keys=True))
    return 2 if report.get('status') in {'blocked', 'incomplete'} else 0


if __name__ == '__main__':
    raise SystemExit(main())
