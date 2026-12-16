"""Exercise the standalone review boundary over real TLS and protected SQLite."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import http.client
import json

import secrets
import ssl
import subprocess
import threading
import unittest
import uuid
from unittest.mock import patch

from tests.test_protected_review_dashboard_authority import (
    _count, _propose, authority_fixture,
)


@contextmanager
def listener(f):
    from adapters.protected_review_dashboard import serve

    root = f['root']
    cert, key = root / 'cert.pem', root / 'key.pem'
    subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes',
                    '-days', '1', '-subj', '/CN=127.0.0.1', '-addext',
                    'subjectAltName=IP:127.0.0.1', '-keyout', str(key), '-out', str(cert)],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
    server = serve(f['authority'], 0, cert, key)
    server.test_cert = cert
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)
        assert not thread.is_alive()


class Client:
    def __init__(self, server):
        self.server = server
        self.cookie = None
        self.csrf = None

    def call(self, method, path, payload=None, headers=None):
        request = {'Sec-Fetch-Site': 'same-origin'}
        if method == 'POST':
            request.update({'Origin': self.server.origin, 'Content-Type': 'application/json'})
        if self.cookie:
            request['Cookie'] = self.cookie
        if self.csrf:
            request['X-Palimpsest-Review-CSRF'] = self.csrf
        request.update(headers or {})
        host, port = self.server.server_address
        context = ssl.create_default_context(cafile=str(self.server.test_cert))
        with_connection = http.client.HTTPSConnection(host, port, timeout=8, context=context)
        try:
            data = json.dumps(payload) if isinstance(payload, dict) else payload
            with_connection.request(method, path, data, request)
            response = with_connection.getresponse()
            raw = response.read()
            return response.status, response.headers, json.loads(raw) if response.headers.get_content_type() == 'application/json' else raw
        finally:
            with_connection.close()

    def login(self, fixture, name):
        return self.login_code(self.server.issue(fixture['records'][name]['token']))

    def login_code(self, code):
        status, headers, result = self.call('POST', '/review/session', {'code': code})
        assert status == 200, (status, result)
        self.cookie = headers['Set-Cookie'].split(';', 1)[0]
        self.csrf = result['csrf']
        return headers['Set-Cookie']

    def preview(self, id_):
        return self.call('GET', '/review/' + id_)

    def decision(self, id_, token, decision='approve', key=None, headers=None, **extra):
        return self.call('POST', f'/review/{id_}/decision',
                         {'review_token': token, 'decision': decision, **extra},
                         {'Idempotency-Key': key or str(uuid.uuid4()), **(headers or {})})

    def receipt(self, id_):
        return self.call('GET', f'/review/{id_}/decision')


class DashboardHTTPTests(unittest.TestCase):
    def test_approval_requires_review_session_and_exact_same_origin_intent(self):
        with authority_fixture() as f, listener(f) as server:
            id_ = _propose(f, 'The garnet dashboard uniquely approves this fixture.')[0]['id']
            agent, client = Client(server), Client(server)
            for ref in (id_, str(uuid.uuid4())):
                status, _, body = agent.decision(ref, secrets.token_urlsafe(32), headers={
                    'Authorization': 'Bearer ' + f['records']['proposer']['token']})
                self.assertEqual((status, body), (401, {'error': 'unauthenticated'}))
            cookie = client.login(f, 'reviewer')
            for marker in ('Secure', 'HttpOnly', 'SameSite=Strict', 'Path=/review/'):
                self.assertIn(marker, cookie)
            self.assertNotIn('Domain=', cookie)
            status, headers, preview = client.preview(id_)
            self.assertEqual(status, 200)
            self.assertEqual(headers['Cache-Control'], 'no-store')
            self.assertIn("frame-ancestors 'none'", headers['Content-Security-Policy'])
            self.assertNotIn('review_envelope_sha256', preview)
            token = preview['review_token']
            for bad in ({'Origin': 'https://elsewhere.invalid'}, {'Sec-Fetch-Site': 'same-site'},
                        {'X-Palimpsest-Review-CSRF': 'wrong'}):
                status, _, body = client.decision(id_, token, headers=bad)
                self.assertEqual((status, body), (403, {'error': 'request_denied'}))
            self.assertEqual(client.decision(id_, token, reviewer='someone')[0], 400)
            self.assertEqual(_count(f['db'], 'memories'), 0)
            key = str(uuid.uuid4())
            result = client.decision(id_, token, key=key)
            self.assertEqual(result[0], 201, result[2])
            self.assertEqual(client.receipt(id_)[2], result[2])
            finished = client.preview(id_)
            self.assertEqual((finished[0], finished[2]), (404, {'error': 'not_found'}))
            replay = client.decision(id_, token, key=key)
            self.assertEqual((replay[0], replay[2]), (200, result[2]))
            self.assertEqual(client.decision(id_, token, decision='reject', key=key)[0], 409)
            self.assertEqual(_count(f['db'], 'memories'), 1)
            self.assertEqual(_count(f['db'], 'promotion_events'), 1)
            self.assertEqual(_count(f['db'], 'candidate_review_events'), 1)

    def test_foreign_project_and_absent_have_identical_public_responses(self):
        from palimpsest.service import Service
        from palimpsest.store import Store

        with authority_fixture() as f, listener(f) as server:
            other = dict(f, workspace='beta')
            other['service'] = Service(Store(f['db'], f['namespace'], 'beta'),
                                       require_principal=True, protected_review=True)
            other['records'] = {'proposer': other['service'].security.provision_protected(
                'beta-proposer', 'synthetic', 'beta', 'proposal_submit')}
            id_ = _propose(other, 'Private text in a separate verified project.')[0]['id']
            client = Client(server)
            client.login(f, 'reviewer')
            absent = str(uuid.uuid4())
            for call in (client.preview, client.receipt, lambda ref: client.decision(ref, secrets.token_urlsafe(32))):
                foreign, missing = call(id_), call(absent)
                self.assertEqual((foreign[0], list(foreign[1].items()), foreign[2]),
                                 (missing[0], list(missing[1].items()), missing[2]))
                self.assertEqual((foreign[0], foreign[2]), (404, {'error': 'not_found'}))

    def test_two_distinct_reviewers_race_and_exact_replay_only_reads(self):
        with authority_fixture() as f, listener(f) as server:
            clients = [Client(server), Client(server)]
            for client, actor in zip(clients, ('reviewer', 'reviewer_two')):
                client.login(f, actor)
            id_ = _propose(f, 'A concurrently reviewed amber compass.')[0]['id']
            tokens = [client.preview(id_)[2]['review_token'] for client in clients]
            decisions = ['approve', 'reject']
            keys = [str(uuid.uuid4()), str(uuid.uuid4())]
            fence = threading.Barrier(2, timeout=8)

            def action(i):
                fence.wait()
                return clients[i].decision(id_, tokens[i], decisions[i], keys[i])

            with ThreadPoolExecutor(2) as pool:
                results = list(pool.map(action, range(2)))
            self.assertEqual(sorted(result[0] for result in results), [201, 409])
            winner = 0 if results[0][0] == 201 else 1
            receipt = results[winner][2]
            self.assertEqual(_count(f['db'], 'memories'), int(receipt['state'] == 'approved'))
            self.assertEqual(_count(f['db'], 'promotion_events'), int(receipt['state'] == 'approved'))
            self.assertEqual(_count(f['db'], 'candidate_review_events') +
                             _count(f['db'], 'candidate_review_rejections'), 1)
            with patch.object(f['authority'], 'decide', side_effect=AssertionError('decision retried')) as decide:
                replay = clients[winner].decision(id_, tokens[winner], decisions[winner], keys[winner])
                self.assertEqual((replay[0], replay[2]), (200, receipt))
                decide.assert_not_called()
            self.assertEqual(clients[1 - winner].receipt(id_)[0], 404)

    def test_duplicate_json_and_single_use_signin(self):
        from adapters.protected_review_authority import ReviewError

        with authority_fixture() as f, listener(f) as server:
            first, second = Client(server), Client(server)
            with self.assertRaises(ReviewError) as denied:
                server.issue(f['records']['proposer']['token'])
            self.assertEqual(denied.exception.status, 403)
            code = server.issue(f['records']['reviewer']['token'])
            reply = first.call('POST', '/review/session', b'{"code":"foo","code":"bar"}')
            self.assertEqual((reply[0], reply[2]), (400, {'error': 'invalid_request'}))
            first.login_code(code)
            reply = second.call('POST', '/review/session', {'code': code})
            self.assertEqual((reply[0], reply[2]), (401, {'error': 'unauthenticated'}))
