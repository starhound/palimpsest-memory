"""Offline paired context measurement; NEVER a real model/task outcome score."""
import json
import os
from pathlib import Path
import tempfile
from unittest.mock import patch

from evaluation.offline import isolated_environment
from evaluation.subscription_study import register, seed


class Context:
    def __init__(self):
        self.hooks, self.middleware = {}, {}

    def register_hook(self, name, callback):
        self.hooks[name] = callback

    def register_middleware(self, name, callback):
        self.middleware[name] = callback

    def register_tool(self, **kwargs):
        pass  # No model/tool process: tool evidence is an explicit fixture input.


def probe():
    result = {'schema_version': 'followup-context-probe-v1',
              'execution_kind': 'offline-real-service-and-hooks-fake-model-terminal',
              'paired_n': 1, 'task_scores': None, 'human_judgments': None,
              'uplift_claim': False, 'arms': {},
              'limitations': ['one selected bounded-packet miss, not general retrieval coverage',
                              'fixture tool evidence, not a model-generated tool call',
                              'context bytes are exact hook frames, token estimates are not billed tokens',
                              'unknown original query terms can still prevent conjunctive followup support']}
    with tempfile.TemporaryDirectory(prefix='followup-probe-') as directory, isolated_environment():
        root = Path(directory)
        seed(root)
        for enabled in (False, True):
            home = root / str(enabled); home.mkdir()
            (home / 'study-controls.json').write_text(json.dumps({
                'database': str(root / 'memory.sqlite3'), 'query': 'Seere transfer',
                'limit': 1, 'prompt': 'dispatch-probe', 'followup': enabled}))
            ctx = Context()
            with patch.dict(os.environ, {'HERMES_HOME': str(home)}):
                register(ctx)
            ctx.hooks['pre_llm_call'](session_id='session', turn_id='turn',
                user_message='dispatch-probe', conversation_history=[])
            messages = [{'role': 'user', 'content': 'dispatch-probe'}]
            for index in range(3):
                request = {'messages': messages, 'tools': [{'type': 'function', 'function': {'name': 'inspect_dependency'}}]}
                updated = ctx.middleware['llm_request'](request=request, session_id='session', turn_id='turn')
                request = updated['request'] if updated else request
                ctx.middleware['llm_execution'](request=request, next_call=lambda request: None,
                    session_id='session', turn_id='turn', api_request_id=str(index))
                if index == 0:
                    messages += [{'role': 'tool', 'content': '{"dependency":"carrier-policy"}'}]
            receipts = [json.loads(line)['delivery'] for line in (home / 'handoff.jsonl').read_text().splitlines()]
            safe = [{key: row[key] for key in ('followup_count', 'included_count', 'byte_estimate', 'duplicates', 'retrieval_errors')} for row in receipts]
            assert safe[0]['included_count'] == 1
            assert safe[-1]['followup_count'] == int(enabled)
            assert safe[-1]['included_count'] == (2 if enabled else 1)
            assert safe[-1]['byte_estimate'] == safe[1]['byte_estimate']
            result['arms']['followup' if enabled else 'initial_only'] = safe
    baseline, canary = result['arms']['initial_only'], result['arms']['followup']
    result['extra_context_bytes_at_second_handoff'] = canary[1]['byte_estimate'] - baseline[1]['byte_estimate']
    return result


if __name__ == '__main__':
    print(json.dumps(probe(), indent=2, sort_keys=True))
