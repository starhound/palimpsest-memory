import hashlib
import http.client
import json
import os
from pathlib import Path
import socket
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from adapters import global_http, local_ui
from palimpsest.cognition_bridge import default_sidecar


class CognitionSurfaces(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.api = self.enterContext(global_http.serve(self.root / 'source.db', '127.0.0.1', 0, 'synthetic-owner'))
        self.service = self.api.RequestHandlerClass.service
        store = self.service.store
        self.ident = store.remember('Cedar release uses blue paper.', 'user')['id']
        store.provenance_repair(self.ident, source_ref='tests/test_cognition_surfaces.py')
        backend = local_ui.Backend('http://127.0.0.1:1', 'synthetic-owner')
        self.browser = self.enterContext(local_ui.Viewer(0, backend, self.root / 'fixture-code'))
        self.tab = self.login()
        self.relay = self.enterContext(patch.object(backend, '_request', side_effect=self.forward))

    def wire(self, app, path, body=None, **headers):
        # The actual HTTP parser and handlers, without starting either service.
        peer, server = socket.socketpair()
        address = ('127.0.0.1', 1)
        errors = []

        def handle():
            with server:
                try:
                    app.RequestHandlerClass(server, address, app)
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
        reply, _ = self.wire(self.browser, '/api/login', {'code': self.browser.code}, **{'X-Palimpsest-UI': '1'})
        self.assertEqual(reply.status, 200)
        return reply.getheader('Set-Cookie').split(';')[0]

    def forward(self, path, data):
        reply, result = self.wire(self.api, path, data, Authorization='Bearer synthetic-owner')
        self.assertEqual(reply.status, 200)
        self.assertEqual(reply.getheader('Cache-Control'), 'no-store')
        return result['result']

    def view(self, data, **headers):
        return self.wire(self.browser, '/api/cognition', data, Cookie=self.tab,
                         **{'X-Palimpsest-UI': '1', **headers})

    def test_browser_defaults_to_authenticated_preview_without_opening_storage(self):
        self.assertEqual(self.wire(self.browser, '/api/cognition', {'action': 'status', 'args': {}},
                                   **{'X-Palimpsest-UI': '1'})[0].status, 401)
        page, html = self.wire(self.browser, '/cognition', Cookie=self.tab)
        self.assertEqual(page.status, 200)
        self.assertIn(b'Cognition', html)
        self.assertEqual(self.relay.call_count, 0)
        reply, state = self.view({'action': 'status', 'args': {}})
        self.assertEqual(reply.status, 200)
        self.assertEqual(state['state'], 'available')
        _, preview = self.view({'action': 'preview', 'args': {'query': 'cedar'}})
        self.assertEqual(preview['refs'][0]['id'], self.ident)
        _, value = self.view({'action': 'view', 'args': {'handle': preview['handle'], 'operation': 'retrieve',
                                                         'args': {'query': 'cedar'}}})
        self.assertEqual(value['result']['refs'][0]['id'], self.ident)
        self.assertEqual(value['storage'], 'preview_only')
        self.assertFalse(default_sidecar(self.service.store).exists())

    def test_browser_reauth_and_scope_are_checked_on_every_request(self):
        _, preview = self.view({'action': 'preview', 'args': {'query': 'cedar'}})
        args = {'action': 'view', 'args': {'handle': preview['handle'], 'operation': 'refs', 'args': {}}}
        second = self.login()
        self.assertEqual(self.wire(self.browser, '/api/cognition', args, Cookie=second,
                                   **{'X-Palimpsest-UI': '1'})[1], {'status': 'selection_unavailable'})
        self.assertEqual(self.view(args, Origin='https://untrusted.example')[0].status, 403)
        key = hashlib.sha256(self.tab.split('=', 1)[1].encode()).hexdigest()
        with self.browser.lock:
            self.browser.sessions.pop(key)
        self.assertEqual(self.view(args)[0].status, 401)

    def test_explicit_opt_out_never_calls_backend(self):
        with patch.dict('os.environ', {'PALIMPSEST_COGNITION': '0'}):
            self.assertEqual(self.view({'action': 'status', 'args': {}})[1], {'state': 'disabled'})
            self.assertEqual(self.view({'action': 'preview', 'args': {'query': 'cedar'}})[1], {'state': 'disabled'})
        self.relay.assert_not_called()
        self.assertFalse(default_sidecar(self.service.store).exists())

    def test_separate_browser_management_accepts_only_the_repreviewed_revision(self):
        store = self.service.store
        token = self.service.security.provision('manager', 'fixture', store.workspace, 'admin')['token']
        backend = local_ui.Backend('http://127.0.0.1:1', 'synthetic-owner')
        manager = local_ui.Backend('http://127.0.0.1:1', token)
        self.browser = self.enterContext(local_ui.Viewer(0, backend, self.root / 'local-code',
            admin_backend=manager, admin_code_file=self.root / 'local-admin-code', cognition_store=store))
        self.tab = self.login()
        origin = f'http://127.0.0.1:{self.browser.server_port}'
        self.assertEqual(self.view({'action': 'bind', 'args': {'handle': 'unknown'}}, Origin=origin)[0].status, 403)
        admin_reply, _ = self.wire(self.browser, '/api/admin-login', {'code': self.browser.admin_code},
                                   Cookie=self.tab, **{'X-Palimpsest-UI': '1'})
        self.assertEqual(admin_reply.status, 200)
        self.assertTrue(self.view({'action': 'status', 'args': {}})[1]['can_bind'])

        def preview():
            value = self.view({'action': 'preview', 'args': {'query': 'cedar'}})[1]
            handle = value['handle']
            reviewed = self.view({'action': 'view', 'args': {'handle': handle, 'operation': 'refs', 'args': {}}})[1]
            self.assertEqual(reviewed['result']['items'][0]['id'], self.ident)
            return value

        old = preview()
        with store.transaction() as db:
            db.execute('UPDATE memories SET provenance_version=? WHERE id=?', ('new-provenance', self.ident))
        before = {p.name: p.read_bytes() for p in self.root.glob('source.db*') if p.is_file()}
        bind = {'action': 'bind', 'args': {'handle': old['handle']}}
        self.assertEqual(self.view(bind)[0].status, 403)  # POST Origin is mandatory for mutation.
        self.assertEqual(self.view(bind, Origin=origin)[1], {'status': 'selection_changed'})
        self.assertEqual({p.name: p.read_bytes() for p in self.root.glob('source.db*') if p.is_file()}, before)
        target = default_sidecar(store)
        self.assertFalse(target.exists())
        new = preview()
        self.assertNotEqual(old['refs'], new['refs'])
        bind['args']['handle'] = new['handle']
        outcomes = []
        barrier = threading.Barrier(2)

        def confirm():
            barrier.wait(2)
            outcomes.append(self.view(bind, Origin=origin)[1])

        threads = [threading.Thread(target=confirm) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(8)
            self.assertFalse(thread.is_alive())
        self.assertCountEqual(outcomes, [{'status': 'ok', 'refs': new['refs']}, {'status': 'already_bound'}])
        self.assertEqual(sorted(p.name for p in target.iterdir()), ['cognition.db'])
        self.relay.assert_not_called()

    @unittest.skipUnless(os.environ.get('PALIMPSEST_COGNITION_CHROME'), 'Chromium fixture not selected')
    def test_chromium_review_stale_then_confirm_new_revision(self):
        from playwright.sync_api import expect, sync_playwright

        store = self.service.store
        token = self.service.security.provision('manager', 'browser-test', store.workspace, 'admin')['token']
        backend = local_ui.Backend('http://127.0.0.1:1', 'synthetic-owner')
        manager = local_ui.Backend('http://127.0.0.1:1', token)
        self.browser = self.enterContext(local_ui.Viewer(0, backend, self.root / 'chrome-code',
            admin_backend=manager, admin_code_file=self.root / 'chrome-admin-code', cognition_store=store))
        self.tab = self.login()
        admin, _ = self.wire(self.browser, '/api/admin-login', {'code': self.browser.admin_code},
                             Cookie=self.tab, **{'X-Palimpsest-UI': '1'})
        self.assertEqual(admin.status, 200)
        origin = f'http://127.0.0.1:{self.browser.server_port}'
        requests = []
        deny_receipt = {'enabled': False}

        def dispatch(route):
            request = route.request
            parsed = urlsplit(request.url)
            if f'{parsed.scheme}://{parsed.netloc}' != origin:
                return route.abort()
            body = request.post_data_json if request.method == 'POST' else None
            headers = {key.title(): value for key, value in request.all_headers().items()
                       if key in {'cookie', 'origin', 'x-palimpsest-ui'}}
            if 'X-Palimpsest-Ui' in headers:
                headers['X-Palimpsest-UI'] = headers.pop('X-Palimpsest-Ui')
            if deny_receipt['enabled'] and body and body.get('action') == 'receipt':
                requests.append((parsed.path, 'receipt-denied'))
                return route.fulfill(status=403, headers={'Content-Type': 'application/json'},
                                     body='{"status":"denied"}')
            reply, data = self.wire(self.browser, parsed.path, body, **headers)
            requests.append((parsed.path, body and body.get('action')))
            return route.fulfill(status=reply.status, headers={key: value for key, value in reply.getheaders()
                                  if key.lower() in {'content-type', 'content-security-policy', 'cache-control'}},
                                 body=data if isinstance(data, bytes) else json.dumps(data))

        with sync_playwright() as engine:
            browser = engine.chromium.launch(executable_path=os.environ['PALIMPSEST_COGNITION_CHROME'],
                args=['--disable-background-networking', '--disable-sync', '--no-first-run'])
            try:
                context = browser.new_context(viewport={'width': 390, 'height': 844}, has_touch=True)
                context.add_cookies([dict(name='pm_session', value=self.tab.split('=', 1)[1],
                                          url=origin, httpOnly=True, sameSite='Strict')])
                context.route('**/*', dispatch)
                page = context.new_page()
                failures = []
                page.on('pageerror', lambda error: failures.append(str(error)))
                page.goto(origin + '/cognition')
                expect(page.get_by_role('heading', name='Cognition', exact=True)).to_be_visible()
                expect(page.locator('#state')).to_contain_text('Available')
                self.assertFalse(default_sidecar(store).exists())
                self.assertEqual([a for _, a in requests if a], ['status'])

                def review():
                    page.get_by_label('Recall query').fill('cedar')
                    page.get_by_role('button', name='Preview exact revisions').click()
                    page.get_by_role('button', name='Review source text').click()
                    expect(page.locator('#result')).to_contain_text('Cedar release')
                    expect(page.get_by_role('button', name='Save this exact working set')).to_be_enabled()
                    return page.locator('#refs').inner_text()

                empty_query = page.get_by_label('Recall query')
                empty_query.fill('no-synthetic-match')
                page.get_by_role('button', name='Preview exact revisions').click()
                expect(page.locator('#notice')).to_contain_text('No eligible source matched')
                expect(page.locator('#review')).to_be_hidden()
                self.assertEqual(page.locator('#result').text_content(), '')
                receipt_button = page.get_by_role('button', name='Inspect evidence receipt')
                old = review()
                receipt_button.focus()
                receipt_button.press('Enter')
                expect(page.locator('#result')).to_contain_text('measured_candidates')
                expect(page.locator('#result')).to_contain_text('configured_candidates')
                self.assertNotIn('Cedar release', page.locator('#result').inner_text())
                receipt_data = json.loads(page.locator('#result').inner_text())
                citation_revision = receipt_data['evidence'][0]['revision']
                page.get_by_role('button', name=f'{self.ident} · revision {citation_revision}').click()
                expect(page.locator('#receipt-citations')).to_contain_text('Cedar release uses blue paper.')
                for scheme in ('light', 'dark'):
                    page.emulate_media(color_scheme=scheme)
                    self.assertIn(scheme, page.locator('html').evaluate(
                        "element => getComputedStyle(element).colorScheme"))
                self.assertEqual(page.locator('body').evaluate(
                    "element => element.scrollWidth <= window.innerWidth"), True)
                with store.transaction() as conn:
                    conn.execute('UPDATE memories SET provenance_version=? WHERE id=?', ('browser-new', self.ident))
                receipt_button.click()
                expect(page.locator('#notice')).to_contain_text('Source revisions changed')
                expect(page.locator('#review')).to_be_hidden()
                expect(page.locator('#receipt-citations')).to_be_hidden()
                self.assertEqual(page.locator('#result').text_content(), '')
                self.assertEqual(page.locator('#refs').text_content(), '')
                self.assertFalse(default_sidecar(store).exists())
                new = review()
                self.assertNotEqual(new, old)
                page.get_by_role('button', name='Save this exact working set').click()
                expect(page.locator('#notice')).to_contain_text('saved locally')
                page.get_by_label('Operation', exact=True).select_option('retrieve')
                page.get_by_role('button', name='Read selected evidence').click()
                expect(page.locator('#notice')).to_have_text('Bound working set.')
                expect(page.locator('#result')).to_contain_text('Cedar release')
                page.get_by_role('button', name='Record helpful').click()
                expect(page.locator('#notice')).to_have_text('Feedback recorded locally.')
                self.assertEqual([a for _, a in requests if a].count('bind'), 1)
                self.assertEqual([a for _, a in requests if a].count('receipt'), 2)
                denied = context.new_page()
                denied.goto(origin + '/cognition')
                denied.get_by_label('Recall query').fill('cedar')
                denied.get_by_role('button', name='Preview exact revisions').click()
                deny_receipt['enabled'] = True
                denied.get_by_role('button', name='Inspect evidence receipt').click()
                expect(denied.locator('#notice')).to_have_text('Request refused.')
                expect(denied.locator('#review')).to_be_hidden()
                self.assertEqual([action for _, action in requests].count('receipt-denied'), 1)
                self.assertEqual(denied.locator('#result').text_content(), '')
                self.assertEqual(denied.locator('#refs').text_content(), '')
                deny_receipt['enabled'] = False
                other = context.new_page()
                other.on('pageerror', lambda error: failures.append(str(error)))
                other.goto(origin + '/cognition')
                other.get_by_label('Recall query').fill('cedar')
                other.get_by_role('button', name='Preview exact revisions').click()
                other.get_by_role('button', name='Review source text').click()
                expect(other.locator('#result')).to_contain_text('Cedar release')
                # Hold a real, successfully authorized response after transport.
                # Aborting the fetch alone cannot stop a queued continuation.
                page.set_viewport_size({'width': 1440, 'height': 900})
                page.evaluate("""() => {
                    const send = window.fetch.bind(window);
                    window.fetch = async (...args) => {
                        const response = await send(...args);
                        if (args[0] === '/api/cognition') {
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
                page.get_by_role('button', name='Review source text').click()
                expect(page.locator('body')).to_have_attribute('data-held', 'yes')
                expect(page.locator('#logout')).to_be_visible(timeout=2000)
                page.locator('#logout').click()
                expect(page.locator('#state')).to_have_text('Signed out.')
                self.assertEqual(self.view({'action': 'status', 'args': {}})[0].status, 401)
                # An already open tab still has its cookie, but the session was revoked.
                other.get_by_role('button', name='Review source text').click()
                expect(other.locator('#notice')).to_contain_text('Sign in again')
                expect(other.locator('#review')).to_be_hidden()
                self.assertEqual(other.locator('#refs').text_content(), '')
                self.assertEqual(other.locator('#result').text_content(), '')
                page.evaluate('window.releaseView()')
                page.evaluate('new Promise(resolve => requestAnimationFrame(resolve))')
                for selector in ('#result', '#refs', '#transition-from', '#transition-to'):
                    self.assertEqual(page.locator(selector).text_content(), '')
                self.assertEqual(page.locator('#query').input_value(), '')
                self.assertTrue(page.locator('#preview-button').is_disabled())
                self.assertEqual(failures, [])
            finally:
                browser.close()


class HermesCognitionDiscovery(unittest.TestCase):
    @unittest.skipUnless(os.environ.get('PALIMPSEST_CAPTURE_HERMES_SOURCE'),
                         'requires the prepared Hermes native fixture, not the context-hook checkout')
    def test_native_discovery_does_not_admit_source_access_from_tool_args(self):
        from integrations.hermes.authority import PalimpsestProvider
        provider = PalimpsestProvider()
        with (patch.dict(os.environ, {'PALIMPSEST_COGNITION': '1'}),
              patch.object(provider, '_authority', side_effect=AssertionError('must not resolve credentials'))):
            tools = {tool['name'] for tool in provider.get_tool_schemas()}
            self.assertEqual({t for t in tools if 'cognition' in t}, {'palimpsest_cognition_status'})
            # A provider that was never initialized for a profile has no turn to admit and no credentials.
            unavailable = {'status': 'unavailable', 'reason': 'provider_unavailable'}
            self.assertEqual(json.loads(provider.handle_tool_call('palimpsest_cognition_status', {})), unavailable)
            self.assertEqual(json.loads(provider.handle_tool_call('palimpsest_cognition_status',
                             {'owner': 'fixture', 'session_id': 'fixture', 'confirm': True})), unavailable)
        with patch.dict(os.environ, {'PALIMPSEST_COGNITION': '0'}):
            self.assertEqual(json.loads(provider.handle_tool_call('palimpsest_cognition_status', {})),
                             {'state': 'disabled'})
