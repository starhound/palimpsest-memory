"""Hermes bfc3c81c host qualification through the real inline tool and HTTP client."""
import copy
import json
import logging
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from starlette.testclient import TestClient
from adapters.opensearch_authority_mcp import create_authority_app
from adapters.opensearch_credential_integration import OpenSearchAuthorityCredentialAdapter
from tests.test_opensearch_protected_proposals import ProposalEnvironment
from palimpsest import opensearch_proposal_review as proposals

ROOT = Path(__file__).resolve().parents[1]
PROTECTED_SOURCE = os.environ.get('PALIMPSEST_PROTECTED_HERMES_SOURCE')
HOST = Path(PROTECTED_SOURCE or os.environ.get('PALIMPSEST_HERMES_SOURCE', ROOT / '.ci-hermes-source')).resolve()
# The stock CI pin eb8421ba predates inline executors. A requested protected
# fixture must run all host cases, even if misconfigured (fail rather than skip).
STOCK = (PROTECTED_SOURCE is None and (HOST / 'run_agent.py').is_file()
         and subprocess.run(['git', '-C', str(HOST), 'rev-parse', 'HEAD'],
                            capture_output=True, text=True).stdout.strip()
         == 'eb8421ba9864cd58b0cf246cdffc6d45f6949372')


class Loopback:
    def __init__(self, client):
        self.client = client
        self.events = []
        self.drop = None
        self.outage = False
        self.strip_write_proposal_contract = False
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers['Content-Length']))
                rpc = json.loads(body)
                params = rpc['params']
                tool = params.get('name', rpc['method'])
                owner.events.append((tool, params.get('arguments', {})))
                if owner.outage:
                    self.send_error(503)
                    return
                res = owner.client.post(self.path, content=body, headers={
                    key: self.headers[key] for key in ('Authorization', 'Accept', 'Content-Type')})
                content = res.content
                if owner.strip_write_proposal_contract and tool == 'memory_health':
                    envelope = res.json()
                    result = envelope['result']
                    status = result.get('structuredContent') or json.loads(result['content'][0]['text'])
                    if status.get('credential_role') == 'write':
                        status.pop('proposal_contract', None)
                        result['content'][0]['text'] = json.dumps(status)
                        content = json.dumps(envelope).encode()
                if owner.drop == tool:
                    owner.drop = None
                    # Only drop a completed, successful authority acknowledgement.
                    assert not res.json()['result'].get('isError'), res.text
                    self.connection.shutdown(socket.SHUT_RDWR)
                    return
                self.send_response(res.status_code)
                self.send_header('Content-Type', res.headers['Content-Type'])
                self.send_header('Content-Length', str(len(content)))
                self.end_headers()
                self.wfile.write(content)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f'http://127.0.0.1:{self.server.server_port}/mcp'

    def close(self):
        self.server.shutdown()
        self.thread.join(timeout=5)
        self.server.server_close()


@unittest.skipUnless(STOCK, 'Stock Hermes eb8421ba compatibility check only')
class StockHostTests(unittest.TestCase):
    def test_stock_host_has_no_inline_executor_and_direct_write_is_denied(self):
        self.assertFalse((HOST / 'agent/inline_tool_executors.py').exists())
        self.assertTrue((HOST / 'agent/background_review.py').is_file())
        env = ProposalEnvironment()
        before = env.report()
        with TestClient(env.app, base_url='http://127.0.0.1:15311', client=('127.0.0.1', 12345)) as client:
            response = client.post('/mcp', headers={
                'Authorization': 'Bearer ' + env.tokens['writer'],
                'Accept': 'application/json, text/event-stream'}, json={
                    'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                    'params': {'name': 'memory_remember', 'arguments': {'content': 'direct', 'source': 'probe'}}})
            self.assertTrue(response.json()['result']['isError'])
        self.assertEqual(env.report(), before)


@unittest.skipIf(STOCK, 'Stock eb8421ba lacks inline executors; separate patched-host qualification required')
@unittest.skipUnless(PROTECTED_SOURCE is not None or (HOST / 'run_agent.py').is_file(), 'Exact Hermes host checkout required')
class ProtectedHostTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not PROTECTED_SOURCE and PROTECTED_SOURCE is not None:
            raise RuntimeError('Empty protected Hermes source')
        if not (HOST / 'agent/inline_tool_executors.py').is_file():
            raise RuntimeError('Protected Hermes source requires inline_tool_executors')

    def setUp(self):
        self.env = ProposalEnvironment()
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.client = self.enterContext(TestClient(
            self.env.app, base_url='http://127.0.0.1:15311', client=('127.0.0.1', 12345)))
        self.wire = Loopback(self.client)
        self.addCleanup(self.wire.close)

    def call(self, tool, args, role, *, via_wire=False):
        headers = {'Authorization': 'Bearer ' + self.env.tokens[role],
                   'Accept': 'application/json, text/event-stream'}
        payload = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                   'params': {'name': tool, 'arguments': args}}
        if via_wire:
            import http.client
            conn = http.client.HTTPConnection('127.0.0.1', self.wire.server.server_port, timeout=5)
            try:
                conn.request('POST', '/mcp', json.dumps(payload),
                             {**headers, 'Content-Type': 'application/json'})
                result = json.loads(conn.getresponse().read())['result']
            finally:
                conn.close()
        else:
            result = self.client.post('/mcp', headers=headers, json=payload).json()['result']
        if result.get('isError'):
            return {'error': result['content'][0]['text']}
        return result.get('structuredContent') or json.loads(result['content'][0]['text'])

    def host(self, origin, action, call_id, *, role='proposer', local_approval=False,
             protected=True, **args):
        home = self.tmp / 'home'
        home.mkdir(exist_ok=True)
        start = len(self.wire.events)
        arguments = dict(target='memory', **args)
        if action is not None:
            arguments['action'] = action
        p = subprocess.run([sys.executable, str(Path(__file__).with_name('protected_host_worker.py'))],
            input=json.dumps(dict(origin=origin, args=arguments,
                call_id=call_id, local_approval=local_approval, protected=protected, url=self.wire.url,
                namespace=self.env.namespace, workspace=self.env.workspace,
                read=self.env.tokens['reader'], write=self.env.tokens[role])),
            text=True, capture_output=True, timeout=15, cwd=self.tmp,
            env=dict(PATH=os.defpath, HOME=str(self.tmp), HERMES_HOME=str(home),
                     HERMES_RUNTIME_DIR=str(self.tmp / 'runtime'), TMPDIR=str(self.tmp),
                     HERMES_DISABLE_LAZY_INSTALLS='1', PALIMPSEST_HERMES_SOURCE=str(HOST),
                     PYTHONPATH=os.pathsep.join((str(ROOT), str(HOST))), PYTHONNOUSERSITE='1'))
        self.assertEqual(p.returncode, 0, p.stderr)
        out = json.loads(p.stdout)
        self.assertTrue(Path(out['host_source']).is_relative_to(HOST), out)
        self.assertTrue(Path(out['provider_source']).is_relative_to(home / 'plugins' / 'palimpsest'), out)
        if protected:
            self.assertEqual(out['mirrored'], [], out)
            forbidden = {'memory_remember', 'memory_correct', 'memory_forget',
                         'memory_proposal_decide', 'memory_proposal_receipt', 'memory_proposal_preview'}
            self.assertFalse(forbidden & {tool for tool, _ in self.wire.events[start:]}, self.wire.events[start:])
        self.assertEqual(list(self.tmp.rglob('MEMORY.md')), [])
        self.assertEqual(list(self.tmp.rglob('USER.md')), [])
        return out

    def pending(self, out, op):
        result = out['result']
        self.assertEqual((result.get('proposal_operation'), result.get('proposal_status'),
                          result.get('proposal_submitted'), result.get('applied')),
                         (op, 'pending', True, False), result)
        self.assertNotIn('write saved', result.get('note', '').lower(), result)
        self.assertIn('pending independent review', result['message'].lower(), result)
        self.assertIs(result.get('success'), True, result)
        self.assertIs(result.get('review_required'), True, result)
        return result['proposal_id']

    def preview(self, proposal_id):
        result = self.call('memory_proposal_preview', {'proposal_id': proposal_id}, 'reviewer')
        self.assertNotIn('error', result)
        return result

    @staticmethod
    def decision_args(preview):
        proposal_id = preview['proposal_id']
        return dict(proposal_id=proposal_id, decision='approve', request_id='decision-' + proposal_id,
                    expected_proposal_revision=preview['proposal_revision'],
                    review_envelope_sha256=preview['review_envelope_sha256'],
                    confirmed_intent_sha256=preview['intent_sha256'],
                    confirmed_content_sha256=preview['content_sha256'])

    def test_pending_feedback_and_no_local_approval_queue(self):
        for origin in ('foreground', 'background_review'):
            with self.subTest(origin=origin):
                out = self.host(origin, 'add', 'first', local_approval=True, content='Identical synthetic preference.')
                first = self.pending(out, 'add')
                if origin == 'background_review':
                    self.assertEqual(out['summary'], [out['result']['message']])
                distinct = self.host(origin, None, 'second', local_approval=True,
                                     operations=[{'action': 'add', 'content': 'Identical synthetic preference.'}])
                self.assertNotEqual(self.pending(distinct, 'add'), first)
                before = self.env.report()
                changed = self.host(origin, 'add', 'first', content='Different synthetic preference.')
                self.assertTrue(changed['result']['proposal_unconfirmed'])
                self.assertEqual(self.env.report(), before)
        self.assertEqual(self.env.authority_backend.documents, {})

    def test_write_endpoint_must_advertise_exact_proposal_contract(self):
        self.wire.strip_write_proposal_contract = True
        for origin in ('foreground', 'background_review'):
            out = self.host(origin, 'add', 'unsupported', content='Synthetic unsupported contract.')
            self.assertTrue(out['result']['proposal_unconfirmed'], out)
        self.assertNotIn('memory_proposal_submit', {tool for tool, _ in self.wire.events})
        self.assertEqual(self.env.candidate_backend.documents, {})

    def test_denial_and_outage_do_not_stage_mirror_or_mutate(self):
        approved_seed = self.call('memory_proposal_submit', {
            'operation': 'add', 'content': 'Synthetic protected seed preference.', 'intent': 'seed test',
            'source': 'hermes-builtin:memory', 'category': 'general', 'request_id': 'test-seed'}, 'proposer')
        preview = self.preview(approved_seed['proposal_id'])
        self.assertEqual(self.call('memory_proposal_decide', self.decision_args(preview), 'reviewer')['status'], 'approved')
        seed = copy.deepcopy(self.env.report())
        for origin in ('foreground', 'background_review'):
            for outage in (False, True):
                for action in ('add', 'patch', 'remove'):
                    with self.subTest(origin=origin, outage=outage, action=action):
                        self.wire.outage = outage
                        out = self.host(origin, action, 'denied-' + action, role='writer', local_approval=True,
                                        old_text='Synthetic protected seed preference.',
                                        content='Denied synthetic preference.')
                        self.assertIs(out['result'].get('success'), False, out)
                        self.assertTrue(out['result'].get('proposal_unconfirmed'), out)
                        if origin == 'background_review':
                            self.assertEqual(out['summary'], [out['result']['error']])
        self.assertEqual(self.env.report(), seed)

    def test_unprotected_add_edit_forget_still_commit(self):
        unprotected = create_authority_app(self.env.authority,
            OpenSearchAuthorityCredentialAdapter(self.env.registry), audit_chain=self.env.audit)
        with TestClient(unprotected, base_url='http://127.0.0.1:15311', client=('127.0.0.1', 12345)) as app:
            self.wire.client = app
            for origin in ('foreground', 'background_review'):
                before_ids = set(self.env.authority_backend.documents)
                text = f'Unprotected synthetic {origin} record.'
                new = text + ' Edited.'
                for action, args in (('add', {'content': text}),
                                     ('patch', {'old_text': text, 'content': new}),
                                     ('remove', {'old_text': new})):
                    with self.subTest(origin=origin, action=action):
                        out = self.host(origin, action, 'direct-' + action, role='writer', protected=False, **args)
                        self.assertTrue(out['result'].get('success'), out)
                        self.assertNotIn('proposal_submitted', out['result'])
                        self.assertEqual(len(out['mirrored']), 0 if origin == 'background_review' else 1, out)
                new_ids = {ident for ident, entry in self.env.authority_backend.documents.items()
                           if ident not in before_ids and entry['_source'].get('state') != 'forget_claim'}
                self.assertEqual(len(new_ids), 1)
                row = self.env.authority_backend.documents[new_ids.pop()]['_source']
                self.assertEqual((row['revision'], row['state']), (3, 'forgotten'))
        self.assertEqual(self.env.candidate_backend.documents, {})

    def test_submit_ack_loss_fresh_host_before_and_after_preview_expiry(self):
        import http.client
        for origin in ('foreground', 'background_review'):
            original = f'Synthetic {origin} record.'
            edited = f'Synthetic {origin} edited record.'
            memory_id = None
            for action, op, args, final_revision in (
                    ('add', 'add', {'content': original}, 1),
                    ('patch', 'edit', {'old_text': original, 'content': edited}, 2),
                    ('remove', 'forget', {'old_text': edited}, 3)):
                with self.subTest(origin=origin, op=op):
                    before = copy.deepcopy(self.env.authority_backend.documents)
                    event_start = len(self.wire.events)
                    self.wire.drop = 'memory_proposal_submit'
                    call_id = 'recover-' + op
                    out = self.host(origin, action, call_id, **args)
                    self.assertIs(out['result'].get('success'), False, out)
                    self.assertTrue(out['result'].get('proposal_unconfirmed'), out)
                    attempt = [a for tool, a in self.wire.events[event_start:] if tool == 'memory_proposal_submit']
                    self.assertEqual(len(attempt), 1)
                    self.assertIsNone(self.wire.drop)
                    principal = self.env.principal('proposer')
                    proposal_id = proposals.proposal_id_for(self.env.namespace, self.env.workspace,
                                                            principal.principal_id, attempt[0]['request_id'])
                    self.assertEqual(self.env.aggregate.get(proposal_id)['status'], 'pending')
                    self.assertEqual(self.env.authority_backend.documents, before)
                    proposal_list = self.call('memory_proposal_list', {}, 'proposer')
                    self.assertEqual([p['proposal_id'] for p in proposal_list['proposals']
                                      if p['status'] == 'pending'], [proposal_id])
                    preview = self.preview(proposal_id)
                    self.assertEqual(self.pending(self.host(origin, action, call_id, **args), op), proposal_id)
                    expired = datetime.fromisoformat(preview['expires_at']) + timedelta(seconds=1)
                    with patch.object(proposals, '_utcnow', return_value=expired):
                        self.assertEqual(self.pending(self.host(origin, action, call_id, **args), op), proposal_id)
                        expired_decision = self.call('memory_proposal_decide', self.decision_args(preview), 'reviewer')
                        self.assertIn('conflict', expired_decision['error'])
                        earlier = datetime.now(timezone.utc)
                        fresh = self.preview(proposal_id)  # New preview with a distinct future expiry.
                    self.assertLess(earlier, expired)
                    submits = [a for tool, a in self.wire.events[event_start:] if tool == 'memory_proposal_submit']
                    self.assertEqual(submits, attempt * 3)
                    self.assertEqual(self.env.authority_backend.documents, before)
                    self.assertEqual([p['proposal_id'] for p in self.call(
                        'memory_proposal_list', {}, 'proposer')['proposals']
                        if p['status'] == 'pending'], [proposal_id])
                    decision = self.decision_args(fresh)
                    self.wire.drop = 'memory_proposal_decide'
                    with self.assertRaises(http.client.RemoteDisconnected):
                        self.call('memory_proposal_decide', decision, 'reviewer', via_wire=True)
                    committed = self.env.report()
                    self.assertIsNone(self.wire.drop)
                    audit = committed['audit']
                    self.assertEqual(sum(e['operation'] == 'proposal_decide' and
                                         e['details'].get('proposal_id') == proposal_id for e in audit), 1)
                    replay = self.call('memory_proposal_decide', decision, 'reviewer')
                    self.assertTrue(replay['replayed'], replay)
                    self.assertEqual(replay['revision'], final_revision)
                    memory_id = replay['target'] if memory_id is None else memory_id
                    self.assertEqual(replay['target'], memory_id)
                    snapshot = committed['authority'][memory_id]['_source']
                    self.assertEqual(snapshot['revision'], final_revision)
                    self.assertEqual(snapshot['state'], 'forgotten' if op == 'forget' else 'active')
                    def memory_rows(documents):
                        return {ident: row for ident, row in documents.items()
                                if row['_source'].get('state') in {'active', 'forgotten'}}

                    old_rows, new_rows = map(memory_rows, (before, committed['authority']))
                    self.assertEqual(set(new_rows), set(old_rows) | {memory_id})
                    self.assertEqual({k: v for k, v in new_rows.items() if k != memory_id},
                                     {k: v for k, v in old_rows.items() if k != memory_id})
                    if op != 'forget':
                        self.assertEqual(snapshot['content'], original if op == 'add' else edited)
                    self.assertEqual(self.env.aggregate.get(proposal_id)['audit'][0]['actor'],
                                     self.env.principal('reviewer').principal_id)
                    self.assertEqual(len(self.env.aggregate.get(proposal_id)['audit']), 1)
                    with patch.object(proposals, '_utcnow', return_value=
                                      datetime.fromisoformat(fresh['expires_at']) + timedelta(seconds=1)):
                        lookup = {'proposal_id': proposal_id, 'request_id': decision['request_id']}
                        self.assertIn('request_denied', self.call('memory_proposal_receipt', lookup, 'proposer')['error'])
                        receipt = self.call('memory_proposal_receipt', lookup, 'receipt')
                        self.assertTrue(receipt['read_only'] and receipt['committed'], receipt)
                        self.assertEqual(receipt['receipt']['resulting_revision'], final_revision)
                        self.assertNotIn('content', receipt['receipt'])
                    self.assertEqual(self.env.report(), committed)
                    self.assertEqual(self.env.audit.read(), audit)


if __name__ == '__main__':
    logging.disable(logging.CRITICAL)
    unittest.main()
