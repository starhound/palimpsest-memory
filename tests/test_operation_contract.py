import json, tempfile, threading, unittest
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.error import HTTPError
from contracts.operations import REGISTRY, ALIASES, validate, ContractError, IdempotencyConflict
from adapters.global_http import serve
from palimpsest.service import Service
from palimpsest.store import Store

class OperationContractTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.service = Service(Store(Path(self.tmp.name) / 'm.db', namespace='n', workspace='w'))

    def test_registry_has_all_service_operations_and_aliases_resolve(self):
        for name in ('health', 'search', 'remember', 'session_open', 'evidence_append', 'prospective_add', 'workflow_create'):
            self.assertIn(name, REGISTRY)
        self.assertEqual(set(ALIASES) - set(REGISTRY), set(ALIASES))
        self.assertEqual(validate('evidence_record', {'content': 'x', 'source': 't'})[0], 'evidence_append')

    def test_invalid_args_have_stable_codes(self):
        with self.assertRaises(ContractError) as cm:
            self.service.dispatch('search', {'namespace': 'evil'})
        self.assertEqual(cm.exception.code, 'unsupported_argument')
        with self.assertRaises(ContractError) as cm:
            self.service.dispatch('does_not_exist', {})
        self.assertEqual(cm.exception.code, 'unknown_operation')

    def test_representative_durable_writes_replay_idempotently(self):
        cases = [
            ('evidence_append', {'content': 'quote', 'source': 'note'}),
            ('prospective_add', {'content': 'follow up', 'due': 'tomorrow', 'source': 'user'}),
            ('workflow_create', {'name': 'safe', 'steps': ['inspect']}),
            ('session_open', {}),
        ]
        for operation, args in cases:
            with self.subTest(operation=operation):
                first = self.service.dispatch(operation, {**args, 'request_id': 'req-' + operation})
                second = self.service.dispatch(operation, {**args, 'request_id': 'req-' + operation})
                self.assertEqual(first, second)
        with self.assertRaises(IdempotencyConflict):
            self.service.dispatch('evidence_append', {'content': 'different', 'source': 'note', 'request_id': 'req-evidence_append'})

    def test_http_rejects_scope_fields_and_reports_contract_errors(self):
        srv = serve(Path(self.tmp.name) / 'http.db', '127.0.0.1', 0, 'token', agent='agent', deployment='prod', workspace='w')
        thread = threading.Thread(target=srv.serve_forever, daemon=True); thread.start()
        self.addCleanup(srv.shutdown); self.addCleanup(srv.server_close)
        url = f'http://127.0.0.1:{srv.server_port}/v1/dispatch'
        def post(payload):
            try:
                return urlopen(Request(url, data=json.dumps(payload).encode(), headers={'Authorization': 'Bearer token', 'Content-Type': 'application/json'}))
            except HTTPError as exc:
                return exc
        bad = post({'operation': 'search', 'args': {'query': 'x', 'workspace': 'evil'}})
        self.addCleanup(bad.close)
        self.assertEqual(bad.code, 403)
        unknown = post({'operation': 'unknown', 'args': {}})
        self.addCleanup(unknown.close)
        self.assertEqual(unknown.code, 400)
        payload = json.loads(unknown.read())
        self.assertEqual(payload['error']['code'], 'unknown_operation')

if __name__ == '__main__':
    unittest.main()
