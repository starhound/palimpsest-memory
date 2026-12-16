"""Approval boundary through the actual SQLite MCP dispatcher, independent of any client plugin."""
import hashlib
import http.client
import json
import unittest

from tests.protected_review_fixture import protected_fixture


def call(fixture, role, name, args):
    host, port = fixture['endpoint'].split('://', 1)[1].split('/', 1)[0].split(':')
    conn = http.client.HTTPConnection(host, int(port), timeout=10)
    try:
        body = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                'params': {'name': name, 'arguments': args}}
        conn.request('POST', '/mcp', json.dumps(body), {
            'Authorization': 'Bearer ' + fixture[role], 'Content-Type': 'application/json',
            'Accept': 'application/json, text/event-stream',
        })
        response = conn.getresponse()
        if response.status != 200:
            raise AssertionError(response.status)
        return json.loads(response.read())['result']
    finally:
        conn.close()


def payload(result):
    return json.loads(result['content'][0]['text'])


def propose(fixture, role, text):
    result = call(fixture, role, 'candidate_propose_batch', {
        'content': text, 'source': 'probe:agent-approval', 'facts': [text],
        'category': 'general', 'session': 'probe',
    })
    candidate = payload(result)['candidates'][0]
    return {'id': candidate['id'], 'confirmed_content_sha256': hashlib.sha256(candidate['content'].encode()).hexdigest()}


class ProtectedReviewAuthorityTests(unittest.TestCase):
    def test_agent_credential_denied_approval_real_and_absent_proposal(self):
        with protected_fixture('alpha') as alpha:
            args = propose(alpha, 'proposer', 'The release codename for project Delta is Delta Lantern.')
            for role in ('proposer', 'writer'):
                real = call(alpha, role, 'candidate_review_approve', args)
                absent = call(alpha, role, 'candidate_review_approve',
                              dict(args, id='00000000-0000-4000-8000-000000000000'))
                self.assertTrue(real['isError'])
                self.assertEqual(real['content'][0]['text'], '{"error":"request_denied"}')
                self.assertEqual(real, absent)
            state = payload(call(alpha, 'proposer', 'semantic_candidate_inspect', {'id': args['id']}))
            self.assertEqual(state['status'], 'pending')
            search = call(alpha, 'reader', 'memory_search', {'query': 'Delta Lantern', 'limit': 5, 'prefetch': False})
            self.assertEqual(payload(search)['results'], [])

    def test_legacy_writer_can_propose_and_approve_outside_protected_mode(self):
        with protected_fixture('alpha', protected=False) as alpha:
            text = 'Legacy shared trust codename is Amber Lantern.'
            args = propose(alpha, 'writer', text)
            approved = payload(call(alpha, 'writer', 'candidate_review_approve', args))
            self.assertEqual(approved['status'], 'approved')
            search = call(alpha, 'reader', 'memory_search', {'query': 'Amber Lantern', 'limit': 5, 'prefetch': False})
            self.assertEqual([row['content'] for row in payload(search)['results']], [text])
