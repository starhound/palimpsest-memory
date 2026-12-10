"""Dedicated operator-config runtime checks with synthetic Git and OpenSearch state."""
import copy
import json
import os
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from adapters.opensearch_document_runtime import OpenSearchDocumentRuntime
from palimpsest.native_search_backends import NativeOpenSearchVectorStore
from palimpsest.security import Principal
from tests.test_opensearch_document_sync import Backend

ROOT = Path(__file__).resolve().parents[1]
SCOPE = ("synthetic-namespace", "synthetic-workspace")
ACTOR = Principal("synthetic-owner-id", "synthetic-owner", "synthetic-deployment", SCOPE[1],
                  "read-write", "synthetic-credential")
SOURCE = "fixture-source"
REF = "refs/heads/operator-tracked"
CLUSTER = "palimpsest-authority-contract-test"
PORT = os.environ.get("PALIMPSEST_TEST_OPENSEARCH_PORT")
EXACT_SEARCH = '/_search?allow_partial_search_results=false&search_pipeline=_none&preference=_primary'
EXACT_BODY = {'size': 0, 'track_total_hits': True, '_source': False, 'query': {'match_all': {}}}


def exact_search_response(value=0):
    return {'timed_out': False, '_shards': {'total': 2, 'successful': 2, 'failed': 0, 'skipped': 0},
            'hits': {'total': {'value': value, 'relation': 'eq'}, 'hits': []}}


class SyntheticBackend(NativeOpenSearchVectorStore):
    def __init__(self):
        super().__init__("http://127.0.0.1:19273", "fixture-authority", 2, auth_mode="none")
        self.indexes, self.calls, self.search_override = {}, [], {}

    def _request(self, method, path, body=None, **kwargs):
        self.calls.append((self.index, method, path, body))
        if kwargs.get("root"):
            return {"cluster_uuid": "synthetic-cluster", "version": {"distribution": "opensearch"}}
        fixture = self.indexes.get(self.index)
        if path == "" and fixture is None:
            if method == "GET":
                return {"status": 404, "error": {"type": "index_not_found_exception", "index": self.index}}
            fixture = self.indexes[self.index] = Backend()
            fixture.index = self.index
        if fixture is None:
            raise AssertionError("no synthetic index for request")
        if path == "/_refresh" and method == "POST":
            return {"_shards": {"total": 1, "successful": 1, "failed": 0}}
        if path == "/_count" and method == "GET":
            return {"count": len(self.search_override.get(self.index, fixture.docs)),
                    "_shards": {"total": 1, "successful": 1, "failed": 0, "skipped": 0}}
        if path == EXACT_SEARCH:
            assert method == 'POST' and not kwargs
            assert body == EXACT_BODY and body['track_total_hits'] is True and type(body['size']) is int
            return exact_search_response(len(self.search_override.get(self.index, fixture.docs)))
        if isinstance(body, dict) and body.get('query') == {'match_all': {}}:
            raise AssertionError('initial-sync search must target primary shards')
        if path.startswith("/_search?"):
            # The native search transport in the runtime must ask for IDs only.
            assert isinstance(body, dict) and body["_source"] is False
            if self.index in self.search_override:
                ids = self.search_override[self.index]
            else:
                def matches(row, clause):
                    (field, value), = clause["term"].items()
                    actual = row.get(field)
                    return value in actual if isinstance(actual, list) else actual == value

                ids = [ident for ident, doc in fixture.docs.items()
                       if all(matches(doc["_source"], clause) for clause in body["query"]["bool"]["filter"])]
                ids = ids[:body["size"]]
            return {"timed_out": False, "_shards": {"total": 1, "successful": 1, "skipped": 0, "failed": 0},
                    "hits": {"hits": [{"_id": ident, "_index": self.index} for ident in ids]}}
        return fixture._request(method, path, body, **kwargs)


class GitFixture(unittest.TestCase):
    def make_repo(self):
        temp = tempfile.TemporaryDirectory(prefix=".document-runtime-fixture-", dir=ROOT)
        self.addCleanup(temp.cleanup)
        fixture = Path(temp.name)
        self.repo = fixture / "repo"
        self.repo.mkdir()
        self.sync_state = fixture / "sync-state"
        self.sync_state.mkdir(mode=0o700)
        self.git("init", "-q", "--template=")
        self.git("symbolic-ref", "HEAD", "refs/heads/not-the-configured-ref")

    def git(self, *args):
        result = subprocess.run(
            ["git", *args], cwd=self.repo, check=True, capture_output=True, text=True,
            env={"PATH": os.environ["PATH"], "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
                 "GIT_AUTHOR_NAME": "Synthetic Fixture", "GIT_COMMITTER_NAME": "Synthetic Fixture",
                 "GIT_AUTHOR_EMAIL": "fixture@example.invalid", "GIT_COMMITTER_EMAIL": "fixture@example.invalid"},
        )
        return result.stdout.strip()

    def snapshot(self, parent=None):
        self.git("add", "-A")
        tree = self.git("write-tree")
        parents = ("-p", parent) if parent else ()
        target = self.git("commit-tree", tree, *parents, "-m", "Synthetic document snapshot")
        self.git("update-ref", REF, target)
        return target

    def config(self, index, **options):
        grant = {key: getattr(ACTOR, key) for key in ("principal_id", "agent", "deployment", "workspace")}
        return {"repositories": {"approved": str(self.repo)}, "list_limit": 1,
                "sync_state_dir": str(self.sync_state),
                "sources": [{"source_id": SOURCE, "alias": "approved", "ref": REF, "index": index,
                             "principal": grant, **options}]}


class DocumentRuntimeTests(GitFixture):
    def setUp(self):
        self.make_repo()
        self.backend = SyntheticBackend()
        self.index = "fixture-documents"
        self.configured = self.config(self.index)

    def runtime(self, config=None, **kwargs):
        return OpenSearchDocumentRuntime(self.backend, *SCOPE, self.configured if config is None else config, **kwargs)

    def test_typed_sync_status_uses_shipped_mcp_grants_and_opt_in(self):
        import uvicorn

        from adapters.opensearch_authority_mcp import create_authority_app
        from adapters.opensearch_credential_integration import (
            OpenSearchAuthorityCredentialAdapter,
        )
        from palimpsest.authority_client import AuthorityClient, AuthorityClientError
        from palimpsest.opensearch_authority import OpenSearchAuthority
        from palimpsest.security import AuthenticationError
        from tests.test_authority_client import native_authority_listener
        from tests.test_opensearch_authority import Embeddings, OpenSearchFixture

        (self.repo / 'note.txt').write_text('Synthetic sync-status document', encoding='utf-8')
        target = self.snapshot()

        store = OpenSearchAuthority(OpenSearchFixture(), Embeddings(), *SCOPE)
        store.initialize()
        reader, writer, ungranted = 'r' * 32, 'w' * 32, 'u' * 32

        class Registry:
            namespace, workspace = SCOPE

            def authenticate(self, token, *, workspace):
                if workspace != SCOPE[1] or token not in {reader, writer, ungranted}:
                    raise AuthenticationError('unauthorized')
                if token == reader:
                    return replace(ACTOR, role='agent')
                return ACTOR if token == writer else replace(ACTOR, principal_id='ungranted')

        enabled = self.runtime({**self.configured, 'expose_sync_status': True})
        enabled.initialize()
        enabled.sync_source(ACTOR, SOURCE)
        (checkpoint,) = self.sync_state.glob('*.json')
        before = checkpoint.read_bytes()
        credentials = OpenSearchAuthorityCredentialAdapter(Registry())

        for document_runtime in (enabled, self.runtime()):
            app = create_authority_app(store, credentials, document_runtime=document_runtime)
            with native_authority_listener(app, uvicorn) as url, patch(
                    'sqlite3.connect', side_effect=AssertionError('unexpected SQLite access')):
                client = AuthorityClient(url, *SCOPE, reader, writer)
                if document_runtime is enabled:
                    self.assertEqual(client.source_sync_status(SOURCE), {
                        'source_id': SOURCE, 'confirmed_target_commit': target,
                    })
                else:
                    with self.assertRaises(AuthorityClientError):
                        client.source_sync_status(SOURCE)
                with self.assertRaises(AuthorityClientError):
                    AuthorityClient(url, *SCOPE, reader, ungranted).source_sync_status(SOURCE)
        self.assertEqual(checkpoint.read_bytes(), before)

    def test_authenticated_mcp_document_reads_use_current_grant(self):
        from starlette.testclient import TestClient

        from adapters.opensearch_authority_mcp import (
            AuthorityCredentials,
            create_authority_app,
        )
        from adapters.opensearch_credential_integration import (
            OpenSearchAuthorityCredentialAdapter,
        )
        from palimpsest.opensearch_authority import OpenSearchAuthority
        from palimpsest.security import AuthenticationError
        from tests.test_opensearch_authority import Embeddings, OpenSearchFixture

        runtime = self.runtime({**self.configured, 'expose_sync_status': True})
        runtime.initialize()
        (self.repo / 'note.txt').write_text('Synthetic project document', encoding='utf-8')
        first = self.snapshot()
        runtime.sync_source(ACTOR, SOURCE)
        store = OpenSearchAuthority(OpenSearchFixture(), Embeddings(), *SCOPE)
        store.initialize()

        class Registry:
            namespace, workspace = SCOPE

            def authenticate(self, token, *, workspace):
                if workspace != SCOPE[1] or token not in {'granted', 'other', 'writer'}:
                    raise AuthenticationError('unauthorized')
                return replace(ACTOR, role='read-write' if token != 'granted' else 'agent',
                               principal_id='other' if token == 'other' else ACTOR.principal_id)

        with self.assertRaisesRegex(ValueError, 'native credentials'):
            create_authority_app(store, AuthorityCredentials('r' * 32, 'w' * 32, SCOPE[1]), document_runtime=runtime)
        credentials = OpenSearchAuthorityCredentialAdapter(Registry())

        def list_tools(client):
            response = client.post('/mcp', headers={'Accept': 'application/json, text/event-stream',
                'Authorization': 'Bearer writer'}, json={'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'})
            self.assertEqual(response.status_code, 200)
            return {tool['name']: tool for tool in response.json()['result']['tools']}

        default_app = create_authority_app(store, credentials, document_runtime=self.runtime())
        with TestClient(default_app, base_url='http://127.0.0.1:15301', client=('127.0.0.1', 45100)) as client:
            default_tools = list_tools(client)
            self.assertNotIn('source_sync_status', default_tools)

        app = create_authority_app(store, credentials, document_runtime=runtime)
        with patch('sqlite3.connect', side_effect=AssertionError('no SQLite')), TestClient(
                app, base_url='http://127.0.0.1:15301', client=('127.0.0.1', 45100)) as client:
            def call(name, token, **arguments):
                response = client.post('/mcp', headers={'Accept': 'application/json, text/event-stream',
                    'Authorization': 'Bearer ' + token}, json={'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                    'params': {'name': name, 'arguments': arguments}})
                self.assertEqual(response.status_code, 200)
                return response.json()['result']

            status = 'source_sync_status'
            tools = list_tools(client)
            schema = tools.pop(status)['inputSchema']
            self.assertEqual(tools, default_tools)
            self.assertEqual(set(schema['properties']), {'source_id'})
            self.assertEqual(schema['required'], ['source_id'])
            calls = len(self.backend.calls)
            for verb in ('source_sync', 'source_refresh_history', 'memory_source_refresh_history'):
                self.assertTrue(call(verb, 'writer', source_id=SOURCE)['isError'])
            for token in ('granted', 'other'):
                self.assertTrue(call(status, token, source_id=SOURCE)['isError'])
            self.assertTrue(call(status, 'writer', source_id=SOURCE, ref='HEAD')['isError'])
            self.assertEqual(len(self.backend.calls), calls)
            (slot,) = self.sync_state.glob('*.json')
            before = slot.read_bytes()
            self.assertEqual(call(status, 'writer', source_id=SOURCE)['structuredContent'],
                             {'source_id': SOURCE, 'confirmed_target_commit': first})
            self.assertEqual(slot.read_bytes(), before)
            self.assertTrue(all(method == 'GET' and path in ('/', '')
                                for _, method, path, _ in self.backend.calls[calls:]))

            calls = len(self.backend.calls)
            self.assertTrue(call('source_documents', 'other', source_id=SOURCE)['isError'])
            self.assertEqual(len(self.backend.calls), calls)
            self.assertTrue(call('source_documents', 'granted', source_id=SOURCE, ref='HEAD')['isError'])
            self.assertEqual(len(self.backend.calls), calls)
            documents = call('source_documents', 'granted', source_id=SOURCE)['structuredContent']['documents']
            ident = documents[0]['document_id']
            self.assertEqual(call('source_document', 'granted', source_id=SOURCE,
                                  document_id=ident)['structuredContent']['content'], 'Synthetic project document')
            document_backend = runtime._sources[SOURCE].authority.backend
            request = document_backend._request
            for damage in ({'terminated_early': True}, {'error': {}},
                           {'_shards': {'total': 2, 'successful': 1, 'skipped': 0, 'failed': 0}},
                           {'_shards': {'total': 1, 'successful': 1, 'skipped': 0, 'failed': False}}):
                def partial(method, path, *args, **kwargs):
                    result = request(method, path, *args, **kwargs)
                    if method == 'POST' and path.startswith('/_search?'):
                        envelope = result.get('hits')
                        assert isinstance(envelope, dict)
                        hits = envelope.get('hits')
                        assert isinstance(hits, list)
                        self.assertEqual([hit['_id'] for hit in hits], [ident])
                        return {**result, **damage}
                    return result

                with (self.subTest(damage=damage),
                      patch.object(document_backend, '_request', side_effect=partial) as transport):
                    offset = len(self.backend.calls)
                    refused = call('source_documents', 'granted', source_id=SOURCE)
                    self.assertIs(refused['isError'], True)
                    self.assertNotIn('structuredContent', refused)
                    self.assertEqual(sum(call.args[0] == 'POST' and call.args[1].startswith('/_search?')
                                         for call in transport.call_args_list), 1)
                    self.assertFalse(any(path.startswith('/_doc/') for _, _, path, _ in self.backend.calls[offset:]))
            self.assertEqual(call('source_documents', 'granted', source_id=SOURCE)['structuredContent']['documents'],
                             documents)
            (self.repo / 'note.txt').unlink()
            second = self.snapshot(first)
            maintainer = self.runtime(self.config(self.index, indexed_commit=first))
            with patch('adapters.opensearch_document_runtime._DocumentAuthority.sync',
                       side_effect=RuntimeError('interrupted')):
                with self.assertRaisesRegex(RuntimeError, 'interrupted'):
                    maintainer.sync_source(ACTOR, SOURCE, checkpoint_history=True)
            self.assertEqual(call(status, 'writer', source_id=SOURCE)['structuredContent'],
                             {'source_id': SOURCE, 'confirmed_target_commit': None})
            maintainer.sync_source(ACTOR, SOURCE, checkpoint_history=True)
            self.assertEqual(call(status, 'writer', source_id=SOURCE)['structuredContent'],
                             {'source_id': SOURCE, 'confirmed_target_commit': second})
            self.assertTrue(call('source_document', 'granted', source_id=SOURCE, document_id=ident)['isError'])

            # A retained older receipt must not be accepted as the current confirmation.
            confirmed = slot.read_bytes()
            envelope = json.loads(confirmed)
            older, latest = envelope['completed']
            self.assertEqual((older['target'], latest['target']), (first, second))
            envelope['active'] = {**older, 'phase': 'confirmed'}
            inconsistent = json.dumps(envelope).encode('ascii')
            slot.write_bytes(inconsistent)
            calls = len(self.backend.calls)
            result = call(status, 'writer', source_id=SOURCE)
            self.assertTrue(result['isError'], result)
            self.assertNotIn('structuredContent', result)
            with self.assertRaisesRegex(ValueError, 'invalid Git sync checkpoint'):
                maintainer.read_sync_history(ACTOR, SOURCE)
            with patch.object(maintainer._repositories, 'refresh', side_effect=AssertionError('unexpected Git read')):
                with self.assertRaisesRegex(ValueError, 'invalid Git sync checkpoint'):
                    maintainer.sync_source(ACTOR, SOURCE, checkpoint_history=True)
            self.assertEqual(slot.read_bytes(), inconsistent)
            self.assertTrue(all(method == 'GET' and path in ('/', '')
                                for _, method, path, _ in self.backend.calls[calls:]))

            slot.write_bytes(confirmed)
            self.assertEqual(call(status, 'writer', source_id=SOURCE)['structuredContent'],
                             {'source_id': SOURCE, 'confirmed_target_commit': second})

            # Status is a reader: a missing lock must not be recreated over an
            # existing journal, and the journal must stay byte-for-byte intact.
            (lock,) = self.sync_state.glob('*.lock')
            inode = lock.stat().st_ino
            with maintainer._locked_sync_journal(ACTOR, SOURCE, checkpoint_history=True):
                # The MCP server owns a different runtime object; it must
                # contend on the maintainer's actual filesystem lock.
                result = call(status, 'writer', source_id=SOURCE)
                self.assertTrue(result['isError'], result)
            self.assertEqual(lock.stat().st_ino, inode)
            lock.unlink()
            result = call(status, 'writer', source_id=SOURCE)
            self.assertTrue(result['isError'], result)
            self.assertNotIn('structuredContent', result)
            self.assertFalse(lock.exists())
            self.assertEqual(slot.read_bytes(), confirmed)

    def test_cli_requires_native_registry_for_document_config(self):
        result = subprocess.run([sys.executable, '-m', 'adapters.palimpsest_mcp_http',
                                 '--storage-backend', 'opensearch', '--authority-document-config', 'unused.json'],
                                env={**os.environ, 'PALIMPSEST_OPENSEARCH_AUTHORITY_CREDENTIAL_INDEX': ''},
                                cwd=ROOT, capture_output=True, text=True, timeout=12)
        self.assertEqual(result.returncode, 2)
        self.assertIn('--authority-document-config requires --credential-registry-index', result.stderr)

    def test_document_config_refuses_fifo_without_waiting_for_writer(self):
        from adapters.palimpsest_mcp_http import _authority_documents

        fifo = self.repo / 'source-config.fifo'
        os.mkfifo(fifo)
        with self.assertRaisesRegex(ValueError, 'invalid authority document configuration file'):
            _authority_documents(None, str(fifo), None, None, None, None, None)

    def test_repository_subprocess_has_only_local_isolated_git_environment(self):
        from palimpsest.knowledge_git import _git_env

        with patch.dict(os.environ, {'GIT_DIR': 'another-repo', 'GIT_WORK_TREE': 'another-tree',
                                    'GIT_CONFIG_COUNT': '1', 'GIT_ALLOW_PROTOCOL': 'file:https'}):
            settings = _git_env()
        self.assertFalse({'GIT_DIR', 'GIT_WORK_TREE', 'GIT_CONFIG_COUNT'} & settings.keys())
        self.assertEqual(settings['GIT_ALLOW_PROTOCOL'], '')
        self.assertEqual(settings['GIT_NO_LAZY_FETCH'], '1')

    def test_rejects_config_collisions_and_malformed_grants_without_io(self):
        for mutation in (
            {"index": self.backend.index}, {"index": self.backend.index + "-bsc"},
            {"index": "fixture-candidates"}, {"index": "fixture-evidence"}, {"index": "fixture-credentials"},
            {"index": "fixture%2fother"}, {"principal": {"role": "admin"}},
            {"alias": str(self.repo)}, {"ref": "HEAD~1"}, {"path": str(self.repo)},
            {"indexed_commit": "HEAD"},
        ):
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                self.runtime({**self.configured, "sources": [{**self.configured["sources"][0], **mutation}]},
                             reserved_indexes=("fixture-candidates", "fixture-evidence", "fixture-credentials"))
        for duplicate in ({"index": "other-index"}, {"source_id": "other-source"}):
            with self.subTest(duplicate=duplicate), self.assertRaisesRegex(ValueError, "collision"):
                entry = self.configured["sources"][0]
                self.runtime({**self.configured, "sources": [entry, {**entry, **duplicate}]})
        self.assertEqual(self.backend.calls, [])
        with self.assertRaisesRegex(TypeError, "native OpenSearch"):
            OpenSearchDocumentRuntime(Backend(), *SCOPE, self.configured)

    def test_preflights_all_indexes_and_reads_never_create(self):
        entry = self.configured["sources"][0]
        runtime = self.runtime({**self.configured, "sources": [entry, {**entry, "source_id": "other",
                                                                         "index": "existing-wrong-schema"}]})
        other = self.backend.indexes["existing-wrong-schema"] = Backend()
        other.index = "existing-wrong-schema"
        other.mapping = {"dynamic": "strict"}
        with self.assertRaisesRegex(ValueError, "schema"):
            runtime.initialize()
        self.assertNotIn(self.index, self.backend.indexes)
        with self.assertRaisesRegex(ValueError, "explicit initialization"):
            runtime.read_documents(ACTOR, runtime.resolve_source(ACTOR, SOURCE))
        with self.assertRaisesRegex(ValueError, "explicit initialization"):
            runtime.sync_source(ACTOR, SOURCE)
        with self.assertRaisesRegex(ValueError, "new document index"):
            self.runtime(self.config(self.index, indexed_commit="0" * 40)).initialize()
        self.assertTrue(all(method == "GET" for _, method, _, _ in self.backend.calls))

    def test_handles_are_runtime_owned_and_rechecked_against_native_principal(self):
        runtime = self.runtime()
        handle = runtime.resolve_source(ACTOR, SOURCE)
        forged = type(handle)(SOURCE)
        foreign = self.runtime().resolve_source(ACTOR, SOURCE)
        for outsider in (None, "write", ACTOR.__dict__, replace(ACTOR, principal_id="other"),
                         replace(ACTOR, agent="other"), replace(ACTOR, deployment="other"),
                         replace(ACTOR, workspace="other"), replace(ACTOR, role="owner")):
            with self.subTest(outsider=outsider):
                with self.assertRaises(PermissionError):
                    runtime.resolve_source(outsider, SOURCE)
                with self.assertRaises(PermissionError):
                    runtime.read_documents(outsider, handle)
                with self.assertRaises(PermissionError):
                    runtime.read_document(outsider, handle, "0" * 64)
        for bad in (forged, foreign, SOURCE):
            with self.assertRaises(PermissionError):
                runtime.read_documents(ACTOR, bad)
        with self.assertRaises(PermissionError):
            runtime.resolve_source(ACTOR, "unconfigured")
        with self.assertRaises(PermissionError):
            runtime.sync_source(replace(ACTOR, role="agent"), SOURCE)
        for caller_override in ({"ref": "HEAD"}, {"path": str(self.repo)}, {"indexed_commit": "0" * 40}):
            with self.assertRaises(TypeError):
                runtime.sync_source(ACTOR, SOURCE, **caller_override)
        with self.assertRaises(ValueError):
            runtime.read_document(ACTOR, handle, "../one.txt")
        self.assertEqual(self.backend.calls, [])

    def test_list_is_bounded_and_rereads_stale_candidates(self):
        runtime = self.runtime()
        runtime.initialize()
        (self.repo / "a.txt").write_text("Synthetic first document", encoding="utf-8")
        (self.repo / "b.txt").write_text("Synthetic second document", encoding="utf-8")
        first = self.snapshot()
        self.assertEqual(runtime.sync_source(ACTOR, SOURCE)["created"], 2)
        reader = replace(ACTOR, role="agent", credential_id="rotated-credential")
        handle = runtime.resolve_source(reader, SOURCE)
        initial = runtime.read_documents(reader, handle)
        self.assertTrue(initial["truncated"])
        self.assertEqual([doc["title"] for doc in initial["documents"]], ["a.txt"])
        ident = initial["documents"][0]["document_id"]
        self.assertNotIn("content", initial["documents"][0])
        self.assertEqual(runtime.read_document(reader, handle, ident)["content"], "Synthetic first document")
        self.backend.search_override[self.index] = [ident]
        (self.repo / "a.txt").unlink()
        self.snapshot(first)
        maintainer = self.runtime(self.config(self.index, indexed_commit=first))
        self.assertEqual(maintainer.sync_source(ACTOR, SOURCE)["deleted"], 1)
        self.assertEqual(runtime.read_documents(reader, handle)["documents"], [])
        with self.assertRaisesRegex(LookupError, "not visible"):
            runtime.read_document(reader, handle, ident)
        requests = [body for _, _, path, body in self.backend.calls if path.startswith("/_search?")]
        self.assertTrue(all(body["size"] <= 2 for body in requests))

    def test_current_document_acl_overrides_stale_list_candidates(self):
        runtime = self.runtime()
        runtime.initialize()
        (self.repo / "notes.txt").write_text("Synthetic private notes", encoding="utf-8")
        first = self.snapshot()
        runtime.sync_source(ACTOR, SOURCE)
        handle = runtime.resolve_source(ACTOR, SOURCE)
        ident = runtime.read_documents(ACTOR, handle)["documents"][0]["document_id"]
        self.backend.search_override[self.index] = [ident]
        (self.repo / "notes.txt").write_text("Revised private notes", encoding="utf-8")
        next_revision = self.snapshot(first)
        # Simulate the authority changing the row's ACL after search admitted it.
        binding = runtime._sources[SOURCE]
        binding.authority.sync([{"external_id": "notes.txt", "revision": next_revision, "title": "notes.txt",
                                 "content": "Revised private notes", "acl": ["another principal"]}],
                               principal="another principal")
        self.assertEqual(runtime.read_documents(ACTOR, handle)["documents"], [])
        with self.assertRaisesRegex(LookupError, "not visible"):
            runtime.read_document(ACTOR, handle, ident)

    def test_oversized_git_plan_fails_without_writes(self):
        with patch("adapters.opensearch_document_runtime._MAX_ITEMS", 1):
            runtime = self.runtime()
            runtime.initialize()
            for name in ("a.txt", "b.txt"):
                (self.repo / name).write_text("Synthetic text", encoding="utf-8")
            self.snapshot()
            self.backend.calls.clear()
            with self.assertRaisesRegex(ValueError, "Git refresh path limit exceeded"):
                runtime.sync_source(ACTOR, SOURCE)
        self.assertFalse(any(method == "PUT" for _, method, _, _ in self.backend.calls))

    def test_config_and_index_identity_are_pinned_and_missing_baselines_fail_closed(self):
        runtime = self.runtime()
        runtime.initialize()
        (self.repo / "a.txt").write_text("Synthetic checkpoint document", encoding="utf-8")
        target = self.snapshot()
        runtime.sync_source(ACTOR, SOURCE)
        legacy_state = self.repo.parent / "legacy-state"
        legacy_state.mkdir(mode=0o700)
        with self.assertRaisesRegex(ValueError, "operator Git checkpoint"):
            self.runtime({**self.configured, "sync_state_dir": str(legacy_state)}).sync_source(ACTOR, SOURCE)
        with self.assertRaisesRegex(ValueError, "checkpoint is unavailable"):
            missing = self.config(self.index, indexed_commit="0" * 40)
            self.runtime({**missing, "sync_state_dir": str(legacy_state)}).sync_source(ACTOR, SOURCE)
        self.assertEqual(self.runtime().sync_source(ACTOR, SOURCE)["target_commit"], target)
        with self.assertRaisesRegex(ValueError, "last confirmed target"):
            self.runtime(self.config(self.index, indexed_commit="0" * 40)).sync_source(ACTOR, SOURCE)
        self.assertEqual(self.runtime(self.config(self.index, indexed_commit=target)).sync_source(ACTOR, SOURCE)["created"], 0)
        changed = copy.deepcopy(self.configured)
        changed["sources"][0]["principal"]["principal_id"] = "different-id"
        with self.assertRaisesRegex(ValueError, "schema"):
            self.runtime(changed).verify()
        self.backend.indexes.pop(self.index)
        with self.assertRaisesRegex(ValueError, "missing"):
            runtime.read_documents(ACTOR, runtime.resolve_source(ACTOR, SOURCE))
        with self.assertRaisesRegex(ValueError, "missing"):
            runtime.initialize()
        self.assertNotIn(self.index, self.backend.indexes)

    def test_initial_sync_refreshes_before_refusing_unseen_destination_rows(self):
        runtime = self.runtime()
        runtime.initialize()
        (self.repo / "a.txt").write_text("Synthetic new document", encoding="utf-8")
        self.snapshot()
        fixture = self.backend.indexes[self.index]
        fixture.docs['f' * 64] = {'_source': {'external_id': 'unrelated'}}
        self.backend.search_override[self.index] = []
        client = runtime._sources[SOURCE].authority.backend
        request = client._request

        def refresh(method, path, body=None, **kwargs):
            if path == '/_refresh':
                self.backend.search_override.pop(self.index)
            return request(method, path, body, **kwargs)

        self.backend.calls.clear()
        with patch.object(client, '_request', side_effect=refresh), \
                patch.object(runtime._repositories, 'refresh', side_effect=AssertionError('Git plan was built')):
            with self.assertRaisesRegex(ValueError, 'populated document index'):
                runtime.sync_source(ACTOR, SOURCE, checkpoint_history=True)
        self.assertEqual(list(self.sync_state.glob('*.json')), [])
        self.assertFalse(any(method == 'PUT' for _, method, _, _ in self.backend.calls))
        self.assertEqual(list(fixture.docs), ['f' * 64])
        self.assertEqual([(index, method, path) for index, method, path, _ in self.backend.calls
                          if path in ('/_refresh', '/_count', EXACT_SEARCH)],
                         [(self.index, 'POST', '/_refresh'), (self.index, 'POST', EXACT_SEARCH)])

    def test_initial_sync_refuses_incomplete_refresh_without_checkpoint(self):
        runtime = self.runtime()
        runtime.initialize()
        (self.repo / 'a.txt').write_text('Synthetic document', encoding='utf-8')
        self.snapshot()
        client = runtime._sources[SOURCE].authority.backend
        request = client._request
        for response in (None, {}, {'_shards': {'total': 1, 'successful': 0, 'failed': 1}},
                         {'_shards': {'total': True, 'successful': 1, 'failed': 0}}):
            def interrupted(method, path, body=None, *, fixture_response=response, **kwargs):
                if path == '/_refresh':
                    return fixture_response
                return request(method, path, body, **kwargs)

            self.backend.calls.clear()
            with self.subTest(response=response), patch.object(client, '_request', side_effect=interrupted):
                with self.assertRaisesRegex(RuntimeError, 'incomplete document index refresh'):
                    runtime.sync_source(ACTOR, SOURCE, checkpoint_history=True)
                self.assertEqual(list(self.sync_state.glob('*.json')), [])
                self.assertFalse(any(method == 'PUT' or path in ('/_count', EXACT_SEARCH)
                                     for _, method, path, _ in self.backend.calls))
        self.assertEqual(runtime.sync_source(ACTOR, SOURCE, checkpoint_history=True)['created'], 1)

    def test_initial_sync_requires_complete_exact_search_without_checkpoint(self):
        runtime = self.runtime()
        runtime.initialize()
        (self.repo / 'a.txt').write_text('Synthetic document', encoding='utf-8')
        self.snapshot()
        client = runtime._sources[SOURCE].authority.backend
        request = client._request
        complete = exact_search_response()
        shards = complete['_shards']
        responses = [
            {'count': 0},
            {**complete, 'timed_out': True},
            {**complete, 'timed_out': 0},
            {**complete, 'terminated_early': True},
            {**complete, 'terminated_early': None},
            {**complete, '_shards': {**shards, 'skipped': 1}},
            {**complete, '_shards': {**shards, 'failed': 1}},
            {**complete, '_shards': {**shards, 'successful': 0}},
            {**complete, 'hits': {'total': {'value': 0, 'relation': 'gte'}, 'hits': []}},
            {**complete, 'hits': {'total': {'value': False, 'relation': 'eq'}, 'hits': []}},
            {**complete, 'hits': {'total': {'value': -1, 'relation': 'eq'}, 'hits': []}},
            {**complete, 'hits': {'total': {'value': 0, 'relation': 'eq'}, 'hits': [{}]}},
        ]
        for response in responses:
            def incomplete(method, path, body=None, *, fixture_response=response, **kwargs):
                if path == EXACT_SEARCH:
                    request(method, path, body, **kwargs)
                    return fixture_response
                return request(method, path, body, **kwargs)

            self.backend.calls.clear()
            with self.subTest(response=response), patch.object(client, '_request', side_effect=incomplete), \
                    patch.object(runtime._repositories, 'refresh', side_effect=AssertionError('Git plan was built')):
                with self.assertRaisesRegex(RuntimeError, 'incomplete document index search'):
                    runtime.sync_source(ACTOR, SOURCE, checkpoint_history=True)
                self.assertEqual(list(self.sync_state.glob('*.json')), [])
                self.assertFalse(any(method in ('PUT', 'DELETE', 'PATCH')
                                     for _, method, _, _ in self.backend.calls))
        self.assertEqual(runtime.sync_source(ACTOR, SOURCE, checkpoint_history=True)['created'], 1)

    def test_initial_sync_refuses_index_replacement_during_search(self):
        runtime = self.runtime()
        runtime.initialize()
        (self.repo / 'a.txt').write_text('Synthetic document', encoding='utf-8')
        self.snapshot()
        client = runtime._sources[SOURCE].authority.backend
        request = client._request
        replaced = False

        def replace_after_search(method, path, body=None, **kwargs):
            nonlocal replaced
            response = request(method, path, body, **kwargs)
            if path == EXACT_SEARCH:
                replaced = True
            if replaced and path == '':
                response[self.index]['settings']['index']['uuid'] = 'replacement-index'
            return response

        self.backend.calls.clear()
        with patch.object(client, '_request', side_effect=replace_after_search), \
                patch.object(runtime._repositories, 'refresh', side_effect=AssertionError('Git plan was built')):
            with self.assertRaisesRegex(RuntimeError, 'document authority identity changed'):
                runtime.sync_source(ACTOR, SOURCE, checkpoint_history=True)
        self.assertTrue(replaced)
        self.assertEqual(list(self.sync_state.glob('*.json')), [])
        self.assertFalse(any(method == 'PUT' for _, method, _, _ in self.backend.calls))

    def test_interrupted_sync_replays_exact_target_before_config_can_advance(self):
        (self.repo / "a.txt").write_text("Original synthetic text", encoding="utf-8")
        first = self.snapshot()
        runtime = self.runtime()
        runtime.initialize()
        runtime.sync_source(ACTOR, SOURCE)
        fixture = self.backend.indexes[self.index]
        remote = self.repo.parent / "synthetic-remote.json"
        remote.write_text(json.dumps(vars(fixture)))
        config_file = self.repo.parent / "config.json"

        def run(commit, mode="sync"):
            config = self.config(self.index, indexed_commit=commit)
            config_file.write_text(json.dumps(config))
            return subprocess.run([sys.executable, '-m', 'tests.test_opensearch_document_runtime',
                                   str(config_file), str(remote), mode],
                                  cwd=ROOT, capture_output=True, text=True, timeout=15,
                                  env={"PATH": os.environ["PATH"], "PYTHONDONTWRITEBYTECODE": "1"})

        (self.repo / "a.txt").write_text("Interrupted synthetic text", encoding="utf-8")
        (self.repo / "b.txt").write_text("Second synthetic document", encoding="utf-8")
        second = self.snapshot(first)
        # The competing process must not alter either the checkpoint or the index.
        from fcntl import LOCK_EX, flock

        (lock_path,) = self.sync_state.glob("*.lock")
        before_lock_test = remote.read_bytes()
        with lock_path.open("rb") as lock:
            flock(lock, LOCK_EX)
            busy = run(first)
        self.assertNotEqual(busy.returncode, 0)
        self.assertIn("another maintainer holds the Git sync lock", busy.stderr)
        self.assertEqual(remote.read_bytes(), before_lock_test)

        crash = run(first, "crash")
        self.assertEqual(crash.returncode, 91, crash.stderr)
        (journal_path,) = self.sync_state.glob("*.json")
        from adapters.opensearch_document_checkpoint import maintain_git_sync

        pending = json.loads(journal_path.read_text())

        def receipt(binding=pending["binding"]):
            with maintain_git_sync(self.sync_state, self.index, binding) as journal:
                return journal.completed_receipt()

        self.assertIsNone(receipt())
        self.assertEqual((pending["base"], pending["target"], pending["phase"]), (first, second, "pending"))
        rows = [doc["_source"] for doc in json.loads(remote.read_text())["docs"].values()]
        self.assertEqual([(row["external_id"], row["source_revision"]) for row in rows], [("a.txt", second)])

        # A direct first→third delta would omit a.txt, leaving the partial update alive.
        (self.repo / "a.txt").write_text("Original synthetic text", encoding="utf-8")
        (self.repo / "b.txt").unlink()
        (self.repo / "c.txt").write_text("Third synthetic document", encoding="utf-8")
        third = self.snapshot(second)
        before = remote.read_bytes()
        for wrong_base in (second, third):
            denied = run(wrong_base)
            self.assertNotEqual(denied.returncode, 0)
            self.assertIn("pending Git sync requires its original configured checkpoint", denied.stderr)
            self.assertEqual(remote.read_bytes(), before)

        resumed = run(first)
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertEqual(json.loads(resumed.stdout), {"source_id": SOURCE, "target_commit": second,
                         "created": 1, "updated": 0, "unchanged": 1, "stale": 0, "deleted": 0})
        completed = receipt()
        self.assertIsNotNone(completed)
        self.assertEqual((completed.base, completed.target), (first, second))
        with self.assertRaisesRegex(ValueError, "does not match"):
            receipt("0" * 64)
        repeated = run(first)
        self.assertEqual(repeated.returncode, 0, repeated.stderr)
        self.assertEqual(json.loads(repeated.stdout)["target_commit"], second)
        self.assertEqual(receipt(), completed)

        advanced = run(second)
        self.assertEqual(advanced.returncode, 0, advanced.stderr)
        self.assertEqual(json.loads(advanced.stdout)["target_commit"], third)
        latest = receipt()
        self.assertIsNotNone(latest)
        self.assertNotEqual(latest, completed)
        self.assertEqual((latest.base, latest.target), (second, third))
        self.assertEqual(list(self.sync_state.glob("*.json")), [journal_path])
        rows = {row["_source"]["external_id"]: row["_source"]
                for row in json.loads(remote.read_text())["docs"].values()}
        self.assertEqual(rows["a.txt"]["content"], "Original synthetic text")
        self.assertEqual(rows["b.txt"]["state"], "withdrawn")
        self.assertEqual(rows["c.txt"]["source_revision"], third)

    def test_opt_in_receipt_readback_after_partial_write_and_restart(self):
        runtime = self.runtime()
        runtime.initialize()
        (self.repo / "a.txt").write_text("Synthetic first revision", encoding="utf-8")
        first = self.snapshot()
        runtime.sync_source(ACTOR, SOURCE, checkpoint_history=True)
        (self.repo / "a.txt").write_text("Synthetic second revision", encoding="utf-8")
        (self.repo / "b.txt").write_text("Synthetic added document", encoding="utf-8")
        second = self.snapshot(first)
        remote = self.repo.parent / "synthetic-remote.json"
        remote.write_text(json.dumps(vars(self.backend.indexes[self.index])))
        config = {**self.config(self.index, indexed_commit=first), "list_limit": 2}
        config_file = self.repo.parent / "config.json"
        config_file.write_text(json.dumps(config))

        def run(mode):
            return subprocess.run([sys.executable, '-m', 'tests.test_opensearch_document_runtime',
                                   str(config_file), str(remote), mode],
                                  cwd=ROOT, capture_output=True, text=True, timeout=15,
                                  env={"PATH": os.environ["PATH"], "PYTHONDONTWRITEBYTECODE": "1"})

        def readback():
            from dataclasses import asdict

            vars(self.backend.indexes[self.index]).update(json.loads(remote.read_text()))
            reader = self.runtime(config)
            with self.assertRaises(PermissionError):
                reader.read_sync_history(replace(ACTOR, deployment="other"), SOURCE)
            history = [asdict(receipt) for receipt in reader.read_sync_history(ACTOR, SOURCE)]
            handle = reader.resolve_source(ACTOR, SOURCE)
            docs = reader.read_documents(ACTOR, handle)["documents"]
            return history, [reader.read_document(ACTOR, handle, doc["document_id"]) for doc in docs]

        crashed = run("history-crash")
        self.assertEqual(crashed.returncode, 91, crashed.stderr)
        (slot,) = self.sync_state.glob("*.json")
        pending = json.loads(slot.read_bytes())
        self.assertEqual((pending["active"]["phase"], pending["active"]["target"]), ("pending", second))
        history, docs = readback()
        self.assertEqual([receipt["target"] for receipt in history], [first])
        self.assertEqual([(doc["title"], doc["source_revision"]) for doc in docs], [("a.txt", second)])

        resumed = run("history-sync")
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertEqual(json.loads(resumed.stdout)["target_commit"], second)
        before = (slot.read_bytes(), remote.read_bytes())
        completed, docs = readback()
        self.assertEqual(completed[:1], history)
        self.assertEqual(completed[1:], [{k: pending["active"][k] for k in ("binding", "base", "target", "plan")}])
        self.assertEqual({doc["title"]: (doc["source_revision"], doc["content"]) for doc in docs},
                         {"a.txt": (second, "Synthetic second revision"),
                          "b.txt": (second, "Synthetic added document")})
        self.assertEqual((slot.read_bytes(), remote.read_bytes()), before)

    def test_pending_replay_waits_for_refresh_visible_readback(self):
        runtime = self.runtime()
        runtime.initialize()
        (self.repo / "a.txt").write_text("Synthetic document", encoding="utf-8")
        target = self.snapshot()
        fixture = self.backend.indexes[self.index]
        request = fixture._request

        def lose_write_response(method, path, *args, **kwargs):
            response = request(method, path, *args, **kwargs)
            if method == "PUT" and path.startswith("/_create/"):
                raise TimeoutError("lost response before refresh")
            return response

        with patch.object(fixture, "_request", side_effect=lose_write_response):
            with self.assertRaisesRegex(TimeoutError, "lost response"):
                runtime.sync_source(ACTOR, SOURCE, checkpoint_history=True)
        (slot,) = self.sync_state.glob("*.json")
        pending = slot.read_bytes()
        self.assertEqual(json.loads(pending)["active"]["phase"], "pending")
        (ident,) = fixture.docs

        def before_refresh(method, path, *args, **kwargs):
            if method == "GET" and path == f"/_doc/{ident}?realtime=false":
                return {"_id": ident, "_index": self.index, "found": False}
            return request(method, path, *args, **kwargs)

        self.backend.calls.clear()
        with patch.object(fixture, "_request", side_effect=before_refresh):
            with self.assertRaisesRegex(RuntimeError, "refresh-visible readback"):
                self.runtime().sync_source(ACTOR, SOURCE, checkpoint_history=True)
        self.assertEqual(slot.read_bytes(), pending)
        self.assertEqual(self.runtime().read_sync_history(ACTOR, SOURCE), ())
        recovered = self.runtime().sync_source(ACTOR, SOURCE, checkpoint_history=True)
        self.assertEqual((recovered["target_commit"], recovered["unchanged"]), (target, 1))
        self.assertEqual([receipt.target for receipt in self.runtime().read_sync_history(ACTOR, SOURCE)], [target])
        self.assertFalse(any(method == "PUT" or path in ("/_refresh", "/_count", EXACT_SEARCH)
                             for _, method, path, _ in self.backend.calls))

    def test_pending_replay_rejects_async_translog_durability(self):
        runtime = self.runtime()
        runtime.initialize()
        (self.repo / "a.txt").write_text("Synthetic document", encoding="utf-8")
        target = self.snapshot()
        with patch("adapters.opensearch_document_runtime._DocumentAuthority.sync",
                   side_effect=RuntimeError("interrupted before ingest")):
            with self.assertRaisesRegex(RuntimeError, "interrupted before ingest"):
                runtime.sync_source(ACTOR, SOURCE, checkpoint_history=True)
        (slot,) = self.sync_state.glob("*.json")
        pending = slot.read_bytes()
        self.assertEqual(json.loads(pending)["active"]["phase"], "pending")
        fixture = self.backend.indexes[self.index]
        request = fixture._request

        def async_settings(method, path, *args, **kwargs):
            response = request(method, path, *args, **kwargs)
            if method == "GET" and path == "":
                response[self.index]["settings"]["index"]["translog"] = {"durability": "async"}
            return response

        self.backend.calls.clear()
        with patch.object(fixture, "_request", side_effect=async_settings):
            with self.assertRaisesRegex(ValueError, "requires request translog durability"):
                self.runtime().sync_source(ACTOR, SOURCE, checkpoint_history=True)
        self.assertEqual(slot.read_bytes(), pending)
        self.assertFalse(any(method == "PUT" for _, method, _, _ in self.backend.calls))
        self.assertEqual(self.runtime().read_sync_history(ACTOR, SOURCE), ())
        recovered = self.runtime().sync_source(ACTOR, SOURCE, checkpoint_history=True)
        self.assertEqual((recovered["target_commit"], recovered["created"]), (target, 1))
        self.assertEqual([receipt.target for receipt in self.runtime().read_sync_history(ACTOR, SOURCE)], [target])

    def test_checkpoint_durability_failure_precedes_any_document_write(self):
        runtime = self.runtime()
        runtime.initialize()
        (self.repo / "a.txt").write_text("Synthetic document", encoding="utf-8")
        self.snapshot()
        self.backend.calls.clear()
        real_fsync = os.fsync

        def fail_directory_fsync(fd):
            import stat

            if stat.S_ISDIR(os.fstat(fd).st_mode):
                raise OSError("synthetic directory fsync failure")
            real_fsync(fd)

        with patch("adapters.opensearch_document_checkpoint.os.fsync", side_effect=fail_directory_fsync):
            with self.assertRaisesRegex(OSError, "synthetic directory fsync failure"):
                runtime.sync_source(ACTOR, SOURCE)
        self.assertFalse(any(method == "PUT" for _, method, _, _ in self.backend.calls))
        self.assertEqual(self.runtime().sync_source(ACTOR, SOURCE)["created"], 1)

    def test_confirmed_receipt_requires_directory_fsync_after_rename(self):
        import stat

        from adapters.opensearch_document_checkpoint import maintain_git_sync

        runtime = self.runtime()
        runtime.initialize()
        (self.repo / "a.txt").write_text("Synthetic document", encoding="utf-8")
        target = self.snapshot()
        real_fsync = os.fsync
        durable_phases = []
        fsync_available = False
        failure = "synthetic confirmed directory fsync failure"

        def sync_directory_unless_confirmed(fd):
            if not stat.S_ISDIR(os.fstat(fd).st_mode):
                return real_fsync(fd)
            (slot,) = self.sync_state.glob("*.json")
            phase = json.loads(slot.read_text())["phase"]
            if phase == "confirmed" and not fsync_available:
                raise OSError(failure)
            real_fsync(fd)
            durable_phases.append(phase)

        with patch("adapters.opensearch_document_checkpoint.os.fsync", side_effect=sync_directory_unless_confirmed):
            with self.assertRaisesRegex(OSError, failure):
                runtime.sync_source(ACTOR, SOURCE)
            self.assertEqual(durable_phases, ["pending"])
            (slot,) = self.sync_state.glob("*.json")
            confirmed = json.loads(slot.read_text())
            self.assertEqual((confirmed["phase"], confirmed["target"]), ("confirmed", target))

            def receipt():
                with maintain_git_sync(self.sync_state, self.index, confirmed["binding"]) as journal:
                    return journal.completed_receipt()

            with self.assertRaisesRegex(OSError, failure):
                receipt()
            self.assertEqual(durable_phases, ["pending"])

            # A restart must not replace the visible confirmation with pending
            # before it can make that confirmation durable.
            self.backend.calls.clear()
            with self.assertRaisesRegex(OSError, failure):
                self.runtime().sync_source(ACTOR, SOURCE)
            self.assertEqual(json.loads(slot.read_text()), confirmed)
            self.assertFalse(any(method == "PUT" for _, method, _, _ in self.backend.calls))

            fsync_available = True
            recovered = receipt()
            assert recovered is not None
            self.assertEqual(durable_phases, ["pending", "confirmed"])
            self.assertEqual((recovered.binding, recovered.base, recovered.target, recovered.plan),
                             tuple(confirmed[key] for key in ("binding", "base", "target", "plan")))
            self.assertEqual(json.loads(slot.read_text()), confirmed)
            self.assertEqual(self.runtime().sync_source(ACTOR, SOURCE)["target_commit"], target)
            self.assertEqual(json.loads(slot.read_text()), confirmed)

    def test_history_confirmation_must_be_durable_before_new_plan(self):
        import stat
        from dataclasses import asdict

        runtime = self.runtime()
        runtime.initialize()
        (self.repo / "a.txt").write_text("First synthetic document", encoding="utf-8")
        first = self.snapshot()
        runtime.sync_source(ACTOR, SOURCE, checkpoint_history=True)
        (slot,) = self.sync_state.glob("*.json")
        prior, = map(asdict, runtime.read_sync_history(ACTOR, SOURCE))
        self.assertEqual(prior["target"], first)

        (self.repo / "b.txt").write_text("Second synthetic document", encoding="utf-8")
        second = self.snapshot(first)
        real_fsync = os.fsync
        failure = "synthetic history confirmation directory fsync failure"

        # Allow the first confirmation's durability check and pending saves;
        # fail only once a later confirmed envelope is visible on disk.
        def fail_latest_confirmation(fd):
            if stat.S_ISDIR(os.fstat(fd).st_mode):
                active = json.loads(slot.read_bytes())["active"]
                if active["target"] != first and active["phase"] == "confirmed":
                    raise OSError(failure)
            real_fsync(fd)

        maintainer = self.runtime(self.config(self.index, indexed_commit=first))
        with patch("adapters.opensearch_document_checkpoint.os.fsync", side_effect=fail_latest_confirmation):
            with self.assertRaisesRegex(OSError, failure):
                maintainer.sync_source(ACTOR, SOURCE, checkpoint_history=True)
            confirmed = slot.read_bytes()
            envelope = json.loads(confirmed)
            latest = envelope["active"].copy()
            self.assertEqual(latest.pop("phase"), "confirmed")
            self.assertEqual((latest["base"], latest["target"]), (first, second))
            self.assertEqual(envelope["completed"], [prior, latest])

            (self.repo / "c.txt").write_text("Third synthetic document", encoding="utf-8")
            third = self.snapshot(second)
            config = self.config(self.index, indexed_commit=second)
            self.backend.calls.clear()
            with self.assertRaisesRegex(OSError, failure):
                self.runtime(config).sync_source(ACTOR, SOURCE, checkpoint_history=True)
            self.assertEqual(slot.read_bytes(), confirmed)
            self.assertFalse(any(method == "PUT" for _, method, _, _ in self.backend.calls))

        recovered = self.runtime(config)
        self.assertEqual(tuple(map(asdict, recovered.read_sync_history(ACTOR, SOURCE))), (prior, latest))
        self.backend.calls.clear()
        result = recovered.sync_source(ACTOR, SOURCE, checkpoint_history=True)
        self.assertEqual((result["target_commit"], result["created"]), (third, 1))
        self.assertEqual(sum(method == "PUT" for _, method, _, _ in self.backend.calls), 1)
        receipts = tuple(map(asdict, recovered.read_sync_history(ACTOR, SOURCE)))
        self.assertEqual(receipts[:2], (prior, latest))
        self.assertEqual(tuple(receipt["target"] for receipt in receipts), (first, second, third))

    def test_cli_checkpoint_history_is_offline_and_opt_in(self):
        from contextlib import redirect_stderr, redirect_stdout
        from io import StringIO
        from types import SimpleNamespace
        from unittest.mock import Mock

        from adapters.palimpsest_mcp_http import main

        config_path = self.repo.parent / 'documents.json'
        config_path.write_text(json.dumps(self.config(self.index)), encoding='utf-8')
        config_path.chmod(0o600)
        runtime = self.runtime()
        runtime.initialize()
        (self.repo / 'cli.txt').write_text('Synthetic CLI document', encoding='utf-8')
        target = self.snapshot()
        store = SimpleNamespace(backend=self.backend, namespace=SCOPE[0], workspace=SCOPE[1], verify=Mock())
        registry = Mock(index='fixture-credentials')
        registry.authenticate.return_value = ACTOR
        command = ['fixture-cli', '--storage-backend', 'opensearch', '--authority-document-config',
                   str(config_path), '--credential-registry-index', registry.index]
        sync = ('--sync-authority-source', SOURCE)
        history = '--sync-authority-checkpoint-history'
        token = 'synthetic-sync-token'

        def cli(*args, env=None, status=0):
            out, err = StringIO(), StringIO()
            with patch.object(sys, 'argv', [*command, *args]), \
                    patch.dict(os.environ, env or {}, clear=True), redirect_stdout(out), redirect_stderr(err):
                if status:
                    with self.assertRaises(SystemExit) as raised:
                        main()
                    self.assertEqual(raised.exception.code, status)
                    self.assertEqual(out.getvalue(), '')
                    return err.getvalue()
                self.assertEqual(main(), 0)
            return json.loads(out.getvalue())

        with patch('palimpsest.opensearch_authority.OpenSearchAuthority.from_environment', return_value=store) as factory, \
                patch('adapters.palimpsest_mcp_http._credential_registry', return_value=registry):
            self.assertIn(f'{history} requires --sync-authority-source', cli(history, status=2))
            for action in ('--initialize-authority', '--bootstrap-admin'):
                self.assertIn('cannot initialize or bootstrap', cli(*sync, history, action, status=2))
            self.assertIn('requires PALIMPSEST_DOCUMENT_SYNC_TOKEN', cli(*sync, history, status=2))
            factory.assert_not_called()
            env = {'PALIMPSEST_DOCUMENT_SYNC_TOKEN': token, 'PATH': os.environ['PATH']}
            registry.authenticate.return_value = replace(ACTOR, role='read-only')
            self.backend.calls.clear()
            self.assertIn('source sync failed', cli(*sync, history, env=env, status=2))
            self.assertEqual(list(self.sync_state.iterdir()), [])
            self.assertEqual(self.backend.calls, [])
            registry.authenticate.return_value = ACTOR
            fixture = self.backend.indexes[self.index]
            fixture.docs['f' * 64] = {'_source': {'external_id': 'synthetic-private-row'}}
            error = cli(*sync, history, env=env, status=2)
            self.assertIn('source sync failed', error)
            self.assertNotIn('synthetic-private-row', error)
            self.assertEqual(list(self.sync_state.glob('*.json')), [])
            self.assertEqual(list(fixture.docs), ['f' * 64])
            self.assertFalse(any(method == 'PUT' for _, method, _, _ in self.backend.calls))
            fixture.docs.clear()
            legacy = cli(*sync, env=env)
            assert isinstance(legacy, dict)
            self.assertEqual((legacy['target_commit'], legacy['created']), (target, 1))
            (slot,) = self.sync_state.glob('*.json')
            (lock,) = self.sync_state.glob('*.lock')
            inode = lock.stat().st_ino
            self.assertEqual(json.loads(slot.read_text())['phase'], 'confirmed')

            self.assertEqual(cli(*sync, history, env=env), {**legacy, 'created': 0, 'unchanged': 1})
            envelope = json.loads(slot.read_text())
            self.assertEqual(envelope['active']['phase'], 'confirmed')
            self.assertEqual(len(envelope['completed']), 1)
            self.assertIn('source sync failed', cli(*sync, env=env, status=2))
            self.assertEqual(json.loads(slot.read_text()), envelope)
            self.assertEqual(list(self.sync_state.glob('*.json')), [slot])
            self.assertEqual(list(self.sync_state.glob('*.lock')), [lock])
            self.assertEqual(lock.stat().st_ino, inode)
            self.assertEqual(json.loads(config_path.read_text()), self.config(self.index))
            registry.authenticate.assert_called_with(token, workspace=SCOPE[1])

            read = ('--read-authority-sync-history', SOURCE)
            factory.reset_mock()
            for conflict in (sync, ('--initialize-authority',), ('--bootstrap-admin',),
                             ('--drain-on-exit',), ('--_supervised-server-child',)):
                self.assertIn('cannot initialize, bootstrap, sync, or serve', cli(*conflict, *read, env=env, status=2))
            self.assertIn('requires serving', cli('--authority-exact-revision-metadata', *read, env=env, status=2))
            self.assertIn(f'{history} requires --sync-authority-source', cli(history, *read, env=env, status=2))
            self.assertIn('requires PALIMPSEST_DOCUMENT_SYNC_TOKEN', cli(*read, status=2))
            factory.assert_not_called()

            from palimpsest.security import AuthenticationError

            registry.authenticate.side_effect = AuthenticationError('synthetic private details')
            error = cli(*read, env=env, status=2)
            self.assertIn('source history read failed', error)
            self.assertNotIn('synthetic private details', error)
            registry.authenticate.side_effect = None
            registry.authenticate.return_value = replace(ACTOR, role='read-only')
            self.assertIn('source history read failed', cli(*read, env=env, status=2))
            registry.authenticate.return_value = ACTOR
            self.assertIn('source history read failed', cli(read[0], 'unknown-source', env=env, status=2))

            before = slot.read_bytes()
            self.backend.calls.clear()
            with patch('subprocess.Popen', side_effect=AssertionError('history invoked Git')), \
                    patch.object(type(runtime), 'sync_source', side_effect=AssertionError('history invoked sync')):
                self.assertEqual(cli(*read, env=env), {'source_id': SOURCE, 'completed': envelope['completed']})
            registry.authenticate.assert_called_with(token, workspace=SCOPE[1])
            self.assertTrue(self.backend.calls)
            self.assertTrue(all(method == 'GET' and path in ('/', '')
                                for _, method, path, _ in self.backend.calls))
            self.assertEqual(slot.read_bytes(), before)
            self.assertEqual(lock.stat().st_ino, inode)

            with runtime._locked_sync_journal(ACTOR, SOURCE, checkpoint_history=True):
                self.assertIn('source history read failed', cli(*read, env=env, status=2))
                self.assertEqual(lock.stat().st_ino, inode)
                self.assertEqual(slot.read_bytes(), before)
            lock.unlink()
            self.assertIn('source history read failed', cli(*read, env=env, status=2))
            self.assertEqual(list(self.sync_state.iterdir()), [slot])
            self.assertEqual(slot.read_bytes(), before)

    def test_cli_sync_status_reads_only_the_exact_durable_active_confirmation(self):
        from contextlib import redirect_stderr, redirect_stdout
        from io import StringIO
        from types import SimpleNamespace
        from unittest.mock import Mock

        from adapters.opensearch_document_checkpoint import GitSyncCheckpoint
        from adapters.palimpsest_mcp_http import main
        from palimpsest.security import AuthenticationError

        runtime = self.runtime()
        runtime.initialize()
        config_path = self.repo.parent / 'documents.json'
        config_path.write_text(json.dumps(self.configured), encoding='utf-8')
        config_path.chmod(0o600)
        store = SimpleNamespace(backend=self.backend, namespace=SCOPE[0], workspace=SCOPE[1])
        registry = Mock(backend=SimpleNamespace(index='fixture-credentials'))
        registry.authenticate.return_value = ACTOR
        command = ['fixture-cli', '--storage-backend', 'opensearch', '--authority-document-config',
                   str(config_path), '--credential-registry-index', registry.backend.index,
                   '--namespace', SCOPE[0], '--workspace', SCOPE[1]]
        read = ('--read-authority-sync-status', SOURCE)
        token = 'synthetic-sync-token'

        def cli(*args, status=0, env=None):
            out, err = StringIO(), StringIO()
            with patch.object(sys, 'argv', [*command, *(args or read)]), \
                    patch.dict(os.environ, {'PALIMPSEST_DOCUMENT_SYNC_TOKEN': token} if env is None else env,
                               clear=True), redirect_stdout(out), redirect_stderr(err):
                if status:
                    with self.assertRaises(SystemExit) as raised:
                        main()
                    self.assertEqual(raised.exception.code, status)
                    self.assertEqual(out.getvalue(), '')
                    return err.getvalue()
                self.assertEqual(main(), 0)
            self.assertEqual(err.getvalue(), '')
            return json.loads(out.getvalue())

        empty = {'source_id': SOURCE, 'confirmed_target_commit': None}
        target = 'a' * 40
        with patch('palimpsest.opensearch_authority.OpenSearchAuthority.from_environment', return_value=store) as factory, \
                patch('adapters.palimpsest_mcp_http._credential_registry', return_value=registry), \
                patch('subprocess.Popen', side_effect=AssertionError('status invoked Git')), \
                patch('sqlite3.connect', side_effect=AssertionError('status opened SQLite')), \
                patch('uvicorn.run', side_effect=AssertionError('status started a listener')), \
                patch.object(type(runtime), 'sync_source', side_effect=AssertionError('status invoked sync')), \
                patch.object(type(runtime), 'read_sync_history', side_effect=AssertionError('status fell back to history')):
            for conflict in (('--sync-authority-source', SOURCE), ('--read-authority-sync-history', SOURCE),
                             ('--initialize-authority',), ('--bootstrap-admin',), ('--drain-on-exit',),
                             ('--_supervised-server-child',), ('--sync-authority-checkpoint-history',),
                             ('--storage-backend', 'sqlite')):
                with self.subTest(conflict=conflict):
                    self.assertIn('error:', cli(*read, *conflict, status=2))
            self.assertIn('requires PALIMPSEST_DOCUMENT_SYNC_TOKEN', cli(status=2, env={}))
            factory.assert_not_called()
            registry.authenticate.assert_not_called()

            self.backend.calls.clear()
            for actor, source in ((replace(ACTOR, role='read-only'), SOURCE),
                                  (replace(ACTOR, principal_id='other'), SOURCE), (ACTOR, 'other-source')):
                with self.subTest(actor=actor, source=source):
                    registry.authenticate.return_value = actor
                    self.assertIn('source status read failed', cli(read[0], source, status=2))
            registry.authenticate.return_value = ACTOR
            registry.authenticate.side_effect = AuthenticationError('synthetic private details')
            self.assertNotIn('synthetic private details', cli(status=2))
            registry.authenticate.side_effect = None
            self.assertEqual(self.backend.calls, [])
            self.assertIn('source status read failed', cli(status=2))
            self.assertEqual(list(self.sync_state.iterdir()), [])

            with runtime._locked_sync_journal(ACTOR, SOURCE, checkpoint_history=True) as (_, journal, binding):
                self.assertIn('source status read failed', cli(status=2))
            self.assertEqual(cli(), empty)
            pending = GitSyncCheckpoint(binding, None, target, 'b' * 64, 'pending')
            with runtime._locked_sync_journal(ACTOR, SOURCE, checkpoint_history=True) as (_, journal, _):
                journal.save(pending)
                journal.save(replace(pending, phase='confirmed'))
            (slot,) = self.sync_state.glob('*.json')
            (lock,) = self.sync_state.glob('*.lock')
            before = slot.read_bytes(), lock.stat().st_ino
            self.backend.calls.clear()
            self.assertEqual(cli(), {**empty, 'confirmed_target_commit': target})
            with patch('adapters.opensearch_document_checkpoint.os.fsync', side_effect=OSError('private fsync error')):
                error = cli(status=2)
            self.assertIn('source status read failed', error)
            self.assertNotIn('private fsync error', error)
            self.assertTrue(self.backend.calls)
            self.assertTrue(all(index == self.index and method == 'GET' and path in ('/', '')
                                for index, method, path, _ in self.backend.calls))
            self.assertEqual((slot.read_bytes(), lock.stat().st_ino), before)

            with runtime._locked_sync_journal(ACTOR, SOURCE, checkpoint_history=True) as (_, journal, _):
                journal.save(replace(pending, base=target, target='c' * 40))
            before = slot.read_bytes()
            self.assertEqual(json.loads(before)['completed'][0]['target'], target)
            self.assertEqual(cli(), empty)
            self.assertEqual(slot.read_bytes(), before)
            registry.authenticate.assert_called_with(token, workspace=SCOPE[1])

    def test_opt_in_history_only_confirms_after_verified_sync(self):
        runtime = self.runtime()
        runtime.initialize()
        (self.repo / "a.txt").write_text("Synthetic document", encoding="utf-8")
        target = self.snapshot()
        with patch("adapters.opensearch_document_checkpoint.os.fsync", side_effect=OSError("fsync")):
            with self.assertRaisesRegex(OSError, "fsync"):
                runtime.sync_source(ACTOR, SOURCE, checkpoint_history=True)
        self.assertEqual(list(self.sync_state.glob("*.json")), [])
        result = runtime.sync_source(ACTOR, SOURCE, checkpoint_history=True)
        self.assertEqual(result["target_commit"], target)
        self.assertEqual(result["created"], 1)
        (slot,) = self.sync_state.glob("*.json")
        envelope = json.loads(slot.read_text())
        self.assertEqual(envelope["active"]["phase"], "confirmed")
        self.assertEqual(envelope["completed"], [{k: v for k, v in envelope["active"].items() if k != "phase"}])
        with self.assertRaises(ValueError):
            runtime.sync_source(ACTOR, SOURCE)
        self.assertEqual(json.loads(slot.read_text()), envelope)

    def test_operator_history_reads_legacy_and_retains_only_verified_plans(self):
        from dataclasses import asdict

        runtime = self.runtime()
        runtime.initialize()
        (self.repo / "a.txt").write_text("Synthetic document", encoding="utf-8")
        first = self.snapshot()
        runtime.sync_source(ACTOR, SOURCE)
        (slot,) = self.sync_state.glob("*.json")
        expected = json.loads(slot.read_bytes())
        self.assertEqual(expected.pop("phase"), "confirmed")

        def check_history(operator):
            before = slot.read_bytes()
            self.backend.calls.clear()
            with patch("subprocess.Popen", side_effect=AssertionError("history invoked Git")):
                receipts = operator.read_sync_history(ACTOR, SOURCE)
            self.assertEqual(tuple(map(asdict, receipts)), (expected,))
            self.assertEqual(slot.read_bytes(), before)
            self.assertTrue(self.backend.calls)
            self.assertTrue(all(method == "GET" and path in ("/", "")
                                for _, method, path, _ in self.backend.calls))

        check_history(runtime)
        with runtime._locked_sync_journal(ACTOR, SOURCE):
            with self.assertRaisesRegex(RuntimeError, "another maintainer holds the Git sync lock"):
                self.runtime().read_sync_history(ACTOR, SOURCE)
        (self.repo / "a.txt").write_text("Second synthetic document", encoding="utf-8")
        second = self.snapshot(first)
        maintainer = self.runtime(self.config(self.index, indexed_commit=first))
        with patch("adapters.opensearch_document_runtime._DocumentAuthority.sync",
                   side_effect=RuntimeError("interrupted before ingest")):
            with self.assertRaisesRegex(RuntimeError, "interrupted before ingest"):
                maintainer.sync_source(ACTOR, SOURCE, checkpoint_history=True)
        active = json.loads(slot.read_bytes())["active"]
        self.assertEqual((active["phase"], active["target"]), ("pending", second))
        check_history(maintainer)

    def test_operator_history_denial_precedes_index_and_journal_access(self):
        runtime = self.runtime()
        with patch("adapters.opensearch_document_runtime.maintain_git_sync") as journal:
            for principal, source in ((ACTOR, "unknown"), (replace(ACTOR, deployment="other"), SOURCE),
                                      (replace(ACTOR, role="agent"), SOURCE)):
                with self.subTest(source=source, principal=principal), self.assertRaises(PermissionError):
                    runtime.read_sync_history(principal, source)
            journal.assert_not_called()
        self.assertEqual(self.backend.calls, [])

    def test_operator_history_refuses_index_replacement_after_decoding(self):
        from adapters.opensearch_document_checkpoint import _Journal

        runtime = self.runtime()
        runtime.initialize()
        (self.repo / 'a.txt').write_text('Synthetic document', encoding='utf-8')
        self.snapshot()
        runtime.sync_source(ACTOR, SOURCE)
        self.assertEqual(len(runtime.read_sync_history(ACTOR, SOURCE)), 1)
        fixture = self.backend.indexes[self.index]
        request = fixture._request
        read_history = _Journal.completed_history
        decoded = False

        def after_decode(journal):
            nonlocal decoded
            receipts = read_history(journal)
            self.assertEqual(len(receipts), 1)
            decoded = True
            return receipts

        def replacement(method, path, *args, **kwargs):
            response = request(method, path, *args, **kwargs)
            if decoded and method == 'GET' and path == '':
                response[self.index]['settings']['index']['uuid'] = 'new-index-uuid'
            return response

        with (patch.object(fixture, '_request', side_effect=replacement),
              patch.object(_Journal, 'completed_history', after_decode)):
            with self.assertRaisesRegex(RuntimeError, 'identity changed'):
                runtime.read_sync_history(ACTOR, SOURCE)
        self.assertTrue(decoded)

    def test_restarted_maintainer_rejects_different_index_uuid_and_source_config(self):
        runtime = self.runtime()
        runtime.initialize()
        (self.repo / "a.txt").write_text("Synthetic document", encoding="utf-8")
        target = self.snapshot()
        runtime.sync_source(ACTOR, SOURCE)
        config = self.config(self.index, indexed_commit=target)
        alias = self.repo.parent / "aliased-repo"
        alias.symlink_to(self.repo, target_is_directory=True)
        different_config = {**config, "repositories": {"approved": str(alias)}}
        self.backend.calls.clear()
        with self.assertRaisesRegex(ValueError, "does not match the configured source or index identity"):
            self.runtime(different_config).sync_source(ACTOR, SOURCE)
        fixture = self.backend.indexes[self.index]
        request = fixture._request

        def replacement(method, path, *args, **kwargs):
            response = request(method, path, *args, **kwargs)
            if method == "GET" and path == "":
                response[self.index]["settings"]["index"]["uuid"] = "new-index-uuid"
            return response

        with patch.object(fixture, "_request", side_effect=replacement):
            with self.assertRaisesRegex(ValueError, "does not match the configured source or index identity"):
                self.runtime(config).sync_source(ACTOR, SOURCE)
            with self.assertRaisesRegex(ValueError, "does not match the configured source or index identity"):
                self.runtime(config).read_sync_history(ACTOR, SOURCE)
            with self.assertRaisesRegex(RuntimeError, "identity changed"):
                runtime.read_sync_history(ACTOR, SOURCE)
        self.assertTrue(all(method == "GET" for _, method, _, _ in self.backend.calls))

    def test_late_revision_collision_does_not_write_earlier_documents(self):
        runtime = self.runtime()
        runtime.initialize()
        (self.repo / "b.txt").write_text("Initial synthetic content", encoding="utf-8")
        first = self.snapshot()
        runtime.sync_source(ACTOR, SOURCE)
        (self.repo / "a.txt").write_text("New synthetic document", encoding="utf-8")
        (self.repo / "b.txt").write_text("Revised synthetic content", encoding="utf-8")
        second = self.snapshot(first)
        binding = runtime._sources[SOURCE]
        binding.authority.sync([{"external_id": "b.txt", "revision": second, "title": "b.txt",
                                 "content": "Conflicting synthetic content", "acl": [binding.token]}],
                               principal=binding.token)
        before = copy.deepcopy(self.backend.indexes[self.index].docs)
        self.backend.calls.clear()
        with self.assertRaisesRegex(ValueError, "revision replay"):
            self.runtime(self.config(self.index, indexed_commit=first)).sync_source(ACTOR, SOURCE)
        self.assertEqual(self.backend.indexes[self.index].docs, before)
        self.assertFalse(any(method == "PUT" for _, method, _, _ in self.backend.calls))


@unittest.skipUnless(PORT, "requires disposable loopback OpenSearch")
class LiveDocumentRuntimeTests(GitFixture):
    def test_cli_initialization_and_operator_sync(self):
        import json

        from starlette.testclient import TestClient

        from adapters.opensearch_authority_mcp import create_authority_app
        from adapters.opensearch_credential_integration import (
            OpenSearchAuthorityCredentialAdapter,
        )
        from palimpsest.opensearch_authority import OpenSearchAuthority
        from palimpsest.opensearch_credentials import OpenSearchCredentialRegistry
        from tests.test_opensearch_authority import Embeddings

        self.assertEqual(PORT, '19273')
        self.make_repo()
        base = 'palimpsest-doc-cli-' + uuid4().hex
        names = {key: f'{base}-{key}' for key in ('authority', 'credentials', 'document')}
        backend = NativeOpenSearchVectorStore('http://127.0.0.1:19273', names['authority'], 2, auth_mode='none')
        root = backend._request('GET', '/', root=True)
        self.assertEqual(root['cluster_name'], CLUSTER)
        self.assertEqual(root['version']['distribution'], 'opensearch')
        for name in names.values():
            client = copy.copy(backend)
            client.index = name
            self.assertEqual(client._request('GET', '', allow_not_found=True)['status'], 404)
            template = '/_index_template/' + name
            self.addCleanup(client._request, 'DELETE', template, root=True, allow_not_found=True)
            self.addCleanup(client._request, 'DELETE', '', allow_not_found=True)
            client._request('PUT', template, {'index_patterns': [name],
                            'template': {'settings': {'number_of_replicas': 0}}}, root=True)
        cfg = self.config(names['credentials'])
        path = self.repo.parent / (base + '.json')
        self.addCleanup(path.unlink, missing_ok=True)
        path.write_text(json.dumps(cfg), encoding='utf-8')
        path.chmod(0o600)
        env = {key: os.environ[key] for key in ('HOME', 'PATH', 'TMPDIR') if key in os.environ}
        env.update(PALIMPSEST_OPENSEARCH_AUTHORITY_URL='http://127.0.0.1:19273',
                   PALIMPSEST_OPENSEARCH_AUTHORITY_INDEX=names['authority'],
                   PALIMPSEST_OPENSEARCH_AUTHORITY_DIMENSION='2',
                   PALIMPSEST_OPENSEARCH_AUTHORITY_CREDENTIAL_INDEX=names['credentials'],
                   PALIMPSEST_OPENSEARCH_AUTHORITY_AUTH_MODE='none',
                   REMOTE_GPU_EMBEDDING_URL='http://127.0.0.1:9', REMOTE_GPU_EMBEDDING_MODEL='synthetic')
        command = [sys.executable, '-m', 'adapters.palimpsest_mcp_http', '--storage-backend', 'opensearch',
                   '--namespace', SCOPE[0], '--workspace', SCOPE[1],
                   '--authority-document-config', str(path)]

        def cli(*args, token=None):
            scoped = env if token is None else {**env, 'PALIMPSEST_DOCUMENT_SYNC_TOKEN': token}
            return subprocess.run([*command, *args], cwd=ROOT, env=scoped, text=True, capture_output=True, timeout=25)

        denied = cli('--initialize-authority')
        self.assertIn('index collision', denied.stderr)
        self.assertEqual(backend._request('GET', '', allow_not_found=True)['status'], 404)
        registry_client = copy.copy(backend)
        registry_client.index = names['credentials']
        self.assertEqual(registry_client._request('GET', '', allow_not_found=True)['status'], 404)
        cfg['sources'][0]['index'] = names['document']
        path.write_text(json.dumps(cfg), encoding='utf-8')
        registry = OpenSearchCredentialRegistry(registry_client, *SCOPE)
        registry.initialize()
        owned = registry.provision(ACTOR.agent, ACTOR.deployment, ACTOR.workspace, role='read-write')
        cfg['sources'][0]['principal']['principal_id'] = owned['principal_id']
        document = copy.copy(backend)
        document.index = names['document']
        path.write_text(json.dumps(cfg), encoding='utf-8')
        initialized = cli('--initialize-authority')
        self.assertEqual(initialized.returncode, 0, initialized.stderr)
        (self.repo / 'cli.txt').write_text('Synthetic CLI-only reference', encoding='utf-8')
        target = self.snapshot()
        denied = cli('--sync-authority-source', SOURCE, token='synthetic-invalid-token')
        self.assertEqual(denied.returncode, 2)
        self.assertIn('source sync failed', denied.stderr)
        self.assertEqual(document._request('GET', '/_count')['count'], 0)
        # A prior accepted write may not yet be searchable. The first sync
        # must refuse it without creating a checkpoint or writing a Git row.
        document._request('PUT', '/_settings', {'index': {'refresh_interval': '-1'}})
        unrelated = 'f' * 64
        document._request('PUT', f'/_doc/{unrelated}?refresh=false', {'external_id': 'fixture_unrelated'})
        self.assertIs(document._request('GET', f'/_doc/{unrelated}')['found'], True)
        self.assertEqual(document._request('POST', EXACT_SEARCH, EXACT_BODY)['hits']['total'],
                         {'relation': 'eq', 'value': 0})
        refused = cli('--sync-authority-source', SOURCE, token=owned['token'])
        self.assertEqual(refused.returncode, 2)
        self.assertIn('source sync failed', refused.stderr)
        self.assertEqual(list(self.sync_state.glob('*.json')), [])
        self.assertEqual(document._request('GET', '/_count')['count'], 1)
        document._request('DELETE', f'/_doc/{unrelated}?refresh=true')
        document._request('PUT', '/_settings', {'index': {'refresh_interval': '1s'}})
        synced = cli('--sync-authority-source', SOURCE, token=owned['token'])
        self.assertEqual(synced.returncode, 0, synced.stderr)
        self.assertEqual(json.loads(synced.stdout)['target_commit'], target)
        self.assertEqual(document._request('GET', '/_count')['count'], 1)
        self.assertNotIn('indexed_commit', json.loads(path.read_text())['sources'][0])
        read = ('--read-authority-sync-history', SOURCE)
        (slot,) = self.sync_state.glob('*.json')
        before = slot.read_bytes()
        expected = json.loads(before)
        self.assertEqual(expected.pop('phase'), 'confirmed')
        for token in ('synthetic-invalid-token', registry.provision(
                'other-agent', 'other-deployment', ACTOR.workspace, role='read-write')['token']):
            denied = cli(*read, token=token)
            self.assertEqual(denied.returncode, 2)
            self.assertEqual(denied.stdout, '')
            self.assertIn('source history read failed', denied.stderr)
        receipts = cli(*read, token=owned['token'])
        self.assertEqual(receipts.returncode, 0, receipts.stderr)
        self.assertEqual(json.loads(receipts.stdout), {'source_id': SOURCE, 'completed': [expected]})
        self.assertEqual(slot.read_bytes(), before)
        self.assertEqual(document._request('GET', '/_count')['count'], 1)
        cfg['expose_sync_status'] = True
        authority = OpenSearchAuthority(backend, Embeddings(), *SCOPE)
        return_app = create_authority_app(authority, OpenSearchAuthorityCredentialAdapter(registry),
                                          document_runtime=OpenSearchDocumentRuntime(backend, *SCOPE, cfg))
        with TestClient(return_app, base_url='http://127.0.0.1:15301', client=('127.0.0.1', 45100)) as client:
            def read_status(token):
                response = client.post('/mcp', headers={'Accept': 'application/json, text/event-stream',
                    'Authorization': f'Bearer {token}'}, json={'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                    'params': {'name': 'source_sync_status', 'arguments': {'source_id': SOURCE}}})
                self.assertEqual(response.status_code, 200)
                return response.json()['result']

            foreign = registry.provision('status-other', 'fixture', ACTOR.workspace, role='read-write')
            self.assertTrue(read_status(foreign['token'])['isError'])
            self.assertEqual(read_status(owned['token'])['structuredContent'],
                             {'source_id': SOURCE, 'confirmed_target_commit': target})
        self.assertEqual(slot.read_bytes(), before)
        self.assertEqual(document._request('GET', '/_count')['count'], 1)
        (self.repo / 'cli.txt').unlink()
        next_target = self.snapshot(target)
        cfg['sources'][0]['indexed_commit'] = target
        path.write_text(json.dumps(cfg), encoding='utf-8')
        synced = cli('--sync-authority-source', SOURCE, token=owned['token'])
        self.assertEqual(synced.returncode, 0, synced.stderr)
        self.assertEqual(json.loads(synced.stdout)['target_commit'], next_target)
        self.assertEqual(json.loads(synced.stdout)['deleted'], 1)

    def test_attribution_index_cannot_also_be_a_document_index(self):
        from types import SimpleNamespace

        from adapters.palimpsest_mcp_http import _authority_documents

        self.make_repo()
        config_path = self.repo.parent / 'documents.json'
        config_path.write_text(json.dumps(self.config('fixture-attribution')), encoding='utf-8')
        config_path.chmod(0o600)
        store = SimpleNamespace(backend=SyntheticBackend(), namespace=SCOPE[0], workspace=SCOPE[1])
        with self.assertRaisesRegex(ValueError, 'index collision'):
            _authority_documents(store, str(config_path), None, None, None, None, None,
                                 attribution_index='fixture-attribution')
        self.assertEqual(store.backend.calls, [])

    def test_native_git_rename_withdrawal_update_and_checkpoint_restart(self):
        self.assertEqual(PORT, "19273")
        self.make_repo()
        name = "palimpsest-document-runtime-contract-" + uuid4().hex
        backend = NativeOpenSearchVectorStore("http://127.0.0.1:19273", name + "-authority", 2, auth_mode="none")
        index = copy.copy(backend)
        index.index = name
        root = index._request("GET", "/", root=True)
        self.assertEqual(root["cluster_name"], CLUSTER)
        self.assertEqual(root["version"]["distribution"], "opensearch")
        self.assertTrue(root["cluster_uuid"] and root["cluster_uuid"] != "_na_")

        def assert_missing():
            missing = index._request("GET", "", allow_not_found=True)
            self.assertEqual(missing["status"], 404)
            self.assertEqual(missing["error"]["type"], "index_not_found_exception")
            self.assertEqual(missing["error"]["index"], name)

        assert_missing()

        def clean():
            current_root = index._request("GET", "/", root=True)
            self.assertEqual((current_root["cluster_name"], current_root["cluster_uuid"]),
                             (CLUSTER, root["cluster_uuid"]))
            current = index._request("GET", "", allow_not_found=True)
            if current.get("status") != 404:
                self.assertEqual(set(current), {name})
                self.assertIs(index._request("DELETE", "")["acknowledged"], True)
            assert_missing()

        self.addCleanup(clean)
        runtime = OpenSearchDocumentRuntime(backend, *SCOPE, self.config(name))
        runtime.initialize()
        runtime.verify()
        original = self.repo / "original.txt"
        renamed = self.repo / "renamed.txt"
        original.write_text("Original synthetic cobalt document", encoding="utf-8")
        first = self.snapshot()
        settings_path = '/_settings'
        self.assertIs(index._request('PUT', settings_path, {
            'index': {'translog': {'durability': 'async'}},
        })['acknowledged'], True)
        settings = index._request('GET', '')[name]['settings']['index']
        self.assertEqual(settings['translog']['durability'], 'async')
        with self.assertRaisesRegex(ValueError, 'requires request translog durability'):
            runtime.sync_source(ACTOR, SOURCE, checkpoint_history=True)
        self.assertEqual(list(self.sync_state.glob('*.json')), [])
        self.assertEqual(index._request('GET', '/_count')['count'], 0)
        self.assertIs(index._request('PUT', settings_path, {
            'index': {'translog': {'durability': 'request'}},
        })['acknowledged'], True)
        confirmed = runtime.sync_source(ACTOR, SOURCE, checkpoint_history=True)
        self.assertEqual((confirmed['target_commit'], confirmed['created']), (first, 1))
        self.assertEqual([receipt.target for receipt in runtime.read_sync_history(ACTOR, SOURCE)], [first])
        handle = runtime.resolve_source(ACTOR, SOURCE)
        original_id = runtime.read_documents(ACTOR, handle)["documents"][0]["document_id"]
        original.rename(renamed)
        second = self.snapshot(first)
        result = OpenSearchDocumentRuntime(backend, *SCOPE, self.config(name, indexed_commit=first)).sync_source(
            ACTOR, SOURCE, checkpoint_history=True)
        self.assertEqual((result["created"], result["deleted"], result["target_commit"]), (1, 1, second))
        with self.assertRaises(LookupError):
            runtime.read_document(ACTOR, handle, original_id)
        self.assertEqual([doc["title"] for doc in runtime.read_documents(ACTOR, handle)["documents"]], [renamed.name])
        runtime = OpenSearchDocumentRuntime(backend, *SCOPE, self.config(name, indexed_commit=second))
        runtime.verify()
        renamed.write_text("Updated synthetic amber document", encoding="utf-8")
        third = self.snapshot(second)
        self.assertEqual(runtime.sync_source(ACTOR, SOURCE, checkpoint_history=True)["updated"], 1)
        handle = runtime.resolve_source(ACTOR, SOURCE)
        ident = runtime.read_documents(ACTOR, handle)["documents"][0]["document_id"]
        self.assertEqual(runtime.read_document(ACTOR, handle, ident)["content"], "Updated synthetic amber document")
        renamed.unlink()
        self.snapshot(third)
        maintainer = OpenSearchDocumentRuntime(backend, *SCOPE, self.config(name, indexed_commit=third))
        self.assertEqual(maintainer.sync_source(ACTOR, SOURCE, checkpoint_history=True)["deleted"], 1)
        self.assertEqual(runtime.read_documents(ACTOR, handle)["documents"], [])
        with self.assertRaises(LookupError):
            runtime.read_document(ACTOR, handle, ident)
        self.assertEqual(index._request("GET", f"/_doc/{ident}")["_source"]["state"], "withdrawn")


def _run_synthetic_sync_worker(config_path, remote_path, mode):
    config = json.loads(Path(config_path).read_text())
    remote = Path(remote_path)

    class WorkerBackend(SyntheticBackend):
        def _request(self, method, path, body=None, **kwargs):
            result = super()._request(method, path, body, **kwargs)
            if method == "PUT" and path.startswith(("/_doc/", "/_create/")):
                remote.write_text(json.dumps(vars(self.indexes[self.index])))
                if mode in {"crash", "history-crash"}:
                    os._exit(91)  # After server-side CAS, before client acknowledgment/readback.
            return result

    backend = WorkerBackend()
    fixture = Backend()
    vars(fixture).update(json.loads(remote.read_text()))
    backend.indexes[fixture.index] = fixture
    runtime = OpenSearchDocumentRuntime(backend, *SCOPE, config)
    print(json.dumps(runtime.sync_source(ACTOR, SOURCE, checkpoint_history=mode.startswith("history-"))))


if __name__ == "__main__":
    _run_synthetic_sync_worker(*sys.argv[1:])
