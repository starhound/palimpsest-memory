"""#51 dependency-free exhaustive generation, with small reproducible subtest witnesses."""
import argparse
from http.client import HTTPMessage
from contextlib import redirect_stderr
import inspect
import io
import itertools
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from contracts.operations import ALIASES, REGISTRY, UnsupportedArgument, validate
from evaluation.authorization_inventory import coverage_inventory, operation_cases
from evaluation.offline import ACTOR, fixture_service, isolated_environment, remember
from palimpsest.identity import Identity
from palimpsest.security import Principal
from palimpsest.store import Store


class GeneratedAuthorizationTests(unittest.TestCase):
    def test_all_registry_operations_and_aliases_reject_scope_injection(self):
        tested = set()
        for name, spec, args in operation_cases():
            for field in ('namespace', 'principal', 'database', 'endpoint', 'profile'):
                self.assertNotIn(field, spec.args)
                with self.subTest(operation=name, field=field), self.assertRaises(UnsupportedArgument):
                    validate(name, dict(args, **{field: 'forged'}))
            tested.add(name)
        self.assertEqual(tested, set(REGISTRY) | set(ALIASES))

    def test_every_operation_rejects_invalid_role_wrong_workspace_and_missing_required_principal(self):
        with isolated_environment(), fixture_service() as service:
            invalid = Principal('p', 'a', 'd', ACTOR.workspace, 'invalid-role', 'c')
            foreign = Principal('p', 'a', 'd', 'other-workspace', 'admin', 'c')
            reader = Principal('p', 'a', 'd', ACTOR.workspace, 'agent', 'c')
            for name, spec, args in operation_cases():
                for principal in (invalid, foreign):
                    with self.subTest(operation=name, principal=principal), self.assertRaises(PermissionError):
                        service.dispatch(name, args, principal=principal)
                if spec.principal_required:
                    with self.subTest(operation=name, principal=None), self.assertRaises(PermissionError):
                        service.dispatch(name, args)
                if spec.permission in {'write', 'admin', 'diagnostic'}:
                    with self.subTest(operation=name, role='agent'), self.assertRaises(PermissionError):
                        service.dispatch(name, args, principal=reader)
            with service.store._connection() as db:
                self.assertEqual(db.execute('SELECT count(*) FROM memories').fetchone()[0], 0)
                self.assertEqual(db.execute('SELECT count(*) FROM credentials').fetchone()[0], 0)

    def test_generated_visibility_owner_deployment_namespace_and_time_boundaries(self):
        with isolated_environment(), fixture_service() as service:
            cases = itertools.product(('global', 'workspace', 'agent', 'private'),
                                      ('owner', 'other-agent', 'other-deployment'),
                                      ('current', 'future', 'expired'))
            for index, (visibility, actor, temporal) in enumerate(cases):
                content = f'Project{index} gateway owner is Mira'
                row = remember(service, content, visibility=visibility)
                if temporal != 'current':
                    field, value = ('t_valid', '2999-01-01T00:00:00Z') if temporal == 'future' else ('t_invalid', '2001-01-01T00:00:00Z')
                    with service.store._connection(write=True) as db:
                        db.execute(f'UPDATE memories SET {field}=? WHERE id=?', (value, row['id']))
                principal = Identity('other' if actor == 'other-agent' else ACTOR.agent,
                                     'other' if actor == 'other-deployment' else ACTOR.deployment, ACTOR.workspace)
                # Store's agent/private gates both bind agent AND deployment;
                # matching agent names do not grant cross-deployment access.
                expected = temporal == 'current' and (visibility in {'global', 'workspace'} or actor == 'owner')
                for operation in ('search', 'search_hybrid', 'embedding_search', 'search_page'):
                    with self.subTest(visibility=visibility, actor=actor, temporal=temporal, operation=operation):
                        hits = service.dispatch(operation, {'query': content, 'limit': 100}, principal=principal)['results']
                        self.assertEqual(row['id'] in {r['id'] for r in hits}, expected)
                # A different namespace can never acquire the row, even global visibility.
                foreign = Store(service.store._path, namespace='other-namespace', workspace=ACTOR.workspace, initialize=False)
                self.assertEqual(foreign.search(content, principal=principal), [])

    def test_real_http_handler_authenticates_then_rejects_scope_for_every_operation(self):
        # Actual handler code/credential authentication; no network server or wire-level fuzz claim.
        from adapters.global_http import APIHandler
        from adapters.http_admission import BoundedHTTPServer
        import socket
        with isolated_environment(), fixture_service() as service, BoundedHTTPServer(("127.0.0.1", 0), APIHandler) as server, socket.socket() as connection:
            service.security.provision(ACTOR.agent, ACTOR.deployment, ACTOR.workspace, 'admin', token='synthetic-token')
            for name, spec, args in operation_cases():
                handler = APIHandler.__new__(APIHandler)
                handler.path = '/v1/dispatch'; handler.security = service.security; handler.service = service
                raw = json.dumps({'operation': name, 'args': dict(args, namespace='forged')}).encode()
                handler.server = server
                handler.connection = connection
                handler.headers = HTTPMessage()
                handler.headers['Authorization'] = 'Bearer synthetic-token'
                handler.headers['Content-Length'] = str(len(raw))
                handler.rfile = io.BytesIO(raw)
                responses = []; handler._json = lambda status, value: responses.append((status, value))
                with self.subTest(operation=name), patch.object(service, 'dispatch', wraps=service.dispatch) as dispatch:
                    handler.do_POST()
                    self.assertEqual(responses[0][0], 403)
                    dispatch.assert_not_called()
                    self.assertEqual(handler.principal.workspace, ACTOR.workspace)

    def test_mcp_wrapper_signatures_and_cli_parsers_reject_caller_principal(self):
        from adapters import palimpsest_mcp as mcp
        from palimpsest.cli import build_parser
        wrappers = [(name, fn) for name, fn in inspect.getmembers(mcp, inspect.isfunction)
                    if name.startswith(('memory_', 'code_')) and fn.__module__ == mcp.__name__]
        self.assertTrue(wrappers)
        for name, fn in wrappers:
            signature = inspect.signature(fn)
            with self.subTest(wrapper=name), self.assertRaises(TypeError):
                signature.bind_partial(principal='forged')
        parser = build_parser()
        choices = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction)).choices
        for name, subparser in choices.items():
            argv = [name]
            for action in subparser._actions:
                if action.dest == 'help': continue
                if not action.option_strings or action.required:
                    if action.option_strings: argv.append(action.option_strings[-1])
                    # Required consent switches consume no value; preserve the
                    # successful control before testing forged-principal refusal.
                    if action.nargs == 0: continue
                    value = (str(action.choices[0]) if action.choices else
                             json.dumps({'version': 'fixture-v1', 'rules': []}) if action.type is json.loads else
                             '1' if action.type is int else 'fixture')
                    argv.append(value)
            # Successful control avoids a vacuous rejection caused by missing required args.
            with self.subTest(cli=name, control='valid'):
                parsed = parser.parse_args(argv)
                self.assertEqual(parsed.op, name)
                if name == 'operator-bundle':
                    self.assertIs(parsed.trusted_local_admin_consent, True)
                    self.assertEqual(argv, [name, '--trusted-local-admin-consent'])
            with self.subTest(cli=name), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as refused:
                parser.parse_args(argv + ['--principal', 'forged'])
            self.assertEqual(refused.exception.code, 2)

    def test_provider_scope_fields_are_rejected_for_every_exposed_tool_and_nested_payload(self):
        # Adapter isolation helper deliberately stubs the Hermes base; not real loader evidence.
        from tests.test_hermes_provider_isolation import load_provider
        with isolated_environment():
            provider = load_provider().PalimpsestProvider()
            for tool in provider.get_tool_schemas():
                for field in ('namespace', 'workspace', 'principal', 'database', 'endpoint'):
                    for payload in ({field: 'forged'}, {'nested': [{field: 'forged'}]}):
                        with self.subTest(tool=tool['name'], payload=payload):
                            self.assertEqual(json.loads(provider.handle_tool_call(tool['name'], payload))['error'],
                                             'scope and endpoint are server-controlled')

    def test_inventory_reports_missing_transport_surfaces_instead_of_claiming_parity(self):
        report = coverage_inventory()
        self.assertEqual(report['registry_count'], len(REGISTRY))
        self.assertEqual(sum(report['permissions'].values()), len(REGISTRY))
        self.assertEqual(set(report['service_denial_operations']), set(REGISTRY))
        self.assertTrue(report['cli_not_exposed'])
        self.assertTrue(report['mcp_not_statically_routed'])
        self.assertIn('backup', report['principal_optional'])
        self.assertTrue(report['gaps'])


if __name__ == '__main__':
    unittest.main()
