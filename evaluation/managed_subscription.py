"""Managed-profile paired real-Hermes fixture study, with no credential handling.

Repository, service, and runtime-hook code runs in the project checkout. An
external broker runs the supported CLI and returns hash-bound session metadata.
Evidence is deterministic fixture playback, NOT a claim that the cloud profile
has the production automatic RuntimeHooks plugin installed.
"""
import argparse
from contextlib import ExitStack
import hashlib
import json
import re
import os
from pathlib import Path
import subprocess
from unittest.mock import patch

from evaluation.followup_probe import Context
from evaluation.hermes_benchmark import score_pairs
from evaluation.offline import isolated_environment
from evaluation.subscription_study import FACTS, TASKS, grade, register, seed

MODEL = 'gpt-6.1-sol'
PROVIDER = 'openai-codex'
REPO = Path(__file__).resolve().parents[1]


def digest(value):
    return hashlib.sha256(value).hexdigest()


def fixture_packets(root, task, database, followup):
    """Compose exact production-hook frames once; replay never performs a search."""
    home = root
    home.mkdir(mode=0o700)
    (home / 'study-controls.json').write_text(json.dumps({
        'database': str(database), 'query': task['query'], 'prompt': 'managed-study-turn',
        'limit': 1 if task['id'] == 'followup' else 5, 'followup': followup}))
    ctx = Context()
    with patch.dict(os.environ, {'HERMES_HOME': str(home)}), isolated_environment(), ExitStack() as resources:
        resources.callback(register(ctx))
        ctx.hooks['pre_llm_call'](session_id='session', turn_id='turn',
            user_message='managed-study-turn', conversation_history=[])
        messages = [{'role': 'user', 'content': 'managed-study-turn'}]
        packets = []
        for index in range(3):
            request = {'messages': messages, 'tools': [{'type': 'function', 'function': {'name': 'inspect_dependency'}}]}
            update = ctx.middleware['llm_request'](request=request, session_id='session', turn_id='turn')
            request = update['request'] if update else request
            sent = []
            ctx.middleware['llm_execution'](request=request, next_call=sent.append,
                session_id='session', turn_id='turn', api_request_id=str(index))
            # Only the bounded added context, never the rubric/expected answer.
            added = [m for m in sent[0]['messages'] if m not in messages]
            packets.append({'eligible_context': added})
            if index == 0:
                messages += [{'role': 'tool', 'content': '{"dependency":"carrier-policy"}'}]
        receipts = [json.loads(line)['delivery'] for line in (home / 'handoff.jsonl').read_text().splitlines()]
    assert receipts[-1]['followup_count'] == receipts[1]['followup_count']
    assert receipts[-1]['byte_estimate'] == receipts[1]['byte_estimate']
    return {'initial': packets[0], 'dependency': {'dependency': 'carrier-policy', **packets[1]}}, receipts


def prepare(root):
    root = root.absolute()
    if any(p.is_symlink() for p in (root, *root.parents)):
        raise ValueError('symlink root forbidden')
    root.mkdir(mode=0o700)
    seed(root)
    runs = []
    for track in ('memory', 'followup'):
        tasks = TASKS if track == 'memory' else [TASKS[-1]]
        for index, task in enumerate(tasks):
            for arm in (('baseline', 'palimpsest') if index % 2 == 0 else ('palimpsest', 'baseline')):
                label = f'r{len(runs):02d}'
                database = root / (('empty' if arm == 'baseline' and track == 'memory' else 'memory') + '.sqlite3')
                packets, receipts = fixture_packets(root / label, task, database,
                    arm == 'palimpsest' if track == 'followup' else True)
                (root / label / 'packets.json').write_text(json.dumps(packets))
                runs.append({'run_id': label, 'task_id': task['id'], 'kind': task['kind'],
                    'track': track, 'arm': arm, 'question': task['question'], 'choices': task['choices'],
                    'phases': ['initial', 'dependency'] if task['id'] == 'followup' else ['initial'],
                    'receipts': receipts,
                    'context_bytes': {phase: len(json.dumps(packet, sort_keys=True).encode()) for phase, packet in packets.items()}})
    manifest = {'schema_version': 'managed-subscription-manifest-v1', 'model': MODEL, 'provider': PROVIDER,
        'runs': runs, 'controls': {'profile': 'swarm-eval', 'reasoning': 'low', 'max_turns': 4,
            'wall_seconds': 90, 'toolsets': ['terminal'], 'context_frame_bytes': 3000},
        'source_commit': subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=REPO, text=True).strip(),
        'runner_sha256': digest(Path(__file__).read_bytes()),
        'redacted_corpus_sha256': digest(json.dumps(FACTS).encode()),
        'integration': 'real Hermes CLI terminal tool; precomposed real Service/RuntimeHooks fixture frames; not native cloud plugin'}
    (root / 'manifest.json').write_text(json.dumps(manifest, indent=2))
    return manifest


def evidence(root, run_id, phase):
    # This is the only repo operation the model is authorized to execute.
    manifest = json.loads((root / 'manifest.json').read_text())
    run = next((r for r in manifest['runs'] if r['run_id'] == run_id), None)
    if run is None or phase not in run['phases']:
        raise ValueError('unknown run/phase')
    return json.loads((root / run_id / 'packets.json').read_text())[phase]


def validate_observation(row, run, model=MODEL):
    required = {'run_id', 'status', 'session_id', 'model', 'billing_provider', 'billing_mode',
                'final_text', 'input_tokens', 'output_tokens', 'total_tokens', 'api_calls',
                'latency_ms', 'tool_names', 'tool_schema_sha256', 'tool_results', 'commands', 'error'}
    if set(row) != required or row['run_id'] != run['run_id']:
        raise ValueError('invalid observation schema')
    if row['status'] != 'completed':
        return False
    if row['model'] != model or row['billing_provider'] != PROVIDER:
        raise ValueError('route mismatch, including fallback')
    if row['billing_mode'] != 'subscription_included':
        raise ValueError('subscription billing not verified')
    if not isinstance(row['session_id'], str) or not row['session_id']:
        raise ValueError('session receipt missing')
    for key in ('input_tokens', 'output_tokens', 'total_tokens', 'api_calls', 'tool_results'):
        if type(row[key]) is not int or row[key] < 0:
            raise ValueError('invalid usage counter')
    if row['total_tokens'] < row['input_tokens'] + row['output_tokens']:
        raise ValueError('inconsistent usage')
    expected = run['commands']
    if row['commands'] != expected or row['tool_results'] != len(expected):
        raise ValueError('tool execution departed from the authorized fixture protocol')
    if not isinstance(row['tool_schema_sha256'], str) or not re.fullmatch('[0-9a-f]{64}', row['tool_schema_sha256']):
        raise ValueError('tool schema receipt missing')
    return True


def summarize(manifest, observations):
    runs = {r['run_id']: r for r in manifest['runs']}
    if len(observations) != len(runs) or {r['run_id'] for r in observations} != set(runs):
        raise ValueError('missing or duplicate planned observation')
    rows, judgments = [], []
    for observation in observations:
        run = runs[observation['run_id']]
        row = {k: observation[k] for k in observation if k not in {'final_text', 'commands'}}
        row.update({k: run[k] for k in ('track', 'task_id', 'kind', 'arm', 'context_bytes', 'receipts')})
        valid = validate_observation(observation, run, manifest['model'])
        if valid:
            row['output_sha256'] = digest(observation['final_text'].encode())
            task = next(t for t in TASKS if t['id'] == run['task_id'])
            rubric = grade(observation['final_text'], task)
            row['automated_rubric'] = rubric
            judgments.append({'task_id': run['track'] + '-' + run['task_id'], 'arm': run['arm'],
                'output_sha256': row['output_sha256'], **rubric,
                'source': 'automated closed-choice rubric v1; not human judgment'})
        rows.append(row)
    completed = [r for r in rows if r['status'] == 'completed']
    signatures = {(tuple(r['tool_names']), r['tool_schema_sha256']) for r in completed}
    if len(signatures) > 1:
        raise ValueError('effective tool surfaces differ')
    scores_input = [{**r, 'task_id': r['track'] + '-' + r['task_id']} for r in rows]
    scores = {track: score_pairs([r for r in scores_input if r['track'] == track],
        [g for g in judgments if g['task_id'].startswith(track + '-')]) for track in ('memory', 'followup')}
    return {'schema_version': 'managed-subscription-study-v1',
        'manifest': {k: v for k, v in manifest.items() if k != 'runs'}, 'observations': rows,
        'completed': len(completed), 'planned': len(runs), 'automated_scores': scores,
        'human_judgments': None, 'uplift_claim': False,
        'limitations': ['small selected closed-choice architectural tasks, not coding repairs or human usefulness',
            'stale/conflict tasks explicitly cue abstention', 'one independent followup task',
            'effective tool schemas resolved from each exact session content-addressed runtime receipt; not an independent network capture',
            'fixture context precomposed by the harness then delivered by real terminal tool, not automatic cloud profile hook installation',
            'terminal tool provides broader capabilities; protocol checked against actual session calls, not an OS security sandbox',
            'wall timeout bounds client; no gateway run_budget override supported by this CLI',
            'cold means fresh session/cwd, not OS caches; no semantic embeddings or production data used']}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('operation', choices=['prepare', 'evidence', 'summarize'])
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--run')
    parser.add_argument('--phase', choices=['initial', 'dependency'])
    parser.add_argument('--input', type=Path)
    parser.add_argument('--report', type=Path)
    args = parser.parse_args()
    if args.operation == 'prepare':
        result = prepare(args.root)
    elif args.operation == 'evidence':
        result = evidence(args.root, args.run, args.phase)
    else:
        value = json.loads(args.input.read_text())
        result = summarize(value['manifest'], value['observations'])
        args.report.write_text(json.dumps(result, indent=2, sort_keys=True) + '\n')
    print(json.dumps(result, sort_keys=True))


if __name__ == '__main__':
    main()
