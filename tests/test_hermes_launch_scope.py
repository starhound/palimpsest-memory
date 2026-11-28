"""The real Hermes launch binder deliberately omits a home stamp."""
import os
import sys
import types
import unittest
from unittest.mock import Mock, patch
from tests.test_hermes_provider_isolation import load_provider

class LaunchScopeCredentialTests(unittest.TestCase):
    def resolve(self, *, scope=None, home='/data', process_home='/data'):
        scope = {'PALIMPSEST_TOKEN':'synthetic-owned-token'} if scope is None else scope
        secrets = types.ModuleType('agent.secret_scope')
        secrets.current_secret_scope = Mock(return_value=scope)
        secrets.current_secret_scope_home = Mock(return_value=None)
        secrets.get_secret = Mock(side_effect=AssertionError('must use bound scope only'))
        constants = types.ModuleType('hermes_constants')
        constants.get_hermes_home = Mock(return_value=home)
        constants.get_process_hermes_home = Mock(return_value=process_home)
        loader = types.ModuleType('hermes_cli.env_loader')
        loader.hydrate_profile_secret_sources = Mock(side_effect=AssertionError('no hydration on bound scope'))
        package = types.ModuleType('hermes_cli'); package.__path__=[]
        modules={'agent.secret_scope':secrets,'hermes_constants':constants,'hermes_cli':package,'hermes_cli.env_loader':loader}
        module=load_provider()
        with patch.dict(sys.modules,modules),patch.dict(os.environ,{'PALIMPSEST_TOKEN':'synthetic-foreign-token'},clear=True):
            value=module.PalimpsestProvider()._bearer_token
        secrets.get_secret.assert_not_called()
        loader.hydrate_profile_secret_sources.assert_not_called()
        return value

    def test_unstamped_launch_scope_uses_its_own_bound_credential(self):
        self.assertEqual(self.resolve(),'synthetic-owned-token')

    def test_unstamped_launch_scope_miss_does_not_borrow_or_hydrate(self):
        self.assertEqual(self.resolve(scope={}), '')

    def test_unstamped_foreign_active_home_refuses_production(self):
        self.assertEqual(self.resolve(home='/data/profiles/evaluation'), '')

    def test_unstamped_foreign_process_home_refuses_production(self):
        self.assertEqual(self.resolve(process_home='/data/profiles/evaluation'), '')

    def test_unstamped_absent_process_identity_fails_closed(self):
        self.assertEqual(self.resolve(process_home=None), '')
