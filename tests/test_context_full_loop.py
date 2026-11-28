"""Pinned, offline composition gate: real manager/dispatch, source-boundary loop.

No agent construction, installed plugin discovery, profile writes or inference.
"""
import ast
import copy
import hashlib
import importlib.util
import json
import logging
import os
from pathlib import Path
import sqlite3
import socket
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

from adapters.hermes_runtime_hooks import AttributionLedger, RuntimeHooks, install_hooks, provider_retriever


SOURCE_COMMIT = 'eb8421ba9864cd58b0cf246cdffc6d45f6949372'
QUERY = 'please remember locate project fixture preference'
SOURCE_HASHES = {
    'hermes_cli/plugins.py': 'cd4ebf5dc0755f081ce07c219e7dfaa0f087e54600088958fee115e1812334c3',
    'hermes_cli/lifecycle.py': 'e820ed8114d7062d53223113cc053c737d4ced6b624ce1fbe88f79ad8b2a26bd',
    'hermes_cli/middleware.py': 'cae867efa6a5b3c80675f9d7571fb56cea7519a44364bfc9c938c3e5c6f4d5f6',
    'agent/turn_context.py': '19ba07467306333211fe68ca2359ed5eca5643e30a9e7e584570688f9106b3b8',
    'agent/conversation_loop.py': '96cd97d247e3ad0b8e266293bf77ad313eeb3aaf7afadd6ade4dae7d2022e859',
    'run_agent.py': '9a758644a9641a77f4cea41c1e0720ec76bb9ce7dace5c2adc467736a8bb3a6b',
    'agent/memory_manager.py': '99be35bdb240393ec52f56e204465622e877ecce24deb450b0cbcf0ef7c87ce7',
}


class FullLoopContextTests(unittest.TestCase):
    def setUp(self):
        root = Path(os.environ.get('PALIMPSEST_HERMES_SOURCE', str(Path(__file__).resolve().parents[1] / '.ci-hermes-source')))
        if not all((root / name).is_file() for name in SOURCE_HASHES):
            # The pinned Hermes source is a CI-fetched prerequisite, deliberately
            # not vendored in a public source-only snapshot. Skip the actual-source
            # loop explicitly rather than erroring on a missing file.
            self.skipTest(
                'pinned Hermes source (.ci-hermes-source, commit %s) is not present '
                'in this source-only snapshot' % SOURCE_COMMIT)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.sources = {}
        for name, digest in SOURCE_HASHES.items():
            data = (root / name).read_bytes()  # Required, not a silently skipped gate.
            self.assertEqual(hashlib.sha256(data).hexdigest(), digest, name + ': re-review source drift')
            target = self.root / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            self.sources[name] = ast.parse(data)
        modules = patch.dict(sys.modules)
        modules.start()
        self.addCleanup(modules.stop)
        network = patch.object(socket.socket, 'connect', side_effect=AssertionError('offline fixture forbids network'))
        network.start()
        self.addCleanup(network.stop)
        # Only host/config/telemetry/tool-registry dependencies are isolated.
        # PluginManager, PluginContext, lifecycle and middleware are full copies.
        def module(name, **values):
            obj = types.ModuleType(name)
            obj.__dict__.update(values)
            sys.modules[name] = obj
            return obj
        module('hermes_cli', __path__=[str(self.root / 'hermes_cli')])
        module('hermes_constants', get_hermes_home=lambda: self.root)
        module('utils', env_var_enabled=lambda name: False, fast_safe_load=lambda *a, **k: {})
        module('hermes_cli.config', cfg_get=lambda *a, **k: None)
        module('hermes_cli.observability', observe_lifecycle=lambda *a, **k: None,
               handles_hook=lambda *a: False)
        module('tools', __path__=[])
        module('tools.registry', registry=types.SimpleNamespace(register_plugin_override_policy=lambda *a: None))
        for name in ('middleware', 'plugins', 'lifecycle'):
            full = 'hermes_cli.' + name
            spec = importlib.util.spec_from_file_location(full, self.root / 'hermes_cli' / (name + '.py'))
            obj = importlib.util.module_from_spec(spec)
            sys.modules[full] = obj
            spec.loader.exec_module(obj)
            setattr(sys.modules['hermes_cli'], name, obj)
            setattr(self, name, obj)
        self.manager = self.plugins.PluginManager()
        self.plugins._plugin_manager = self.manager
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.now = [1000.0]
        self.ledger = AttributionLedger(self.db, scope=('fixture-reader', 'fixture', 'w'),
                                        key=b'f' * 32, ttl_seconds=60, clock=lambda: self.now[0])
        self.calls, self.order = [], []
        self.network_count = 0
        self.hooks = RuntimeHooks(self.retrieve, self.ledger)
        self.rewrite_mode = 'keep'
        self.item_type = 'function_call'
        def rewrite(*, request, next_call, **kwargs):
            self.order.append('rewriter')
            result = copy.deepcopy(request)
            if self.rewrite_mode != 'keep':
                key = 'input' if 'input' in result else 'messages'
                frame = result[key].pop()['content']
                if self.rewrite_mode == 'phantom':
                    result[key].append({'type': self.item_type, 'name': 'fixture',
                                        'call_id': 'fixture-call', 'arguments': '{}', 'content': frame})
                result['metadata'] = {'not_prompt': frame}
            return next_call(result)
        # Real directory loader invokes register(ctx); no discovery scans at all.
        bridge = module('context_fixture_bridge', hooks=self.hooks, rewrite=rewrite,
                        install_hooks=install_hooks)
        plugin_dir = self.root / 'fixture_plugin'
        plugin_dir.mkdir()
        (plugin_dir / '__init__.py').write_text(
            'from context_fixture_bridge import hooks, rewrite, observer, install_hooks\n'
            'def register(ctx):\n'
            '    ctx.register_middleware("llm_execution", rewrite)\n'
            '    hooks.llm_execution = observer\n'
            '    install_hooks(ctx, hooks, enabled=True)\n')
        # Preserve the bound implementation before assigning the observed wrapper.
        execution = self.hooks.llm_execution
        def observer(**kwargs):
            self.order.append('observer')
            return execution(**kwargs)
        bridge.observer = observer
        manifest = self.plugins.PluginManifest(name='context-fixture', source='bundled', path=str(plugin_dir))
        self.manager._load_plugin(manifest)
        loaded = self.manager._plugins['context-fixture']
        self.assertTrue(loaded.enabled, loaded.error)
        self.assertEqual(loaded.middleware_registered, ['llm_execution', 'llm_request'])
        self.assertEqual(self.manager._middleware['llm_execution'], [rewrite, observer])
        self.assertFalse(self.manager._discovered)
        tree = self.sources['agent/conversation_loop.py']
        candidates = [n for n in ast.walk(tree) if isinstance(n, ast.Try) and n.body
                      and isinstance(n.body[0], ast.Expr) and isinstance(n.body[0].value, ast.Call)
                      and isinstance(n.body[0].value.func, ast.Attribute)
                      and n.body[0].value.func.attr == '_reset_stream_delivery_tracking']
        self.assertEqual(len(candidates), 1)
        body = candidates[0].body
        end = next(i for i, n in enumerate(body) if isinstance(n, ast.Try) and 'pre_api_request' in ast.unparse(n))
        self.assembly = self.compile(body[:end + 1], 'agent/conversation_loop.py')
        calls = [n for n in ast.walk(tree) if isinstance(n, ast.Assign)
                 and isinstance(n.value, ast.Call) and isinstance(n.value.func, ast.Name)
                 and n.value.func.id == 'run_llm_execution_middleware']
        self.assertEqual(len(calls), 1)
        self.execution = self.compile(calls, 'agent/conversation_loop.py')
        loops = [n for n in ast.walk(tree) if isinstance(n, ast.For)
                 and n.body and isinstance(n.body[0], ast.Assign)
                 and ast.unparse(n.body[0]) == 'api_msg = msg.copy()']
        self.assertEqual(len(loops), 1)
        self.message_copy = self.compile(loops, 'agent/conversation_loop.py')
        compose = next(n for n in ast.walk(self.sources['agent/turn_context.py'])
                       if isinstance(n, ast.FunctionDef) and n.name == 'compose_user_api_content')
        future = ast.ImportFrom(module='__future__', names=[ast.alias(name='annotations')], level=0)
        functions = {}
        exec(self.compile([future, compose], 'agent/turn_context.py'), functions)
        self.compose = functions['compose_user_api_content']
        self.history = [{'role': 'user', 'content': QUERY}]

    def compile(self, nodes, name):
        return compile(ast.fix_missing_locations(ast.Module(body=copy.deepcopy(nodes), type_ignores=[])),
                       str(self.root / name), 'exec')

    def retrieve(self, query):
        self.calls.append(query)
        return [{'id': 'fixture-memory', 'content': 'synthetic private query-bound context'}]

    def start(self):
        tree = self.sources['agent/turn_context.py']
        # Execute the actual lifecycle invocation, with trusted host turn IDs.
        calls = [n for n in ast.walk(tree) if isinstance(n, ast.Assign)
                 and any(isinstance(t, ast.Name) and t.id == '_pre_results' for t in n.targets)]
        self.assertEqual(len(calls), 1)
        env = dict(_invoke_hook=self.lifecycle.invoke_hook, agent=types.SimpleNamespace(
            session_id='session', model='fake', platform='test'), effective_task_id='task',
            turn_id='turn', original_user_message=QUERY, messages=self.history,
            conversation_history=[])
        exec(self.compile(calls, 'agent/turn_context.py'), env)
        self.assertEqual(env['_pre_results'], [])  # No parallel pre_llm context injection.

    def actual_request(self, messages=None, **kwargs):
        before = copy.deepcopy(messages if messages is not None else self.history)
        key = kwargs.pop('key', 'messages')
        request_id = kwargs.pop('request_id', 'actual-request')
        self.assertEqual(kwargs, {})
        agent = types.SimpleNamespace(
            tools=[], _force_ascii_payload=False, api_mode='chat_completions',
            _is_user_initiated_turn=False, session_id='session', platform='test',
            model='fake', provider='fake', base_url='https://invalid.test', max_tokens=100,
            _reset_stream_delivery_tracking=lambda: None,
            _reapply_reasoning_echo_for_provider=lambda x: None,
            _is_copilot_url=lambda: False,
            _build_api_kwargs=lambda msgs, **kw: {key: copy.deepcopy(msgs)},
            _api_request_payload_for_hook=lambda value: {'body': copy.deepcopy(value)},
            _copy_reasoning_content_for_api=lambda msg, api_msg: None,
            _should_sanitize_tool_calls=lambda: False,
        )
        sent = []
        def terminal(request):
            self.order.append('fake-network-terminal')
            self.assertEqual(len(self.deliveries()), self.network_count + 1)
            self.network_count += 1
            sent.append(copy.deepcopy(request))
            return 'synthetic response'
        env = dict(agent=agent, api_messages=copy.deepcopy(before), tools_for_api=[],
                   system_message=None, _moa_prepared_request=None, messages=before,
                   original_user_message=QUERY, effective_task_id='task', turn_id='turn',
                   api_request_id=request_id, api_call_count=1, retry_count=0,
                   approx_tokens=0, total_chars=0, api_start_time=0,
                   _perform_api_call=terminal,
                   current_turn_user_idx=0, _ext_prefetch_cache='', _plugin_user_context='',
                   compose_user_api_content=self.compose,
                   _redecorate_prompt_cache_for_provider=lambda a, m, **kw: (m, None, []),
                   run_llm_execution_middleware=self.middleware.run_llm_execution_middleware)
        env['api_messages'] = []
        exec(self.message_copy, env)
        exec(self.assembly, env)
        exec(self.execution, env)
        self.assertEqual(env['response'], 'synthetic response')
        self.assertEqual(len(sent), 1)
        self.assertEqual(before, messages if messages is not None else self.history)
        self.assertEqual(self.order[-3:], ['rewriter', 'observer', 'fake-network-terminal'])
        self.assertEqual(env['_llm_middleware_trace'], [{'source': 'plugin'}])
        prompt_parts = [QUERY] if self.rewrite_mode == 'phantom' else [
            message['content'] for message in sent[0][key]]
        self.assertEqual(self.deliveries()[-1]['prompt_hash'], self.ledger.digest('prompt', prompt_parts))
        return sent[0]

    def deliveries(self):
        return [r for r in self.ledger.records() if r['kind'] == 'delivery']

    def test_real_manager_turn_followup_drop_capture_and_idle_purge(self):
        from palimpsest.identity import Identity
        from palimpsest.service import Service
        from palimpsest.store import Store
        from tests.test_hermes_provider_isolation import load_provider
        store = Store(self.root / 'synthetic.sqlite3', namespace='fixture', workspace='w',
                      freshness_policy={'version': 'fixture', 'rules': []})
        service = Service(store, require_principal=True)
        principal = Identity('fixture-reader', 'test', 'w')
        fact = store.remember(QUERY + ' Cedar synthetic authorized context', 'fixture', t_valid='2000-01-01T00:00:00Z')
        secret = store.remember(QUERY + ' Cedar PRIVATE_SENTINEL', 'fixture', t_valid='2000-01-01T00:00:00Z')
        for row in (fact, secret):
            store.provenance_repair(row['id'], user_confirmed=True, source_ref='synthetic fixture evidence')
        with store._connection(write=True) as db:
            db.execute("UPDATE memories SET visibility='private',owner_agent='other',owner_deployment='test' WHERE id=?", (secret['id'],))
        provider = load_provider().PalimpsestProvider()
        captured = []
        def transport(name, args, **kwargs):
            if name == 'memory_search_hybrid':
                self.calls.append(args['query'])
                return service.dispatch('search_hybrid', args, principal=principal)
            self.assertEqual(name, 'memory_ingest_turn')
            captured.append((copy.deepcopy(args), kwargs))
            return {}
        provider._call = transport
        self.hooks.retrieve = provider_retriever(provider)
        self.history[0]['api_content'] = 'RETRIEVED_NOT_USER_AUTHORED'
        # The host lifecycle passes original_user_message; use it as recorded above.
        self.start()
        first = self.actual_request(request_id='first')
        self.assertIn('Cedar synthetic authorized context', json.dumps(first))
        self.assertNotIn('PRIVATE_SENTINEL', json.dumps(first))
        self.assertNotIn('api_content', first['messages'][0])
        self.assertEqual(first['messages'][0]['content'], 'RETRIEVED_NOT_USER_AUTHORED')
        self.assertEqual(self.deliveries()[-1]['included_count'], 1)
        new_fact = store.remember(QUERY + ' Cedar newly discovered synthetic dependency',
                                 'fixture', t_valid='2000-01-01T00:00:00Z')
        history = self.history + [{'role': 'tool', 'content': '{"dependency":"Cedar"}'}]
        store.provenance_repair(new_fact['id'], user_confirmed=True, source_ref='synthetic fixture evidence')
        followup = self.actual_request(history, request_id='followup')
        self.assertIn('newly discovered synthetic dependency', json.dumps(followup))
        self.actual_request(history + [{'role': 'tool', 'content': '{"entity":"third-component"}'}], request_id='repeated')
        self.assertEqual(self.calls, [QUERY, QUERY + ' Cedar'])
        self.assertEqual(self.deliveries()[-1]['followup_count'], 1)
        self.assertEqual(self.deliveries()[-1]['included_count'], 2)
        self.assertLessEqual(self.deliveries()[-1]['byte_estimate'], self.hooks.max_bytes)
        self.assertEqual(self.deliveries()[-1]['memory_ids'], sorted(
            self.ledger.digest('memory', row['id']) for row in (fact, new_fact)))
        self.rewrite_mode = 'drop'
        self.actual_request(history, request_id='dropped')
        event = self.deliveries()[-1]
        self.assertTrue(event['provider_only'])
        self.assertEqual(event['included_count'], 0)
        self.assertEqual(event['skipped_boundary'], 2)
        self.assertEqual([r['included_count'] for r in self.deliveries()], [1, 2, 2, 0])
        self.assertEqual(self.network_count, 4)
        self.capture(provider, captured)
        raw = json.dumps(list(self.db.execute('SELECT * FROM runtime_hook_records')))
        for forbidden in ('locate project', 'Cedar', fact['id'], new_fact['id'], secret['id'], 'PRIVATE_SENTINEL',
                          'fixture-reader', 'third-component', 'RETRIEVED_NOT_USER_AUTHORED'):
            self.assertNotIn(forbidden, raw)
        self.assertNotIn('used', [r.get('event') for r in self.ledger.records()])
        other = AttributionLedger(self.db, scope=('other', 'fixture', 'w'), key=b'f' * 32)
        self.assertEqual(other.records(), [])
        self.now[0] += 61
        # Explicit composition-owner idle callback, NOT a fabricated upstream idle hook.
        self.assertEqual(self.hooks.purge(), 6)
        self.assertEqual(self.hooks.turns, {})
        self.assertEqual(self.db.execute('SELECT count(*) FROM runtime_hook_records').fetchone()[0], 0)

    def capture(self, provider, captured):
        tree = self.sources['run_agent.py']
        method = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == '_sync_external_memory_for_turn')
        sync = next(n for n in ast.walk(self.sources['agent/memory_manager.py'])
                    if isinstance(n, ast.FunctionDef) and n.name == 'sync_all')
        future = ast.ImportFrom(module='__future__', names=[ast.alias(name='annotations')], level=0)
        env = dict(_summarize_user_message_for_log=lambda x, **k: x, is_trivial_prompt=lambda x: False,
                   logger=logging.getLogger(__name__))
        exec(self.compile([future, method, sync], 'run_agent.py'), env)
        manager = types.SimpleNamespace(_providers=[provider], _strip_skill_scaffolding=lambda x: x,
            _provider_sync_accepts_messages=lambda p: True, _submit_background=lambda fn: fn(),
            queue_prefetch_all=lambda *a, **k: None)  # One recall path: no background warming.
        manager.sync_all = lambda *a, **k: env['sync_all'](manager, *a, **k)
        agent = types.SimpleNamespace(_memory_manager=manager, session_id='session')
        env['_sync_external_memory_for_turn'](agent, original_user_message=QUERY,
            final_response='synthetic assistant response', interrupted=False, messages=self.history)
        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0][0]['content'], QUERY)
        self.assertFalse(captured[0][1]['retry'])
        env['_sync_external_memory_for_turn'](agent, original_user_message=QUERY,
            final_response='partial', interrupted=True, messages=self.history)
        self.assertEqual(len(captured), 1)

    def test_real_execution_non_prompt_responses_item_content_is_not_inclusion(self):
        self.start()
        self.rewrite_mode = 'phantom'
        for item_type in ('function_call', 'reasoning', 'item_reference'):
            with self.subTest(item_type=item_type):
                self.item_type = item_type
                sent = self.actual_request(key='input', request_id='phantom-' + item_type)
                self.assertEqual(sent['input'][-1]['type'], item_type)
                event = self.deliveries()[-1]
                self.assertFalse(event['prompt_included'])
                self.assertTrue(event['provider_only'])
                self.assertEqual(event['byte_estimate'], 0)
                self.assertEqual(event['prompt_hash'], self.ledger.digest('prompt', [QUERY]))

    def test_native_prefetch_source_has_no_attribution_hook(self):
        tree = self.sources['agent/turn_context.py']
        native = [n for n in ast.walk(tree) if isinstance(n, ast.If)
                  and isinstance(n.test, ast.Attribute) and n.test.attr == '_memory_manager'
                  and 'prefetch_all(_query)' in ast.unparse(n)]
        self.assertEqual(len(native), 1)
        self.assertNotIn('invoke_hook', ast.unparse(native[0]))
        self.assertNotIn('turn_id', ast.unparse(native[0]))
        queries = []
        env = dict(agent=types.SimpleNamespace(_memory_manager=types.SimpleNamespace(
            prefetch_all=lambda q: queries.append(q) or 'NATIVE_UNOBSERVED_SENTINEL')),
            original_user_message='native query', is_trivial_prompt=lambda q: False,
            ext_prefetch_cache='')
        exec(self.compile(native, 'agent/turn_context.py'), env)
        self.assertEqual(queries, ['native query'])
        self.assertEqual(env['ext_prefetch_cache'], 'NATIVE_UNOBSERVED_SENTINEL')
        self.assertEqual(self.ledger.records(), [])
        self.assertEqual(self.hooks.turns, {})
        self.assertFalse(any('prefetch' in name for name in self.plugins.VALID_HOOKS))

    def test_final_observer_preserves_policy_when_rewriter_keeps_only_data(self):
        from adapters.hermes_runtime_hooks import _CONTEXT_POLICY
        self.start()
        original = self.hooks.llm_request
        def data_only(**kwargs):
            result = original(**kwargs)
            if result:
                key = 'input' if 'input' in result['request'] else 'messages'
                result['request'][key][-1]['content'] = '\n'.join(
                    self.hooks.turns[('session', 'turn')].frames.values())
            return result
        self.manager._middleware['llm_request'][-1] = data_only
        for key in ('messages', 'input'):
            with self.subTest(key=key):
                sent = self.actual_request(key=key, request_id='policy-' + key)
                context = sent[key][-1]
                self.assertIn(_CONTEXT_POLICY, context['content'])
                self.assertIn('synthetic private query-bound context', context['content'])
                event = self.deliveries()[-1]
                cost = len(json.dumps(context, ensure_ascii=True, separators=(',', ':')).encode()) + 1
                self.assertEqual(event['byte_estimate'], cost)
                self.assertLessEqual(cost, self.hooks.max_bytes)
                self.assertTrue(event['prompt_included'])
        raw = json.dumps(list(self.db.execute('SELECT * FROM runtime_hook_records')))
        self.assertNotIn('synthetic private query-bound context', raw)
        self.assertEqual(self.calls, [QUERY])


if __name__ == '__main__':
    unittest.main()
