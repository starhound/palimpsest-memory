"""Original context gates at read-only Hermes source boundaries; no model calls."""
import ast
import copy
import json
import os
from pathlib import Path
import types
import unittest

from tests import test_hermes_runtime_hooks as runtime


class FinalContextBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(os.environ.get(
            'PALIMPSEST_HERMES_SOURCE', str(Path(__file__).resolve().parents[1] / '.ci-hermes-source')))
        if not (self.root / 'agent/conversation_loop.py').is_file():
            # The pinned Hermes source is a CI-fetched prerequisite, deliberately
            # not vendored in a public source-only snapshot. Skip explicitly
            # rather than asserting a missing private test input.
            self.skipTest(
                'pinned Hermes source (.ci-hermes-source) is not present in this '
                'source-only snapshot')
        # Reuse the existing controlled actual-source assembly harness, not its
        # tests. Its network is fake and plugin discovery is never initialized.
        self.boundary = runtime.RealHermesAssemblyTests()
        self.addCleanup(self.boundary.doCleanups)
        self.boundary.setUp()

    def test_responses_function_output_text_is_observed_at_actual_handoff(self):
        b = self.boundary
        b.start()
        for parts in (False, True):
            with self.subTest(parts=parts):
                def relocate(*, request, **kwargs):
                    result = copy.deepcopy(request)
                    frame = result['input'].pop()['content']
                    result['input'].extend([
                        {'type': 'function_call', 'call_id': 'fixture-call',
                         'name': 'fixture_search', 'arguments': '{}'},
                        {'type': 'function_call_output', 'call_id': 'fixture-call',
                         'output': [{'type': 'input_text', 'text': frame}] if parts else frame},
                    ])
                    return {'request': result}
                b.ctx._middleware['llm_request'] = [b.hooks.llm_request, relocate]
                sent = b.actual_request([{'role': 'user', 'content': 'locate project'}],
                                        key='input', request_id='output-' + str(parts))
                event = b.deliveries()[-1]
                output = sent['input'][-1]['output']
                frame = output[0]['text'] if parts else output
                self.assertEqual(event['included_count'], 1)
                self.assertTrue(event['prompt_included'])
                self.assertFalse(event['provider_only'])
                self.assertEqual(event['byte_estimate'], len(json.dumps(sent['input'][-1],
                                 ensure_ascii=True, separators=(',', ':')).encode()) + 1)
                self.assertEqual(event['boundary'], 'execution_handoff')
        self.assertEqual(b.calls, ['locate project'])

    def test_function_output_content_is_not_a_prompt_field(self):
        b = self.boundary
        b.start()
        def phantom_content(*, request, **kwargs):
            result = copy.deepcopy(request)
            frame = result['input'].pop()['content']
            result['input'].append({'type': 'function_call_output',
                                    'call_id': 'fixture-call', 'output': 'filtered',
                                    'content': frame})
            return {'request': result}
        b.ctx.register_middleware('llm_request', phantom_content)
        b.actual_request([{'role': 'user', 'content': 'locate project'}], key='input')
        event = b.deliveries()[0]
        self.assertEqual(event['included_count'], 0)
        self.assertFalse(event['prompt_included'])
        self.assertTrue(event['provider_only'])
        self.assertEqual(event['skipped_boundary'], 1)
        self.assertEqual(event['byte_estimate'], 0)

    def test_capture_sidecar_metadata_and_partial_output_are_not_inclusion(self):
        b = self.boundary
        b.start()
        history = [{'role': 'user', 'content': 'locate project'}]
        untouched = copy.deepcopy(history)
        def filter_to_bookkeeping(*, request, **kwargs):
            result = copy.deepcopy(request)
            frame = result['input'].pop()['content']
            result['input'][0]['api_content'] = frame
            result['input'][0]['output'] = frame
            result['metadata'] = {'provider_return': frame}
            result['input'].append({'type': 'function_call_output',
                                    'call_id': 'fixture-call', 'output': next(iter(b.hooks.turns[('session', 'turn')].frames.values()))[:-1]})
            return {'request': result}
        b.ctx.register_middleware('llm_request', filter_to_bookkeeping)
        b.actual_request(history, key='input')
        self.assertEqual(history, untouched)
        event = b.deliveries()[0]
        self.assertEqual(event['eligible_count'], 1)
        self.assertFalse(event['prompt_included'])
        self.assertTrue(event['provider_only'])
        self.assertTrue(event['truncated'])
        self.assertEqual(event['memory_ids'], [])

    def test_actual_capture_sync_uses_original_user_not_api_context(self):
        # Execute only the actual upstream capture selector, without constructing
        # an agent or starting MemoryManager's background worker.
        path = self.root / 'run_agent.py'
        tree = ast.parse(path.read_text())
        methods = [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)
                   and n.name == '_sync_external_memory_for_turn']
        self.assertEqual(len(methods), 1, 'capture source changed; re-review required')
        method = copy.deepcopy(methods[0])
        method.decorator_list = []
        module = ast.Module(body=[ast.ImportFrom(module='__future__',
                            names=[ast.alias(name='annotations')], level=0), method],
                            type_ignores=[])
        env = {'_summarize_user_message_for_log': lambda value, **kwargs: value,
               'is_trivial_prompt': lambda value: False}
        exec(compile(ast.fix_missing_locations(module), str(path), 'exec'), env)
        original = 'please remember my preference is fixture-only'
        history = [{'role': 'user', 'content': original,
                    'api_content': original + '\nRETRIEVED_NOT_USER_AUTHORED'}]
        synced, warmed = [], []
        manager = types.SimpleNamespace(
            sync_all=lambda *args, **kwargs: synced.append((args, kwargs)),
            queue_prefetch_all=lambda *args, **kwargs: warmed.append((args, kwargs)))
        agent = types.SimpleNamespace(_memory_manager=manager, session_id='fixture-session')
        sync = env['_sync_external_memory_for_turn']
        sync(agent, original_user_message=original, final_response='fixture assistant',
             interrupted=False, messages=history)
        self.assertEqual(synced[0][0], (original, 'fixture assistant'))
        self.assertIs(synced[0][1]['messages'], history)
        self.assertEqual(warmed[0][0], (original,))
        # The actual provider selector, unlike the prompt observer, must use
        # only explicit original user text for durable capture.
        from tests.test_hermes_provider_isolation import load_provider
        provider = load_provider().PalimpsestProvider()
        calls = []
        provider._call = lambda *args, **kwargs: calls.append((args, kwargs))
        provider.sync_turn(*synced[0][0], **synced[0][1])
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0][0], 'memory_ingest_turn')
        self.assertEqual(calls[0][0][1]['content'], original)
        self.assertFalse(calls[0][1]['retry'])
        sync(agent, original_user_message=original, final_response='partial',
             interrupted=True, messages=history)
        self.assertEqual(len(synced), 1)
        self.assertEqual(len(warmed), 1)


if __name__ == '__main__':
    unittest.main()
