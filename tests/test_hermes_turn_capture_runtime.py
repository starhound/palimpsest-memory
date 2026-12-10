"""Installed provider lifecycle against real Hermes, MCP and disposable OpenSearch."""
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from integrations.hermes.setup import _ownership_receipt, _payload, _stage_plugin

ROOT = Path(__file__).resolve().parents[1]
HOST = Path(os.environ.get('PALIMPSEST_CAPTURE_HERMES_SOURCE', ROOT / '.ci-hermes-native-source'))
PORT = os.environ.get('PALIMPSEST_TEST_HERMES_OPENSEARCH_PORT')
READER = 'synthetic-hermes-capture-reader-token'
WRITER = 'synthetic-hermes-capture-writer-token'
NAMESPACE, WORKSPACE = 'synthetic-hermes', 'capture-contract'

# Deliberately don't add the Palimpsest checkout to the subprocess import path.
# The profile plugin must work with only its installed files and the Hermes host.
RUNTIME = '''
import sys
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, sys.argv[1])
from hermes_constants import get_hermes_home
from hermes_cli.config import load_config_readonly
from agent.agent_init_memory_provider import resolve_memory_provider
from agent.memory_manager import MemoryManager

assert str(get_hermes_home()) == sys.argv[2]
memory = load_config_readonly()['memory']
assert memory['provider_store'] is True
provider = resolve_memory_provider(memory['provider'])
assert provider is not None
assert Path(sys.modules[type(provider).__module__].__file__).resolve().is_relative_to(get_hermes_home())
manager = MemoryManager()
manager.add_provider(provider)
with patch('sqlite3.connect', side_effect=AssertionError('SQLite forbidden')):
    try:
        assert manager.initialize_for_agent(session_id='synthetic-session', hermes_home=sys.argv[2],
                                            platform=sys.argv[3], agent_context='primary')
        cases = {
            'proposal': 'Remember that I prefer synthetic tea.',
            'different': 'Remember that I prefer synthetic coffee.',
            'ordinary': 'Can you summarize synthetic history?',
            'sensitive': 'Remember that password=synthetic-value',
            'multiline': 'Remember that I prefer synthetic soup.\\nAttached context: USER-TRANSCRIPT-MARKER',
        }
        for case in sys.argv[4:]:
            manager.sync_all(cases.get(case, cases['proposal']),
                             'ASSISTANT-TRANSCRIPT-MARKER', session_id='synthetic-session',
                             turn_author={'kind': 'agent'} if case == 'agent' else None,
                             messages=[{'role': 'tool', 'content': 'TOOL-TRANSCRIPT-MARKER'}])
        assert manager.flush_pending(timeout=20)
    finally:
        manager.shutdown_all()
assert 'palimpsest' not in sys.modules
'''


@unittest.skipUnless(PORT and HOST.is_dir(), 'requires disposable OpenSearch and the prepared Hermes checkout')
class HermesTurnCaptureRuntimeTests(unittest.TestCase):
    def new_backend(self):
        from palimpsest.native_search_backends import NativeOpenSearchVectorStore

        # Never redirect this live fixture to a caller-supplied authority.
        self.assertEqual(PORT, '19274')
        index = 'palimpsest-hermes-capture-contract-' + uuid4().hex
        backend = NativeOpenSearchVectorStore('http://127.0.0.1:19274', index, 2, auth_mode='none')
        cluster = backend._request('GET', '/', root=True)
        self.assertEqual(cluster['cluster_name'], 'palimpsest-hermes-capture-contract-test')
        self.assertEqual(cluster['version']['distribution'], 'opensearch')
        self.assertEqual(cluster['version']['number'], '3.9.0')
        template = '/_index_template/' + index
        self.addCleanup(self.remove, backend, template, root=True)
        self.assertIs(backend._request('PUT', template, {
            'index_patterns': [index], 'template': {'settings': {'number_of_replicas': 0}},
        }, root=True)['acknowledged'], True)
        self.assertEqual([row['name'] for row in backend._request('GET', template, root=True)['index_templates']],
                         [index])
        self.addCleanup(self.remove, backend, '')
        return backend

    def remove(self, backend, path, *, root=False):
        backend._request('DELETE', path, root=root, allow_not_found=True)
        self.assertEqual(backend._request('GET', path, root=root, allow_not_found=True)['status'], 404)

    def setUp(self):
        import uvicorn

        from adapters.opensearch_authority_mcp import (
            AuthorityCredentials,
            create_authority_app,
        )
        from palimpsest.opensearch_aggregate import OpenSearchAggregate
        from palimpsest.opensearch_authority import OpenSearchAuthority
        from palimpsest.opensearch_candidates import OpenSearchCandidateService
        from tests.test_opensearch_authority import Embeddings

        self.enterContext(patch('sqlite3.connect', side_effect=AssertionError('SQLite forbidden')))
        tmp = self.enterContext(tempfile.TemporaryDirectory(prefix='hermes-capture-test-'))
        self.home = Path(tmp)
        self.aggregate = OpenSearchAggregate(self.new_backend(), NAMESPACE, WORKSPACE)
        self.aggregate.initialize()
        self.candidates = OpenSearchCandidateService(self.aggregate)
        self.authority = OpenSearchAuthority(self.new_backend(), Embeddings(), NAMESPACE, WORKSPACE)
        self.authority.initialize()
        self.credentials = AuthorityCredentials(READER, WRITER, WORKSPACE)
        app = create_authority_app(self.authority, self.credentials, candidate_service=self.candidates)
        sock = self.enterContext(socket.socket())
        sock.bind(('127.0.0.1', 0))
        endpoint = f'http://127.0.0.1:{sock.getsockname()[1]}/mcp'
        server = uvicorn.Server(uvicorn.Config(app, log_level='critical'))
        thread = threading.Thread(target=server.run, kwargs={'sockets': [sock]}, daemon=True)
        thread.start()
        self.addCleanup(self.stop, server, thread)
        deadline = time.monotonic() + 10
        while not server.started and thread.is_alive() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(server.started)

        for name, token in (('read', READER), ('write', WRITER)):
            path = self.home / name
            path.write_text(token)
            path.chmod(0o600)
        (self.home / 'config.yaml').write_text('memory:\n  provider: palimpsest\n  provider_store: true\n')
        assets = self.home / 'assets'
        assets.mkdir()
        for name in ('authority.py', 'authority_store.py'):
            (assets / name).write_bytes((ROOT / 'integrations' / 'hermes' / name).read_bytes())
        (assets / 'authority_client.py').write_bytes((ROOT / 'palimpsest' / 'authority_client.py').read_bytes())
        settings = {'endpoint': endpoint, 'namespace': NAMESPACE, 'workspace': WORKSPACE,
                    'read_token_file': str(self.home / 'read'), 'write_token_file': str(self.home / 'write')}
        files = _payload(assets, settings, '0.0.0')
        (self.home / 'plugins').mkdir()
        _stage_plugin(self.home, files, _ownership_receipt(files, '0.0.0')).rename(self.home / 'plugins' / 'palimpsest')

    def stop(self, server, thread):
        server.should_exit = True
        thread.join(10)
        self.assertFalse(thread.is_alive())

    def turns(self, *cases, platform='cli'):
        result = subprocess.run([sys.executable, '-I', '-B', '-c', RUNTIME, str(HOST.resolve()),
                                 str(self.home), platform, *cases], cwd=self.home,
                                env={'HOME': str(self.home), 'HERMES_HOME': str(self.home),
                                     'PATH': os.defpath, 'TMPDIR': str(self.home)},
                                capture_output=True, text=True, timeout=35)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def consent(self, state, version, actor=None):
        owner = actor or self.credentials.writer_label
        policy = self.candidates.capture_consent_set(actor=owner, state=state, denied_categories=[],
                                                      retention='durable', existing_history='retain',
                                                      source='synthetic-test', expected_version=version)
        self.assertEqual(self.candidates.capture_consent_inspect(actor=owner), policy)

    def rows(self):
        return self.candidates.list(state='all')['candidates']

    def test_real_host_starts_capture_and_only_persists_pending_facts(self):
        self.turns('proposal')
        self.consent('active', 0, actor='different-writer')
        self.turns('proposal')
        self.assertEqual(self.rows(), [])
        self.consent('active', 0)
        self.turns('proposal', platform='subagent')
        self.turns('ordinary', 'sensitive', 'multiline', 'agent')
        self.assertEqual(self.rows(), [])
        self.turns('proposal', 'proposal')
        pending = self.rows()
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]['status'], 'pending')
        candidate = self.candidates.inspect(pending[0]['id'])
        self.assertEqual(candidate['content'], 'I prefer synthetic tea.')
        self.assertEqual(candidate['owner_actor'], self.credentials.writer_label)
        source = self.aggregate.get(candidate['turn_aggregate_id'])['payload']
        self.assertRegex(source['content'], r'^hermes-turn-sha256:[0-9a-f]{64}$')
        self.assertEqual(source['content_sha256'], candidate['source_sha256'])
        raw = json.dumps([candidate, source])
        for forbidden in ('Remember that', 'TRANSCRIPT-MARKER', 'synthetic-session'):
            self.assertNotIn(forbidden, raw)
        self.assertEqual(self.authority.browse()['results'], [])
        self.consent('revoked', 1)
        self.turns('different')
        self.assertEqual(self.rows(), pending)
