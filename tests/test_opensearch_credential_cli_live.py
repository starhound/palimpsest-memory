"""Black-box CLI coverage for OpenSearch credential registry startup/bootstrap."""
import os
import subprocess
import sys
import unittest
import uuid

from palimpsest.native_search_backends import NativeOpenSearchVectorStore

PORT = os.environ.get("PALIMPSEST_TEST_OPENSEARCH_PORT", "")


@unittest.skipUnless(PORT,
                     "requires the explicitly selected disposable contract cluster")
class OpenSearchCredentialCliTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(PORT.isascii() and PORT.isdecimal() and 1 <= int(PORT) <= 65535)
        self.index = "palimpsest-cli-registry-" + uuid.uuid4().hex
        self.registry_index = self.index + "-credentials"
        self.namespace = "cli-ns-" + uuid.uuid4().hex
        self.workspace = "cli-ws-" + uuid.uuid4().hex
        self.backend = NativeOpenSearchVectorStore(f"http://127.0.0.1:{PORT}", self.index, 2)
        root = self.backend._request("GET", "/", root=True)
        self.assertEqual(root.get("cluster_name"), "palimpsest-authority-contract-test")
        template = "/_index_template/" + self.index
        self.addCleanup(self.backend._request, "DELETE", template, root=True, allow_not_found=True)
        self.backend._request("PUT", template, {"index_patterns": [self.index],
            "template": {"settings": {"number_of_replicas": 0}}}, root=True)
        registry_template = "/_index_template/" + self.registry_index
        self.addCleanup(self.backend._request, "DELETE", registry_template, root=True, allow_not_found=True)
        self.backend._request("PUT", registry_template, {"index_patterns": [self.registry_index],
            "template": {"settings": {"number_of_replicas": 0}}}, root=True)
        self.addCleanup(self.backend._request, "DELETE", "", allow_not_found=True)
        self.env = os.environ.copy()
        self.env.update({
            "PALIMPSEST_OPENSEARCH_AUTHORITY_URL": f"http://127.0.0.1:{PORT}",
            "PALIMPSEST_OPENSEARCH_AUTHORITY_INDEX": self.index,
            "PALIMPSEST_OPENSEARCH_AUTHORITY_DIMENSION": "2",
            "REMOTE_GPU_EMBEDDING_URL": "http://127.0.0.1:19999/embed",
            "REMOTE_GPU_EMBEDDING_MODEL": "synthetic-test-model",
            "PALIMPSEST_TEST_OPENSEARCH_PORT": PORT,
        })

    def run_cli(self, *args):
        return subprocess.run([sys.executable, "-m", "adapters.palimpsest_mcp_http",
            "--storage-backend", "opensearch", "--namespace", self.namespace,
            "--workspace", self.workspace, *args], cwd=os.path.dirname(os.path.dirname(__file__)),
            env=self.env, text=True, capture_output=True, timeout=30)

    def test_offline_admin_bootstrap_returns_token_once_without_logging_it(self):
        result = self.run_cli("--credential-registry-index", self.registry_index,
                              "--bootstrap-admin", "--admin-agent", "operator", "--admin-deployment", "offline")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("token", result.stderr.lower())
        self.assertNotIn("token_hash", result.stdout)
        self.assertIn('"role": "admin"', result.stdout)
        self.assertIn('"token":', result.stdout)

    def test_historical_lexical_layout_requires_matching_cli_configuration(self):
        flag = 'PALIMPSEST_OPENSEARCH_AUTHORITY_HISTORICAL_LEXICAL'
        self.env[flag] = 'true'
        result = self.run_cli('--initialize-authority')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('OpenSearch authority index verified', result.stdout)
        raw = self.backend._request('GET', '')
        mapping = raw[self.index]['mappings']
        self.assertEqual(mapping['_meta']['schema'], 'palimpsest-authority-v3-historical-lexical')
        fields = mapping['properties']['temporal_history']['properties']
        self.assertEqual({key: fields[key]['type'] for key in ('content', 'start_us', 'end_us', 'is_canary')},
                         {'content': 'text', 'start_us': 'long', 'end_us': 'long', 'is_canary': 'boolean'})
        for settings in ({flag: 'false'}, {flag: 'yes'},
                         {flag: 'true', 'PALIMPSEST_OPENSEARCH_AUTHORITY_OPERATIONAL': 'true'}):
            with self.subTest(settings=settings):
                self.env.update(settings)
                refused = self.run_cli('--initialize-authority')
                self.assertNotEqual(refused.returncode, 0)
                self.assertNotIn('OpenSearch authority index verified', refused.stdout)
                self.assertEqual(self.backend._request('GET', ''), raw)
        self.env.pop('PALIMPSEST_OPENSEARCH_AUTHORITY_OPERATIONAL', None)
        self.env[flag] = 'true'
        self.assertEqual(self.run_cli('--initialize-authority').returncode, 0)
        self.assertEqual(self.backend._request('GET', ''), raw)

    def test_registry_scope_mismatch_fails_closed_without_fallback(self):
        boot = self.run_cli("--credential-registry-index", self.registry_index,
                            "--bootstrap-admin", "--admin-agent", "operator", "--admin-deployment", "offline")
        self.assertEqual(boot.returncode, 0, boot.stderr)
        other = self.run_cli("--credential-registry-index", self.registry_index, "--initialize-authority",
                             "--namespace", "wrong-namespace")
        self.assertNotEqual(other.returncode, 0)
        self.assertIn("schema, scope", other.stderr)

    def test_invalid_registry_index_is_rejected_before_network_or_fallback(self):
        result = self.run_cli("--credential-registry-index", "Bad_Index", "--bootstrap-admin",
                              "--admin-agent", "operator", "--admin-deployment", "offline")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("ValueError", result.stderr)


if __name__ == "__main__":
    unittest.main()
