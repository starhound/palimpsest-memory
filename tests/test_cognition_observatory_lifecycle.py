"""Private operator Observatory management of scoped working-set lifecycle state.

Everything runs against the real Store, real credential registry, real lifecycle Engine and the
real HTTP handlers (and Chromium when PALIMPSEST_COGNITION_CHROME is set). Data is synthetic.
"""
import hashlib
import http.client
import json
import os
import socket
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import ClassVar
from unittest.mock import patch
from urllib.parse import urlsplit

from palimpsest.candidate_adjudication import CandidateAdjudicator, PersonalPolicy
from palimpsest.cognition_bridge import default_sidecar
from palimpsest.cognition_lifecycle import MaintenancePolicy
from palimpsest.opensearch_aggregate import OpenSearchAggregate
from palimpsest.opensearch_authority import OpenSearchAuthority
from palimpsest.opensearch_candidates import OpenSearchCandidateService
from palimpsest.security import CredentialRegistry

from adapters import cognition_http, local_ui
from adapters.cognition_http import Lifecycle
from palimpsest.store import Store
from tests.test_opensearch_authority import Embeddings
from tests.test_opensearch_protected_review import SearchFixture

NS, WS = 'synthetic', 'adjudicate-test'
UI = {'X-Palimpsest-UI': '1'}
OWNER = 'owner-one'


def adjudication_fixture(namespace=NS, workspace=WS):
    repo = OpenSearchAggregate(SearchFixture('lc-candidates', index_uuid='cand-' + workspace), namespace, workspace)
    repo.initialize()
    service = OpenSearchCandidateService(repo)
    authority = OpenSearchAuthority(SearchFixture('lc-authority', index_uuid='auth-' + workspace),
                                    Embeddings(), namespace, workspace)
    authority.initialize()
    return service, CandidateAdjudicator(service, authority)


class Base(unittest.TestCase):
    policy: ClassVar[dict | None] = {'authorized_by': 'operator-one', 'recheck': True, 'interval_s': 60}
    with_adjudicator = False

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = Store(self.root / 'source.db', NS, WS)
        self.ids = [self.store.remember(f'Cedar release uses blue paper {i}.', 'user')['id'] for i in (1, 2, 3)]
        for ident in self.ids:
            self.store.provenance_repair(ident, source_ref='tests/test_cognition_observatory_lifecycle.py')
        registry = CredentialRegistry(self.store)
        self.reader = registry.provision('reader', 'fixture', WS)
        self.manager = registry.provision('manager', 'fixture', WS, 'admin')
        self.service = self.adjudicator = None
        if self.with_adjudicator:
            self.service, self.adjudicator = adjudication_fixture()
        self.state_dir = self.root / 'engine-state'
        self.start()

    def start(self, **extra):
        policy = None if self.policy is None else MaintenancePolicy.from_mapping(self.policy)
        self.starts = getattr(self, 'starts', 0) + 1
        self.skew = 0.0
        self.life = Lifecycle(self.state_dir, policy, self.adjudicator, lambda: time.time() + self.skew)
        self.browser = self.enterContext(local_ui.Viewer(
            0, local_ui.Backend('http://127.0.0.1:1', self.reader['token']), self.root / f'code{self.starts}',
            admin_backend=local_ui.Backend('http://127.0.0.1:1', self.manager['token']),
            admin_code_file=self.root / f'admin-code{self.starts}', cognition_store=self.store,
            cognition_lifecycle=self.life, **extra))
        self.origin = f'http://127.0.0.1:{self.browser.server_port}'
        self.tab = self.login()
        self.admin_login(self.tab)

    # -- HTTP -------------------------------------------------------------------------------
    def wire(self, app, path, body=None, **headers):
        peer, server = socket.socketpair()
        errors = []

        def handle():
            with server:
                try:
                    app.RequestHandlerClass(server, ('127.0.0.1', 1), app)
                except Exception as exc:
                    errors.append(exc)

        runner = threading.Thread(target=handle)
        runner.start()
        with peer:
            peer.settimeout(8)
            raw = json.dumps(body).encode() if body is not None else b''
            method = 'POST' if body is not None else 'GET'
            meta = {'Host': f'127.0.0.1:{app.server_port}', 'Connection': 'close',
                    **({'Content-Length': str(len(raw)), 'Content-Type': 'application/json'} if raw else {}),
                    **headers}
            packet = f'{method} {path} HTTP/1.1\r\n' + ''.join(f'{k}: {v}\r\n' for k, v in meta.items()) + '\r\n'
            peer.sendall(packet.encode() + raw)
            reply = http.client.HTTPResponse(peer)
            reply.begin()
            payload = reply.read()
        runner.join(8)
        self.assertFalse(runner.is_alive())
        if errors:
            raise errors[0]
        return reply, json.loads(payload) if reply.getheader('Content-Type') == 'application/json' else payload

    def login(self):
        reply, _ = self.wire(self.browser, '/api/login', {'code': self.browser.code}, **UI)
        self.assertEqual(reply.status, 200)
        return reply.getheader('Set-Cookie').split(';')[0]

    def admin_login(self, tab):
        reply, _ = self.wire(self.browser, '/api/admin-login', {'code': self.browser.admin_code}, Cookie=tab, **UI)
        self.assertEqual(reply.status, 200)

    def call(self, action, args=None, *, tab=None, origin=True, **headers):
        extra = {'Origin': origin if isinstance(origin, str) else self.origin} if origin else {}
        return self.wire(self.browser, '/api/cognition', {'action': action, 'args': args or {}},
                         Cookie=tab or self.tab, **UI, **extra, **headers)

    def reviewed(self, query='cedar', tab=None):
        _, preview = self.call('preview', {'query': query}, tab=tab)
        self.assertEqual(preview['status'], 'ok', preview)
        _, view = self.call('view', {'handle': preview['handle'], 'operation': 'refs', 'args': {}}, tab=tab)
        self.assertEqual(view['status'], 'ok', view)
        return preview

    def bind(self, preview, name='set-a', request='req-1', **kwargs):
        return self.call('lifecycle.bind', {'handle': preview['handle'], 'set_id': name,
                                            'request_id': request, 'confirm': True}, **kwargs)

    def stored(self, table='cog_lc_sets'):
        path = self.state_dir / 'engine.db'
        if not path.exists():
            return None
        with sqlite3.connect(path) as db:
            return db.execute(f'SELECT count(*) FROM {table}').fetchone()[0]

    def sets(self):
        reply, data = self.call('lifecycle.status')
        self.assertEqual(reply.status, 200)
        return data


class OperatorLifecycle(Base):
    def test_status_before_any_action_is_real_and_binds_nothing(self):
        self.assertTrue(self.call('status')[1]['lifecycle'])
        data = self.sets()
        self.assertEqual((data['status'], data['sets']), ('ok', []))
        maintenance = data['maintenance']
        self.assertTrue(maintenance['configured'] and maintenance['active'])
        self.assertEqual(maintenance['authorized_by'], 'operator-one')
        self.assertTrue(maintenance['switches']['recheck'])
        self.assertFalse(maintenance['switches']['approve_unique'])
        self.assertEqual(self.call('lifecycle.history')[1], {'status': 'ok', 'history': {
            'state': 'not_configured', 'entries': []}})
        # Discovery, preview, review and status never auto-bind anything.
        self.reviewed()
        self.assertEqual(self.sets()['sets'], [])
        self.assertEqual(self.stored(), 0)
        self.assertFalse(default_sidecar(self.store).exists())

    def test_explicit_confirmed_bind_pins_exact_reviewed_revisions(self):
        preview = self.reviewed()
        _, bad = self.call('lifecycle.bind', {'handle': preview['handle'], 'set_id': 'set-a', 'request_id': 'r'})
        self.assertEqual(bad, {'status': 'selection_unavailable'})  # no confirm
        for confirm in (False, 'true', 1):
            self.assertEqual(self.call('lifecycle.bind', {'handle': preview['handle'], 'set_id': 'set-a',
                                                         'request_id': 'r', 'confirm': confirm})[1],
                             {'status': 'selection_unavailable'})
        self.assertEqual(self.bind(preview, origin=False)[0].status, 403)
        self.assertEqual(self.bind(preview, name='bad name')[1], {'status': 'selection_unavailable'})
        self.assertIsNone(self.stored())  # every refusal happened before any state was created
        reply, done = self.bind(preview)
        self.assertEqual((reply.status, done['status'], done['generation']), (200, 'bound', 1))
        self.assertEqual(done['refs'], preview['refs'])
        data = self.sets()
        self.assertEqual([(s['set_id'], s['state']) for s in data['sets']], [('set-a', 'active')])
        self.assertEqual(data['sets'][0]['refs'], preview['refs'])
        self.assertNotIn('Cedar release', json.dumps(data))
        # Idempotent replay and no overwrite.
        self.assertEqual(self.bind(preview)[1]['status'], 'bound')
        self.assertEqual(self.bind(preview, request='req-2')[1], {'status': 'conflict'})
        self.assertEqual(self.stored(), 1)
        self.assertFalse(default_sidecar(self.store).exists())  # the sidecar binding stays separate

    def test_bind_requires_review_and_fresh_revisions(self):
        _, preview = self.call('preview', {'query': 'cedar'})
        self.assertEqual(self.bind(preview)[1], {'status': 'selection_changed'})  # never reviewed
        self.assertEqual(self.bind({'handle': 'x' * 43})[1], {'status': 'selection_unavailable'})
        preview = self.reviewed()
        with self.store.transaction() as db:
            db.execute('UPDATE memories SET provenance_version=? WHERE id=?', ('moved', self.ids[0]))
        self.assertEqual(self.bind(preview)[1], {'status': 'selection_changed'})
        self.assertEqual(self.stored(), 0)
        self.assertEqual(self.bind(self.reviewed(), name='set-b')[1]['status'], 'bound')

    def test_handle_is_bound_to_the_browser_session(self):
        preview = self.reviewed()
        other = self.login()
        self.admin_login(other)
        self.assertEqual(self.bind(preview, tab=other)[1], {'status': 'selection_unavailable'})
        self.assertEqual(self.stored(), 0)

    def test_recheck_invalidates_on_changed_evidence_and_forget_clears(self):
        self.bind(self.reviewed())
        _, ok = self.call('lifecycle.recheck', {'set_id': 'set-a', 'confirm': True})
        self.assertEqual(ok['status'], 'ok')
        recorded = self.sets()['sets'][0]['schedule']
        self.assertEqual(recorded['last_status'], 'ok')
        self.assertEqual(self.call('lifecycle.recheck', {'set_id': 'missing', 'confirm': True})[1],
                         {'status': 'not_found'})
        with self.store.transaction() as db:
            db.execute('UPDATE memories SET provenance_version=? WHERE id=?', ('moved', self.ids[0]))
        _, invalid = self.call('lifecycle.recheck', {'set_id': 'set-a', 'confirm': True})
        self.assertEqual(invalid['status'], 'invalidated')
        row = self.sets()['sets'][0]
        self.assertEqual((row['state'], row['refs'], row['schedule']), ('invalidated', [], None))
        self.assertEqual(row['invalid'][0]['reason'], 'revision_changed')
        self.assertEqual(self.call('lifecycle.forget', {'set_id': 'set-a', 'request_id': 'f1', 'confirm': True})[1],
                         {'status': 'forgotten', 'set_id': 'set-a'})
        self.assertEqual(self.sets()['sets'][0]['state'], 'forgotten')
        self.assertEqual(self.call('lifecycle.forget', {'set_id': 'set-a', 'request_id': 'f2'})[1],
                         {'status': 'selection_unavailable'})  # confirm is mandatory

    def test_sets_of_another_scope_are_never_listed_or_acted_on(self):
        self.bind(self.reviewed())
        with sqlite3.connect(self.state_dir / 'engine.db') as db:
            row = db.execute('SELECT payload FROM cog_lc_sets').fetchone()[0]
            foreign = json.loads(row)
            foreign['owner'] = 'f' * 64
            db.execute('INSERT INTO cog_lc_sets VALUES(?,?,?)', ('foreign-set', 1, json.dumps(foreign)))
        self.assertEqual([s['set_id'] for s in self.sets()['sets']], ['set-a'])
        self.assertEqual(self.call('lifecycle.recheck', {'set_id': 'foreign-set', 'confirm': True})[1]['status'],
                         'scope_mismatch')
        self.assertEqual(self.call('lifecycle.forget', {'set_id': 'foreign-set', 'request_id': 'x',
                                                        'confirm': True})[1]['status'], 'forgotten')

    def test_maintenance_runs_only_on_explicit_confirmed_request_under_policy(self):
        self.bind(self.reviewed())
        self.assertEqual(self.call('lifecycle.tick', {})[1], {'status': 'selection_unavailable'})
        before = self.sets()['sets'][0]['schedule']
        self.assertIsNone(before['last_checked'])
        self.skew = before['next_due'] - time.time() + 1  # the set is now due
        _, report = self.call('lifecycle.tick', {'confirm': True})
        self.assertEqual(report['status'], 'ok')
        self.assertEqual(report['recheck'], [{'set_id': 'set-a', 'status': 'ok'}])
        self.assertEqual(self.sets()['sets'][0]['schedule']['last_status'], 'ok')

    def test_no_policy_means_no_maintenance(self):
        self.policy = None
        self.start()
        self.bind(self.reviewed())
        self.assertFalse(self.sets()['maintenance']['configured'])
        self.assertEqual(self.call('lifecycle.tick', {'confirm': True})[1], {'status': 'disabled'})
        self.assertIsNone(self.sets()['sets'][0]['schedule']['last_checked'])

    def test_expired_policy_is_inactive(self):
        self.policy = {'authorized_by': 'operator-one', 'recheck': True, 'expires_at': 1.0}
        self.start()
        self.assertFalse(self.sets()['maintenance']['active'])
        self.assertEqual(self.call('lifecycle.tick', {'confirm': True})[1], {'status': 'disabled'})


class NoOperatorAuthority(Base):
    def test_public_or_read_only_viewer_has_no_lifecycle_capability(self):
        read_only = self.login()  # ordinary dashboard session, no management login
        self.assertFalse(self.call('status', tab=read_only)[1]['lifecycle'])
        self.assertFalse(self.call('status', tab=read_only)[1]['can_bind'])
        preview = self.reviewed(tab=read_only)
        calls = [('lifecycle.status', {}), ('lifecycle.history', {}), ('lifecycle.tick', {'confirm': True}),
                 ('lifecycle.recheck', {'set_id': 'set-a', 'confirm': True}),
                 ('lifecycle.forget', {'set_id': 'set-a', 'request_id': 'r', 'confirm': True}),
                 ('lifecycle.bind', {'handle': preview['handle'], 'set_id': 'set-a', 'request_id': 'r',
                                     'confirm': True})]
        for action, args in calls:
            for origin in (True, False):
                reply, body = self.call(action, args, tab=read_only, origin=origin)
                self.assertEqual((reply.status, body), (403, {'status': 'selection_unavailable'}), action)
        self.assertIsNone(self.stored())
        self.assertFalse(self.state_dir.exists())

    def test_unauthenticated_and_cross_origin_requests_are_refused(self):
        for tab in ('', 'pm_session=invalid'):
            self.assertEqual(self.wire(self.browser, '/api/cognition', {'action': 'lifecycle.status', 'args': {}},
                                       Cookie=tab, Origin=self.origin, **UI)[0].status, 401)
        self.assertEqual(self.call('lifecycle.status', origin='https://untrusted.example')[0].status, 403)

    def test_viewer_without_lifecycle_wiring_reports_needs_configuration(self):
        self.browser.cognition_lifecycle = None
        self.assertFalse(self.call('status')[1]['lifecycle'])
        self.assertEqual(self.call('lifecycle.status')[1], {'state': 'needs_configuration',
                                                            'reason': 'lifecycle_not_configured'})
        self.assertIsNone(self.stored())

    def test_lifecycle_needs_the_private_management_store(self):
        with self.assertRaises(ValueError):
            local_ui.Viewer(0, local_ui.Backend('http://127.0.0.1:1', 't'), self.root / 'c2',
                            cognition_lifecycle=self.life)
        with self.assertRaises(ValueError):
            local_ui.Viewer(0, local_ui.Backend('http://127.0.0.1:1', 't'), self.root / 'c3',
                            admin_backend=local_ui.Backend('http://127.0.0.1:1', 'a'),
                            admin_code_file=self.root / 'a3', cognition_store=self.store,
                            cognition_lifecycle=object())

    def test_ordinary_viewer_without_cognition_store_is_unchanged(self):
        ordinary = self.enterContext(local_ui.Viewer(0, local_ui.Backend('http://127.0.0.1:1', 'synthetic'),
                                                     self.root / 'plain-code'))
        reply, _ = self.wire(ordinary, '/api/login', {'code': ordinary.code}, **UI)
        tab = reply.getheader('Set-Cookie').split(';')[0]
        origin = f'http://127.0.0.1:{ordinary.server_port}'
        reply, body = self.wire(ordinary, '/api/cognition', {'action': 'lifecycle.status', 'args': {}},
                                Cookie=tab, Origin=origin, **UI)
        self.assertEqual((reply.status, body), (403, {'status': 'selection_unavailable'}))
        self.assertEqual(self.wire(ordinary, '/cognition', Cookie=tab)[0].status, 200)


class DelayedDenial(Base):
    def test_logout_during_status_withholds_everything(self):
        self.bind(self.reviewed())
        real = cognition_http._sets

        def slow(engine):
            result = real(engine)
            self.wire(self.browser, '/api/logout', {}, Cookie=self.tab, **UI)  # same session, mid-flight
            return result

        with patch.object(cognition_http, '_sets', slow):
            reply, body = self.call('lifecycle.status')
        self.assertEqual((reply.status, body), (401, {'status': 'selection_unavailable'}))
        self.assertEqual(self.call('lifecycle.status')[0].status, 401)

    def test_revoked_management_credential_withholds_state_mid_flight(self):
        self.bind(self.reviewed())
        real = cognition_http._sets

        def slow(engine):
            result = real(engine)
            with self.store._connection(write=True) as db:
                db.execute('UPDATE credentials SET revoked_at=? WHERE id=?', ('2026-01-01T00:00:00Z',
                                                                           self.manager['credential_id']))
            return result

        with patch.object(cognition_http, '_sets', slow):
            _, body = self.call('lifecycle.status')
        self.assertEqual(body, {'status': 'selection_unavailable'})
        self.assertNotIn('set-a', json.dumps(body))
        self.assertEqual(self.call('lifecycle.status')[1], {'status': 'selection_unavailable'})

    def test_credential_revoked_after_review_denies_the_bind(self):
        preview = self.reviewed()
        with self.store._connection(write=True) as db:
            db.execute('UPDATE credentials SET revoked_at=? WHERE id=?', ('2026-01-01T00:00:00Z',
                                                                       self.manager['credential_id']))
        _, body = self.bind(preview)
        self.assertEqual(body, {'status': 'selection_unavailable'})
        self.assertEqual(self.stored(), None if not (self.state_dir / 'engine.db').exists() else 0)

    def test_management_lease_expiry_after_review_denies_the_bind(self):
        preview = self.reviewed()
        key = hashlib.sha256(self.tab.split('=', 1)[1].encode()).hexdigest()
        with self.browser.lock:
            self.browser.admin_sessions.pop(key)
        reply, _ = self.bind(preview)
        self.assertEqual(reply.status, 403)
        self.assertIsNone(self.stored())
        self.assertFalse(self.call('status')[1]['lifecycle'])

    def test_logout_between_check_and_response_never_returns_bind_result(self):
        preview = self.reviewed()
        real = cognition_http.Engine.bind

        def late(engine, *args, **kwargs):
            # A real logout cannot interleave here (it needs the host lock held by the mutation);
            # a revoked credential can, and must discard the reply.
            result = real(engine, *args, **kwargs)
            with self.store._connection(write=True) as db:
                db.execute('UPDATE credentials SET revoked_at=? WHERE id=?', ('2026-01-01T00:00:00Z',
                                                                           self.manager['credential_id']))
            return result

        with patch.object(cognition_http.Engine, 'bind', late):
            _, body = self.bind(preview)
        self.assertEqual(body, {'status': 'selection_unavailable'})
        self.assertNotIn('refs', body)


class RecordedHistory(Base):
    with_adjudicator = True
    policy: ClassVar[dict | None] = {'authorized_by': 'operator-one', 'recheck': True, 'adjudicate': True, 'approve_unique': True,
              'consolidate_duplicates': True, 'personal_owner': OWNER}

    def capture(self, turn, fact):
        result = self.service.capture(turn, 'source text for ' + turn, [fact], request_id='cap-' + turn,
                                      owner_actor=OWNER)
        return result['candidates'][0]['id']

    def test_history_lists_only_recorded_decisions(self):
        first = self.capture('t1', 'Orchid shelf is green.')
        second = self.capture('t2', '  Orchid   shelf is green. ')
        pending = self.capture('t3', 'Lily pond is deep.')
        policy = PersonalPolicy('operator-one', OWNER, approve_unique=True, consolidate_duplicates=True)
        self.adjudicator.adjudicate(first, policy)
        self.adjudicator.adjudicate(second, policy)
        history = self.call('lifecycle.history')[1]['history']
        self.assertEqual(history['state'], 'ok')
        by_id = {e['candidate_id']: e for e in history['entries']}
        self.assertEqual(set(by_id), {first, second})  # the undecided candidate has no invented record
        self.assertNotIn(pending, by_id)
        self.assertEqual(by_id[first]['outcome']['decision'], 'approved')
        self.assertEqual(by_id[first]['outcome']['vector'], {'model': 'fixture-v1', 'dimension': 2})
        self.assertEqual(by_id[second]['action'], 'reject_duplicate')
        self.assertEqual(by_id[second]['outcome'], {
            'decision': 'rejected_duplicate', 'duplicate_of': by_id[first]['outcome']['authority_memory_id']})
        self.assertEqual(by_id[second]['authorized_by'], 'operator-one')
        self.assertNotIn('Orchid', json.dumps(history))  # identifiers and receipts, never content

    def test_interrupted_decision_shows_intent_without_a_made_up_outcome(self):
        cid = self.capture('t1', 'Orchid shelf is green.')
        policy = PersonalPolicy('operator-one', OWNER, approve_unique=True)
        with patch.object(self.adjudicator, '_vector_receipt', side_effect=RuntimeError('crash')):
            with self.assertRaises(RuntimeError):
                self.adjudicator.adjudicate(cid, policy)
        entry = self.call('lifecycle.history')[1]['history']['entries'][0]
        self.assertEqual((entry['candidate_id'], entry['action']), (cid, 'approve'))
        self.assertIsNone(entry['outcome'])

    def test_adjudicator_for_another_scope_is_not_shown(self):
        service, other = adjudication_fixture(NS, 'other-workspace')
        service.capture('t1', 'source', ['Orchid shelf is green.'], request_id='cap', owner_actor=OWNER)
        self.adjudicator = other
        self.start()
        self.assertEqual(self.call('lifecycle.history')[1]['history'], {'state': 'scope_mismatch', 'entries': []})
        self.assertTrue(self.sets()['maintenance']['adjudicator_configured'])

    def test_tick_runs_the_authorized_adjudication_and_history_records_it(self):
        cid = self.capture('t1', 'Orchid shelf is green.')
        self.assertEqual(self.call('lifecycle.history')[1]['history']['entries'], [])
        _, report = self.call('lifecycle.tick', {'confirm': True})
        self.assertEqual(report['status'], 'ok')
        self.assertEqual([r['candidate_id'] for r in report['adjudicate']], [cid])
        entries = self.call('lifecycle.history')[1]['history']['entries']
        self.assertEqual([(e['candidate_id'], e['outcome']['decision']) for e in entries], [(cid, 'approved')])


@unittest.skipUnless(os.environ.get('PALIMPSEST_COGNITION_CHROME'), 'Chromium fixture not selected')
class ChromiumLifecycle(Base):
    def route(self, requests):
        def dispatch(route):
            request = route.request
            parsed = urlsplit(request.url)
            if f'{parsed.scheme}://{parsed.netloc}' != self.origin:
                return route.abort()
            body = request.post_data_json if request.method == 'POST' else None
            headers = {key.title(): value for key, value in request.all_headers().items()
                       if key in {'cookie', 'origin', 'x-palimpsest-ui'}}
            if 'X-Palimpsest-Ui' in headers:
                headers['X-Palimpsest-UI'] = headers.pop('X-Palimpsest-Ui')
            reply, data = self.wire(self.browser, parsed.path, body, **headers)
            requests.append((parsed.path, body and body.get('action'), reply.status))
            return route.fulfill(status=reply.status, headers={k: v for k, v in reply.getheaders()
                                 if k.lower() in {'content-type', 'content-security-policy', 'cache-control'}},
                                 body=data if isinstance(data, bytes) else json.dumps(data))
        return dispatch

    def test_operator_flow_read_only_session_and_logout(self):
        from playwright.sync_api import expect, sync_playwright

        requests, failures = [], []
        read_only = self.login()
        with sync_playwright() as engine:
            browser = engine.chromium.launch(executable_path=os.environ['PALIMPSEST_COGNITION_CHROME'],
                                             args=['--disable-background-networking', '--no-first-run'])
            try:
                # 1. A read-only dashboard session never sees any management surface.
                ro = browser.new_context(viewport={'width': 1280, 'height': 900})
                ro.add_cookies([dict(name='pm_session', value=read_only.split('=', 1)[1], url=self.origin,
                                     httpOnly=True, sameSite='Strict')])
                ro.route('**/*', self.route(requests))
                page = ro.new_page()
                page.on('pageerror', lambda e: failures.append(str(e)))
                page.goto(self.origin + '/cognition')
                expect(page.locator('#state')).to_contain_text('Available')
                expect(page.locator('#lifecycle')).to_be_hidden()
                expect(page.locator('#access-audit')).to_contain_text('Not exposed to this session')
                self.assertFalse([r for r in requests if r[1] and r[1].startswith('lifecycle.')])
                ro.close()

                # 2. The management session sees stored state and acts only on explicit confirmation.
                context = browser.new_context(viewport={'width': 1280, 'height': 900})
                context.add_cookies([dict(name='pm_session', value=self.tab.split('=', 1)[1], url=self.origin,
                                          httpOnly=True, sameSite='Strict')])
                context.route('**/*', self.route(requests))
                page = context.new_page()
                page.on('pageerror', lambda e: failures.append(str(e)))
                page.on('dialog', lambda dialog: dialog.accept())
                page.goto(self.origin + '/cognition')
                expect(page.locator('#lifecycle')).to_be_visible()
                expect(page.locator('#lifecycle-sets')).to_contain_text('No working sets are recorded')
                expect(page.locator('#lifecycle-maintenance')).to_contain_text('operator-one')
                expect(page.locator('#access-audit')).to_contain_text('No candidate adjudicator')
                self.assertEqual(self.stored(), 0)  # opening the page binds nothing

                page.get_by_label('Recall query').fill('cedar')
                page.get_by_role('button', name='Preview exact revisions').click()
                expect(page.locator('#lifecycle-bind')).to_be_hidden()  # not before reviewing sources
                page.get_by_role('button', name='Review source text').click()
                expect(page.locator('#lifecycle-bind')).to_be_visible()
                expect(page.locator('#lifecycle-bind-button')).to_be_disabled()
                page.locator('#lifecycle-name').fill('browser-set')
                expect(page.locator('#lifecycle-bind-button')).to_be_disabled()  # still needs confirmation
                page.locator('#lifecycle-bind-confirm').check()
                page.locator('#lifecycle-bind-button').click()
                expect(page.locator('#notice')).to_contain_text('browser-set pinned')
                expect(page.locator('#lifecycle-sets')).to_contain_text('browser-set')
                expect(page.locator('#lifecycle-sets')).to_contain_text('generation 1')
                self.assertEqual(self.stored(), 1)

                page.get_by_role('button', name='Recheck exactly').click()
                expect(page.locator('#notice')).to_contain_text('Recheck of browser-set: ok.')
                expect(page.locator('#lifecycle-sets')).to_contain_text('last check ok')

                page.locator('#lifecycle-tick-confirm').check()
                page.locator('#lifecycle-tick').click()
                expect(page.locator('#notice')).to_contain_text('Maintenance pass finished')

                page.get_by_role('button', name='Forget').click()
                expect(page.locator('#notice')).to_contain_text('Forget of browser-set: forgotten.')
                expect(page.locator('#lifecycle-sets')).to_contain_text('forgotten')

                # 3. Delayed denial: a successful response is held, then the session is signed out.
                page.evaluate("""() => {
                    const send = window.fetch.bind(window);
                    window.fetch = async (...args) => {
                        const response = await send(...args);
                        if (args[0] === '/api/cognition' && String(args[1].body).includes('lifecycle.status')) {
                            const decode = response.json.bind(response);
                            response.json = async () => {
                                const data = await decode();
                                await new Promise(resolve => { window.releaseView = resolve; document.body.dataset.held = 'yes'; });
                                return data;
                            };
                        }
                        return response;
                    };
                }""")
                page.get_by_role('button', name='Refresh stored state').click()
                expect(page.locator('body')).to_have_attribute('data-held', 'yes')
                page.locator('#logout').click()
                expect(page.locator('#state')).to_have_text('Signed out.')
                page.evaluate('window.releaseView()')
                page.evaluate('new Promise(resolve => requestAnimationFrame(resolve))')
                expect(page.locator('#lifecycle')).to_be_hidden()
                for selector in ('#lifecycle-sets', '#lifecycle-maintenance', '#lifecycle-history'):
                    self.assertEqual(page.locator(selector).text_content(), '')
                self.assertEqual(self.call('lifecycle.status')[0].status, 401)
                self.assertEqual(failures, [])
            finally:
                browser.close()

    def test_denial_after_page_load_clears_management_surface(self):
        from playwright.sync_api import expect, sync_playwright

        requests, failures = [], []
        with sync_playwright() as engine:
            browser = engine.chromium.launch(executable_path=os.environ['PALIMPSEST_COGNITION_CHROME'],
                                             args=['--disable-background-networking', '--no-first-run'])
            try:
                context = browser.new_context(viewport={'width': 1280, 'height': 900})
                context.add_cookies([dict(name='pm_session', value=self.tab.split('=', 1)[1], url=self.origin,
                                          httpOnly=True, sameSite='Strict')])
                context.route('**/*', self.route(requests))
                page = context.new_page()
                page.on('pageerror', lambda e: failures.append(str(e)))
                page.goto(self.origin + '/cognition')
                expect(page.locator('#lifecycle')).to_be_visible()
                expect(page.locator('#lifecycle-history-state')).to_contain_text('No candidate adjudicator')
                key = hashlib.sha256(self.tab.split('=', 1)[1].encode()).hexdigest()
                with self.browser.lock:  # management lease expires; the dashboard session survives
                    self.browser.admin_sessions.pop(key)
                page.get_by_role('button', name='Refresh stored state').click()
                expect(page.locator('#notice')).to_contain_text('Request refused')
                expect(page.locator('#lifecycle')).to_be_hidden()
                self.assertEqual(page.locator('#lifecycle-sets').text_content(), '')
                self.assertEqual(failures, [])
            finally:
                browser.close()


if __name__ == '__main__':
    unittest.main()
