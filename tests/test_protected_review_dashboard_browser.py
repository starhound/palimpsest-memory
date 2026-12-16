"""Opt-in Chromium acceptance: no shared profile or external network."""
from datetime import timedelta
import hashlib
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from palimpsest import candidate_review
from tests.test_protected_review_dashboard_authority import (
    _count, _principal, _propose, _sqlite, authority_fixture,
)
from tests.test_protected_review_dashboard_http import listener


def search(fixture, query):
    result = fixture['service'].dispatch('search', {'query': query, 'limit': 5, 'prefetch': False},
                                         principal=_principal(fixture, 'reader'))
    return result['results']


def revise_fixture(fixture, id_, text):
    # Test-only simulation of a newer candidate revision, retaining valid source evidence.
    with _sqlite(fixture['db']) as conn:
        session, provenance = conn.execute(
            'SELECT session,provenance FROM semantic_candidates WHERE id=?', (id_,)).fetchone()
        source = json.loads(provenance)
        base = (f"explicit:{fixture['namespace']}:{fixture['workspace']}:{session}:"
                f"{source['source']}:{source['source_hash']}:{hashlib.sha256(text.encode()).hexdigest()[:16]}")
        conn.execute('UPDATE semantic_candidates SET content=?, idempotency_key=? WHERE id=?',
                     (text, hashlib.sha256(base.encode()).hexdigest(), id_))


@unittest.skipUnless(os.environ.get('PALIMPSEST_REVIEW_CHROME'), 'opt in with PALIMPSEST_REVIEW_CHROME')
class DashboardBrowserTests(unittest.TestCase):
    def test_desktop_mobile_exact_revision_stale_recovery_and_read_only_receipt(self):
        from playwright.sync_api import sync_playwright, expect

        with authority_fixture() as f, listener(f) as server, sync_playwright() as playwright:
            browser = playwright.chromium.launch(executable_path=os.environ['PALIMPSEST_REVIEW_CHROME'],
                                                 args=['--disable-dev-shm-usage'])
            for width, height in ((1440, 1000), (390, 844)):
                with self.subTest(width=width):
                    adjective = 'Cobalt' if width == 1440 else 'Crimson'
                    old = f'{adjective} garnet revision alpha. <img src="/no" onerror="alert(1)">'
                    new = f'{adjective} garnet revision bravo with verified changes.'
                    candidate = _propose(f, old, source=f'inert-review-source-{width}')[0]
                    id_ = candidate['id']
                    self.assertEqual(search(f, adjective + ' garnet'), [])
                    context = browser.new_context(ignore_https_errors=True, viewport={'width': width, 'height': height},
                                                  is_mobile=width == 390, has_touch=width == 390)
                    context.route('**/*', lambda route: route.continue_() if route.request.url.startswith(server.origin + '/') else route.abort())
                    page = context.new_page()
                    errors, methods, assets = [], [], []
                    page.on('pageerror', lambda error: errors.append(str(error)))
                    page.on('console', lambda message: errors.append(message.text) if message.type == 'error' and not message.text.startswith('Failed to load resource:') else None)
                    page.on('request', lambda req: methods.append((req.method, req.url.split(server.origin, 1)[-1])))
                    page.on('response', lambda response: assets.append(response) if response.url.rsplit('/', 1)[1] in ('', 'app.js', 'style.css') else None)
                    page.goto(server.origin + '/review/')
                    code = server.issue(f['records']['reviewer']['token'])
                    page.get_by_label('Review code').fill(code)
                    page.get_by_label('Review code').press('Enter')
                    expect(page.get_by_label('Proposal ID')).to_be_focused()
                    page.get_by_label('Proposal ID').fill(id_)
                    page.get_by_label('Proposal ID').press('Enter')
                    expect(page.get_by_role('button', name='Approve', exact=True)).to_be_enabled()
                    expect(page.locator('#preview-title')).to_be_focused()
                    self.assertEqual(page.locator('#proposal-content').text_content(), candidate['content'])
                    expect(page.locator('#proposal-source')).to_have_text(candidate['source'])
                    self.assertEqual(page.locator('#proposal-content img').count(), 0)
                    rev_a = page.locator('dt').filter(has_text='Revision').locator('xpath=following-sibling::dd[1]').text_content()
                    self.assertTrue(page.evaluate('document.documentElement.scrollWidth === innerWidth'))
                    evidence = os.environ.get('PALIMPSEST_REVIEW_EVIDENCE')
                    if evidence:
                        page.screenshot(path=str(Path(evidence) / f'preview-{width}.png'), full_page=True)
                    if width == 1440:
                        prior_memory = _count(f['db'], 'memories')
                        revise_fixture(f, id_, new)
                        # Native Tab and Enter move through the preview to the decision.
                        for _ in range(8):
                            if page.evaluate('document.activeElement.id') == 'approve':
                                break
                            page.keyboard.press('Tab')
                        expect(page.get_by_role('button', name='Approve', exact=True)).to_be_focused()
                        page.keyboard.press('Enter')
                        expect(page.locator('#stale')).to_be_visible()
                        expect(page.get_by_role('button', name='Approve', exact=True)).to_be_disabled()
                        self.assertEqual(_count(f['db'], 'memories'), prior_memory)
                        self.assertEqual(_count(f['db'], 'promotion_events'), 0)
                        self.assertEqual(_count(f['db'], 'candidate_review_events'), 0)
                        self.assertEqual(search(f, adjective + ' garnet'), [])
                        if evidence:
                            page.screenshot(path=str(Path(evidence) / 'stale-1440.png'), full_page=True)
                        page.get_by_role('button', name='Preview proposal').click()
                        expect(page.locator('#proposal-content')).to_have_text(new)
                        self.assertNotEqual(page.locator('dt').filter(has_text='Revision').locator('xpath=following-sibling::dd[1]').text_content(), rev_a)
                        self.assertEqual(_count(f['db'], 'memories'), prior_memory)
                        # Let the authority commit, then lose the response at the browser.
                        from adapters.protected_review_dashboard import ReviewHandler

                        original = ReviewHandler._respond
                        dropped = []

                        def lose_response(handler, status, payload, *args):
                            if status == 201 and handler.path == f'/review/{id_}/decision':
                                dropped.append(payload['event_id'])
                                handler.close_connection = True
                                return
                            original(handler, status, payload, *args)

                        with patch.object(ReviewHandler, '_respond', lose_response):
                            page.get_by_role('button', name='Approve', exact=True).click()
                            expect(page.locator('#status')).to_contain_text('Receipt found: approved')
                        self.assertEqual(len(dropped), 1)
                        expect(page.locator('#status')).to_contain_text(dropped[0])
                        self.assertEqual(methods.count(('POST', f'/review/{id_}/decision')), 2)  # A and explicit B, no retry.
                        self.assertEqual(methods.count(('GET', f'/review/{id_}/decision')), 1)
                        self.assertEqual([hit['content'] for hit in search(f, adjective + ' garnet')], [new])
                        self.assertEqual(_count(f['db'], 'memories'), prior_memory + 1)
                    else:
                        page.get_by_role('button', name='Reject', exact=True).tap()
                        expect(page.locator('#status')).to_contain_text('Decision recorded: rejected')
                        self.assertEqual(search(f, adjective + ' garnet'), [])
                    self.assertEqual(len({r.url for r in assets}), 3)
                    leaked = [code, *(record['token'] for record in f['records'].values())]
                    for response in assets:
                        asset = response.text()
                        self.assertFalse(any(secret in asset for secret in leaked))
                    page.reload()
                    expect(page.get_by_role('button', name='Read decision receipt')).to_be_enabled()
                    page.get_by_label('Proposal ID').fill(id_)
                    page.get_by_role('button', name='Read decision receipt').click()
                    expect(page.locator('#status')).to_contain_text('Receipt found:')
                    if evidence:
                        page.screenshot(path=str(Path(evidence) / f'receipt-{width}.png'), full_page=True)
                    self.assertEqual(errors, [])
                    self.assertEqual(page.evaluate('[localStorage.length, sessionStorage.length, document.cookie]'), [0, 0, ''])
                    for value in context.cookies():
                        self.assertTrue(value['httpOnly'] and value['secure'])
                    context.close()
            browser.close()

    def test_expiry_and_revocation_are_presented_as_refusals(self):
        from playwright.sync_api import sync_playwright, expect

        with authority_fixture() as f, listener(f) as server, sync_playwright() as playwright:
            browser = playwright.chromium.launch(executable_path=os.environ['PALIMPSEST_REVIEW_CHROME'])
            context = browser.new_context(ignore_https_errors=True)
            page = context.new_page()
            page.goto(server.origin + '/review/')
            page.get_by_label('Review code').fill(server.issue(f['records']['reviewer']['token']))
            page.get_by_label('Review code').press('Enter')
            for mode in ('expired', 'revoked'):
                id_ = _propose(f, f'Distinct {mode} fixture for safe refusal.')[0]['id']
                page.get_by_label('Proposal ID').fill(id_)
                page.get_by_role('button', name='Preview proposal').click()
                expect(page.get_by_role('button', name='Approve', exact=True)).to_be_enabled()
                if mode == 'expired':
                    with patch.object(candidate_review, '_utcnow', return_value=candidate_review._utcnow() + timedelta(seconds=301)):
                        page.get_by_role('button', name='Approve', exact=True).click()
                        expect(page.locator('#stale')).to_be_visible()
                else:
                    with _sqlite(f['db']) as conn:
                        conn.execute('DELETE FROM protected_review_grants WHERE principal_id=?',
                                     (_principal(f, 'reviewer').principal_id,))
                    page.get_by_role('button', name='Approve', exact=True).click()
                    expect(page.locator('#status')).to_contain_text('not permitted')
                self.assertEqual(_count(f['db'], 'memories'), 0)
            context.close()
            browser.close()
