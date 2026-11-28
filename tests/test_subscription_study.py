"""Offline contracts for the explicitly authorized subscription-only study."""
import json
from contextlib import ExitStack
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from evaluation.subscription_study import FACTS, TASKS, grade, register, run, seed
from evaluation.offline import isolated_environment
from palimpsest.identity import Identity
from palimpsest.service import Service
from palimpsest.store import Store


class SubscriptionStudyTests(unittest.TestCase):
    def test_actual_hooks_missed_context_followup_suppression_and_tool_filter(self):
        from tests.test_hermes_runtime_hooks import Context
        with tempfile.TemporaryDirectory() as directory, isolated_environment(), ExitStack() as resources:
            root = Path(directory)
            seed(root)
            for enabled in (False, True):
                home = root / str(enabled)
                home.mkdir()
                (home / 'study-controls.json').write_text(json.dumps({
                    'database': str(root / 'memory.sqlite3'), 'query': 'Seere transfer', 'limit': 1,
                    'prompt': 'dispatch-probe', 'followup': enabled}))
                ctx = Context()
                ctx.register_tool = lambda **kwargs: None
                with patch.dict('os.environ', {'HERMES_HOME': str(home)}):
                    resources.callback(register(ctx))
                ctx.invoke('pre_llm_call', session_id='session', turn_id='turn',
                           user_message='dispatch-probe', conversation_history=[])
                messages = [{'role': 'user', 'content': 'dispatch-probe'}]
                for index in range(3):
                    request = {'messages': messages, 'tools': [
                        {'type': 'function', 'function': {'name': name}}
                        for name in ('inspect_dependency', 'memory', 'session_search')]}
                    for result in ctx.middleware('llm_request', request=request, session_id='session', turn_id='turn'):
                        if result:
                            request = result['request']
                    sent = []
                    callback = ctx._middleware['llm_execution'][0]
                    callback(request=request, next_call=lambda value: sent.append(value),
                             session_id='session', turn_id='turn', api_request_id=str(index))
                    self.assertEqual(len(sent[0]['tools']), 1)
                    if index == 0:
                        messages = messages + [{'role': 'tool', 'content': '{"dependency":"carrier-policy"}'}]
                receipts = [json.loads(line) for line in (home / 'handoff.jsonl').read_text().splitlines()]
                deliveries = [r['delivery'] for r in receipts]
                self.assertEqual(deliveries[0]['included_count'], 1)
                self.assertEqual(deliveries[-1]['followup_count'], int(enabled))
                if enabled:
                    self.assertGreater(deliveries[-1]['included_count'], deliveries[0]['included_count'])
                    self.assertGreater(deliveries[-1]['byte_estimate'], deliveries[0]['byte_estimate'])
                    self.assertEqual(deliveries[-1]['included_count'], deliveries[1]['included_count'])
                else:
                    self.assertEqual(deliveries[-1]['included_count'], 1)

    def test_authorization_precedes_any_artifact_or_model(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / 'private'
            with self.assertRaises(ValueError):
                run(root, Path(directory) / 'public.json', '/missing/hermes')
            self.assertFalse(root.exists())

    def test_closed_choice_rubric_is_not_prose_or_human_judgment(self):
        task = TASKS[0]
        self.assertTrue(grade(json.dumps({'decision': task['answer']}), task)['task_success'])
        for answer in ('', 'VERIFYING', '{"decision":"VERIFYING","claim":"invented"}', '{"decision":"OTHER"}'):
            row = grade(answer, task)
            self.assertFalse(row['task_success'])
            self.assertIsNone(row['unsupported_claims'])
        wrong = grade('{"decision":"IMPORTED"}', task)
        self.assertEqual(wrong['unsupported_claims'], 1)
        unknown = grade('{"decision":"UNKNOWN"}', task)
        self.assertFalse(unknown['task_success'])
        self.assertEqual(unknown['unsupported_claims'], 0)

    def test_fixture_current_positive_stale_conflict_and_scope_denial(self):
        with tempfile.TemporaryDirectory() as directory, isolated_environment(), ExitStack() as resources:
            root = Path(directory)
            seed(root)
            for arm in ('empty', 'memory'):
                service = Service(Store(root / (arm + '.sqlite3'), namespace='subscription-study', workspace='fixture',
                                        initialize=False, read_only=True,
                                        freshness_policy={'version': 'study-no-age-v1', 'rules': []}), require_principal=True)
                actor = Identity('study-reader', 'study', 'fixture')
                rows = service.dispatch('search_hybrid', {'query': TASKS[0]['query'], 'limit': 5, 'prefetch': True}, principal=actor)['results']
                self.assertEqual(bool(rows), arm == 'memory')
                for query in ('Seere obsolete owner', 'Seere disputed timeout'):
                    self.assertEqual(service.dispatch('search_hybrid', {'query': query, 'limit': 5, 'prefetch': True}, principal=actor)['results'], [])
                denied = Identity('study-reader', 'study', 'other-workspace')
                self.assertEqual(service.dispatch('search_hybrid', {'query': TASKS[0]['query']}, principal=denied)['results'], [])
            self.assertEqual(len(FACTS), 5)


if __name__ == '__main__':
    unittest.main()
