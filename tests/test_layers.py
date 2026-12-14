"""Only loopback fixtures and dummy credentials; no profile discovery."""
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from palimpsest.authority_client import AuthorityClient, AuthorityClientError
from palimpsest.layers import Layer, main

from tests.test_authority_client import authority_fixture


ACTOR = 'blue/worker'
ENV = {'LAYER_READ_TOKEN': 'r' * 32, 'LAYER_WRITE_TOKEN': 'w' * 32}


def policy(endpoint, **changes):
    return dict({'actor': ACTOR, 'layer': 'operational', 'group': 'demo',
                 'workspace': 'lab', 'endpoint': endpoint,
                 'readers': [ACTOR], 'writers': [ACTOR]}, **changes)


class LayerTests(unittest.TestCase):
    def test_allowlists_before_transport(self):
        with authority_fixture() as (url, calls):
            for changes in ({'actor': 'other/worker'}, {'readers': [], 'writers': []},
                            {'layer': 'agent', 'readers': [ACTOR, 'red/bot']},
                            {'readers': '*'}, {'writers': ['*']}, {'layer': 'global'}):
                for action in ('search', 'remember'):
                    with self.subTest(changes=changes, action=action), self.assertRaises(PermissionError):
                        getattr(Layer(policy(url, **changes), ENV), action)('release')
            self.assertEqual(calls, [])

    def test_scope_mismatch_sends_no_content(self):
        with authority_fixture() as (url, calls):
            layer = Layer(policy(url), ENV)
            for action in (layer.search, layer.remember):
                with self.assertRaises(AuthorityClientError):
                    action('release')
            self.assertEqual([call[2] for call in calls], ['memory_health'] * 2)

    def test_independent_grants_and_sensitive_inputs(self):
        with authority_fixture() as (url, calls):
            with self.assertRaises(PermissionError):
                Layer(policy(url, readers=[]), ENV).search('release')
            with self.assertRaises(PermissionError):
                Layer(policy(url, writers=[]), ENV).remember('release')
            layer = Layer(policy(url), ENV)
            for action in (layer.search, layer.remember):
                for text in ('token=example', 'contact me@example.com', '/home/example/private'):
                    with self.assertRaises(ValueError):
                        action(text)
            self.assertEqual(calls, [])

    def test_projection_excludes_off_scope_unattributed_sensitive_and_sidecars(self):
        scope = {'namespace': 'layers/operational/demo', 'workspace': 'lab'}
        good = dict(scope, id='a' * 32, revision=1, content='release', category='operational',
                    source='layer-v1:blue/worker:1700000000:0', status='active', extra='password=hidden')
        rows = [good] + [dict(good, **changes) for changes in (
            {'workspace': 'another'}, {'namespace': 'layers/user/demo'}, {'category': 'user'},
            {'source': 'manual'}, {'source': 'layer-v1:red/worker:1700000000:0'},
            {'content': 'token=example'}, {'status': 'forgotten'}, {'id': 'secret=hidden'})]
        with authority_fixture(scope, tool_result={'structuredContent': {'results': rows}}) as (url, calls):
            layer = Layer(policy(url, actor='green/reader', readers=['green/reader']),
                          {'LAYER_READ_TOKEN': ENV['LAYER_READ_TOKEN']})
            self.assertEqual(layer.search('release'), [dict(scope, id='a' * 32, revision=1,
                             content='release', layer='operational', author=ACTOR,
                             created_at=1700000000, expires_at=None)])
            self.assertEqual([call[2] for call in calls], ['memory_health', 'memory_search_hybrid'])

    def test_private_namespace_and_all_durable_writes(self):
        for kind in ('agent', 'user', 'operational', 'project', 'episodic'):
            namespace = 'layers/' + kind + '/demo' + ('/' + ACTOR if kind == 'agent' else '')
            scope = {'namespace': namespace, 'workspace': 'lab'}
            row = dict(scope, id='a' * 32, revision=1, content='release', category=kind,
                       source='layer-v1:blue/worker:1700000000:0', status='active')
            with self.subTest(layer=kind), patch('palimpsest.layers._now', return_value=1700000000), \
                    authority_fixture(scope, tool_result={'structuredContent': row}) as (url, calls):
                receipt = Layer(policy(url, layer=kind, readers=[]), ENV).remember('release')
                self.assertNotIn('content', receipt)
                self.assertEqual(receipt['author'], ACTOR)
                self.assertEqual(receipt['namespace'], namespace)
                self.assertEqual([call[2] for call in calls], ['memory_health', 'memory_remember'])

    @patch('palimpsest.layers._now', return_value=1700000000)
    def test_working_expiry(self, clock):
        scope = {'namespace': 'layers/working/demo', 'workspace': 'lab'}
        row = dict(scope, id='b' * 32, revision=1, content='release', category='working',
                   source='layer-v1:blue/worker:1700000000:1700000060', status='active')
        layer = Layer(policy('http://127.0.0.1:1/mcp', layer='working'), ENV)
        deadline = '2023-11-14T22:14:20Z'
        ack = dict(id=row['id'], revision=2, expires_at=deadline)
        with patch.object(AuthorityClient, '_rpc', side_effect=[
                dict(scope, status='ok', engine='Palimpsest', memory_backend='opensearch',
                     authoritative=True, embedding_dimension=768, credential_role='write'), row,
                dict(scope, status='ok', engine='Palimpsest', memory_backend='opensearch',
                     authoritative=True, embedding_dimension=768, credential_role='write'), ack]) as rpc:
            for ttl in (None, False, 0, -1, 86401):
                with self.assertRaises(ValueError):
                    layer.remember('release', ttl=ttl)
            rpc.assert_not_called()
            receipt = layer.remember('release', ttl=60)
            self.assertEqual(receipt['revision'], 2)
            self.assertEqual(receipt['expires_at'], 1700000060)
            self.assertEqual(rpc.call_args_list[1].args[1]['source'], row['source'])
            rpc.assert_called_with('memory_set_retention', dict(id=row['id'], expires_at=deadline,
                                   expected_revision=1), ENV['LAYER_WRITE_TOKEN'])
        data = {'structuredContent': {'results': [row, dict(row, revision=2)]}}
        with authority_fixture(scope, tool_result=data) as (url, _):
            layer = Layer(policy(url, layer='working'), ENV)
            self.assertEqual(layer.search('release'), [dict(receipt, content='release')])
            clock.return_value = 1700000060
            self.assertEqual(layer.search('release'), [])

    @patch('palimpsest.layers._now', return_value=1700000000)
    def test_unconfirmed_retention_is_not_success(self, clock):
        scope = {'namespace': 'layers/working/demo', 'workspace': 'lab'}
        row = dict(scope, id='b' * 32, revision=1, content='release', category='working',
                   source='layer-v1:blue/worker:1700000000:1700000060', status='active')
        with authority_fixture(scope, tool_result={'structuredContent': row}) as (url, calls):
            with self.assertRaises(AuthorityClientError):
                Layer(policy(url, layer='working'), ENV).remember('release', ttl=60)
            self.assertEqual(calls[-1][2], 'memory_set_retention')

    def test_cli_opt_in_and_safe_errors(self):
        scope = {'namespace': 'layers/operational/demo', 'workspace': 'lab'}
        data = {'structuredContent': {'results': []}}
        with tempfile.TemporaryDirectory() as tmp, authority_fixture(scope, tool_result=data) as (url, calls):
            path = Path(tmp) / 'policy.json'
            env = dict(ENV, LAYER_POLICY=str(path))

            def invoke(*args, text='release'):
                return subprocess.run([sys.executable, '-B', '-m', 'palimpsest.layers', *args],
                                      env=env, text=True, input=text, capture_output=True, timeout=10)

            self.assertNotEqual(invoke('search').returncode, 0)
            path.write_text(json.dumps(policy(url)))
            path.chmod(0o644)
            self.assertNotEqual(invoke('search').returncode, 0)
            path.chmod(0o600)
            self.assertNotEqual(invoke('remember').returncode, 0)
            unsafe = invoke('remember', '--apply', text='password=example')
            self.assertNotEqual(unsafe.returncode, 0)
            self.assertNotIn('example', unsafe.stdout + unsafe.stderr)
            self.assertEqual(calls, [])
            found = invoke('search')
            self.assertEqual(found.returncode, 0, found.stderr)
            self.assertEqual(json.loads(found.stdout), [])
            self.assertEqual(calls[-1][2], 'memory_search_hybrid')
            path.write_text('{"readers": [],' + json.dumps(policy(url))[1:])
            self.assertNotEqual(invoke('search').returncode, 0)
            self.assertEqual(len(calls), 2)

    def test_cli_write_via_transport(self):
        scope = {'namespace': 'layers/project/demo', 'workspace': 'lab'}
        with tempfile.TemporaryDirectory() as tmp, authority_fixture(scope) as (url, calls):
            path = Path(tmp) / 'policy.json'
            path.write_text(json.dumps(policy(url, layer='project')))
            path.chmod(0o600)
            # Default fixture sends a partial receipt. Never claim success or retry.
            result = subprocess.run([sys.executable, '-B', '-m', 'palimpsest.layers',
                                     'remember', '--apply'], env=dict(ENV, LAYER_POLICY=str(path)),
                                    text=True, input='reviewed note', capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 1)
            self.assertEqual(result.stdout, '')
            self.assertEqual([call[2] for call in calls], ['memory_health', 'memory_remember'])

    def test_missing_grants_and_missing_credentials(self):
        with authority_fixture() as (url, calls):
            config = policy(url)
            del config['readers'], config['writers']
            with self.assertRaises(PermissionError):
                Layer(config, ENV).search('query')
            with self.assertRaises(PermissionError):
                Layer(config, ENV).remember('content')
            with self.assertRaises(AuthorityClientError):
                Layer(policy(url), {}).search('query')
            with self.assertRaises(AuthorityClientError):
                Layer(policy(url), {'LAYER_READ_TOKEN': ENV['LAYER_READ_TOKEN']}).remember('test')
            self.assertEqual(calls, [])

    @patch('palimpsest.layers._now', return_value=1700000000)
    def test_cli_successful_write(self, clock):
        scope = {'namespace': 'layers/project/demo', 'workspace': 'lab'}
        row = dict(scope, id='c' * 32, revision=1, content='reviewed note', category='project',
                   source='layer-v1:blue/worker:1700000000:0', status='active')
        with tempfile.TemporaryDirectory() as tmp, authority_fixture(
                scope, tool_result={'structuredContent': row}) as (url, calls):
            path = Path(tmp) / 'policy.json'
            path.write_text(json.dumps(policy(url, layer='project')))
            path.chmod(0o600)
            with patch.dict(os.environ, dict(ENV, LAYER_POLICY=str(path)), clear=True), \
                    patch('sys.stdin', io.StringIO('reviewed note\n')), patch('sys.stdout', io.StringIO()) as out:
                self.assertEqual(main(['remember', '--apply']), 0)
                self.assertEqual(json.loads(out.getvalue())['id'], row['id'])
                self.assertNotIn(row['content'], out.getvalue())
            self.assertEqual(calls[-1][2], 'memory_remember')
