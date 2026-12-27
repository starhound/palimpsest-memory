"""Opt-in ASGI integration: real profile settings, read client and synthetic MCP authority."""
import json
import os
import tempfile
import unittest
from email.message import Message
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from urllib.request import OpenerDirector
from urllib.response import addinfourl


@unittest.skipUnless(os.environ.get('PALIMPSEST_TEST_DASHBOARD_PREVIEW') == '1', 'requires compatible Hermes and FastAPI')
class PrivatePreview(unittest.TestCase):
    def test_owner_preview_and_late_refusal(self):
        from fastapi import FastAPI
        from starlette.testclient import TestClient
        from hermes_cli.dashboard_auth.base import Session
        from hermes_cli.dashboard_auth import registry
        from integrations.hermes.plugin.dashboard import plugin_api as api
        from adapters.opensearch_authority_mcp import AuthorityCredentials, create_authority_app
        from palimpsest.opensearch_authority import OpenSearchAuthority
        from tests.test_opensearch_authority import Embeddings, OpenSearchFixture

        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        directory = root / 'plugins/palimpsest'
        directory.mkdir(parents=True)
        token = root / 'reader'
        token.write_text('r' * 32)
        token.chmod(0o600)
        endpoint = 'http://127.0.0.1:15301/mcp'
        (directory / 'authority.json').write_text(json.dumps(dict(endpoint=endpoint, namespace='demo',
            workspace='desk', read_token_file=str(token))))
        (directory / 'authority.json').chmod(0o600)
        self.enterContext(patch.object(api, '_active_home', return_value=root))
        owner = Session('owner', '', '', 'tenant', 'fixture', 9999999999, 'test-only', '')
        current = [owner]
        from hermes_cli.dashboard_auth.middleware import gated_auth_middleware
        from unittest.mock import Mock
        provider = Mock()
        provider.name = 'fixture'
        provider.supports_session = True
        provider.verify_session.side_effect = lambda *, access_token: current[0] if access_token == 'test-only' else None
        self.enterContext(patch.dict(registry._providers, {'fixture': provider}, clear=True))
        app = FastAPI()
        app.state.auth_required = True
        app.middleware('http')(gated_auth_middleware)
        app.include_router(api.router, prefix='/api/plugins/palimpsest')
        client = self.enterContext(TestClient(app))
        self.assertEqual(client.post('/api/plugins/palimpsest/cognition/preview', json={'query': 'paper'}).status_code, 401)
        client.cookies.set('hermes_session_at', 'test-only')
        def preview(**extra):
            return client.post('/api/plugins/palimpsest/cognition/preview', json={'query': 'paper', **extra})

        store = OpenSearchAuthority(OpenSearchFixture(), Embeddings(), 'demo', 'desk')
        store.initialize()
        ident = store.remember('Paper label release version one.', 'user')['id']
        auth = AuthorityCredentials('r' * 32, 'w' * 32, 'desk')
        server = create_authority_app(store, auth, enable_exact_revision_metadata=True)
        mcp = self.enterContext(TestClient(server, base_url=endpoint, client=('127.0.0.1', 12345)))
        calls = []
        def local(request, *, timeout):
            self.assertEqual(request.full_url, endpoint)
            payload = json.loads(request.data)
            name = payload.get('params', {}).get('name', payload['method'])
            calls.append(name)
            reply = mcp.post(endpoint, content=request.data, headers=dict(request.header_items()))
            headers = Message()
            headers['Content-Type'] = reply.headers['content-type']
            if name == 'memory_select_retained_revision' and revoke:
                if revoke == 'rotate':
                    grant.write_text(grant.read_text().replace('\"one\"', '\"two\"'))
                else:
                    current[0] = None
            return addinfourl(BytesIO(reply.content), headers, endpoint, reply.status_code)

        self.enterContext(patch.object(OpenerDirector, 'open', side_effect=local))
        revoke = False
        denied = preview()
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(denied.headers['cache-control'], 'no-store')
        self.assertEqual(denied.json(), {'detail': 'Preview unavailable'})
        self.assertNotIn(ident, denied.text)
        self.assertNotIn('paper', denied.text)
        self.assertNotIn('test-only', denied.text)
        grant = root / 'cognition-owner.json'
        def allow(user):
            grant.write_text(json.dumps(dict(provider='fixture', user_id=user, org_id='tenant',
                home=str(root), namespace='demo', workspace='desk', endpoint=endpoint, generation='one')))
            grant.chmod(0o600)
        allow('other')
        self.assertEqual(preview().status_code, 403)
        allow('owner')
        self.assertEqual(preview(actor='owner').status_code, 422)
        self.assertEqual(calls, [])
        response = preview()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers['cache-control'], 'no-store')
        refs = response.json()['refs']
        self.assertEqual(refs[0]['id'], ident)
        self.assertRegex(refs[0]['revision'], r'^[a-f0-9]{64}$')
        self.assertEqual(set(refs[0]), {'id', 'revision'})
        self.assertEqual(set(response.json()), {'refs'})
        self.assertIn('memory_select_retained_revision', calls)
        revoke = 'rotate'
        self.assertEqual(preview().status_code, 403)
        allow('owner')
        revoke = True
        response = preview()
        self.assertEqual(response.status_code, 403)
        self.assertNotIn(ident, response.text)
        current[0] = owner
        calls.clear()
        with patch('palimpsest.cognition.AuthorityClient.cognition_identity', return_value=None):
            self.assertEqual(preview().status_code, 403)
        self.assertEqual(calls, [])
