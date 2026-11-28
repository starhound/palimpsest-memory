"""Public composition: authenticated HTTP/Service and trusted-local MCP registry.

The MCP fixture binds a principal in server-owned Python, NOT MCP network auth.
Source MCP HTTP authentication is tested separately in test_mcp_authorization_finish.
"""
import asyncio
import json
import sqlite3
import threading
import unittest
import uuid
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from mcp.server.fastmcp.exceptions import ToolError
from contracts.operations import REGISTRY, ContractPermissionError, UnsupportedArgument
from palimpsest.service import Service
from tests import test_expansion_composition as module
from tests.test_query_expansion import POLICY, QUERY
from tests.test_search_pagination_transports import _payload


class PublicCompositionTests(unittest.TestCase):
    remember = module.ExpansionCompositionTests.remember
    rows = module.ExpansionCompositionTests.rows
    events = module.ExpansionCompositionTests.events

    def setUp(self):
        module.ExpansionCompositionTests.setUp(self)
        from adapters.global_http import APIHandler, ThreadingHTTPServer
        self.actors = {}
        for label, role, workspace in (('writer', 'read-write', 'w'), ('admin', 'admin', 'w'),
                                       ('reader', 'agent', 'w'), ('foreign', 'admin', 'other')):
            token = 'public-composition-test-' + label
            self.service.security.provision(label, 'test', workspace, role, token=token)
            self.actors[label] = self.service.security.authenticate(token)
        handler = type('CompositionHTTP', (APIHandler,), {
            'service': self.service, 'security': self.service.security})
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop_server)

    def stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(5)

    def args(self, **kwargs):
        return dict(query=QUERY, expansion_policy=dict(POLICY), negative=['replication'], **kwargs)

    def http(self, operation, args, actor='writer', headers=None):
        args = dict(args)
        if operation == 'context_packet':
            # Composition fixtures need room for complete framed evidence,
            # citations and finite diagnostics, not just the content string.
            args.setdefault('budget', 20000)
        req = Request(f'http://127.0.0.1:{self.server.server_port}/v1/dispatch',
                      data=json.dumps({'operation': operation, 'args': args}).encode(),
                      headers={'Authorization': 'Bearer public-composition-test-' + actor,
                               'Content-Type': 'application/json', **(headers or {})})
        try:
            with urlopen(req, timeout=5) as response:
                return response.status, json.load(response)
        except HTTPError as exc:
            with exc:
                return exc.code, json.load(exc)

    def call(self, route, operation, args=None, actor='writer', transaction_probe=None):
        args = self.args() if args is None else dict(args)
        if operation == 'context_packet':
            args.setdefault('budget', 20000)
        principal = self.actors[actor]
        if route == 'service':
            invoke = lambda: self.service.dispatch(operation, args, principal=principal)
            return transaction_probe(invoke) if transaction_probe else invoke()
        if route == 'http':
            status, response = self.http(operation, args, actor)
            self.assertEqual(status, 200, response)
            return response['result']
        from adapters import palimpsest_mcp as adapter
        # Local server composition only: this is not credential propagation over MCP.
        def dispatch(_, op, values):
            invoke = lambda: self.service.dispatch(op, values, principal=principal)
            # Transactions/TEMP triggers belong to the actual operation thread.
            # A network caller cannot lend its SQLite transaction to an MCP worker.
            return transaction_probe(invoke) if transaction_probe else invoke()
        scoped = type('Scoped', (), {'dispatch': dispatch})()
        with patch.object(adapter, '_service', scoped):
            return _payload(asyncio.run(adapter.mcp.call_tool('memory_' + operation, args)))

    def paths(self):
        for route in ('service', 'http', 'mcp'):
            for operation in ('retrieval_attribution', 'context_packet'):
                yield route, operation

    def clear_events(self):
        with self.store._connection(write=True) as db:
            db.execute('DELETE FROM attribution_events')

    def test_combined_success_negative_original_query_content_and_item_only_diagnostics(self):
        fact = self.remember('Cedar postgresql database')
        for route, op in self.paths():
            with self.subTest(route=route, operation=op):
                self.clear_events()
                blocked = self.call(route, op, dict(self.args(), negative=['POSTGRESQL DATABASE']))
                self.assertTrue(blocked['abstained'])
                self.assertNotIn('expansion_retrieval', json.dumps(blocked))
                self.assertEqual(self.events(), [])
                response = self.call(route, op)
                self.assertEqual(response['query'], QUERY)
                self.assertNotIn('expansion_retrieval', response)
                item = self.rows(op, response)[0]
                self.assertEqual(item['id'], fact['id'])
                self.assertEqual(item['content'], fact['content'])
                self.assertEqual(item['citation']['revision_id'], fact['id'])
                meta = item['expansion_retrieval']
                self.assertEqual(meta['original_query'], QUERY)
                self.assertEqual(meta['rules'], {'postgres-engine': ['postgres', 'postgresql']})
                self.assertEqual(meta['candidate_limit'], 64)
                self.assertTrue(set(meta).isdisjoint({'candidates', 'work', 'exact_results', 'filtered'}))
                self.assertEqual(len(self.events()), 1)
                event = self.events()[0]
                module.assert_v2_attribution_event(self, event, QUERY, fact['id'], 'supplied',
                                                   self.actors['writer'])
                if op == 'retrieval_attribution':
                    self.assertEqual(item['attribution']['id'], event['id'])
                self.assertNotEqual(event['id'], str(uuid.uuid5(uuid.NAMESPACE_URL,
                    'n/w/' + QUERY + '/' + fact['id'] + '/supplied')))
                # Replay over the same route is idempotent: one row, same id.
                self.assertEqual(self.rows(op, self.call(route, op))[0]['id'], fact['id'])
                self.assertEqual(self.events(), [event])

    def test_permissions_and_mutation_auditing(self):
        self.remember('Cedar postgresql database')
        for op in ('retrieval_attribution', 'context_packet'):
            spec = REGISTRY[op]
            self.assertTrue(spec.mutating)
            self.assertTrue(spec.principal_required)
            self.assertEqual(spec.permission, 'write')
            self.assertFalse(spec.idempotent)
            with self.assertRaises(ContractPermissionError):
                self.service.dispatch(op, self.args())
            for actor in ('reader', 'foreign'):
                for route in ('service', 'mcp'):
                    with self.assertRaises(PermissionError if route == 'service' else ToolError):
                        self.call(route, op, actor=actor)
                status, denied = self.http(op, self.args(), actor)
                self.assertEqual(status, 403)
                self.assertNotIn('expansion_retrieval', json.dumps(denied))
            self.assertEqual(self.events(), [])
            self.assertEqual(self.http(op, self.args(), 'unknown')[0], 401)
        for route, op in self.paths():
            for actor in ('writer', 'admin'):
                self.call(route, op, actor=actor)
                audit = self.store.audit_list(operation=op)[0]
                self.assertEqual(audit['outcome'], 'ok')
                self.assertEqual(audit['principal'], actor + '/test')

    def test_scope_fields_never_accepted_by_contract_or_callable(self):
        from adapters import palimpsest_mcp as adapter
        self.remember('Cedar postgresql database')
        for op in ('retrieval_attribution', 'context_packet'):
            for field in ('principal', 'namespace', 'workspace', 'owner_agent', 'owner_deployment'):
                args = dict(self.args(), **{field: 'spoof'})
                with self.assertRaises(UnsupportedArgument):
                    self.call('service', op, args)
                status, denied = self.http(op, args)
                self.assertEqual(status, 403)
                self.assertNotIn('expansion_retrieval', json.dumps(denied))
                # Python callable and actual transport both reject extra fields.
                with self.assertRaises(TypeError):
                    getattr(adapter, 'memory_' + op)(**args)
                with self.assertRaises(ToolError):
                    self.call('mcp', op, args)
            self.assertEqual(self.http(op, self.args(), headers={'X-Palimpsest-Workspace': 'spoof'})[0], 403)
        self.assertEqual(self.events(), [])

    def test_private_agent_global_and_temporal_prefetch_scope_no_leak(self):
        good = self.remember('Cedar postgresql database')
        for visibility in ('private', 'agent'):
            self.remember('Cedar postgresql database HIDDEN_SENTINEL', visibility=visibility,
                          owner_agent='other', owner_deployment='other')
        for field, value in (('workspace', 'other'), ('namespace', 'other'),
                             ('t_valid', '2999-01-01T00:00:00Z')):
            hidden = self.remember('Cedar postgresql database HIDDEN_SENTINEL')
            with self.store._connection(write=True) as db:
                db.execute(f'UPDATE memories SET {field}=? WHERE id=?', (value, hidden['id']))
        owned = self.remember('Cedar postgresql database OWNED_SENTINEL', visibility='private',
                              owner_agent='writer', owner_deployment='test')
        for route, op in self.paths():
            response = self.call(route, op)
            self.assertEqual({r['id'] for r in self.rows(op, response)}, {good['id'], owned['id']})
            self.assertNotIn('HIDDEN_SENTINEL', json.dumps(response))
            switched = self.call(route, op, actor='admin')
            self.assertEqual([r['id'] for r in self.rows(op, switched)], [good['id']])
            self.assertNotIn('OWNED_SENTINEL', json.dumps(switched))
        with self.store._connection(write=True) as db:
            db.execute("UPDATE memories SET t_invalid='2002-01-01T00:00:00Z' WHERE id IN (?,?)",
                       (good['id'], owned['id']))
        for route, op in self.paths():
            self.assertTrue(self.call(route, op)['abstained'])
            historical = self.call(route, op, self.args(as_of='2001-06-01T00:00:00Z', prefetch=True))
            self.assertEqual({r['id'] for r in self.rows(op, historical)}, {good['id'], owned['id']})
        operational = self.remember('Cedar postgresql database', category='operational')
        for route, op in self.paths():
            self.assertTrue(self.call(route, op, self.args(prefetch=True))['abstained'])
            self.assertEqual(self.rows(op, self.call(route, op))[0]['id'], operational['id'])

    def test_exact_priority_no_top_up_and_budget_empty_has_no_diagnostics(self):
        self.remember('Cedar postgresql database')
        exact = self.remember(QUERY + ' excluded')
        for route, op in self.paths():
            response = self.call(route, op, dict(self.args(), negative=['excluded']))
            self.assertTrue(response['abstained'])
            self.assertNotIn('expansion_retrieval', json.dumps(response))
        self.assertEqual(self.events(), [])
        for route in ('service', 'http', 'mcp'):
            with self.subTest(route=route), patch.object(self.store, 'search', wraps=self.store.search) as search:
                if route == 'http':
                    status, response = self.http('context_packet', self.args(budget=1))
                    self.assertEqual(status, 400)
                    self.assertNotIn('expansion_retrieval', json.dumps(response))
                else:
                    with self.assertRaisesRegex(ValueError if route == 'service' else ToolError, 'envelope'):
                        self.call(route, 'context_packet', self.args(budget=1))
                search.assert_not_called()
                self.assertEqual(self.events(), [])
        # An accepted envelope can still omit the whole item. Supply
        # attribution happens before packing; it is not delivery evidence.
        for route in ('service', 'http', 'mcp'):
            response = self.call(route, 'context_packet', self.args(budget=2000))
            self.assertTrue(response['abstained'])
            self.assertEqual(response['items'], [])
            self.assertEqual(response['budget'], 2000)
            self.assertLessEqual(response['serialized_bytes'], 2000)
            self.assertEqual(response['omitted_count'], 1)
            self.assertNotIn('expansion_retrieval', json.dumps(response))
        self.assertEqual({e['memory_id'] for e in self.events()}, {exact['id']})

    def test_literal_quotes_paths_and_missing_predicates_are_not_repaired(self):
        for content in ('Cedar database /srv/engine:postgresql', 'Cedar database ./engine:postgresql',
                        'Cedar database ../engine:postgresql', 'Cedar database 「postgresql」',
                        'Cedar database 『postgresql』', 'Cedar database «postgresql»'):
            self.remember(content)
        for route, op in self.paths():
            self.assertTrue(self.call(route, op)['abstained'])
        self.assertEqual(self.events(), [])
        self.remember('Cedar postgresql database')
        for route, op in self.paths():
            for suffix in (' without replication', ' encryption key', ' not encrypted'):
                self.assertTrue(self.call(route, op, dict(self.args(), query=QUERY + suffix))['abstained'])
            self.assertFalse(self.call(route, op)['abstained'])

    def test_retention_and_validity_boundaries_apply_before_admission(self):
        fact = self.remember('Cedar postgresql database')
        with self.store._connection(write=True) as db:
            db.execute("UPDATE memories SET t_valid='2001-01-01T00:00:00Z', t_invalid='2003-01-01T00:00:00Z' WHERE id=?",
                       (fact['id'],))
            db.execute('INSERT INTO retention VALUES(?,?,?)',
                       (fact['id'], '2002-01-01T00:00:00Z', 'suppress'))
        for route, op in self.paths():
            for date, admitted in (('2000-12-31T23:59:59Z', False), ('2001-01-01T00:00:00Z', True),
                                   ('2001-12-31T23:59:59Z', True), ('2002-01-01T00:00:00Z', False),
                                   ('2003-01-01T00:00:00Z', False)):
                self.clear_events()
                response = self.call(route, op, self.args(as_of=date))
                self.assertEqual(bool(self.rows(op, response)), admitted)
                self.assertEqual(bool(self.events()), admitted)
                if not admitted:
                    self.assertNotIn('expansion_retrieval', json.dumps(response))

    def test_http_second_event_failure_rolls_back_all_attributions_and_recovers(self):
        self.remember('Cedar postgresql database first')
        self.remember('Cedar postgresql database second')
        for op in ('retrieval_attribution', 'context_packet'):
            self.clear_events()
            successes = sum(a['outcome'] == 'ok' for a in self.store.audit_list(operation=op))
            with module.inject_second_attribution_write_failure(self.store, 'injected HTTP event failure'):
                status, denied = self.http(op, self.args())
                self.assertEqual(status, 500, denied)
                self.assertEqual(denied['error']['code'], 'internal_error')
                self.assertNotIn('expansion_retrieval', json.dumps(denied))
                self.assertNotIn('injected HTTP', json.dumps(denied))
                self.assertEqual(self.events(), [])
                audit = self.store.audit_list(operation=op)
                self.assertEqual(audit[0]['outcome'], 'error')
                self.assertEqual(sum(a['outcome'] == 'ok' for a in audit), successes)
            self.assertEqual(self.events(), [])
            self.assertFalse(self.call('http', op)['abstained'])
            self.assertEqual(len(self.events()), 2)

    def test_http_unknown_persistent_trigger_is_refused_by_admission_before_any_write(self):
        # Schema admission stays fail-closed: an unknown persistent trigger is
        # an incompatible extension schema (400), not an internal failure, and
        # nothing is attributed or audited as a successful request.
        self.remember('Cedar postgresql database')
        for op in ('retrieval_attribution', 'context_packet'):
            self.clear_events()
            successes = sum(a['outcome'] == 'ok' for a in self.store.audit_list(operation=op))
            with self.store._connection(write=True) as db:
                db.execute("""CREATE TRIGGER unknown_persistent_trigger
                    BEFORE INSERT ON attribution_events
                    BEGIN SELECT RAISE(ABORT, 'unknown persistent trigger'); END""")
            try:
                status, denied = self.http(op, self.args())
                self.assertEqual(status, 400, denied)
                self.assertEqual(denied['error']['code'], 'invalid_request')
                self.assertNotIn('expansion_retrieval', json.dumps(denied))
                self.assertNotIn('unknown persistent trigger', json.dumps(denied))
                self.assertEqual(self.events(), [])
                self.assertEqual(sum(a['outcome'] == 'ok' for a in self.store.audit_list(operation=op)), successes)
            finally:
                with self.store._connection(write=True) as db:
                    db.execute('DROP TRIGGER unknown_persistent_trigger')
            self.assertFalse(self.call('http', op)['abstained'])
            self.assertEqual(len(self.events()), 1)

    def test_existing_service_audit_is_best_effort_not_atomic_without_outer_transaction(self):
        self.remember('Cedar postgresql database')
        for route, op in self.paths():
            self.clear_events()
            before = self.store.audit_list(operation=op)
            with patch.object(self.store, 'audit_event', side_effect=RuntimeError('audit unavailable')):
                response = self.call(route, op)
            self.assertFalse(response['abstained'])
            self.assertEqual(len(self.events()), 1)
            self.assertEqual(self.store.audit_list(operation=op), before)
        # Characterizes existing Service behavior, not an atomic audit claim.
        # Tightening it requires the parent/core owner; this lane changes no Service.

    def test_invalid_policy_refuses_without_attribution_and_recovers(self):
        self.remember('Cedar postgresql database')
        for route, op in self.paths():
            for policy in ({}, dict(POLICY, aliases=['invented']), dict(POLICY, max_work=1),
                           dict(POLICY, max_sql_steps=1)):
                args = dict(self.args(), expansion_policy=policy)
                if route == 'http':
                    status, denied = self.http(op, args)
                    self.assertEqual(status, 400)
                    self.assertNotIn('expansion_retrieval', json.dumps(denied))
                else:
                    with self.assertRaises(ValueError if route == 'service' else ToolError):
                        self.call(route, op, args)
                self.assertEqual(self.events(), [])
        self.assertFalse(self.call('mcp', 'context_packet')['abstained'])

    def test_service_and_mcp_outer_transaction_rollback_includes_success_audit(self):
        self.remember('Cedar postgresql database')
        owner = threading.get_ident()
        for route in ('service', 'mcp'):
            for op in ('retrieval_attribution', 'context_packet'):
                before = self.store.audit_list(operation=op)
                observed = []
                def rollback(invoke):
                    observed.append(threading.get_ident())
                    with self.store.transaction():
                        invoke()
                        self.assertEqual(len(self.events()), 1)
                        self.assertEqual(len(self.store.audit_list(operation=op)), len(before) + 1)
                        raise RuntimeError('caller rollback')
                expected = RuntimeError if route == 'service' else ToolError
                with self.assertRaisesRegex(expected, 'caller rollback'):
                    self.call(route, op, transaction_probe=rollback)
                self.assertEqual(len(observed), 1)
                self.assertEqual(observed[0] == owner, route == 'service')
                self.assertEqual(self.events(), [])
                self.assertEqual(self.store.audit_list(operation=op), before)

    def test_second_event_failure_is_atomic_and_service_recovers(self):
        self.remember('Cedar postgresql database first')
        self.remember('Cedar postgresql database second')
        owner = threading.get_ident()
        for route in ('service', 'mcp'):
            for op in ('retrieval_attribution', 'context_packet'):
                successes = sum(a['outcome'] == 'ok' for a in self.store.audit_list(operation=op))
                observed = []
                def fault(invoke):
                    observed.append(threading.get_ident())
                    with self.store.transaction() as db:
                        db.execute("""CREATE TEMP TRIGGER refuse_second_attribution
                            BEFORE INSERT ON attribution_events
                            WHEN (SELECT COUNT(*) FROM attribution_events) > 0
                            BEGIN SELECT RAISE(ABORT, 'injected event failure'); END""")
                        with self.assertRaisesRegex(sqlite3.IntegrityError, 'injected event failure') as caught:
                            invoke()
                        self.assertEqual(self.events(), [])
                        self.assertTrue(db.in_transaction)
                        self.assertEqual(sum(a['outcome'] == 'ok' for a in self.store.audit_list(operation=op)), successes)
                        db.execute('DROP TRIGGER refuse_second_attribution')
                    # Preserve the outward MCP error assertion too, without
                    # losing access to transaction-local rollback observations.
                    raise caught.exception
                expected = sqlite3.IntegrityError if route == 'service' else ToolError
                with self.assertRaisesRegex(expected, 'injected event failure'):
                    self.call(route, op, transaction_probe=fault)
                self.assertEqual(len(observed), 1)
                self.assertEqual(observed[0] == owner, route == 'service')
                self.assertFalse(self.call(route, op)['abstained'])
                self.clear_events()

    def test_trusted_local_mcp_no_principal_has_no_policy_diagnostics(self):
        from adapters import palimpsest_mcp as adapter
        self.remember('Cedar postgresql database')
        local = Service(self.store)
        with patch.object(adapter, '_service', local):
            for op in ('retrieval_attribution', 'context_packet'):
                args = self.args(**({'budget': 20000} if op == 'context_packet' else {}))
                response = _payload(asyncio.run(adapter.mcp.call_tool('memory_' + op, args)))
                self.assertFalse(response['abstained'])
                self.assertNotIn('expansion_retrieval', json.dumps(response))


if __name__ == '__main__':
    unittest.main()
