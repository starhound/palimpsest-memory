import unittest

from adapters.opensearch_authority_mcp import AuthorityCredentials


class StaticMaintenanceCredentialTests(unittest.TestCase):
    def test_four_distinct_credentials_authenticate_only_in_bound_scope(self):
        tokens = ('r' * 32, 'w' * 32, 'm' * 32, 'n' * 32)
        credentials = AuthorityCredentials(tokens[0], tokens[1], 'synthetic',
                                           maintenance_read_token=tokens[2],
                                           maintenance_write_token=tokens[3],
                                           writer_label='personal-policy')
        self.assertEqual([credentials.authenticate(token, 'synthetic') for token in tokens],
                         ['read', 'write', 'maintenance-read', 'maintenance-write'])
        self.assertEqual(credentials.writer_label, 'personal-policy')
        with self.assertRaises(Exception):
            credentials.authenticate(tokens[2], 'other')

    def test_static_read_credential_is_restricted_on_real_mcp_and_client(self):
        import contextlib
        import uvicorn
        from adapters.opensearch_authority_mcp import create_authority_app
        from palimpsest.authority_client import AuthorityClient, AuthorityClientError
        from palimpsest.opensearch_authority import OpenSearchAuthority
        from tests.test_authority_client import native_authority_listener
        from tests.test_opensearch_authority import Embeddings, OpenSearchFixture

        authority = OpenSearchAuthority(OpenSearchFixture(), Embeddings(), 'synthetic-ns', 'synthetic')
        authority.initialize()
        credentials = AuthorityCredentials('r' * 32, 'w' * 32, 'synthetic',
                                           maintenance_read_token='m' * 32,
                                           maintenance_write_token='n' * 32)
        with contextlib.ExitStack() as stack:
            url = stack.enter_context(native_authority_listener(
                create_authority_app(authority, credentials, enable_exact_revision_metadata=True), uvicorn))
            client = AuthorityClient(url, 'synthetic-ns', 'synthetic', 'm' * 32)
            writer = AuthorityClient(url, 'synthetic-ns', 'synthetic', 'r' * 32, write_token='w' * 32)
            created = writer.remember('Synthetic authority row', 'maintenance-test')
            ident = created['id']
            self.assertIsInstance(client.inspect(ident), dict)
            selected = client.select_retained_revision(ident, revision=1)
            self.assertEqual(selected['id'], ident)
            self.assertEqual(selected['revision'], 1)
            self.assertIsNotNone(client.cognition_identity())
            self.assertEqual(client.cognition_identity(), writer.cognition_identity())
            with self.assertRaises(AuthorityClientError):
                client.call('memory_search_hybrid', {'query': 'synthetic'})
            with self.assertRaises(AuthorityClientError):
                client.call('memory_remember', {'content': 'synthetic'})

    def test_protected_review_refuses_static_maintenance_pair(self):
        from types import SimpleNamespace
        from adapters.opensearch_authority_mcp import create_authority_app

        credentials = AuthorityCredentials('r' * 32, 'w' * 32, 'synthetic',
                                           maintenance_read_token='m' * 32,
                                           maintenance_write_token='n' * 32)
        with self.assertRaisesRegex(ValueError, 'unavailable with protected review'):
            create_authority_app(SimpleNamespace(workspace='synthetic'), credentials,
                                 protected_review=True)

    def test_maintenance_pair_is_optional_but_all_four_must_differ(self):
        r, w, m, n = 'r' * 32, 'w' * 32, 'm' * 32, 'n' * 32
        AuthorityCredentials(r, w, 'synthetic')
        with self.assertRaises(ValueError):
            AuthorityCredentials(r, w, 'synthetic', maintenance_read_token=m)
        with self.assertRaises(ValueError):
            AuthorityCredentials(r, w, 'synthetic', maintenance_read_token=r,
                                 maintenance_write_token=n)
        with self.assertRaises(ValueError):
            AuthorityCredentials(r, w, 'synthetic', maintenance_read_token=m,
                                 maintenance_write_token=w)


if __name__ == '__main__':
    unittest.main()
