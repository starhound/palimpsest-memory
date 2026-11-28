"""Independent settings security gates; synthetic principals and disposable DBs."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
from pathlib import Path
import threading
import unittest
from unittest.mock import patch

from tests import test_admin_settings as fixture
from adapters import palimpsest_mcp as mcp
from adapters import palimpsest_mcp_http as transport
from contracts.operations import IdempotencyConflict
from palimpsest.embedding_provider import RemoteGPUEmbeddingProvider
from palimpsest.service import Service


class SettingsAdversarialTests(unittest.TestCase):
    setUp = fixture.SettingsTests.setUp
    read = fixture.SettingsTests.read
    update = fixture.SettingsTests.update
    snapshot = fixture.SettingsTests.snapshot

    def test_restart_resets_effective_values_but_keeps_audit_and_refuses_old_epoch(self):
        applied = self.update(self.read()['version'], {'embedding_timeout': 2})
        restarted = Service(self.store, require_principal=True)
        restarted.research.vector_provider = RemoteGPUEmbeddingProvider(
            'http://127.0.0.1:9', 'synthetic-restart')
        with patch('palimpsest.embedding_provider.urlopen', side_effect=AssertionError('no probe')) as network:
            state = restarted.dispatch('engine_settings_read', {}, principal=self.principals['admin'])
            self.assertEqual(state['settings'][0]['effective'], 10)
            self.assertIn('process-local', state['persistence'])
            with self.assertRaises(IdempotencyConflict):
                restarted.dispatch('engine_settings_update', {
                    'expected_version': applied['version'], 'changes': {'embedding_timeout': 3}},
                    principal=self.principals['admin'])
            network.assert_not_called()
        self.assertEqual(len(self.store.audit_list(operation='engine_settings_update')), 1)

    def test_failed_commit_restores_ram_revision_and_audit_then_allows_retry(self):
        version = self.read()['version']
        before = self.snapshot()
        transaction = self.store.transaction
        @contextmanager
        def fail_commit():
            with transaction() as db:
                yield db
                self.assertEqual(self.provider.timeout, 2)
                raise RuntimeError('synthetic commit failure')
        with patch.object(self.store, 'transaction', fail_commit):
            with self.assertRaisesRegex(RuntimeError, 'commit failure'):
                self.update(version, {'embedding_timeout': 2})
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.provider.timeout, 10)
        self.assertEqual(self.read()['version'], version)
        self.assertEqual(self.update(version, {'embedding_timeout': 3})['outcome'], 'applied')

    def test_failed_writer_cannot_rollback_concurrent_success(self):
        version = self.read()['version']
        entered, release = threading.Event(), threading.Event()
        audit = self.store.audit_event
        def failing_audit(*args, **kwargs):
            audit(*args, **kwargs)
            if kwargs['details']['after']['embedding_timeout'] == 2:
                entered.set()
                if not release.wait(5):
                    raise AssertionError('release timeout')
                raise RuntimeError('first audit failed')
        with patch.object(self.store, 'audit_event', side_effect=failing_audit):
            with ThreadPoolExecutor(max_workers=2) as pool:
                first = pool.submit(self.update, version, {'embedding_timeout': 2})
                self.assertTrue(entered.wait(5))
                second = pool.submit(self.update, version, {'embedding_timeout': 3})
                release.set()
                with self.assertRaisesRegex(RuntimeError, 'first audit failed'):
                    first.result(timeout=10)
                self.assertEqual(second.result(timeout=10)['outcome'], 'applied')
        self.assertEqual(self.provider.timeout, 3)
        events = self.store.audit_list(operation='engine_settings_update')
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]['details']['after'], {'embedding_timeout': 3})

    def test_mcp_authenticated_protocol_apply_readback_rejections_and_redaction(self):
        import httpx
        for obj, name, value in ((mcp, '_service', None), (mcp.mcp, '_session_manager', None),
                                 (mcp.mcp.settings, 'stateless_http', False),
                                 (mcp.mcp.settings, 'json_response', False)):
            p = patch.object(obj, name, value); p.start(); self.addCleanup(p.stop)
        async def exercise():
            app = transport.create_app(self.service)
            async with app.router.lifespan_context(app):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://localhost:8000') as client:
                    headers = {'Authorization': 'Bearer synthetic-admin', 'Accept': 'application/json, text/event-stream'}
                    async def rpc(method, params, role='admin'):
                        h = dict(headers)
                        if role is None: h.pop('Authorization')
                        else: h['Authorization'] = 'Bearer synthetic-' + role
                        return await client.post('/mcp', headers=h, json={'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params})
                    async def call(name, args, role='admin'):
                        return await rpc('tools/call', {'name': 'memory_engine_settings_' + name, 'arguments': args}, role)
                    def value(response):
                        result = response.json()['result']
                        self.assertFalse(result.get('isError', False), response.text)
                        return json.loads(result['content'][0]['text'])
                    initialized = await rpc('initialize', {'protocolVersion': '2025-03-26', 'capabilities': {}, 'clientInfo': {'name': 'settings-test', 'version': '1'}})
                    self.assertEqual(initialized.status_code, 200)
                    listed = (await rpc('tools/list', {})).json()['result']['tools']
                    tools = {t['name']: t for t in listed}
                    for suffix in ('read', 'update'):
                        tool = tools['memory_engine_settings_' + suffix]
                        self.assertEqual(tool['annotations']['readOnlyHint'], suffix == 'read')
                        self.assertIn('process', tool['description'])
                    state = value(await call('read', {}))
                    payload = {'expected_version': state['version'], 'changes': {'embedding_timeout': 2.5}}
                    before = self.snapshot()
                    self.assertEqual((await call('update', payload, None)).status_code, 401)
                    for role in ('agent', 'read-write'):
                        self.assertTrue((await call('update', payload, role)).json()['result']['isError'])
                    for changes in ({'endpoint': 'SYNTHETIC_REJECTED_SECRET'}, {'embedding_timeout': True},
                                    {'embedding_timeout': 'SYNTHETIC_REJECTED_SECRET'},
                                    {'embedding_timeout': 61}, {'embedding_recovery_timeout': 0}):
                        response = await call('update', dict(payload, changes=changes))
                        self.assertTrue(response.json()['result']['isError'], response.text)
                        self.assertNotIn('SYNTHETIC_REJECTED_SECRET', response.text)
                    self.assertEqual(self.snapshot(), before)
                    with patch('palimpsest.embedding_provider.urlopen', side_effect=AssertionError('no probe')) as network:
                        applied = value(await call('update', payload))
                        observed = value(await call('read', {}, 'agent'))
                        self.assertEqual(applied['version'], observed['version'])
                        self.assertEqual(observed['settings'][0]['effective'], 2.5)
                        self.assertTrue((await call('update', payload)).json()['result']['isError'])
                        with patch.object(self.store, 'read_only', True):
                            self.assertFalse(value(await call('read', {}))['can_update'])
                            self.assertTrue((await call('update', dict(payload, expected_version=observed['version']))).json()['result']['isError'])
                        network.assert_not_called()
                    self.assertEqual(len(self.store.audit_list(operation='engine_settings_update')), 1)
                    self.service.security.revoke(self.principals['admin'].credential_id, actor=self.principals['admin'])
                    self.assertEqual((await call('read', {})).status_code, 401)
        asyncio.run(exercise())

    def test_mcp_concurrent_cas_authentication_does_not_hold_waiting_read_snapshot(self):
        version = self.read()['version']
        barrier = threading.Barrier(2)
        def attempt(value):
            context = transport._request_authorization.set((self.service, self.tokens['admin']))
            try:
                barrier.wait(5)
                try:
                    transport.RequestAuthorizedService().dispatch('engine_settings_update', {
                        'expected_version': version, 'changes': {'embedding_timeout': value}})
                    return 'applied'
                except IdempotencyConflict:
                    return 'stale'
            finally:
                transport._request_authorization.reset(context)
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(attempt, v) for v in (2, 3)]
            self.assertCountEqual([f.result(timeout=10) for f in futures], ['applied', 'stale'])
        self.assertEqual(len(self.store.audit_list(operation='engine_settings_update')), 1)

    def test_admin_code_alias_does_not_overwrite_operator_file(self):
        from adapters.local_ui import Backend, Viewer
        root = Path(self.tmp.name)
        (root / 'subdir').mkdir()
        code = root / 'code'
        code.write_text('operator-owned-marker')
        backend = Backend('http://127.0.0.1:9', 'synthetic')
        with self.assertRaises(ValueError):
            Viewer(0, backend, code, admin_backend=backend, admin_code_file=root / 'subdir' / '..' / 'code')
        self.assertEqual(code.read_text(), 'operator-owned-marker')


if __name__ == '__main__':
    unittest.main()
