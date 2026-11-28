"""Managed secret lookup never borrows another profile or retries mutations."""
import os,sys,types,json,unittest,tempfile
from unittest.mock import Mock,patch
from tests.test_hermes_provider_isolation import load_provider

class ManagedCredentialTests(unittest.TestCase):
    def fake_runtime(self, scope=None, scoped=None, home='/data', hydrated=None):
        secrets=types.ModuleType('agent.secret_scope')
        secrets.current_secret_scope=Mock(return_value=scope)
        secrets.current_secret_scope_home=Mock(return_value=home if scope is not None else None)
        secrets.get_secret=Mock(return_value=scoped)
        constants=types.ModuleType('hermes_constants');constants.get_hermes_home=Mock(return_value=home)
        loader=types.ModuleType('hermes_cli.env_loader');loader.hydrate_profile_secret_sources=Mock(return_value=hydrated or {})
        package=types.ModuleType('hermes_cli');package.__path__=[]
        return {'agent.secret_scope':secrets,'hermes_constants':constants,'hermes_cli':package,'hermes_cli.env_loader':loader},secrets,loader

    def test_managed_source_resolves_without_mutating_environment(self):
        m=load_provider();mods,secrets,loader=self.fake_runtime(hydrated={'PALIMPSEST_TOKEN':'synthetic-managed-token'})
        with patch.dict(os.environ,{},clear=True),patch.dict(sys.modules,mods):
            p=m.PalimpsestProvider()
            self.assertEqual(p._bearer_token,'synthetic-managed-token')
            self.assertNotIn('PALIMPSEST_TOKEN',os.environ)
            loader.hydrate_profile_secret_sources.assert_called_once()

    def test_bound_scope_miss_cannot_inherit_ambient_or_hydrate_default(self):
        m=load_provider();mods,secrets,loader=self.fake_runtime(scope={},scoped=None)
        with patch.dict(os.environ,{'PALIMPSEST_TOKEN':'foreign-ambient'},clear=True),patch.dict(sys.modules,mods):
            self.assertEqual(m.PalimpsestProvider()._bearer_token,'')
            loader.hydrate_profile_secret_sources.assert_not_called()

    def test_bound_foreign_profile_cannot_use_production_provider(self):
        m=load_provider();mods,secrets,loader=self.fake_runtime(scope={'PALIMPSEST_TOKEN':'foreign'},scoped='foreign',home='/data/profiles/other')
        with patch.dict(os.environ,{},clear=True),patch.dict(sys.modules,mods):
            self.assertEqual(m.PalimpsestProvider()._bearer_token,'')
            loader.hydrate_profile_secret_sources.assert_not_called()

    def test_lookup_failure_never_falls_back_to_ambient(self):
        m=load_provider();mods,secrets,loader=self.fake_runtime()
        secrets.get_secret.side_effect=RuntimeError('secret-endpoint')
        with patch.dict(os.environ,{'PALIMPSEST_TOKEN':'foreign'},clear=True),patch.dict(sys.modules,mods):
            self.assertEqual(m.PalimpsestProvider()._bearer_token,'')
            loader.hydrate_profile_secret_sources.assert_not_called()

    def test_explicit_configuration_needs_no_source(self):
        m=load_provider();mods,secrets,loader=self.fake_runtime()
        with patch.dict(os.environ,{},clear=True),patch.dict(sys.modules,mods):
            self.assertEqual(m.PalimpsestProvider({'bearer_token':'synthetic-explicit'})._bearer_token,'synthetic-explicit')
            loader.hydrate_profile_secret_sources.assert_not_called()

    def test_evaluation_never_hydrates_production_source(self):
        m=load_provider();mods,secrets,loader=self.fake_runtime(hydrated={'PALIMPSEST_TOKEN':'production'})
        temporary=tempfile.TemporaryDirectory();self.addCleanup(temporary.cleanup)
        vals={'HERMES_HOME':temporary.name,'AGENT_IDENTITY':'eval','NAMESPACE':'eval','WORKSPACE':'test','BASE_URL':'http://127.0.0.1:25100/mcp','DATABASE':temporary.name+'/db.sqlite3','MODE':'canary','READ_ONLY':'1'}
        env={'PALIMPSEST_EVAL_'+k:v for k,v in vals.items()}
        with patch.dict(os.environ,env,clear=True),patch.dict(sys.modules,mods):
            self.assertEqual(m.PalimpsestProvider()._bearer_token,'')
            loader.hydrate_profile_secret_sources.assert_not_called()

    def test_bound_default_scope_uses_own_credential_only(self):
        m=load_provider();mods,secrets,loader=self.fake_runtime(scope={'PALIMPSEST_TOKEN':'owned-token'})
        with patch.dict(os.environ,{'PALIMPSEST_TOKEN':'foreign'},clear=True),patch.dict(sys.modules,mods):
            self.assertEqual(m.PalimpsestProvider()._bearer_token,'owned-token')
            loader.hydrate_profile_secret_sources.assert_not_called()

    def test_foreign_unbound_home_cannot_use_ambient_production_credential(self):
        m=load_provider();mods,secrets,loader=self.fake_runtime(scoped='foreign',home='/data/profiles/other')
        with patch.dict(os.environ,{'PALIMPSEST_TOKEN':'foreign'},clear=True),patch.dict(sys.modules,mods):
            self.assertEqual(m.PalimpsestProvider()._bearer_token,'')
            loader.hydrate_profile_secret_sources.assert_not_called()

    def test_http_auth_errors_close_response_without_replaying_mutation(self):
        import io,urllib.error
        m=load_provider();p=m.PalimpsestProvider({'bearer_token':'synthetic'})
        body=io.BytesIO(b'secret-error-body')
        error=urllib.error.HTTPError('http://127.0.0.1:15300/mcp',401,'Unauthorized',{},body)
        with patch.object(m.urllib.request,'urlopen',side_effect=error) as transport:
            result=json.loads(p.handle_tool_call('memory_remember',{'content':'fictional','source':'test'}))
        self.assertIn('error',result);self.assertTrue(body.closed);transport.assert_called_once()
        self.assertNotIn('secret-error-body',str(result))
