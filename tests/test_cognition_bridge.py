import json
from contextlib import closing
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from palimpsest import cognition
from palimpsest.security import CredentialRegistry
from palimpsest.store import Store


class BridgeTests(unittest.TestCase):
    def setUp(self):
        from palimpsest import cognition_bridge
        self.module = cognition_bridge
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = Store(self.root / 'engine.db', 'demo', 'desk')
        self.keys = CredentialRegistry(self.store)
        self.actor = self.keys.provision('owner', 'test', 'desk', 'admin')
        self.other = self.keys.provision('other', 'test', 'desk')
        self.source = cognition.Native(self.store, self.actor['token'])
        self.ident = self.seed('Paper release uses the cedar label.')
        self.hidden = self.seed('Paper release uses private maple label.', private=True)
        self.target = self.root / 'derived'
        self.bridge = cognition_bridge.Bridge(self.target)

    def seed(self, content, private=False):
        row = self.store.remember(content, 'user', visibility='private' if private else 'global',
                                  owner_agent='other' if private else None,
                                  owner_deployment='test' if private else None)
        self.store.provenance_repair(row['id'], source_ref='tests/test_cognition_bridge.py')
        return row['id']

    def invoke(self, op, **args):
        return self.bridge.call(self.source, 'browser-session', op, args, lambda: True)

    def preview(self):
        return self.invoke('preview', query='paper')

    def test_preview_ordered_authorized_refs_with_no_persistence(self):
        status = self.invoke('status')
        self.assertEqual(status['state'], 'available')
        preview = self.preview()
        self.assertEqual(preview['status'], 'ok')
        self.assertEqual([ref['id'] for ref in preview['refs']], [self.ident])
        self.assertNotIn(self.hidden, json.dumps(preview))
        self.assertNotIn('paper', json.dumps(preview).lower())
        self.assertFalse(self.target.exists())

    def test_receipt_requires_live_handle_and_reports_only_current_flat_citations(self):
        preview = self.preview()
        handle = preview['handle']
        receipt = self.invoke('receipt', handle=handle)
        self.assertEqual(receipt['status'], 'ok')
        self.assertEqual(receipt['result']['status'], 'complete')
        self.assertEqual([item['id'] for item in receipt['result']['evidence']], [self.ident])
        self.assertEqual(receipt['result']['evidence'][0]['revision'], preview['refs'][0]['revision'])
        self.assertNotIn('content', json.dumps(receipt))
        self.assertNotIn('paper', json.dumps(receipt).lower())
        self.assertEqual(receipt['result']['budget']['measured_candidates'], 1)
        self.assertEqual(receipt['result']['budget']['configured_candidates'], 8)
        self.assertEqual(receipt['result']['budget']['configured_bytes'], 4096)
        self.assertGreater(receipt['result']['budget']['measured_serialized_bytes'], 0)
        self.assertFalse(self.bridge._receipt(handle, 'browser-session').reviewed)
        self.assertEqual(self.invoke('receipt', handle=handle, ids=[self.hidden]),
                         {'status': 'selection_unavailable'})
        self.assertFalse(self.target.exists())

    def test_receipt_fails_shut_when_preview_revision_changes(self):
        handle = self.preview()['handle']
        with self.store.transaction() as db:
            db.execute('UPDATE memories SET provenance_version=? WHERE id=?', ('receipt-changed', self.ident))
        self.assertEqual(self.invoke('receipt', handle=handle), {'status': 'selection_changed'})
        self.assertFalse(self.target.exists())

    def test_foreign_audience_and_delayed_login_expiry_get_no_results(self):
        handle = self.preview()['handle']
        args = {'handle': handle, 'operation': 'refs', 'args': {}}
        result = self.bridge.call(self.source, 'other-session', 'view', args, lambda: True)
        self.assertEqual(result, {'status': 'selection_unavailable'})
        allowed = self.bridge.call(self.source, 'browser-session', 'view', args, lambda: True)
        self.assertEqual(allowed['result']['refs'][0]['id'], self.ident)
        original = self.source.snapshot
        admitted = True

        def snapshot(ids, **kwargs):
            nonlocal admitted
            value = original(ids, **kwargs)
            if ids:
                admitted = False
            return value

        with patch.object(self.source, 'snapshot', side_effect=snapshot):
            result = self.bridge.call(self.source, 'browser-session', 'view', args, lambda: admitted)
        self.assertEqual(result, {'status': 'selection_unavailable'})
        self.assertFalse(self.target.exists())

    def test_changed_selection_refuses_without_sidecar(self):
        handle = self.preview()['handle']
        with self.store.transaction() as db:
            db.execute('UPDATE memories SET provenance_version=? WHERE id=?', ('different', self.ident))
        result = self.invoke('view', handle=handle, operation='refs', args={})
        self.assertEqual(result, {'status': 'selection_changed'})
        self.assertFalse(self.target.exists())

    def test_only_reviewed_revision_may_be_bound(self):
        self.target = self.module.default_sidecar(self.store)
        self.bridge = self.module.Bridge(self.target, writer_store=self.store)
        old = self.preview()['handle']
        with self.store.transaction() as db:
            db.execute('UPDATE memories SET provenance_version=? WHERE id=?', ('different', self.ident))
        self.assertEqual(self.invoke('bind', handle=old), {'status': 'selection_changed'})
        self.assertFalse(self.target.exists())
        new = self.preview()['handle']
        self.assertEqual(self.invoke('bind', handle=new), {'status': 'selection_unavailable'})
        reviewed = self.invoke('view', handle=new, operation='refs', args={})
        self.assertIn('cedar label', reviewed['result']['items'][0]['content'])
        bound = self.invoke('bind', handle=new)
        self.assertEqual(bound['status'], 'ok')
        path = self.target / 'cognition.db'
        before = path.read_bytes()
        view = self.invoke('view', handle=new, operation='timeline.query',
                           args={'valid_at': '2026-06-01T00:00:00Z'})
        self.assertEqual(view, {'status': 'ok', 'storage': 'bound', 'result': {'facts': []}})
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(list(self.target.iterdir()), [path])

    def test_revoked_preview_cannot_produce_receipt(self):
        handle = self.preview()['handle']
        admin = self.keys.provision('admin', 'test', 'desk', 'admin')
        actor = self.keys.authenticate(admin['token'])
        self.keys.revoke(self.actor['credential_id'], actor=actor)
        self.assertEqual(self.invoke('receipt', handle=handle), {'status': 'selection_unavailable'})
        self.assertFalse(self.target.exists())

    def test_credential_change_cannot_redeem_handle(self):
        handle = self.preview()['handle']
        other = cognition.Native(self.store, self.other['token'])
        args = {'handle': handle, 'operation': 'refs', 'args': {}}
        self.assertEqual(self.bridge.call(other, 'browser-session', 'view', args, lambda: True),
                         {'status': 'selection_unavailable'})

    def test_stale_and_forgotten_whole_selection_is_unavailable(self):
        deleted = self.seed('Paper release uses blue ink.')
        handle = self.preview()['handle']
        with self.store.transaction() as db:
            db.execute('UPDATE memories SET provenance_version=? WHERE id=?', ('different', self.ident))
        self.store.forget(deleted)
        self.assertEqual(self.invoke('view', handle=handle, operation='refs', args={}),
                         {'status': 'selection_unavailable'})

    def prepare_operator_set(self):
        self.target = self.module.default_sidecar(self.store)
        self.bridge = self.module.Bridge(self.target, writer_store=self.store,
                                         model_dir=str(self.root / 'models' / 'wanted'))
        handle = self.preview()['handle']
        self.assertEqual(self.invoke('view', handle=handle, operation='refs', args={})['status'], 'ok')
        self.assertEqual(self.invoke('bind', handle=handle)['status'], 'ok')
        return handle

    def test_failed_model_setup_keeps_the_working_set_readable(self):
        from palimpsest import cog_token

        handle = self.prepare_operator_set()
        target = self.target / 'cognition.db'
        before = target.read_bytes()
        with (patch.object(cog_token, 'runtime_state', return_value={'state': 'ready'}),
              patch.object(cog_token, '_https_fetch', side_effect=OSError('fixture offline')) as fetch,
              patch.dict(os.environ, {'COG_TOKEN_MODEL_DIR': ''})):
            self.assertEqual(self.invoke('model.rebuild', handle=handle), {'status': 'selection_unavailable'})
            self.assertEqual(self.invoke('view', handle=handle, operation='token.search',
                                         args={'query': 'cedar'})['state'], 'needs_configuration')
            fetch.assert_not_called()
            plan = self.invoke('model.plan', handle=handle)['plan']
            self.assertEqual(plan['repository'], cog_token.MINILM_REPO)
            self.assertGreater(plan['required_free_bytes'], plan['download_bytes'])
            fetch.assert_not_called()
            self.assertEqual(self.invoke('model.rebuild', handle=handle),
                             {'state': 'needs_configuration', 'reason': 'download_failed'})
            fetch.assert_called_once()
            self.assertEqual(self.invoke('model.rebuild', handle=handle), {'status': 'selection_unavailable'})
            fetch.assert_called_once()
        self.assertEqual(target.read_bytes(), before)
        self.assertEqual(self.invoke('view', handle=handle, operation='retrieve',
                                     args={'query': 'cedar'})['result']['refs'][0]['id'], self.ident)

    def test_feedback_requires_a_real_route_result_and_is_single_use(self):
        handle = self.prepare_operator_set()
        bad = self.invoke('feedback', handle=handle, ticket='not-a-ticket', helpful=True)
        self.assertEqual(bad, {'status': 'selection_unavailable'})
        result = self.invoke('view', handle=handle, operation='retrieve', args={'query': 'cedar'})
        self.assertEqual(result['result']['refs'][0]['id'], self.ident)
        ticket = result['feedback_ticket']
        self.assertEqual(self.invoke('feedback', handle=handle, ticket=ticket, helpful=False), {'status': 'ok'})
        self.assertEqual(self.invoke('feedback', handle=handle, ticket=ticket, helpful=True),
                         {'status': 'selection_unavailable'})
        rerouted = self.invoke('view', handle=handle, operation='retrieve', args={'query': 'cedar'})
        self.assertLess(rerouted['result']['weights']['lexical'], result['result']['weights']['lexical'])

    def test_prefetch_requires_explicit_same_audience_transition_evidence(self):
        other = self.seed('Paper release uses beige ink.')
        handle = self.prepare_operator_set()
        refs = self.invoke('view', handle=handle, operation='refs', args={})['result']['refs']
        a = next(ref for ref in refs if ref['id'] == self.ident)
        b = next(ref for ref in refs if ref['id'] == other)
        request = {'handle': handle, 'operation': 'prefetch', 'args': {'source': a}}
        self.assertEqual(self.invoke('view', **request)['result']['refs'], [])
        for event, status in (('observation-a', 'ok'), ('observation-a', 'selection_unavailable'),
                              ('observation-b', 'ok')):
            self.assertEqual(self.invoke('transition', handle=handle, source=a, target=b, event_id=event),
                             {'status': status})
            if event == 'observation-a':
                self.assertEqual(self.invoke('view', **request)['result']['refs'], [])
        self.assertEqual(self.invoke('view', **request)['result']['refs'], [b])
        foreign = self.bridge.call(self.source, 'second-login', 'preview', {'query': 'paper'}, lambda: True)
        request['handle'] = foreign['handle']
        cold = self.bridge.call(self.source, 'second-login', 'view', request, lambda: True)
        self.assertEqual(cold['result']['refs'], [])

    def test_exact_timeline_episode_and_outcome_from_preexisting_derived_evidence(self):
        handle = self.prepare_operator_set()
        ref = self.invoke('view', handle=handle, operation='refs', args={})['result']['refs'][0]
        plan = {'procedure_id': 'label', 'version': 'v1'}
        start = '2026-01-01T00:00:00Z'
        with closing(cognition.sidecar(self.target)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            for operation, payload in (
                ('timeline.put', {'key': 'release', 'ref': ref, 'valid_from': start}),
                ('episodes.event_append', {'events': [{'episode_key': 'cedar', 'project_key': 'paper',
                                                       'occurred_at': start, 'ref': ref}]}),
                ('episodes.rebuild', {}),
                ('practice.put_procedure', {**plan, 'procedure': {'refs':[ref], 'steps':[{'id':'label','text':'Apply label'}],
                                                                  'preconditions':{}, 'alternatives':[]}}),
                ('practice.record_outcome', {**plan, 'observation': {'attempt_id':'fixture-attempt',
                    'branch_id':'primary', 'context':{}, 'trace':['label'], 'outcome':'success', 'refs':[ref]}}),
            ):
                result = cognition.run(db, self.source, operation, payload, confirm=True)
                self.assertNotIn(result.get('status'), {'unavailable','error'})
        database = self.target / 'cognition.db'
        before = database.read_bytes()

        def view(op, **args):
            result = self.invoke('view', handle=handle, operation=op, args=args)
            self.assertEqual(result['status'], 'ok')
            self.assertEqual(result['storage'], 'bound')
            return result['result']

        self.assertEqual(view('timeline.query', valid_at=start)['facts'][0]['value'], ref)
        self.assertEqual(view('episodes.recall')['units'][0]['citations'], [ref])
        self.assertEqual(view('practice.get_procedure', **plan)['procedure']['steps'], [{'text': 'Apply label'}])
        outcome = view('practice.get_outcome', **plan, attempt_id='fixture-attempt')['observation']
        self.assertEqual(outcome, {'kind': 'observed', 'outcome': 'success', 'refs': [ref]})
        self.assertEqual(view('practice.assess', **plan, context={})['branches'][0]['score']['successes'], 1)
        self.assertEqual(database.read_bytes(), before)
        self.assertEqual(list(self.target.iterdir()), [database])
        with patch.object(cognition, '_apply', return_value={'facts': [{'key': 'forged', 'value': {
                'id': self.hidden, 'revision': 'not-authorized'}}]}):
            self.assertEqual(self.invoke('view', handle=handle, operation='timeline.query', args={'valid_at': start}),
                             {'status': 'selection_unavailable'})

    @unittest.skipUnless(os.environ.get('COG_TOKEN_REQUIRE_REAL') == '1', 'real offline MiniLM fixture not selected')
    def test_confirmed_fixture_download_enables_real_token_query_without_restart(self):
        from palimpsest import cog_token

        existing = Path(os.environ['COG_TOKEN_MODEL_DIR'])
        self.assertEqual(cog_token.model_state(str(existing))['state'], 'verified')
        self.assertEqual(cog_token.runtime_state()['state'], 'ready')
        handle = self.prepare_operator_set()
        self.assertEqual(self.invoke('status')['contextual_token']['reason'], 'model_absent')
        self.assertEqual(self.invoke('view', handle=handle, operation='token.search',
                                     args={'query': 'cedar'})['state'], 'needs_configuration')
        plan = self.invoke('model.plan', handle=handle)['plan']
        self.assertEqual(plan['download_bytes'], sum(file[3] for file in cog_token.MINILM_FILES))

        def local_weights(url, destination, maximum):
            match = [(name, size) for name, remote, _, size in cog_token.MINILM_FILES
                     if url == f'https://huggingface.co/{plan["repository"]}/resolve/{plan["revision"]}/{remote}']
            self.assertEqual(len(match), 1)
            name, size = match[0]
            self.assertEqual(size, maximum)
            shutil.copyfile(existing / name, destination)

        previous = cog_token._ENCODERS.copy()
        self.addCleanup(lambda: (cog_token._ENCODERS.clear(), cog_token._ENCODERS.update(previous)))
        with patch.object(cog_token, '_https_fetch', side_effect=local_weights) as fetch:
            rebuilt = self.invoke('model.rebuild', handle=handle)
            self.assertEqual(rebuilt['status'], 'ok')
            self.assertEqual(fetch.call_count, 2)
            value = self.invoke('view', handle=handle, operation='token.search', args={'query': 'cedar label'})
            self.assertEqual(value['result']['results'][0]['ref']['id'], self.ident)
            self.assertEqual(value['contextual_token']['state'], 'available')
            self.assertEqual(value['contextual_token']['fingerprint'], rebuilt['fingerprint'])
            self.assertTrue(rebuilt['fingerprint'].startswith('onnx-minilm-l6-v2|'))
            self.assertEqual(fetch.call_count, 2)
        self.store.forget(self.ident)
        self.assertEqual(self.invoke('view', handle=handle, operation='token.search', args={'query': 'cedar label'}),
                         {'status': 'selection_unavailable'})
