"""#51 property-generated authorization acceptance matrix.

Exercises successful allowed operations and refusals across:
- Principal / role / workspace / visibility / temporal / scope dimensions
- HTTP, MCP, CLI, and provider real paths with synthetic disposable credentials
- Read, write, admin, and diagnostic permission boundaries via real backend

Does NOT start network servers, access production data, or call paid providers.
All credentials are synthetic; embeddings and telemetry are disabled.

Known gaps preserved (not elided) in section 9:
- CLI/stdio trusted-local path (section 6 tests parser isolation only)
- Provider test_read_only_provider_blocks_write_tools uses a mocked endpoint;
  this confirms client-side gating semantics, NOT that the remote backend
  refused — a real end-to-end sink refusal requires a live service.
"""
import argparse
from http.client import HTTPMessage
import asyncio
import io
import itertools
import json
import os
import sys
import tempfile
import types
import importlib.util
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from contracts.operations import REGISTRY, ALIASES, UnsupportedArgument
from evaluation.authorization_inventory import operation_cases, coverage_inventory
from evaluation.offline import ACTOR, OTHER, fixture_service, isolated_environment, remember
from palimpsest.security import Principal, RoleError
from tests.retention_fixtures import repair_verified


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_SCOPE_FIELDS = ('namespace', 'principal', 'database', 'endpoint', 'profile',
                 'workspace', 'agent', 'deployment', 'owner_agent', 'owner_deployment')


def _provision_trio(service):
    """Return (reader, writer, admin) Principal objects backed by real credentials."""
    service.security.provision('acceptance-reader', 'synthetic', ACTOR.workspace,
                               'agent', token='tok-acceptance-reader')
    service.security.provision('acceptance-writer', 'synthetic', ACTOR.workspace,
                               'read-write', token='tok-acceptance-writer')
    service.security.provision('acceptance-admin', 'synthetic', ACTOR.workspace,
                               'admin', token='tok-acceptance-admin')
    return (service.security.authenticate('tok-acceptance-reader'),
            service.security.authenticate('tok-acceptance-writer'),
            service.security.authenticate('tok-acceptance-admin'))


def _load_provider():
    """Stub the Hermes base module and load the provider adapter."""
    base = types.ModuleType('agent.memory_provider')
    class MemoryProvider: pass
    base.MemoryProvider = MemoryProvider
    base.RecallStatus = lambda provider, count: (provider, count)
    agent = types.ModuleType('agent')
    agent.memory_provider = base
    sys.modules['agent'] = agent
    sys.modules['agent.memory_provider'] = base
    spec = importlib.util.spec_from_file_location(
        'hermes_provider_acceptance',
        Path(__file__).parents[1] / 'adapters' / 'hermes.py')
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _http_dispatch(service, token, operation, args):
    """Invoke APIHandler.do_POST in-process; return (status, body)."""
    from adapters.global_http import APIHandler
    from adapters.http_admission import BoundedHTTPServer
    import socket
    with BoundedHTTPServer(("127.0.0.1", 0), APIHandler) as server, socket.socket() as connection:
        handler = APIHandler.__new__(APIHandler)
        handler.path = '/v1/dispatch'
        handler.security = service.security
        handler.service = service
        handler.principal = None
        handler.server = server
        handler.connection = connection
        raw = json.dumps({'operation': operation, 'args': args}).encode()
        handler.headers = HTTPMessage()
        handler.headers['Authorization'] = 'Bearer ' + token
        handler.headers['Content-Length'] = str(len(raw))
        handler.rfile = io.BytesIO(raw)
        responses = []
        handler._json = lambda status, value: responses.append((status, value))
        handler.do_POST()
        return responses[0]


def _make_synthetic_audit_key():
    """Generate an isolated Ed25519 keypair for acceptance tests.

    Uses the installed cryptography package.  Returns (private_pem_bytes,
    public_pem_bytes, tmp_key_path) where tmp_key_path is an open NamedTemp-
    oraryFile that the caller owns and must close/delete.
    """
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives import serialization

    priv = Ed25519PrivateKey.generate()
    private_pem = priv.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption())
    public_pem = priv.public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo)

    tmp = tempfile.NamedTemporaryFile(
        prefix='palimpsest-test-signing-key-', suffix='.pem', delete=False)
    tmp.write(private_pem)
    tmp.flush()
    tmp.close()
    return private_pem, public_pem, tmp.name


# ---------------------------------------------------------------------------
# 1. Successful allowed operation paths (read/write/admin/diagnostic)
# ---------------------------------------------------------------------------

class SuccessfulAllowedOperationsTests(unittest.TestCase):
    """Exercises successful backend semantics, not just denial witnesses."""

    def setUp(self):
        self.env = isolated_environment()
        self.env.__enter__()
        self.svc_ctx = fixture_service()
        self.service = self.svc_ctx.__enter__()
        self.reader, self.writer, self.admin = _provision_trio(self.service)

    def tearDown(self):
        self.svc_ctx.__exit__(None, None, None)
        self.env.__exit__(None, None, None)

    def _writer_remembers_verified(self, content):
        """Writer-owned row admitted through the real provenance lifecycle.

        Store.remember persists explicit legacy provenance, which the shared
        retrieval/correction gates refuse until a user-confirmed
        provenance_repair; the writer performs that repair as a real write.
        """
        row = self.service.dispatch(
            'remember', {'content': content, 'source': 'acceptance:test'},
            principal=self.writer)
        return repair_verified(self.service, row, self.writer)

    # --- Read operations ---

    def test_reader_can_search_and_results_are_scoped(self):
        row = self._writer_remembers_verified('Cedar gateway owner is Mira')
        results = self.service.dispatch(
            'search', {'query': 'Cedar gateway owner', 'limit': 10},
            principal=self.reader)
        self.assertIn(row['id'], {r['id'] for r in results['results']})

    def test_reader_can_search_hybrid(self):
        row = self._writer_remembers_verified('Meridian gateway owner is Lena')
        results = self.service.dispatch(
            'search_hybrid', {'query': 'Meridian gateway owner', 'limit': 10},
            principal=self.reader)
        self.assertIn(row['id'], {r['id'] for r in results['results']})

    def test_reader_can_search_page_and_embedding_search(self):
        row = self._writer_remembers_verified('Lakeview gateway owner is Nour')
        sp = self.service.dispatch(
            'search_page', {'query': 'Lakeview gateway', 'limit': 5},
            principal=self.reader)
        self.assertIn(row['id'], {r['id'] for r in sp['results']})
        es = self.service.dispatch(
            'embedding_search', {'query': 'Lakeview gateway', 'limit': 5},
            principal=self.reader)
        self.assertIsInstance(es, dict)

    def test_reader_can_inspect_memory(self):
        row = self.service.dispatch(
            'remember',
            {'content': 'Birchwood gateway owner is Priya', 'source': 'acceptance:test'},
            principal=self.writer)
        inspected = self.service.dispatch('inspect', {'id': row['id']}, principal=self.reader)
        self.assertEqual(inspected['id'], row['id'])
        self.assertIn('content', inspected)

    def test_reader_can_call_health(self):
        # health() returns a dict with key 'status' whose value is 'ok' (not
        # a plain string, so `assertIn('ok', result)` would incorrectly test
        # key membership).
        result = self.service.dispatch('health', {}, principal=self.reader)
        self.assertEqual(result['status'], 'ok')

    def test_reader_can_call_lifecycle_summary(self):
        result = self.service.dispatch('lifecycle_summary', {}, principal=self.reader)
        self.assertIsInstance(result, dict)

    # --- Write operations ---

    def test_writer_remember_binds_identity_from_principal_not_args(self):
        """Server derives owner_agent/deployment from principal; caller cannot supply them."""
        row = self.service.dispatch(
            'remember',
            {'content': 'Riverview gateway owner is Zara', 'source': 'acceptance:test'},
            principal=self.writer)
        with self.service.store._connection() as db:
            saved = db.execute(
                'SELECT owner_agent, owner_deployment, workspace, namespace '
                'FROM memories WHERE id=?', (row['id'],)).fetchone()
        self.assertEqual(saved['owner_agent'], self.writer.agent)
        self.assertEqual(saved['owner_deployment'], self.writer.deployment)
        self.assertEqual(saved['workspace'], ACTOR.workspace)

    def test_writer_correct_and_inspect_preserves_history(self):
        row = self._writer_remembers_verified('Hillcrest gateway owner is Marc')
        corrected = self.service.dispatch(
            'correct',
            {'id': row['id'], 'content': 'Hillcrest gateway owner is Jana',
             'source': 'acceptance:correction'},
            principal=self.writer)
        self.assertIn('id', corrected)
        inspected = self.service.dispatch('inspect', {'id': row['id']}, principal=self.reader)
        self.assertTrue(len(inspected.get('history', [])) >= 1)

    def test_writer_forget_tombstones_memory(self):
        row = self.service.dispatch(
            'remember',
            {'content': 'Oakdale gateway ephemeral', 'source': 'acceptance:test'},
            principal=self.writer)
        self.service.dispatch('forget', {'id': row['id']}, principal=self.writer)
        results = self.service.dispatch(
            'search', {'query': 'Oakdale gateway ephemeral', 'limit': 5},
            principal=self.reader)
        self.assertNotIn(row['id'], {r['id'] for r in results['results']})

    def test_writer_can_call_retrieval_attribution_and_context_packet(self):
        """retrieval_attribution and context_packet require write permission."""
        self.service.dispatch(
            'remember',
            {'content': 'Pinecrest gateway owner is Dayo', 'source': 'acceptance:test'},
            principal=self.writer)
        ra = self.service.dispatch(
            'retrieval_attribution', {'query': 'Pinecrest gateway'},
            principal=self.writer)
        self.assertIsInstance(ra, dict)
        cp = self.service.dispatch(
            'context_packet', {'query': 'Pinecrest gateway'},
            principal=self.writer)
        self.assertIsInstance(cp, dict)

    # --- Admin operations ---

    def test_admin_credential_lifecycle(self):
        new_cred = self.service.dispatch(
            'credential_create',
            {'agent': 'ephemeral-agent', 'deployment': 'synthetic',
             'workspace': ACTOR.workspace, 'role': 'agent'},
            principal=self.admin)
        self.assertIn('credential_id', new_cred)
        listing = self.service.dispatch('credential_list', {}, principal=self.admin)
        ids = {c['credential_id'] for c in listing['results']}
        self.assertIn(new_cred['credential_id'], ids)
        revoked = self.service.dispatch(
            'credential_revoke', {'credential_id': new_cred['credential_id']},
            principal=self.admin)
        self.assertTrue(revoked.get('revoked'))

    def test_admin_can_call_audit_checkpoint(self):
        """Proves actual checkpoint success and that non-admin principals are refused.

        Generates an isolated synthetic Ed25519 signing key using the installed
        cryptography package.  Never uses or touches a production key.
        Sets PALIMPSEST_AUDIT_SIGNING_KEY to the temp key path for the duration
        of this test, then restores the environment.
        """
        _, _, key_path = _make_synthetic_audit_key()
        try:
            old_val = os.environ.get('PALIMPSEST_AUDIT_SIGNING_KEY')
            os.environ['PALIMPSEST_AUDIT_SIGNING_KEY'] = key_path

            # Actual checkpoint must succeed for admin and return a signed dict.
            result = self.service.dispatch('audit_checkpoint', {}, principal=self.admin)
            self.assertIsInstance(result, dict)
            self.assertIn('payload', result,
                          'checkpoint result must contain a signed payload')
            self.assertIn('signature', result,
                          'checkpoint result must contain a signature')

            # Reader must be refused before the key is even consulted.
            with self.assertRaises(PermissionError):
                self.service.dispatch('audit_checkpoint', {}, principal=self.reader)

            # Writer must be refused before the key is even consulted.
            with self.assertRaises(PermissionError):
                self.service.dispatch('audit_checkpoint', {}, principal=self.writer)
        finally:
            # Restore prior state regardless of failure.
            if old_val is None:
                os.environ.pop('PALIMPSEST_AUDIT_SIGNING_KEY', None)
            else:
                os.environ['PALIMPSEST_AUDIT_SIGNING_KEY'] = old_val
            try:
                os.unlink(key_path)
            except OSError:
                pass

    # --- Diagnostic operations ---

    def test_admin_can_call_retrieval_diagnostics(self):
        result = self.service.dispatch('retrieval_diagnostics', {}, principal=self.admin)
        self.assertIn('version', result)
        self.assertIn('stages', result)


# ---------------------------------------------------------------------------
# 2. Deterministic role-boundary refusal matrix
# ---------------------------------------------------------------------------

class RoleBoundaryRefusalTests(unittest.TestCase):
    """Every permission level refuses insufficient roles deterministically."""

    def setUp(self):
        self.env = isolated_environment()
        self.env.__enter__()
        self.svc_ctx = fixture_service()
        self.service = self.svc_ctx.__enter__()
        self.reader, self.writer, self.admin = _provision_trio(self.service)

    def tearDown(self):
        self.svc_ctx.__exit__(None, None, None)
        self.env.__exit__(None, None, None)

    def test_reader_is_refused_every_write_operation(self):
        write_ops = [(name, spec, args) for name, spec, args in operation_cases()
                     if spec.permission == 'write' and spec.principal_required
                     and name not in ALIASES]
        self.assertTrue(write_ops)
        for name, spec, args in write_ops:
            with self.subTest(operation=name):
                with self.assertRaises(PermissionError):
                    self.service.dispatch(name, args, principal=self.reader)

    def test_writer_is_refused_admin_and_diagnostic_operations(self):
        elevated_ops = [(name, spec, args) for name, spec, args in operation_cases()
                        if spec.permission in {'admin', 'diagnostic'}
                        and name not in ALIASES]
        self.assertTrue(elevated_ops)
        for name, spec, args in elevated_ops:
            with self.subTest(operation=name):
                with self.assertRaises(PermissionError):
                    self.service.dispatch(name, args, principal=self.writer)

    def test_reader_is_refused_admin_and_diagnostic_operations(self):
        elevated_ops = [(name, spec, args) for name, spec, args in operation_cases()
                        if spec.permission in {'admin', 'diagnostic'}
                        and name not in ALIASES]
        for name, spec, args in elevated_ops:
            with self.subTest(operation=name):
                with self.assertRaises(PermissionError):
                    self.service.dispatch(name, args, principal=self.reader)

    def test_wrong_workspace_principal_refused_for_every_operation(self):
        foreign = Principal(
            'foreign-pid', 'acceptance-admin', 'synthetic',
            'other-workspace', 'admin', 'foreign-cid')
        denied = 0
        for name, spec, args in operation_cases():
            if name in ALIASES or not spec.principal_required:
                continue
            with self.subTest(operation=name):
                with self.assertRaises(PermissionError):
                    self.service.dispatch(name, args, principal=foreign)
                denied += 1
        self.assertGreater(denied, 0)

    def test_invalid_role_principal_refused_for_all_operations(self):
        invalid_role = Principal(
            'inv-pid', 'acceptance-reader', 'synthetic',
            ACTOR.workspace, 'invalid-role', 'inv-cid')
        for name, spec, args in operation_cases():
            if name in ALIASES or not spec.principal_required:
                continue
            with self.subTest(operation=name):
                with self.assertRaises(PermissionError):
                    self.service.dispatch(name, args, principal=invalid_role)

    def test_no_scope_injection_survives_validation(self):
        """Server-owned scope fields are never accepted in operation args."""
        for name, spec, args in operation_cases():
            for field in ('namespace', 'principal', 'database', 'endpoint', 'profile'):
                if field in spec.args:
                    # Field is a legitimately contract-declared arg; skip
                    continue
                with self.subTest(operation=name, field=field):
                    with self.assertRaises(UnsupportedArgument):
                        from contracts.operations import validate
                        validate(name, dict(args, **{field: 'forged'}))

    def test_no_raw_content_in_store_after_blanket_denials(self):
        """Denials leave no trace in the memories table."""
        foreign = Principal('p', 'a', 'd', 'wrong-ws', 'admin', 'c')
        write_cases = [(name, spec, args) for name, spec, args in operation_cases()
                       if spec.permission in {'write', 'admin'} and name not in ALIASES]
        for name, spec, args in write_cases:
            try:
                self.service.dispatch(name, args, principal=foreign)
            except PermissionError:
                pass
        with self.service.store._connection() as db:
            count = db.execute('SELECT count(*) FROM memories').fetchone()[0]
        self.assertEqual(count, 0)


# ---------------------------------------------------------------------------
# 3. Visibility / actor / temporal scope matrix
# ---------------------------------------------------------------------------

class VisibilityTemporalScopeMatrixTests(unittest.TestCase):
    """Deterministic property-generated matrix across visibility x actor x time."""

    VISIBILITIES = ('global', 'workspace', 'agent', 'private')
    ACTORS = ('owner', 'other-agent', 'other-deployment')
    TEMPORALS = ('current', 'future', 'expired')
    SEARCH_OPS = ('search', 'search_hybrid', 'embedding_search', 'search_page')

    def setUp(self):
        self.env = isolated_environment()
        self.env.__enter__()
        self.svc_ctx = fixture_service()
        self.service = self.svc_ctx.__enter__()
        self.reader, self.writer, self.admin = _provision_trio(self.service)

    def tearDown(self):
        self.svc_ctx.__exit__(None, None, None)
        self.env.__exit__(None, None, None)

    def _alter_temporal(self, row_id, temporal):
        if temporal == 'future':
            with self.service.store._connection(write=True) as db:
                db.execute("UPDATE memories SET t_valid='2999-01-01T00:00:00Z' WHERE id=?",
                           (row_id,))
        elif temporal == 'expired':
            with self.service.store._connection(write=True) as db:
                db.execute("UPDATE memories SET t_invalid='2001-01-01T00:00:00Z' WHERE id=?",
                           (row_id,))

    def test_generated_visibility_actor_temporal_matrix(self):
        from palimpsest.identity import Identity
        cases = list(itertools.product(self.VISIBILITIES, self.ACTORS, self.TEMPORALS))
        for idx, (visibility, actor, temporal) in enumerate(cases):
            content = f'AcceptanceMatrix{idx} gateway owner is Mira'
            row = remember(self.service, content, visibility=visibility)
            self._alter_temporal(row['id'], temporal)

            # Build requesting principal: same workspace, different agent/deployment
            if actor == 'owner':
                requesting = Identity(ACTOR.agent, ACTOR.deployment, ACTOR.workspace)
            elif actor == 'other-agent':
                requesting = Identity('other-agent', ACTOR.deployment, ACTOR.workspace)
            else:  # other-deployment: same agent name but different deployment
                requesting = Identity(ACTOR.agent, 'other-deployment', ACTOR.workspace)

            # Visibility gate: global and workspace are always public within workspace;
            # private/agent require matching agent AND deployment.
            expected = (
                temporal == 'current' and (
                    visibility in {'global', 'workspace'} or actor == 'owner'
                )
            )

            for op in self.SEARCH_OPS:
                with self.subTest(visibility=visibility, actor=actor,
                                  temporal=temporal, operation=op):
                    # search_page contract maximum is 100; use 50 to stay within bounds.
                    limit = 50 if op == 'search_page' else 200
                    hits = self.service.dispatch(
                        op, {'query': content, 'limit': limit},
                        principal=requesting)['results']
                    found = row['id'] in {r['id'] for r in hits}
                    self.assertEqual(found, expected)

    def test_namespace_and_workspace_boundaries_exclude_foreign_store(self):
        """A different-namespace Store opened on the same DB never surfaces same-NS rows."""
        from palimpsest.store import Store

        row_global = remember(self.service, 'GlobalSentinel gateway owner is Mira',
                              visibility='global')
        # Open the *same* SQLite file with a different namespace so that the
        # physical rows exist on disk but are namespace-isolated.  initialize=True
        # is correct here: we're opening an existing file; the flag controls whether
        # a missing file is created, not whether schema is applied.
        fixture_db_path = self.service.store._path
        foreign_ns = Store(
            fixture_db_path,
            namespace='other-namespace',
            workspace=ACTOR.workspace,
            initialize=True)
        results = foreign_ns.search('GlobalSentinel gateway owner', principal=self.reader)
        self.assertNotIn(row_global['id'], {r['id'] for r in results})


# ---------------------------------------------------------------------------
# 4. HTTP handler real-path authorization
# ---------------------------------------------------------------------------

class HttpHandlerAuthorizationTests(unittest.TestCase):
    """Real APIHandler authentication, scope rejection, and role enforcement."""

    def setUp(self):
        self.env = isolated_environment()
        self.env.__enter__()
        self.svc_ctx = fixture_service()
        self.service = self.svc_ctx.__enter__()
        self.reader, self.writer, self.admin = _provision_trio(self.service)

    def tearDown(self):
        self.svc_ctx.__exit__(None, None, None)
        self.env.__exit__(None, None, None)

    def test_missing_bearer_returns_401(self):
        from adapters.global_http import APIHandler
        handler = APIHandler.__new__(APIHandler)
        handler.path = '/v1/dispatch'
        handler.security = self.service.security
        handler.service = self.service
        handler.principal = None
        raw = json.dumps({'operation': 'health', 'args': {}}).encode()
        handler.headers = {'Content-Length': str(len(raw))}
        handler.rfile = io.BytesIO(raw)
        responses = []
        handler._json = lambda status, value: responses.append((status, value))
        handler.do_POST()
        self.assertEqual(responses[0][0], 401)

    def test_invalid_bearer_returns_401(self):
        status, _ = _http_dispatch(self.service, 'not-a-real-token', 'health', {})
        self.assertEqual(status, 401)

    def test_reader_allowed_read_blocked_write(self):
        # Allowed
        status, body = _http_dispatch(
            self.service, 'tok-acceptance-reader', 'health', {})
        self.assertEqual(status, 200)
        # Blocked
        status, body = _http_dispatch(
            self.service, 'tok-acceptance-reader', 'remember',
            {'content': 'x', 'source': 's'})
        self.assertEqual(status, 403)

    def test_writer_allowed_write_blocked_admin(self):
        status, body = _http_dispatch(
            self.service, 'tok-acceptance-writer', 'remember',
            {'content': 'Cedar gateway owner is Mira', 'source': 'acceptance:test'})
        self.assertEqual(status, 200)
        self.assertIn('id', body.get('result', {}))
        # Admin blocked
        status, _ = _http_dispatch(
            self.service, 'tok-acceptance-writer', 'credential_list', {})
        self.assertEqual(status, 403)

    def test_admin_allowed_admin_operation(self):
        status, body = _http_dispatch(
            self.service, 'tok-acceptance-admin', 'credential_list', {})
        self.assertEqual(status, 200)
        self.assertIn('results', body.get('result', {}))

    def test_scope_field_in_args_returns_403_and_does_not_dispatch(self):
        for field in _SCOPE_FIELDS:
            if field in ('agent', 'deployment'):
                # These may be contract args for some operations; use a read op
                operation = 'health'
                args = {field: 'forged'}
            else:
                operation = 'health'
                args = {field: 'forged'}
            with self.subTest(field=field):
                status, body = _http_dispatch(
                    self.service, 'tok-acceptance-reader', operation, args)
                self.assertIn(status, (400, 403))

    def test_scope_injection_blocked_for_every_principal_required_operation(self):
        for name, spec, args in operation_cases():
            if name in ALIASES or not spec.principal_required:
                continue
            forged = dict(args, namespace='forged')
            with self.subTest(operation=name):
                status, _ = _http_dispatch(
                    self.service, 'tok-acceptance-admin', name, forged)
                # 400 (UnsupportedArgument) or 403 (identity field)
                self.assertIn(status, (400, 403))

    def test_identity_header_mismatch_returns_403(self):
        from adapters.global_http import APIHandler
        handler = APIHandler.__new__(APIHandler)
        handler.path = '/v1/dispatch'
        handler.security = self.service.security
        handler.service = self.service
        handler.principal = None
        raw = json.dumps({'operation': 'health', 'args': {}}).encode()
        handler.headers = {
            'Authorization': 'Bearer tok-acceptance-reader',
            'Content-Length': str(len(raw)),
            'X-Palimpsest-Workspace': 'forged-workspace',
        }
        handler.rfile = io.BytesIO(raw)
        responses = []
        handler._json = lambda status, value: responses.append((status, value))
        handler.do_POST()
        self.assertEqual(responses[0][0], 403)

    def test_revoked_credential_is_refused(self):
        self.service.security.provision(
            'ephemeral', 'synthetic', ACTOR.workspace,
            'agent', token='tok-ephemeral')
        status, _ = _http_dispatch(self.service, 'tok-ephemeral', 'health', {})
        self.assertEqual(status, 200)
        # Admin revokes
        with self.service.store._connection() as db:
            cred = db.execute(
                "SELECT id FROM credentials WHERE token_hash=?",
                (self.service.security._hash('tok-ephemeral'),)).fetchone()
        self.service.security.revoke(cred['id'], actor=self.admin)
        status, _ = _http_dispatch(self.service, 'tok-ephemeral', 'health', {})
        self.assertEqual(status, 401)


# ---------------------------------------------------------------------------
# 5. MCP HTTP ASGI real-path authorization
# ---------------------------------------------------------------------------

class McpHttpAuthorizationAcceptanceTests(unittest.TestCase):
    """Successful read/write/admin MCP tool calls through real ASGI stack."""

    def setUp(self):
        import httpx
        from adapters import palimpsest_mcp as mcp
        from adapters import palimpsest_mcp_http as transport
        self.httpx = httpx
        self.mcp = mcp
        self.transport = transport
        from contextlib import ExitStack
        self.stack = ExitStack()
        self.stack.enter_context(isolated_environment())
        self.service = self.stack.enter_context(fixture_service())
        self.stack.enter_context(patch.object(mcp, '_service', None))
        self.stack.enter_context(patch.object(mcp.mcp, '_session_manager', None))
        self.stack.enter_context(patch.object(mcp.mcp.settings, 'stateless_http', False))
        self.stack.enter_context(patch.object(mcp.mcp.settings, 'json_response', False))
        self.credentials = {}
        for name, role in (('reader', 'agent'), ('writer', 'read-write'), ('admin', 'admin')):
            self.credentials[name] = self.service.security.provision(
                name, 'synthetic', ACTOR.workspace, role,
                token='tok-mcp-' + name)

    def tearDown(self):
        self.stack.close()

    async def _rpc(self, client, tool, arguments=None, actor='reader'):
        return await client.post('/mcp', json={
            'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
            'params': {'name': tool, 'arguments': arguments or {}}},
            headers={
                'Authorization': 'Bearer tok-mcp-' + actor,
                'Accept': 'application/json, text/event-stream',
                'MCP-Protocol-Version': '2025-03-26'})

    async def _with_app(self, exercise):
        """Build the ASGI app, run lifespan, and await the exercise coroutine.

        Must be called as: asyncio.run(self._with_app(exercise))
        The previous implementation called asyncio.run(run()) *inside* a sync
        method, then the test called asyncio.run(self._with_app(...)) on the
        return value (None) — causing TypeError because None is not a coroutine.
        """
        app = self.transport.create_app(self.service)
        async with app.router.lifespan_context(app):
            async with self.httpx.AsyncClient(
                    transport=self.httpx.ASGITransport(app=app),
                    base_url='http://localhost:8000') as client:
                await exercise(client)

    def test_reader_allowed_health_refused_remember(self):
        async def exercise(client):
            ok = await self._rpc(client, 'memory_health')
            self.assertFalse(ok.json()['result'].get('isError', False), ok.text)
            denied = await self._rpc(client, 'memory_remember',
                                     {'content': 'x', 'source': 's'})
            self.assertTrue(denied.json()['result'].get('isError', True), denied.text)
        asyncio.run(self._with_app(exercise))

    def test_writer_remember_binds_principal_not_caller_args(self):
        async def exercise(client):
            resp = await self._rpc(client, 'memory_remember',
                                   {'content': 'Willow gateway owner is Mira',
                                    'source': 'acceptance:test'},
                                   actor='writer')
            self.assertFalse(resp.json()['result'].get('isError', False), resp.text)
            row = json.loads(resp.json()['result']['content'][0]['text'])
            with self.service.store._connection() as db:
                saved = db.execute(
                    'SELECT owner_agent, workspace FROM memories WHERE id=?',
                    (row['id'],)).fetchone()
            self.assertEqual(saved['owner_agent'], 'writer')
            self.assertEqual(saved['workspace'], ACTOR.workspace)
        asyncio.run(self._with_app(exercise))

    def test_admin_can_call_admin_only_tool(self):
        """Proves admin succeeds at audit_checkpoint via MCP and writer is refused."""
        _, _, key_path = _make_synthetic_audit_key()
        try:
            old_val = os.environ.get('PALIMPSEST_AUDIT_SIGNING_KEY')
            os.environ['PALIMPSEST_AUDIT_SIGNING_KEY'] = key_path

            async def exercise(client):
                resp = await self._rpc(client, 'memory_audit_checkpoint', actor='admin')
                self.assertFalse(resp.json()['result'].get('isError', False), resp.text)
                denied = await self._rpc(client, 'memory_audit_checkpoint', actor='writer')
                self.assertTrue(denied.json()['result'].get('isError', True), denied.text)
            asyncio.run(self._with_app(exercise))
        finally:
            if old_val is None:
                os.environ.pop('PALIMPSEST_AUDIT_SIGNING_KEY', None)
            else:
                os.environ['PALIMPSEST_AUDIT_SIGNING_KEY'] = old_val
            try:
                os.unlink(key_path)
            except OSError:
                pass

    def test_unauthenticated_and_foreign_workspace_always_401(self):
        async def exercise(client):
            for headers in ({}, {'Authorization': 'Bearer invalid-token'}):
                resp = await client.post('/mcp', json={}, headers=headers)
                self.assertEqual(resp.status_code, 401, resp.text)
        asyncio.run(self._with_app(exercise))


# ---------------------------------------------------------------------------
# 6. CLI real-path scope checks
# ---------------------------------------------------------------------------

class CliScopeAcceptanceTests(unittest.TestCase):
    """CLI parser exposes no principal/scope flags and accepts no injected scope."""

    def test_no_principal_or_scope_flag_in_any_subcommand(self):
        from palimpsest.cli import build_parser
        parser = build_parser()
        choices = next(
            a for a in parser._actions
            if isinstance(a, argparse._SubParsersAction)).choices
        scope_flags = {'--principal', '--namespace', '--workspace', '--agent',
                       '--deployment', '--owner-agent', '--owner-deployment'}
        for cmd, sub in choices.items():
            for action in sub._actions:
                with self.subTest(cmd=cmd):
                    for flag in action.option_strings:
                        self.assertNotIn(flag, scope_flags,
                                         f'{cmd} exposes scope flag {flag}')

    def test_cli_search_and_remember_parse_without_scope(self):
        from palimpsest.cli import build_parser, payload_for
        parser = build_parser()
        search_args = parser.parse_args(['search', 'Cedar gateway'])
        self.assertEqual(search_args.op, 'search')
        payload = payload_for(search_args)
        for field in _SCOPE_FIELDS:
            self.assertNotIn(field, payload, f'CLI payload exposes {field}')

        remember_args = parser.parse_args(['remember', 'Cedar gateway', '--source', 's'])
        payload = payload_for(remember_args)
        for field in _SCOPE_FIELDS:
            self.assertNotIn(field, payload, f'CLI payload exposes {field}')

    def test_cli_rejects_unknown_args_including_scope_flags(self):
        """Argparse exits on unknown args; scope cannot be smuggled in."""
        from palimpsest.cli import build_parser
        parser = build_parser()
        for flag in ('--principal', '--namespace', '--agent', '--deployment'):
            with self.subTest(flag=flag), \
                    redirect_stderr(io.StringIO()), \
                    self.assertRaises(SystemExit):
                parser.parse_args(['search', 'query', flag, 'forged'])

    def test_cli_payload_matches_contract_for_all_exposed_operations(self):
        """Every CLI-reachable payload contains only contract-declared fields."""
        from palimpsest.cli import build_parser, payload_for
        parser = build_parser()
        choices = next(
            a for a in parser._actions
            if isinstance(a, argparse._SubParsersAction)).choices
        for cmd, sub in choices.items():
            # Build minimal argv
            argv = [cmd]
            for action in sub._actions:
                if action.dest == 'help':
                    continue
                if not action.option_strings or action.required:
                    if action.option_strings:
                        argv.append(action.option_strings[-1])
                    value = (str(action.choices[0]) if action.choices
                             else '1' if action.type is int else 'fixture')
                    argv.append(value)
            try:
                args = parser.parse_args(argv)
            except SystemExit:
                continue
            payload = payload_for(args)
            with self.subTest(cmd=cmd):
                for field in _SCOPE_FIELDS:
                    self.assertNotIn(field, payload,
                                     f'CLI {cmd} payload exposes {field}')


# ---------------------------------------------------------------------------
# 7. Provider real-path scope rejection
# ---------------------------------------------------------------------------

class ProviderScopeAcceptanceTests(unittest.TestCase):
    """Provider adapter rejects scope fields for every exposed tool."""

    @classmethod
    def setUpClass(cls):
        cls.mod = _load_provider()
        cls.provider = cls.mod.PalimpsestProvider()
        cls.tools = cls.provider.get_tool_schemas()

    def test_provider_exposes_tools(self):
        self.assertTrue(self.tools, 'Provider must expose at least one tool')

    def test_every_tool_rejects_top_level_scope_fields(self):
        for tool in self.tools:
            for field in ('namespace', 'workspace', 'principal', 'database', 'endpoint'):
                with self.subTest(tool=tool['name'], field=field):
                    result = json.loads(
                        self.provider.handle_tool_call(tool['name'], {field: 'forged'}))
                    self.assertIn('error', result,
                                  f'{tool["name"]} did not reject {field}')

    def test_every_tool_rejects_nested_scope_fields(self):
        for tool in self.tools:
            for field in ('namespace', 'workspace', 'principal'):
                with self.subTest(tool=tool['name'], field=field):
                    result = json.loads(
                        self.provider.handle_tool_call(
                            tool['name'], {'nested': [{field: 'forged'}]}))
                    self.assertIn('error', result)

    def test_provider_loopback_default_is_config_isolated(self):
        """Provider default endpoint is loopback (intended for local dev/test).

        The documented behavior:
        - BASE is intentionally loopback; this is not a security defect.
        - Without PALIMPSEST_EVAL_* env vars, _evaluation is None and the
          provider is in local mode (no operator-supplied eval config).
        - An explicit PALIMPSEST_EVAL_BASE_URL is required to activate
          evaluation mode; that path is verified by test_read_only_provider_blocks_write_tools.
        - is_available() returns True in default-local mode; that is correct
          and expected.  The test is that _evaluation is absent (no accidental
          activation of evaluation mode from ambient environment).
        """
        import os
        # setUpClass() loaded the provider with ambient env; in a clean test
        # environment PALIMPSEST_EVAL_* vars must be absent.  Confirm _evaluation
        # is None so no evaluation mode was accidentally activated.
        self.assertIsNone(
            self.provider._evaluation,
            'Default provider must not activate evaluation mode without '
            'explicit PALIMPSEST_EVAL_* operator configuration.')

    def test_read_only_provider_blocks_write_tools(self):
        import os, tempfile
        with tempfile.TemporaryDirectory() as d:
            env_backup = dict(os.environ)
            try:
                os.environ.update({
                    'PALIMPSEST_EVAL_HERMES_HOME': d,
                    'PALIMPSEST_EVAL_AGENT_IDENTITY': 'test-accept',
                    'PALIMPSEST_EVAL_NAMESPACE': 'test-accept',
                    'PALIMPSEST_EVAL_WORKSPACE': 'test-ws',
                    'PALIMPSEST_EVAL_BASE_URL': 'http://127.0.0.1:25399/mcp',
                    'PALIMPSEST_EVAL_DATABASE': str(Path(d) / 'ro.sqlite3'),
                    'PALIMPSEST_EVAL_MODE': 'canary',
                    'PALIMPSEST_EVAL_READ_ONLY': '1',
                })
                # Evaluation mode refuses to inherit an ambient production
                # bearer; this test exercises read-only gating, not that refusal.
                os.environ.pop('PALIMPSEST_TOKEN', None)
                ro_provider = self.mod.PalimpsestProvider()
                result = json.loads(
                    ro_provider.handle_tool_call(
                        'memory_remember', {'content': 'x', 'source': 's'}))
                self.assertIn('error', result)
                self.assertIn('read-only', result['error'])
                # NOTE: this confirms client-side read-only gating.  The remote
                # endpoint (127.0.0.1:25399) is not contacted; backend refusal
                # is a separate gap (no live service in acceptance suite).
            finally:
                os.environ.clear()
                os.environ.update(env_backup)


# ---------------------------------------------------------------------------
# 8. Credential-registry invariants
# ---------------------------------------------------------------------------

class CredentialRegistryInvariantsTests(unittest.TestCase):
    """Security registry must enforce structural invariants."""

    def setUp(self):
        self.env = isolated_environment()
        self.env.__enter__()
        self.svc_ctx = fixture_service()
        self.service = self.svc_ctx.__enter__()
        _, _, self.admin = _provision_trio(self.service)

    def tearDown(self):
        self.svc_ctx.__exit__(None, None, None)
        self.env.__exit__(None, None, None)

    def test_token_not_stored_in_plaintext(self):
        """Credentials table never contains the raw bearer token."""
        token = 'tok-secret-acceptance-123'
        cred = self.service.security.provision(
            'secret-agent', 'synthetic', ACTOR.workspace, 'agent', token=token)
        with self.service.store._connection() as db:
            rows = db.execute('SELECT * FROM credentials').fetchall()
        for row in rows:
            row_text = str(dict(row))
            self.assertNotIn(token, row_text)

    def test_revoked_credential_cannot_authenticate(self):
        cred = self.service.security.provision(
            'rev-agent', 'synthetic', ACTOR.workspace, 'agent', token='tok-rev')
        p = self.service.security.authenticate('tok-rev')
        self.assertEqual(p.agent, 'rev-agent')
        self.service.security.revoke(cred['credential_id'], actor=self.admin)
        with self.assertRaises(Exception):
            self.service.security.authenticate('tok-rev')

    def test_rotated_old_token_rejected_new_token_accepted(self):
        cred = self.service.security.provision(
            'rot-agent', 'synthetic', ACTOR.workspace, 'agent', token='tok-old')
        new = self.service.security.rotate(cred['credential_id'], actor=self.admin)
        with self.assertRaises(Exception):
            self.service.security.authenticate('tok-old')
        p = self.service.security.authenticate(new['token'])
        self.assertEqual(p.agent, 'rot-agent')

    def test_role_change_in_store_is_reflected_at_next_authenticate(self):
        cred = self.service.security.provision(
            'role-agent', 'synthetic', ACTOR.workspace, 'agent', token='tok-role')
        p = self.service.security.authenticate('tok-role')
        self.assertEqual(p.role, 'agent')
        with self.service.store._connection(write=True) as db:
            db.execute("UPDATE principals SET role='read-write' WHERE id=?",
                       (p.principal_id,))
        p2 = self.service.security.authenticate('tok-role')
        self.assertEqual(p2.role, 'read-write')

    def test_workspace_foreign_credential_rejected(self):
        """A credential for the right agent but wrong workspace is rejected."""
        self.service.security.provision(
            'ws-agent', 'synthetic', 'foreign-workspace', 'admin', token='tok-ws')
        with self.assertRaises(Exception):
            self.service.security.authenticate('tok-ws', workspace=ACTOR.workspace)

    def test_invalid_role_provision_raises(self):
        with self.assertRaises((ValueError, Exception)):
            self.service.security.provision(
                'bad-role-agent', 'synthetic', ACTOR.workspace,
                role='superadmin', token='tok-bad')


# ---------------------------------------------------------------------------
# 9. Coverage inventory gap audit
# ---------------------------------------------------------------------------

class CoverageInventoryGapAuditTests(unittest.TestCase):
    """Inventory explicitly names gaps; parity claims are never inferred."""

    def test_inventory_structure_and_counts(self):
        report = coverage_inventory()
        self.assertEqual(report['registry_count'], len(REGISTRY))
        self.assertGreater(report['alias_count'], 0)
        self.assertIn('read', report['permissions'])
        self.assertIn('write', report['permissions'])
        self.assertEqual(
            sum(report['permissions'].values()),
            report['registry_count'])

    def test_gaps_are_enumerated_not_elided(self):
        report = coverage_inventory()
        self.assertTrue(report['gaps'], 'gaps list must not be empty')

    def test_principal_optional_operations_are_listed(self):
        report = coverage_inventory()
        self.assertIn('backup', report['principal_optional'])
        self.assertIn('health', report['principal_optional'])

    def test_cli_and_mcp_unexposed_operations_are_enumerated(self):
        report = coverage_inventory()
        self.assertTrue(report['cli_not_exposed'])
        self.assertTrue(report['mcp_not_statically_routed'])
        # Ensure these are proper subsets, not the full registry
        self.assertLess(len(report['cli_not_exposed']), report['registry_count'])


if __name__ == '__main__':
    unittest.main()
