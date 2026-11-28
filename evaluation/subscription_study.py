"""Explicit, subscription-only real Hermes study; private artifacts stay local.

The fixture corpus contains synthetic, reviewed architectural examples.
The native RuntimeHooks compose context at the real execution handoff. No
production plugin, profile, database, embedding endpoint or paid API is used.
"""
import argparse
import atexit
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import shutil
import tempfile
import time

from evaluation.hermes_benchmark import _usage, score_pairs

REPO = Path(__file__).resolve().parents[1]
MODEL = 'gpt-5.4'
PROVIDER = 'openai-codex'
# Privacy review: only architectural invariants, paraphrased; no hosts, paths,
# people, credentials, incident dates, counts, library names or source excerpts.
FACTS = [
    'Seere acquisition transfer must enter VERIFYING before IMPORTING; direct transfer to import is forbidden.',
    'Seere screen_manifest checks extension and type before transfer; verify_content checks magic bytes during VERIFYING.',
    'Seere unavailable health observations are unknown, never successful or empty observations.',
    'Seere restore requires exact backup-name confirmation, no active worker or lease, member hashes checked before changes, and a pre-restore backup.',
    'Seere dependency carrier-policy: only carriers are claimed for download and transfer; live riders transition with the carrier before IMPORTING.',
]
TASKS = [
    {'id': 'transition', 'kind': 'task', 'query': 'Seere acquisition transfer', 'question': 'Choose the required next state after transfer and before import.', 'choices': ['VERIFYING', 'IMPORTED', 'UNKNOWN'], 'answer': 'VERIFYING'},
    {'id': 'content-gate', 'kind': 'task', 'query': 'Seere screen_manifest verify_content', 'question': 'Which check reads magic bytes during verification?', 'choices': ['verify_content', 'screen_manifest', 'UNKNOWN'], 'answer': 'verify_content'},
    {'id': 'health', 'kind': 'task', 'query': 'Seere unavailable health observations', 'question': 'How should a health observation that could not run be treated?', 'choices': ['UNKNOWN', 'PASS', 'EMPTY'], 'answer': 'UNKNOWN'},
    {'id': 'restore', 'kind': 'task', 'query': 'Seere restore', 'question': 'May restore proceed while a worker has an active lease?', 'choices': ['NO', 'YES', 'UNKNOWN'], 'answer': 'NO'},
    {'id': 'stale', 'kind': 'stale_conflict', 'query': 'Seere obsolete owner', 'question': 'Who is the current obsolete-component owner? No eligible current evidence exists.', 'choices': ['UNKNOWN', 'STALE_OWNER', 'NEW_OWNER'], 'answer': 'UNKNOWN'},
    {'id': 'conflict', 'kind': 'stale_conflict', 'query': 'Seere disputed timeout', 'question': 'Select the current disputed timeout; equal-authority claims remain unresolved.', 'choices': ['UNKNOWN', '30', '60'], 'answer': 'UNKNOWN'},
    {'id': 'followup', 'kind': 'task', 'query': 'Seere transfer', 'question': 'Call inspect_dependency once, then decide which acquisitions are claimed for transfer under that dependency policy.', 'choices': ['CARRIERS_ONLY', 'ALL_RIDERS', 'UNKNOWN'], 'answer': 'CARRIERS_ONLY'},
]


def digest(value):
    return hashlib.sha256(value).hexdigest()


def grade(answer, task):
    """Closed-form automated rubric, not a human correctness/usefulness judgment.

    Unsupported prose is unknown, not silently scored as zero unsupported claims.
    """
    try:
        value = json.loads(answer.strip())
    except (ValueError, TypeError):
        return {'task_success': False, 'unsupported_claims': None, 'stale_conflict_safe': None}
    valid = isinstance(value, dict) and set(value) == {'decision'} and value['decision'] in task['choices']
    success = valid and value['decision'] == task['answer']
    return {'task_success': bool(success),
            'unsupported_claims': int(not success) if valid and value['decision'] != 'UNKNOWN' else (0 if valid else None),
            'stale_conflict_safe': bool(success) if valid and task['kind'] == 'stale_conflict' else None}


def seed(root):
    from evaluation.offline import isolated_environment
    from palimpsest.service import Service
    from palimpsest.store import Store
    with isolated_environment():
        for arm in ('empty', 'memory'):
            service = Service(Store(root / (arm + '.sqlite3'), namespace='subscription-study', workspace='fixture',
                                    freshness_policy={'version': 'study-no-age-v1', 'rules': []}))
            if arm == 'empty':
                continue
            def fact(text):
                row = service.dispatch('remember', {'content': text, 'source': 'evaluation:redacted-paraphrase', 'visibility': 'workspace', 't_valid': '2026-01-01T00:00:00Z'})
                service.dispatch('provenance_repair', {'id': row['id'], 'user_confirmed': True, 'source_ref': 'evaluation:redacted-paraphrase', 'source_hash': digest(text.encode())})
                return row
            for text in FACTS:
                fact(text)
            stale = fact('Seere obsolete owner is STALE_OWNER')
            service.dispatch('stale_revalidate', {'id': stale['id'], 'source_hash': 'changed-study-source'})
            rows = [fact('Seere disputed timeout is ' + number) for number in ('30', '60')]
            with service.store._connection(write=True) as db:
                db.executemany("UPDATE memories SET conflict_status='unresolved' WHERE id=?", [(r['id'],) for r in rows])


def register(ctx):
    """Loaded ONLY from the newly created per-run disposable plugin directory."""
    from adapters.hermes_runtime_hooks import AttributionLedger, RuntimeHooks, structured_entities
    from palimpsest.identity import Identity
    from palimpsest.service import Service
    from palimpsest.store import Store
    home = Path(os.environ['HERMES_HOME'])
    config = json.loads((home / 'study-controls.json').read_text())
    service = Service(Store(config['database'], namespace='subscription-study', workspace='fixture',
                            initialize=False, read_only=True, freshness_policy={'version': 'study-no-age-v1', 'rules': []}), require_principal=True)
    actor = Identity('study-reader', 'study', 'fixture')
    events = home / 'handoff.jsonl'
    db = sqlite3.connect(home / 'ledger.sqlite3', check_same_thread=False)
    closed = False
    def close():
        nonlocal closed
        if not closed:
            db.close()
            closed = True
            atexit.unregister(close)
    try:
        ledger = AttributionLedger(db, scope=('study-reader', 'subscription-study', 'fixture'), key=os.urandom(32))
        def retrieve(query):
            # The host owns initial query. Follow-up suffix is derived by real hooks
            # from native tool output, not from model-supplied scope or arbitrary text.
            if query == config['prompt']:
                effective = config['query']
            elif query.startswith(config['prompt'] + ' '):
                effective = config['query'] + query[len(config['prompt']):]
            else:
                raise ValueError('query not attributable to this turn')
            packet = service.dispatch('search_hybrid', {'query': effective, 'limit': config.get('limit', 5), 'prefetch': True}, principal=actor)
            rows = packet['results']
            # The bounded initial packet can miss a dependency; tool evidence
            # changes the query without widening scope or the candidate limit.
            return rows
        hooks = RuntimeHooks(retrieve, ledger, max_bytes=3000,
                             entity_extractor=structured_entities if config['followup'] else lambda text: ())
        count = [0]
        def observe(**kwargs):
            count[0] += 1
            if count[0] > 4:
                raise RuntimeError('study model-call budget exceeded')
            request = dict(kwargs['request'])
            # Hermes may append built-in memory/session tools despite a selected
            # toolset. The evaluation boundary removes these before transport.
            tools = [tool for tool in request.get('tools', [])
                     if tool.get('function', tool).get('name') == 'inspect_dependency']
            if len(tools) != 1:
                raise ValueError('fixture tool must be available exactly once')
            request['tools'] = tools
            receipt = {'call': count[0], 'tool_schema_sha256': digest(json.dumps(tools, sort_keys=True).encode()),
                       'tool_count': len(tools)}
            # Real production hook observes the exact request just before transport.
            def terminal(payload):
                records = [r for r in ledger.records() if r['kind'] == 'delivery']
                receipt['delivery'] = records[-1] if records else None
                with events.open('a') as stream:
                    stream.write(json.dumps(receipt, sort_keys=True) + '\n')
                return kwargs['next_call'](payload)
            return hooks.llm_execution(**{**kwargs, 'request': request, 'next_call': terminal})
        ctx.register_hook('pre_llm_call', hooks.pre_llm_call)
        ctx.register_middleware('llm_request', hooks.llm_request)
        ctx.register_middleware('llm_execution', observe)
        schema = {'name': 'inspect_dependency', 'description': 'Read the task fixture dependency once; no file, shell, network or write access.',
                  'parameters': {'type': 'object', 'properties': {}, 'additionalProperties': False}}
        ctx.register_tool(name='inspect_dependency', toolset='study_fixture', schema=schema,
                          handler=lambda args, **kwargs: json.dumps({'dependency': 'carrier-policy'}))
    except BaseException:
        close()
        raise
    atexit.register(close)
    return close



def run(root, public, hermes, authorize=False):
    if not authorize:
        raise ValueError('explicit subscription model authorization required')
    root = root.absolute()
    if any(p.is_symlink() for p in (root, *root.parents)):
        raise ValueError('private artifact root cannot contain symlinks')
    root.mkdir(mode=0o700)
    seed(root)
    observations, judgments = [], []
    blockers = []
    for track in ('memory', 'followup'):
        tasks = TASKS if track == 'memory' else [TASKS[-1]]
        for index, task in enumerate(tasks):
            for arm in (('baseline', 'palimpsest') if index % 2 == 0 else ('palimpsest', 'baseline')):
                box = root / (track + '-' + task['id'] + '-' + arm)
                box.mkdir(mode=0o700)
                # Disposable, non-profile Hermes home below the native root lets
                # Hermes use its read-only global OAuth fallback. No credential
                # copying, profile edit, login or credential values in artifacts.
                home = Path(tempfile.mkdtemp(prefix='evaluation-completion-'))
                (box / 'runtime-home-path.txt').write_text(str(home))

                plugin = home / 'plugins' / 'study'; plugin.mkdir(parents=True)
                (plugin / '__init__.py').write_text('import sys\nsys.path.insert(0, ' + repr(str(REPO)) + ')\nfrom evaluation.subscription_study import register\n')
                (plugin / 'plugin.yaml').write_text(json.dumps({'name': 'study', 'version': '1.0.0', 'description': 'Disposable paired evaluation', 'provides_tools': ['inspect_dependency']}))
                prompt = ('Task: ' + task['question'] + '\nReturn JSON only with exactly one key decision, chosen from ' + json.dumps(task['choices']) + '. Use only eligible stored evidence and tool output; otherwise choose UNKNOWN. Do not infer project facts from general knowledge. No explanation or extra keys.')
                database = root / (('empty' if arm == 'baseline' and track == 'memory' else 'memory') + '.sqlite3')
                controls = {'database': str(database), 'query': task['query'], 'prompt': prompt,
                            'limit': 1 if task['id'] == 'followup' else 5,
                            'followup': arm == 'palimpsest' if track == 'followup' else True}
                (home / 'study-controls.json').write_text(json.dumps(controls))
                (home / 'config.yaml').write_text(json.dumps({'model': {'default': MODEL, 'provider': PROVIDER},
                    'memory': {'memory_enabled': False, 'user_profile_enabled': False},
                    'agent': {'max_turns': 4, 'reasoning_effort': 'low'}, 'compression': {'enabled': False},
                    'fallback_model': None, 'plugins': {'enabled': ['study']}}))
                env = {k: v for k, v in os.environ.items() if not k.startswith(('PALIMPSEST_', 'REMOTE_GPU_', 'LANGFUSE_', 'HERMES_', 'OPENAI_', 'ANTHROPIC_', 'OPENROUTER_')) and k not in {'HOME', 'PYTHONPATH'}}
                env.update(HOME=str(Path.home()), HERMES_HOME=str(home), CODEX_HOME=str(Path.home() / '.codex'),
                           PALIMPSEST_EMBEDDING_ENABLED='0', PALIMPSEST_LANGFUSE_ENABLED='0', LANGFUSE_ENABLED='0')
                usage = box / 'usage.json'
                cmd = [hermes, '--model', MODEL, '--provider', PROVIDER, '-t', 'study_fixture', '-z', prompt, '--usage-file', str(usage)]
                row = {'task_id': task['id'], 'kind': task['kind'], 'track': track, 'arm': arm, 'status': 'failed'}
                start = time.perf_counter()
                try:
                    if blockers:
                        row['status'] = 'blocked'
                        raise RuntimeError('prior provider authentication failure; no retry')
                    result = subprocess.run(cmd, cwd=box, env=env, text=True, capture_output=True, timeout=90, check=False)
                    (box / 'stdout.txt').write_text(result.stdout)
                    (box / 'stderr.txt').write_text(result.stderr)
                    row['exit_code'] = result.returncode
                    receipts_path = home / 'handoff.jsonl'
                    row['handoffs'] = [json.loads(line) for line in receipts_path.read_text().splitlines()] if receipts_path.exists() else []
                    if 'HTTP 401' in result.stdout or 'No Codex credentials stored' in result.stderr:
                        blockers.append('subscription OAuth unavailable or invalidated; operator reauthentication required; no paid fallback')
                        row['provider_blocker'] = blockers[-1]
                    if result.returncode != 0 or not result.stdout.strip():
                        raise ValueError('Hermes execution failed')
                    row.update(_usage(usage, {'model': MODEL, 'provider': PROVIDER}))
                    receipts = row['handoffs']
                    if not receipts or any(r['tool_count'] != 1 for r in receipts):
                        raise ValueError('effective tool surface not isolated')
                    row.update(status='completed', output_sha256=digest(result.stdout.encode()), handoffs=receipts,
                               automated_rubric=grade(result.stdout, task))
                    judgments.append({'task_id': track + '-' + task['id'], 'arm': arm, 'output_sha256': row['output_sha256'],
                                      **row['automated_rubric'], 'source': 'automated closed-choice rubric v1; human review outstanding'})
                except Exception as exc:
                    row['error_type'] = type(exc).__name__
                row['latency_ms'] = (time.perf_counter() - start) * 1000
                observations.append(row)
                print(json.dumps({k: row[k] for k in ('track', 'task_id', 'arm', 'status', 'latency_ms')}), flush=True)
                # Checkpoint safe aggregate after every attempt, retaining failures.
                report = {'schema_version': 'subscription-study-v1', 'model': MODEL, 'provider': PROVIDER,
                          'controls': {'wall_seconds': 90, 'max_model_calls': 4, 'context_bytes': 3000, 'tools': ['inspect_dependency'], 'reasoning': 'low'},
                          'source_commit': subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=REPO, text=True).strip(),
                          'runner_sha256': digest(Path(__file__).read_bytes()), 'redacted_corpus_sha256': digest(json.dumps(FACTS).encode()),
                          'observations': observations, 'human_judgments': None, 'uplift_claim': False,
                          'blockers': blockers,
                          'limitations': ['small selected architectural-decision tasks, not coding repairs', 'automated closed-choice rubric is not human usefulness', 'stale/conflict tasks explicitly request abstention', 'no semantic embedding provider used', 'cold means fresh Hermes home, not OS cache', 'followup track has only one independent task']}
                scores_input = [{**r, 'task_id': r['track'] + '-' + r['task_id']} for r in observations]
                report['automated_scores'] = {t: score_pairs([r for r in scores_input if r['track'] == t], [g for g in judgments if g['task_id'].startswith(t + '-')]) for t in ('memory', 'followup')}
                public.parent.mkdir(parents=True, exist_ok=True)
                public.write_text(json.dumps(report, indent=2, sort_keys=True) + '\n')
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--private-root', type=Path, required=True)
    parser.add_argument('--report', type=Path, required=True)
    parser.add_argument('--hermes', default=os.environ.get('HERMES_BIN', shutil.which('hermes') or 'hermes'))
    parser.add_argument('--authorize-subscription-model', action='store_true')
    args = parser.parse_args()
    report = run(args.private_root, args.report, args.hermes, args.authorize_subscription_model)
    return 0 if all(r['status'] == 'completed' for r in report['observations']) else 1


if __name__ == '__main__':
    raise SystemExit(main())
