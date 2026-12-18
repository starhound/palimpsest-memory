"""Hosted receipt acceptance. Only the model, embeddings and lost reply are synthetic."""
from __future__ import annotations

import json
import os
import select
import socket
import subprocess
import sys
import tempfile
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.client import IncompleteRead
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import patch

from palimpsest.authority_client import AuthorityClient, AuthorityClientError
from palimpsest.native_search_backends import NativeOpenSearchVectorStore
from palimpsest.opensearch_audit import OpenSearchAuditChain
from palimpsest.opensearch_authority import OpenSearchAuthority
from tests.test_opensearch_authority import Embeddings

ROOT = Path(__file__).resolve().parents[1]
PORT = os.environ.get('PALIMPSEST_TEST_OPENSEARCH_PORT')
NAMESPACE, WORKSPACE = 'synthetic-forget-namespace', 'synthetic-forget-workspace'
READ, WRITE = 'r' * 40, 'w' * 40
WRITER = 'synthetic-forget-writer'
SOURCE, CATEGORY = 'hermes-builtin:memory', 'general'


def backend(index):
    if not PORT or not PORT.isascii() or not PORT.isdecimal() or not 1 <= int(PORT) <= 65535:
        raise ValueError('an explicit disposable OpenSearch loopback port is required')
    return NativeOpenSearchVectorStore(f'http://127.0.0.1:{int(PORT)}', index, 2)


def pin(store):
    root = store._request('GET', '/', root=True)
    if (root.get('cluster_name'), root.get('name'), root['version'].get('distribution'),
            root['version'].get('number')) != (
                'palimpsest-authority-contract-test', 'disposable-contract-node', 'opensearch',
                os.environ['PALIMPSEST_TEST_OPENSEARCH_VERSION']):
        raise AssertionError('not the pinned disposable OpenSearch contract node')
    identity = root.get('cluster_uuid')
    if not isinstance(identity, str) or not identity or identity == '_na_':
        raise AssertionError('missing disposable cluster UUID')
    return identity


def serve(config):
    """Run only the shipped app in a fresh process, on the parent's owned socket."""
    import uvicorn

    from adapters.opensearch_authority_mcp import AuthorityCredentials, create_authority_app

    authority_backend, audit_backend = map(backend, config['indexes'])
    barrier = Barrier(2, timeout=12) if config['race'] else None
    with Path(config['trace']).open('a', encoding='utf-8') as log:
        def observe(client):
            original = client._request

            def request(method, route, body=None, **kwargs):
                path = route.partition('?')[0]
                if method not in {'GET', 'HEAD'} and path not in {'/_search', '/_mget'}:
                    print(json.dumps([client.index, method, path,
                                      body.get('state') if isinstance(body, dict) else None]),
                          file=log, flush=True)
                if barrier is not None and client is authority_backend and path.startswith('/_create/'):
                    barrier.wait()
                return original(method, route, body, **kwargs)

            client._request = request

        for client in (authority_backend, audit_backend):
            if pin(client) != config['cluster_uuid']:
                raise AssertionError('disposable cluster changed before app startup')
            observe(client)
        store = OpenSearchAuthority(authority_backend, Embeddings(), NAMESPACE, WORKSPACE)
        chain = OpenSearchAuditChain(audit_backend, NAMESPACE, WORKSPACE)
        app = create_authority_app(
            store, AuthorityCredentials(READ, WRITE, WORKSPACE, writer_label=config['actor']),
            audit_chain=chain)

        class Server(uvicorn.Server):
            async def startup(self, sockets=None):
                await super().startup(sockets)
                if self.started:
                    print(f'ready {os.getpid()}', flush=True)

        with socket.socket(fileno=config['fd']) as listener:
            Server(uvicorn.Config(app, log_level='critical', access_log=False)).run(sockets=[listener])


@unittest.skipUnless(PORT, 'requires the disposable OpenSearch contract runner')
class LiveForgetReceiptTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='forget-receipts-')
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.listener = socket.socket()
        self.addCleanup(self.listener.close)
        self.listener.bind(('127.0.0.1', 0))
        self.url = f'http://127.0.0.1:{self.listener.getsockname()[1]}/mcp'
        self.documents = backend('palimpsest-forget-live-' + uuid.uuid4().hex)
        self.audit = backend('palimpsest-forget-audit-' + uuid.uuid4().hex)
        self.cluster = pin(self.documents)
        for client in (self.documents, self.audit):
            self.assertEqual(pin(client), self.cluster)
            template = '/_index_template/' + client.index
            self.addCleanup(self.delete, client, template, root=True)
            self.assertIs(client._request('PUT', template, {
                'index_patterns': [client.index],
                'template': {'settings': {'number_of_replicas': 0}},
            }, root=True)['acknowledged'], True)
            self.addCleanup(self.delete, client, '')
        self.store = OpenSearchAuthority(self.documents, Embeddings(), NAMESPACE, WORKSPACE)
        self.store.initialize()
        self.chain = OpenSearchAuditChain(self.audit, NAMESPACE, WORKSPACE)
        self.chain.initialize()
        self.trace = self.root / 'writes.jsonl'
        self.trace.touch()
        self.process = None
        self.addCleanup(self.stop)

    def delete(self, client, route, **kwargs):
        self.assertEqual(pin(client), self.cluster, 'refusing cleanup on replacement cluster')
        client._request('DELETE', route, allow_not_found=True, **kwargs)

    def start(self, *, actor=WRITER, race=False):
        self.assertIsNone(self.process)
        config = dict(fd=self.listener.fileno(), indexes=[self.documents.index, self.audit.index],
                      cluster_uuid=self.cluster, actor=actor, trace=str(self.trace), race=race)
        env = {key: os.environ[key] for key in ('PALIMPSEST_TEST_OPENSEARCH_PORT',
                                                'PALIMPSEST_TEST_OPENSEARCH_VERSION')}
        env.update(HOME=str(self.root), TMPDIR=str(self.root))
        self.process = subprocess.Popen(
            [sys.executable, '-I', '-B', '-c',
             'import json,sys; sys.path.insert(0,sys.argv[1]); '
             'from tests.test_opensearch_forget_receipts_live import serve; serve(json.loads(sys.argv[2]))',
             str(ROOT), json.dumps(config)], env=env, cwd=self.root, stdout=subprocess.PIPE,
            pass_fds=(self.listener.fileno(),))
        stdout = self.process.stdout
        assert stdout is not None  # subprocess.PIPE above
        self.assertTrue(select.select([stdout], [], [], 20)[0], 'authority startup timed out')
        self.assertEqual(stdout.readline(), f'ready {self.process.pid}\n'.encode())
        return self.process.pid

    def stop(self):
        child, self.process = self.process, None
        if child is not None:
            try:
                child.terminate()
                child.wait(timeout=12)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=5)
                raise AssertionError('authority did not shut down cleanly') from None
            finally:
                if child.stdout is not None:
                    child.stdout.close()

    def writes(self):
        return [json.loads(line) for line in self.trace.read_text().splitlines()]

    def doc(self, ident):
        return self.documents._request('GET', '/_doc/' + ident)

    def client(self):
        return AuthorityClient(self.url, NAMESPACE, WORKSPACE, READ, write_token=WRITE, timeout=25)

    @contextmanager
    def hermes(self):
        home = self.root / 'profile'
        env = {key: os.environ[key] for key in ('PALIMPSEST_TEST_OPENSEARCH_PORT',
                                                'PALIMPSEST_TEST_OPENSEARCH_VERSION',
                                                'PALIMPSEST_HERMES_SOURCE')}
        env.update(HOME=str(home), HERMES_HOME=str(home), HERMES_RUNTIME_DIR=str(self.root / 'runtime'),
                   TMPDIR=str(self.root), PATH='/usr/bin:/bin', HERMES_DISABLE_LAZY_INSTALLS='1')
        allowed = {('127.0.0.1', int(env['PALIMPSEST_TEST_OPENSEARCH_PORT'])),
                   self.listener.getsockname()}
        connect = socket.socket.connect

        def connect_fixture(sock, address):
            if address not in allowed:
                raise PermissionError('Hermes acceptance may only connect to its disposable fixture')
            return connect(sock, address)

        with patch.dict(os.environ, env, clear=True), patch.object(socket.socket, 'connect', connect_fixture):
            # Reuse the installer-layout fixture without starting its synthetic authority.
            from tests.test_hermes_authority_provider import HERMES_IMPORT_ERROR, HermesAuthorityTests

            self.assertFalse(HERMES_IMPORT_ERROR, HERMES_IMPORT_ERROR)
            from run_agent import AIAgent
            module_path = sys.modules[AIAgent.__module__].__file__
            assert module_path is not None
            self.assertTrue(Path(module_path).is_relative_to(Path(env['PALIMPSEST_HERMES_SOURCE']).resolve()))

            profile = HermesAuthorityTests()
            profile.home = home
            (home / 'plugins' / 'palimpsest').mkdir(parents=True)
            profile.install_plugin()
            profile.write_config(endpoint=self.url, namespace=NAMESPACE, workspace=WORKSPACE)
            profile.write_tokens(READ, WRITE)
            profile.write_hermes_config()
            agent = AIAgent(model='gpt-4o-mini', provider='custom', api_key='synthetic-no-model',
                            base_url='http://127.0.0.1:1/v1', api_mode='chat_completions',
                            platform='cli', enabled_toolsets=['memory'], quiet_mode=True,
                            skip_context_files=True, save_trajectories=False)
            try:
                profile.assert_deployed(agent._memory_store, 'PalimpsestMemoryStore')
                yield agent
            finally:
                agent.close()
                profile.assert_no_memory_file()

    def dispatch_remove(self, agent, origin, text):
        from agent import background_review
        from agent.tool_executor import execute_tool_calls_sequential
        from tools.skill_provenance import (
            is_unattended_review, reset_current_write_origin, set_current_write_origin,
        )

        results = []

        def dispatch(owner):
            call_id = 'synthetic-forget-tool-call'
            call = SimpleNamespace(id=call_id, type='function', function=SimpleNamespace(
                name='memory', arguments=json.dumps({'action': 'remove', 'target': 'memory', 'old_text': text})))
            messages = []
            execute_tool_calls_sequential(owner, SimpleNamespace(tool_calls=[call]), messages, 'forget-fixture')
            payload = next(message['content'] for message in messages if message.get('tool_call_id') == call_id)
            results.append(json.JSONDecoder().raw_decode(payload)[0])
            return messages

        if origin == 'foreground':
            dispatch(agent)
        else:
            def model_turn(fork, **_):
                self.assertEqual(fork._memory_write_origin, 'background_review')
                self.assertIs(fork._memory_store, agent._memory_store)
                token = set_current_write_origin(fork._memory_write_origin)
                try:
                    self.assertTrue(is_unattended_review())
                    fork._session_messages = dispatch(fork)
                finally:
                    reset_current_write_origin(token)

            with patch.object(type(agent), 'run_conversation', model_turn):
                background_review._run_review_fork(agent, [], 'Synthetic forget', None, None,
                                                   background_review._ReviewForkState(), review_memory=True)
        self.assertEqual(len(results), 1)
        self.assertIs(results[0].get('success'), True, results[0])
        self.assertFalse(results[0].get('staged'), results[0])

    def exercise_loss(self, origin):
        text = 'Synthetic orchid forget receipt'
        seed = self.store.remember(text, SOURCE, category=CATEGORY)
        other = self.store.remember('Synthetic control', SOURCE, category=CATEGORY)
        initial = self.doc(seed['id'])
        writer_pid = self.start()
        calls, snapshots, lost_receipts = [], [], []
        with self.hermes() as agent:
            client = agent._memory_store._authority()
            send = client._opener.open

            @contextmanager
            def interrupt(request, **kwargs):
                rpc = json.loads(request.data)
                tool = rpc['params'].get('name')
                if tool in {'memory_forget', 'memory_forget_receipt'}:
                    assert self.process is not None
                    calls.append((self.process.pid, tool, rpc['params']['arguments']))
                with send(request, **kwargs) as response:
                    if tool != 'memory_forget' or lost_receipts:
                        yield response
                        return
                    # Read the genuine successful reply into the fault injector, not Hermes.
                    # Only after commit/audit are independently visible, simulate interrupted
                    # body read at urllib and restart the authority before Hermes can reconcile.
                    original_read = response.read

                    def lose(size):
                        envelope = json.loads(original_read(size))
                        result = envelope['result']
                        self.assertIs(result.get('isError', False), False)
                        ack = (result['structuredContent'] if 'structuredContent' in result
                               else json.loads(result['content'][0]['text']))
                        args = rpc['params']['arguments']
                        row = self.doc(seed['id'])
                        # The audited MCP write awaits append, and the chain reads by realtime
                        # document ID, not search. Missing evidence here is a contract failure.
                        events = self.chain.read()
                        self.assertEqual(row['_source']['state'], 'forgotten')
                        self.assertEqual(row['_version'], initial['_version'] + 1)
                        receipt = row['_source']['retention_receipt']
                        self.assertEqual(ack, {'id': seed['id'], 'status': 'deleted', 'revision': 2,
                                               'request_id': args['request_id'], 'receipt': receipt})
                        self.assertEqual([(event['operation'], event['outcome'], event['principal'])
                                          for event in events], [('forget', 'confirmed', WRITER)])
                        lost_receipts.append(receipt)
                        claim_id = self.store._forget_claim_id(self.store._forget_request_token(args['request_id']))
                        snapshots.append((row, self.doc(other['id']), self.doc(claim_id), events, self.writes()))
                        self.stop()
                        self.assertNotEqual(self.start(), writer_pid)
                        raise IncompleteRead(b'')

                    with patch.object(response, 'read', lose):
                        yield response

            with patch.object(client._opener, 'open', interrupt):
                self.dispatch_remove(agent, origin, text)

        self.assertEqual(len(lost_receipts), 1)
        assert self.process is not None
        self.assertEqual([(pid, tool) for pid, tool, _ in calls], [
            (writer_pid, 'memory_forget'), (self.process.pid, 'memory_forget_receipt')])
        args = calls[0][2]
        self.assertEqual(calls[1][2], args)
        self.assertEqual((args['id'], args['expected_revision']), (seed['id'], 1))
        claim = self.store._forget_claim_id(self.store._forget_request_token(args['request_id']))
        claim_doc = self.doc(claim)
        self.assertEqual(claim_doc['_source']['state'], 'forget_claim')
        self.assertEqual(claim_doc['_source']['retention_receipt'], lost_receipts[0])
        self.assertEqual(claim_doc['_version'], 1)
        self.assertEqual([line for line in self.writes() if line[0] == self.documents.index], [
            [self.documents.index, 'PUT', '/_create/' + claim, 'forget_claim'],
            [self.documents.index, 'PUT', '/_doc/' + seed['id'], 'forgotten'],
        ])

        client = self.client()

        def lookup(token, arguments):
            return client._rpc('memory_forget_receipt', arguments, token)

        self.assertEqual(lookup(WRITE, args), {'id': seed['id'], 'status': 'deleted', 'revision': 2,
                                             'request_id': args['request_id'], 'receipt': lost_receipts[0]})
        for name, credential, changed in (
            ('read role', READ, args), ('invalid credential', 'x' * 40, args),
            ('target', WRITE, args | {'id': other['id']}),
            ('revision', WRITE, args | {'expected_revision': 2}),
            ('request id', WRITE, args | {'request_id': uuid.uuid4().hex}),
        ):
            with self.subTest(mismatch=name):
                with self.assertRaises(AuthorityClientError):
                    lookup(credential, changed)
        self.stop()
        self.start(actor='different-authorized-writer')
        self.assertEqual(client.health(write=True)['credential_role'], 'write')
        with self.assertRaises(AuthorityClientError):
            lookup(WRITE, args)
        wrong_scope = AuthorityClient(self.url, NAMESPACE, 'different-workspace', READ, write_token=WRITE)
        with self.assertRaises(AuthorityClientError):
            wrong_scope.forget_receipt(seed['id'], expected_revision=1, request_id=args['request_id'])
        self.assertEqual((self.doc(seed['id']), self.doc(other['id']), self.doc(claim),
                          self.chain.read(), self.writes()),
                         snapshots[0], 'lookup or mismatch changed a record, claim, or audit chain')
        self.assertTrue(self.chain.verify()['valid'])

    def test_foreground_lost_ack_reconciles_in_fresh_authority_process(self):
        self.exercise_loss('foreground')

    def test_background_lost_ack_reconciles_in_fresh_authority_process(self):
        self.exercise_loss('background')

    def test_concurrent_cross_target_reuse_allows_only_one_mutation(self):
        targets = [self.store.remember(f'Synthetic race target {i}', 'fixture')['id'] for i in range(2)]
        initial = {ident: self.doc(ident) for ident in targets}
        request_id = uuid.uuid4().hex
        self.start(race=True)

        def submit(ident):
            try:
                return self.client().forget(ident, expected_revision=1, request_id=request_id)
            except AuthorityClientError:
                return None

        with ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(submit, targets))
        self.assertEqual(sum(result is not None for result in results), 1, results)
        winning_slot = 0 if results[0] is not None else 1
        winner, loser = targets[winning_slot], targets[1 - winning_slot]
        winner_doc = self.doc(winner)
        self.assertEqual(results[winning_slot], {'id': winner, 'status': 'deleted', 'revision': 2,
                                               'request_id': request_id,
                                               'receipt': winner_doc['_source']['retention_receipt']})
        self.assertEqual(winner_doc['_source']['state'], 'forgotten')
        self.assertEqual(winner_doc['_version'], initial[winner]['_version'] + 1)
        self.assertEqual(self.doc(loser), initial[loser])
        claim = self.store._forget_claim_id(self.store._forget_request_token(request_id))
        self.assertEqual(self.doc(claim)['_source']['retention_receipt'], winner_doc['_source']['retention_receipt'])
        self.assertEqual(self.doc(claim)['_version'], 1)
        self.assertCountEqual([line for line in self.writes() if line[0] == self.documents.index], [
            [self.documents.index, 'PUT', '/_create/' + claim, 'forget_claim'],
            [self.documents.index, 'PUT', '/_create/' + claim, 'forget_claim'],
            [self.documents.index, 'PUT', '/_doc/' + winner, 'forgotten'],
        ])
        self.assertCountEqual([(e['operation'], e['outcome'], e['principal']) for e in self.chain.read()],
                              [('forget', 'confirmed', WRITER), ('forget', 'not_confirmed', WRITER)])
        self.assertTrue(self.chain.verify()['valid'])
