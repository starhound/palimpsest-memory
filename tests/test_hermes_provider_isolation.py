import importlib.util, json, os, sys, tempfile, types, unittest
from pathlib import Path


def load_provider():
    base = types.ModuleType("agent.memory_provider")
    class MemoryProvider: pass
    base.MemoryProvider = MemoryProvider
    base.RecallStatus = lambda provider, count: (provider, count)
    agent = types.ModuleType("agent"); agent.memory_provider = base
    sys.modules["agent"] = agent; sys.modules["agent.memory_provider"] = base
    spec = importlib.util.spec_from_file_location("hermes_provider_test", Path(__file__).parents[1] / "adapters" / "hermes.py")
    mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod); return mod


class ProviderIsolationTests(unittest.TestCase):
    def setUp(self):
        # Evaluation-mode construction refuses an ambient production bearer;
        # these tests assert isolation semantics, not that ambient refusal.
        self._saved_token = os.environ.pop("PALIMPSEST_TOKEN", None)

    def tearDown(self):
        for k in list(os.environ):
            if k.startswith("PALIMPSEST_EVAL_"): os.environ.pop(k)
        if self._saved_token is not None: os.environ["PALIMPSEST_TOKEN"] = self._saved_token

    def test_production_defaults_are_unchanged(self):
        m = load_provider(); p = m.PalimpsestProvider()
        self.assertEqual(p.base, m.BASE); self.assertEqual(p.namespace, "cloud-hermes/default"); self.assertEqual(p.workspace, "global"); self.assertFalse(p.read_only)

    def test_evaluation_config_isolated_and_read_only(self):
        with tempfile.TemporaryDirectory() as d:
            vals = {"HERMES_HOME": d, "AGENT_IDENTITY": "eval-canary", "NAMESPACE": "eval-canary", "WORKSPACE": "pilot", "BASE_URL": "http://127.0.0.1:25300/mcp", "DATABASE": str(Path(d)/"eval.sqlite3"), "MODE": "canary", "READ_ONLY": "1"}
            os.environ.update({"PALIMPSEST_EVAL_"+k:v for k,v in vals.items()})
            m = load_provider(); p = m.PalimpsestProvider()
            self.assertEqual((p.namespace,p.workspace,p.agent_identity), ("eval-canary","pilot","eval-canary")); self.assertTrue(p.read_only)
            self.assertEqual(p.handle_tool_call("memory_remember", {"content":"x","source":"t"}), '{"error": "evaluation provider is read-only"}')
            self.assertEqual(p.handle_tool_call("memory_search_hybrid", {"query":"x","workspace":"prod"}), '{"error": "scope and endpoint are server-controlled"}')

    def test_missing_or_invalid_config_fails_closed(self):
        old_env = dict(os.environ)
        try:
            os.environ["PALIMPSEST_EVAL_MODE"] = "canary"
            with self.assertRaises(ValueError): load_provider().PalimpsestProvider()
            os.environ.clear()
            os.environ.update({"PALIMPSEST_EVAL_HERMES_HOME":"/data", "PALIMPSEST_EVAL_AGENT_IDENTITY":"x", "PALIMPSEST_EVAL_NAMESPACE":"n", "PALIMPSEST_EVAL_WORKSPACE":"w", "PALIMPSEST_EVAL_BASE_URL":"http://192.0.2.1/mcp", "PALIMPSEST_EVAL_DATABASE":"/tmp/x.sqlite3", "PALIMPSEST_EVAL_MODE":"canary", "PALIMPSEST_EVAL_READ_ONLY":"1"})
            with self.assertRaises(ValueError) as ctx: load_provider().PalimpsestProvider()
            self.assertNotIn("192.0.2.1", str(ctx.exception)); self.assertNotIn("/data", str(ctx.exception))
        finally:
            os.environ.clear()
            os.environ.update(old_env)


    def test_rpc_accepts_direct_json_response(self):
        m = load_provider(); p = m.PalimpsestProvider()
        class Response:
            headers = {}
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def read(self, *args): return b'{"jsonrpc":"2.0","id":1,"result":{"ok":true}}'
        from unittest.mock import patch
        with patch.object(m.urllib.request, "urlopen", return_value=Response()):
            self.assertEqual(p._rpc("health", {}, retry=False), {"ok": True})

    def test_recall_count_matches_only_delivered_rows(self):
        m = load_provider(); p = m.PalimpsestProvider()
        p._ready = True
        p._call = lambda *args, **kwargs: {"results": [
            {"id": "ok", "content": "usable", "category": "general"},
            {"id": "tool", "content": "hidden", "category": "tool"},
            {"id": "rejected", "content": "hidden", "category": "general", "rejection_reasons": ["unsupported"]},
        ]}
        context = p.prefetch("query")
        self.assertIn("usable", context)
        self.assertNotIn("hidden", context)
        self.assertEqual(p.recall_status()[1], 1)

    def test_empty_prefetch_clears_last_recall_count(self):
        m = load_provider(); p = m.PalimpsestProvider()
        p._ready = True
        p._call = lambda *args, **kwargs: {"results": [{"id": "fact-1", "content": "relay is active", "category": "general"}]}
        self.assertIn("fact-1", p.prefetch("relay"))
        self.assertEqual(p.recall_status()[1], 1)
        self.assertEqual(p.prefetch(""), "")
        self.assertEqual(p.recall_status()[1], 0)

    def test_prefetch_delivers_text_wrapped_results_array(self):
        m = load_provider(); p = m.PalimpsestProvider()
        p._ready = True
        p._call = lambda *args, **kwargs: [{"fact_id": "f-1", "content": "verified context", "category": "general"}]
        context = p.prefetch("query")
        self.assertIn("verified context", context)
        self.assertEqual(p.recall_status()[1], 1)

    def test_sync_turn_uses_initialized_session_id_across_sessions(self):
        m = load_provider(); p = m.PalimpsestProvider()
        calls = []
        p._rpc = lambda *args, **kwargs: {}
        p._call = lambda name, args, retry=False: calls.append((name, args)) or {}
        for sid in ("session-a", "session-b"):
            p.initialize(sid)
            p.sync_turn("Please remember that the deploy window is Friday", "ok")
        self.assertEqual([a["session_id"] for _, a in calls], ["session-a", "session-b"])


class LearningWorkflowToolTests(unittest.TestCase):
    def setUp(self):
        self._saved_eval = {k:v for k,v in os.environ.items() if k.startswith("PALIMPSEST_EVAL_")}
        # Evaluation-mode construction refuses an ambient production bearer.
        self._saved_token = os.environ.pop("PALIMPSEST_TOKEN", None)

    def tearDown(self):
        for k in list(os.environ):
            if k.startswith("PALIMPSEST_EVAL_"):
                os.environ.pop(k)
        os.environ.update(self._saved_eval)
        if self._saved_token is not None: os.environ["PALIMPSEST_TOKEN"] = self._saved_token
    def test_attribution_and_explicit_feedback_are_native_provider_tools(self):
        m = load_provider(); p = m.PalimpsestProvider()
        schemas = {item["name"]: item for item in p.get_tool_schemas()}
        expected = {"memory_retrieval_attribution", "memory_usefulness_feedback"}
        self.assertTrue(expected.issubset(schemas), f"missing native Hermes tools: {sorted(expected - schemas.keys())}")
        calls = []
        p._call = lambda name, args, retry=False: calls.append((name, args)) or {"ok": True, "tool": name}
        for name, args in (
            ("memory_retrieval_attribution", {"query": "a non-sensitive product task", "event": "used"}),
            ("memory_usefulness_feedback", {"attribution_id": "attr-1", "usefulness": 1.0, "request_id": "fb-1"}),
        ):
            result = json.loads(p.handle_tool_call(name, args))
            self.assertEqual(result["tool"], name)
        self.assertEqual([name for name, _ in calls], ["memory_retrieval_attribution", "memory_usefulness_feedback"])
        self.assertEqual(calls[0][1]["query"], "a non-sensitive product task")

    def test_evaluation_read_only_provider_blocks_attribution_and_feedback(self):
        with tempfile.TemporaryDirectory() as d:
            vals = {"HERMES_HOME": d, "AGENT_IDENTITY": "eval-canary", "NAMESPACE": "eval-canary", "WORKSPACE": "pilot", "BASE_URL": "http://127.0.0.1:25300/mcp", "DATABASE": str(Path(d)/"eval.sqlite3"), "MODE": "canary", "READ_ONLY": "1"}
            os.environ.update({"PALIMPSEST_EVAL_"+k:v for k,v in vals.items()})
            m = load_provider(); p = m.PalimpsestProvider()
            for name, args in (
                ("memory_retrieval_attribution", {"query": "x"}),
                ("memory_usefulness_feedback", {"attribution_id": "a"}),
            ):
                result = json.loads(p.handle_tool_call(name, args))
                self.assertEqual(result.get("error"), "evaluation provider is read-only")

    def test_mcp_exposes_retrieval_attribution_wrapper(self):
        try:
            from adapters import palimpsest_mcp
        except ImportError as exc:
            self.skipTest(f"optional MCP extra unavailable: {exc}")
        self.assertTrue(callable(getattr(palimpsest_mcp, "memory_retrieval_attribution", None)))



class ProviderBearerTransportTests(unittest.TestCase):
    """Verify the provider sends a server-configured bearer and handles auth failures correctly.

    Tests use real synthetic MCP ASGI (palimpsest_mcp_http) with disposable fixtures.
    No production DB, no backfill, no fullsuite. Embeddings/telemetry disabled via env.
    """

    def setUp(self):
        try:
            import asyncio
            import httpx
            from contextlib import ExitStack
            from unittest.mock import patch
            from adapters import palimpsest_mcp as mcp
            from adapters import palimpsest_mcp_http as transport
            from evaluation.offline import ACTOR, fixture_service, isolated_environment
        except ImportError as exc:
            self.skipTest(f'MCP or httpx extra unavailable: {exc}')
            return
        self._asyncio = asyncio
        self._httpx = httpx
        self._patch = patch
        self._mcp = mcp
        self._transport = transport
        self._ACTOR = ACTOR
        self._fixture_service = fixture_service
        self._isolated_environment = isolated_environment
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(isolated_environment())
        self.service = self.stack.enter_context(fixture_service())
        self.stack.enter_context(patch.object(mcp, '_service', None))
        self.stack.enter_context(patch.object(mcp.mcp, '_session_manager', None))
        self.stack.enter_context(patch.object(mcp.mcp.settings, 'stateless_http', False))
        self.stack.enter_context(patch.object(mcp.mcp.settings, 'json_response', False))
        # Provision a server-side bearer; the returned token is only used in this test setup.
        cred = self.service.security.provision(
            'provider-reader', 'synthetic', ACTOR.workspace, 'agent',
            token='synthetic-provider-reader')
        self._reader_cred_id = cred['credential_id']

    def _run_via_asgi(self, provider, tool='memory_health', args=None):
        """Exercise provider.handle_tool_call via the real ASGI stack in-process.

        Patches urllib.request.urlopen on the *provider's own module* so that
        requests the provider constructs (with its actual headers) are forwarded
        to the real ASGI app. Returns (parsed_result_dict, exchanges_list).
        """
        import io, json, sys, urllib.error
        asyncio = self._asyncio
        httpx = self._httpx
        patch = self._patch
        transport = self._transport

        # The provider was loaded with load_provider() which makes a private module
        # instance. We need to patch urllib.request on that module instance.
        provider_mod = sys.modules.get('hermes_provider_test')
        if provider_mod is None:
            # Fallback: patch via the provider's class module reference
            import importlib
            provider_mod = sys.modules.get(type(provider).__module__)

        app = transport.create_app(self.service)
        exchanges = []

        async def run():
            async with app.router.lifespan_context(app):
                async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=app),
                        base_url=provider.base) as client:
                    loop = asyncio.get_running_loop()

                    def urlopen(request, timeout):
                        response = asyncio.run_coroutine_threadsafe(
                            client.request(
                                request.get_method(), request.full_url,
                                content=request.data,
                                headers=dict(request.header_items())),
                            loop).result(timeout=timeout)
                        exchanges.append({
                            'auth': dict(request.header_items()).get('Authorization', ''),
                            'status': int(response.status_code),
                        })
                        if response.status_code >= 400:
                            raise urllib.error.HTTPError(
                                request.full_url, int(response.status_code),
                                response.reason_phrase, response.headers,
                                io.BytesIO(response.content))
                        body = io.BytesIO(response.content)
                        body.headers = response.headers
                        return body

                    import urllib.request as _urllib_req
                    with patch.object(_urllib_req, 'urlopen', side_effect=urlopen):
                        raw = await asyncio.to_thread(
                            provider.handle_tool_call, tool, args or {})
            return raw

        raw = asyncio.run(run())
        return json.loads(raw), exchanges

    def _make_provider(self, **config_kwargs):
        """Load a fresh provider module instance and construct PalimpsestProvider."""
        m = load_provider()
        return m.PalimpsestProvider(config=config_kwargs if config_kwargs else None), m

    def test_bearer_token_from_env_sends_authorization_header(self):
        """Provider reads PALIMPSEST_TOKEN from env; Authorization header is sent to ASGI app."""
        import os
        os.environ['PALIMPSEST_TOKEN'] = 'synthetic-provider-reader'
        try:
            provider, _ = self._make_provider()
        finally:
            os.environ.pop('PALIMPSEST_TOKEN', None)

        self.assertEqual(provider._bearer_token, 'synthetic-provider-reader')
        result, exchanges = self._run_via_asgi(provider)
        self.assertTrue(exchanges, 'no RPC exchanges recorded')
        for ex in exchanges:
            self.assertIn('Bearer synthetic-provider-reader', ex['auth'],
                          f'Authorization header missing: {ex}')
            self.assertEqual(ex['status'], 200, f'expected 200, got: {ex}')
        self.assertNotIn('error', result, f'health returned error: {result}')

    def test_bearer_token_from_config_sends_authorization_header(self):
        """Provider reads bearer_token from config dict; real ASGI accepts it."""
        provider, _ = self._make_provider(bearer_token='synthetic-provider-reader')
        self.assertEqual(provider._bearer_token, 'synthetic-provider-reader')
        result, exchanges = self._run_via_asgi(provider)
        self.assertTrue(exchanges, 'no RPC exchanges recorded')
        for ex in exchanges:
            self.assertIn('Bearer synthetic-provider-reader', ex['auth'],
                          f'Authorization header missing: {ex}')
            self.assertEqual(ex['status'], 200, f'expected 200, got: {ex}')
        self.assertNotIn('error', result, f'health returned error: {result}')

    def test_missing_bearer_token_returns_error_not_exception(self):
        """Provider with no token gets 401 from ASGI; handle_tool_call returns error dict."""
        provider, _ = self._make_provider()  # no token; env cleared by isolated_environment
        self.assertEqual(provider._bearer_token, '')
        result, exchanges = self._run_via_asgi(provider)
        self.assertTrue(exchanges, 'no RPC exchanges recorded')
        self.assertTrue(any(ex['status'] == 401 for ex in exchanges),
                        f'expected 401 response, got: {exchanges}')
        self.assertIn('error', result, f'expected error key in result: {result}')

    def test_wrong_bearer_token_returns_error_and_does_not_retry(self):
        """Wrong token gets exactly one 401; _rpc must not retry on auth failures."""
        provider, _ = self._make_provider(bearer_token='synthetic-wrong-token')
        self.assertEqual(provider._bearer_token, 'synthetic-wrong-token')
        result, exchanges = self._run_via_asgi(provider)
        # Auth failure must produce exactly one 401 attempt, never retried.
        self.assertEqual(len(exchanges), 1,
                         f'expected exactly 1 attempt on auth failure, got: {exchanges}')
        self.assertEqual(exchanges[0]['status'], 401)
        self.assertIn('error', result, f'expected error key in result: {result}')

    def test_revoked_bearer_token_returns_401_not_exception(self):
        """Revoked token returns 401; provider surfaces error without crashing."""
        # Provision a fresh revocable credential
        cred = self.service.security.provision(
            'revoke-candidate', 'synthetic', self._ACTOR.workspace, 'agent',
            token='synthetic-revoke-candidate')
        admin_cred = self.service.security.provision(
            'revoke-admin', 'synthetic', self._ACTOR.workspace, 'admin',
            token='synthetic-revoke-admin')
        admin_principal = self.service.security.authenticate(
            'synthetic-revoke-admin', workspace=self._ACTOR.workspace)
        # Revoke before the provider uses it
        self.service.security.revoke(cred['credential_id'], actor=admin_principal)

        provider, _ = self._make_provider(bearer_token='synthetic-revoke-candidate')
        result, exchanges = self._run_via_asgi(provider)
        self.assertTrue(any(ex['status'] == 401 for ex in exchanges),
                        f'expected 401 on revoked token, got: {exchanges}')
        self.assertIn('error', result)

    def test_no_retry_on_auth_failure_for_write_tools(self):
        """401 on a write tool must not be retried; only one exchange is recorded."""
        provider, _ = self._make_provider(bearer_token='synthetic-no-such-token')
        result, exchanges = self._run_via_asgi(
            provider, tool='memory_remember', args={'content': 'test', 'source': 'test'})
        # Must not retry on auth failure — exactly one attempt.
        self.assertEqual(len(exchanges), 1,
                         f'expected exactly 1 attempt, got: {exchanges}')
        self.assertEqual(exchanges[0]['status'], 401)
        self.assertIn('error', result)

    def test_no_credential_echo_in_error_result(self):
        """Error results from auth failure must not contain the credential value."""
        token = 'synthetic-secret-must-not-echo'
        provider, _ = self._make_provider(bearer_token=token)
        result, exchanges = self._run_via_asgi(provider)
        result_str = str(result)
        self.assertNotIn(token, result_str,
                         f'token echoed in error result: {result_str}')

    def test_invalid_token_form_rejected_at_construction(self):
        """Tokens with control chars, whitespace, or overlength are discarded at construction.

        Valid base64, URL-safe base64, JWT dot-notation, and opaque tokens with +/=/
        characters MUST be accepted (RFC 7235 / opaque bearer credential format).
        """
        m = load_provider()
        # Rejected: control chars, whitespace, empty, over 8192 bytes
        for bad_token in ('token with space', 'token\ninjected', 'token\r\n', '',
                          'token\x00null', 'a' * 8193):
            with self.subTest(bad=repr(bad_token)):
                provider = m.PalimpsestProvider(config={'bearer_token': bad_token})
                self.assertEqual(provider._bearer_token, '',
                                 f'unsafe token should be discarded: {bad_token!r}')
        # Accepted: opaque credential chars including base64/urlsafe/JWT formats
        for good_token in (
            'synthetic-provider-reader',
            'eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxIn0.abc',  # JWT
            'abc+def/ghi=',   # standard base64
            'abc_def-ghi=',   # URL-safe base64
            'tok~en.val!',    # tilde and other legal chars
            'a' * 8192,       # exactly at limit
        ):
            with self.subTest(good=repr(good_token[:40])):
                provider = m.PalimpsestProvider(config={'bearer_token': good_token})
                self.assertEqual(provider._bearer_token, good_token,
                                 f'valid token should be accepted: {good_token[:40]!r}')

    def test_localhost_stdio_path_has_no_forced_bearer_requirement(self):
        """Provider on default production base does not break when no token is configured.

        Localhost stdio is trusted-local. The provider must not crash or
        mandate a token for local paths; absence of token means no header sent.
        """
        m = load_provider()
        provider = m.PalimpsestProvider()
        # No token configured: _bearer_token is empty but construction succeeds.
        self.assertEqual(provider._bearer_token, '')
        self.assertEqual(provider.base, m.BASE)

    def test_config_token_takes_priority_over_env(self):
        """Explicitly configured bearer_token takes priority over PALIMPSEST_TOKEN env var."""
        import os
        os.environ['PALIMPSEST_TOKEN'] = 'env-token-should-not-win'
        try:
            m = load_provider()
            provider = m.PalimpsestProvider(config={'bearer_token': 'synthetic-provider-reader'})
        finally:
            os.environ.pop('PALIMPSEST_TOKEN', None)
        # Config wins; env value is not used
        self.assertEqual(provider._bearer_token, 'synthetic-provider-reader')




class ProviderBearerFormatAndIsolationTests(unittest.TestCase):
    """Unit-level tests for bearer format validation and evaluation endpoint isolation.

    These do not require the full ASGI stack; they exercise _safe_bearer and
    the __init__ isolation logic directly via the loader.
    """

    def setUp(self):
        self._saved = {k: v for k, v in os.environ.items()
                       if k.startswith('PALIMPSEST_')}
        # Each test sets exactly the credentials it asserts on; an ambient
        # production/eval bearer would change the construction outcome.
        os.environ.pop('PALIMPSEST_TOKEN', None)
        os.environ.pop('PALIMPSEST_EVAL_BEARER_TOKEN', None)

    def tearDown(self):
        for k in list(os.environ):
            if k.startswith('PALIMPSEST_'):
                os.environ.pop(k)
        os.environ.update(self._saved)

    def test_safe_bearer_accepts_standard_base64_chars(self):
        """_safe_bearer must accept tokens with +, /, = (standard base64 alphabet)."""
        m = load_provider()
        for token in ('abc+def/ghi=', 'A+B/C=D==', 'x' * 100 + '='):
            with self.subTest(token=token[:30]):
                self.assertEqual(m._safe_bearer(token), token)

    def test_safe_bearer_accepts_urlsafe_base64_chars(self):
        """_safe_bearer must accept tokens with -, _ (URL-safe base64 alphabet)."""
        m = load_provider()
        for token in ('abc_def-ghi', 'ey--__==', 'tok-en_val'):
            with self.subTest(token=token):
                self.assertEqual(m._safe_bearer(token), token)

    def test_safe_bearer_accepts_jwt_format(self):
        """_safe_bearer must accept JWT-shaped tokens (header.payload.sig with +/=)."""
        m = load_provider()
        jwt = 'eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abc_DEF-=='
        self.assertEqual(m._safe_bearer(jwt), jwt)

    def test_safe_bearer_rejects_crlf_injection(self):
        """_safe_bearer must reject tokens containing CR, LF, or CR+LF sequences."""
        m = load_provider()
        for bad in ('tok\ren', 'tok\nen', 'tok\r\nen', 'tok\n', '\ntok'):
            with self.subTest(bad=repr(bad)):
                self.assertEqual(m._safe_bearer(bad), '')

    def test_safe_bearer_rejects_whitespace(self):
        """_safe_bearer must reject tokens with any whitespace (space, tab, etc.)."""
        m = load_provider()
        for bad in ('tok en', 'tok\ten', ' tok', 'tok '):
            with self.subTest(bad=repr(bad)):
                self.assertEqual(m._safe_bearer(bad), '')

    def test_safe_bearer_rejects_null_and_control_chars(self):
        """_safe_bearer must reject tokens with null bytes or other control chars."""
        m = load_provider()
        for bad in ('tok\x00en', 'tok\x01en', 'tok\x1fen', 'tok\x7fen'):
            with self.subTest(bad=repr(bad)):
                self.assertEqual(m._safe_bearer(bad), '')

    def test_safe_bearer_rejects_overlength(self):
        """_safe_bearer must reject tokens exceeding 8192 bytes."""
        m = load_provider()
        self.assertEqual(m._safe_bearer('a' * 8193), '')
        self.assertEqual(m._safe_bearer('a' * 8192), 'a' * 8192)  # at limit is OK

    def test_evaluation_mode_does_not_inherit_production_token(self):
        """In evaluation mode, PALIMPSEST_TOKEN must NOT be forwarded to the eval endpoint.

        The production credential is scoped to the production BASE URL; sending it to
        an arbitrary evaluation endpoint is cross-origin credential inheritance, which
        must raise ValueError at construction.
        """
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            vals = {
                'HERMES_HOME': d, 'AGENT_IDENTITY': 'eval-canary',
                'NAMESPACE': 'eval-canary', 'WORKSPACE': 'pilot',
                'BASE_URL': 'http://127.0.0.1:25300/mcp',
                'DATABASE': str(Path(d) / 'eval.sqlite3'),
                'MODE': 'canary', 'READ_ONLY': '1',
            }
            os.environ.update({'PALIMPSEST_EVAL_' + k: v for k, v in vals.items()})
            # Set a production token — must be refused in eval mode
            os.environ['PALIMPSEST_TOKEN'] = 'prod-secret-must-not-leak'
            m = load_provider()
            with self.assertRaises(ValueError) as ctx:
                m.PalimpsestProvider()
            err = str(ctx.exception)
            # Error message must NOT echo the credential value
            self.assertNotIn('prod-secret-must-not-leak', err,
                             'error must not echo production credential')
            self.assertIn('inherit', err.lower(),
                          'error should mention credential inheritance')

    def test_evaluation_mode_uses_isolated_eval_bearer(self):
        """In evaluation mode, PALIMPSEST_EVAL_BEARER_TOKEN is used, not PALIMPSEST_TOKEN."""
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            vals = {
                'HERMES_HOME': d, 'AGENT_IDENTITY': 'eval-canary',
                'NAMESPACE': 'eval-canary', 'WORKSPACE': 'pilot',
                'BASE_URL': 'http://127.0.0.1:25300/mcp',
                'DATABASE': str(Path(d) / 'eval.sqlite3'),
                'MODE': 'canary', 'READ_ONLY': '1',
            }
            os.environ.update({'PALIMPSEST_EVAL_' + k: v for k, v in vals.items()})
            os.environ['PALIMPSEST_EVAL_BEARER_TOKEN'] = 'eval-isolated-token'
            # Production token is absent; eval token should be used
            m = load_provider()
            p = m.PalimpsestProvider()
            self.assertEqual(p._bearer_token, 'eval-isolated-token')

    def test_evaluation_mode_no_credential_is_allowed(self):
        """In evaluation mode with no credential at all, construction succeeds (no token sent)."""
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            vals = {
                'HERMES_HOME': d, 'AGENT_IDENTITY': 'eval-canary',
                'NAMESPACE': 'eval-canary', 'WORKSPACE': 'pilot',
                'BASE_URL': 'http://127.0.0.1:25300/mcp',
                'DATABASE': str(Path(d) / 'eval.sqlite3'),
                'MODE': 'canary', 'READ_ONLY': '1',
            }
            os.environ.update({'PALIMPSEST_EVAL_' + k: v for k, v in vals.items()})
            # Neither PALIMPSEST_TOKEN nor PALIMPSEST_EVAL_BEARER_TOKEN set
            m = load_provider()
            p = m.PalimpsestProvider()
            self.assertEqual(p._bearer_token, '')

    def test_evaluation_mode_explicit_config_eval_bearer(self):
        """eval_bearer_token in config dict is used in evaluation mode."""
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            vals = {
                'HERMES_HOME': d, 'AGENT_IDENTITY': 'eval-canary',
                'NAMESPACE': 'eval-canary', 'WORKSPACE': 'pilot',
                'BASE_URL': 'http://127.0.0.1:25300/mcp',
                'DATABASE': str(Path(d) / 'eval.sqlite3'),
                'MODE': 'canary', 'READ_ONLY': '1',
            }
            os.environ.update({'PALIMPSEST_EVAL_' + k: v for k, v in vals.items()})
            m = load_provider()
            p = m.PalimpsestProvider(config={'eval_bearer_token': 'explicit-eval-cred'})
            self.assertEqual(p._bearer_token, 'explicit-eval-cred')

    def test_production_mode_token_with_base64_chars_accepted(self):
        """Production bearer token with base64 chars (+ / =) must be accepted and used."""
        m = load_provider()
        token = 'prod+token/with=base64==chars'
        p = m.PalimpsestProvider(config={'bearer_token': token})
        self.assertEqual(p._bearer_token, token)

    def test_production_mode_crlf_token_rejected(self):
        """Production bearer token with CRLF must be silently rejected."""
        m = load_provider()
        for bad in ('tok\nen', 'tok\r\ninjected'):
            with self.subTest(bad=repr(bad)):
                p = m.PalimpsestProvider(config={'bearer_token': bad})
                self.assertEqual(p._bearer_token, '')

if __name__ == "__main__": unittest.main()
