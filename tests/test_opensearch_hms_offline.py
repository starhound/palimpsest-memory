"""Offline typed BSC policy tests with synthetic authority candidates."""
import hashlib
import io
import json
import tempfile
import unittest
from email.message import Message
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.response import addinfourl

from palimpsest import holographic
from palimpsest.bsc_association import VERSION, _atom
from palimpsest.bsc_sequence import VERSION as SEQUENCE_VERSION
from palimpsest.bsc_sequence import encode, parse
from palimpsest.native_search_backends import NativeOpenSearchVectorStore
from palimpsest.opensearch_authority import OpenSearchAuthority
from palimpsest.opensearch_hms import OpenSearchBSC, _PROJECTION_ABSENT
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified
from tests.test_opensearch_authority import Embeddings, OpenSearchFixture


def http_response(status, body):
    raw = io.BytesIO(body if isinstance(body, bytes) else json.dumps(body).encode())
    if status >= 400:
        return HTTPError('http://127.0.0.1', status, 'fixture', Message(), raw)
    return addinfourl(raw, Message(), 'http://127.0.0.1', status)


class LiteralRecallPolicyTests(unittest.TestCase):
    def test_literal_roles_reach_candidate_selection_without_query_preparation(self):
        backend = OpenSearchFixture()
        provider = Embeddings()
        authority = OpenSearchAuthority(backend, provider, 'fixture', 'synthetic')
        authority.initialize()
        role = 'Can you tell me what Quince'
        fact = authority.remember(role + ' | step:2 | Launch', 'fixture')
        bsc = OpenSearchBSC(authority)
        with patch.object(bsc, '_typed', return_value=None) as typed, \
                patch.object(provider, 'embed', wraps=provider.embed) as embed:
            for query, recall in ((role + ' step:2', lambda: bsc.recall_association(role, 'step:2')),
                                  (role + ' step', lambda: bsc.recall_sequence(role))):
                with self.subTest(query=query):
                    embed.reset_mock()
                    typed.reset_mock()
                    recall()
                    embed.assert_called_once_with([query])
                    typed.assert_called_once()
                    self.assertEqual(typed.call_args.args[0]['id'], fact['id'])

    def test_invalid_values_are_rejected_before_typed_lookup(self):
        contents = [f"Cedar | owner | {value}" for value in ("!", "X" * 257, "Mira")]
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
            store = Store(Path(directory) / "memory.db")
            for content in contents:
                remember_verified(store, content, "fixture")
            sqlite = store.bsc_association_recall("Cedar", "owner")

        scope = {"namespace": "fixture", "workspace": "synthetic"}
        rows = [dict(scope, id=str(i), revision=1, content=content)
                for i, content in enumerate(contents)]
        authority = SimpleNamespace(
            **scope, backend=SimpleNamespace(index="offline-fixture"),
            _search_literal_candidates=Mock(return_value=rows),
            inspect=Mock(side_effect={row["id"]: row for row in rows}.__getitem__),
        )
        bsc = OpenSearchBSC(authority)
        key = holographic.bind(_atom("subject", "Cedar"), _atom("relation", "owner"))

        def typed(source):
            value = _atom("value", source["content"].split(" | ")[2])
            return dict(kind="association", bsc_version=VERSION, source_sha256="fixture"), holographic.bind(key, value), value

        # Even consistent vectors cannot make an invalid literal eligible.
        bsc._typed = Mock(side_effect=typed)
        native = bsc.recall_association("Cedar", "owner")
        self.assertEqual([r["value"] for r in sqlite["results"]], ["Mira"])
        self.assertEqual([r["value"] for r in native["results"]], ["Mira"])
        self.assertEqual(native["observed_result_count"], 1)
        self.assertEqual(native["value_ambiguity"], "not_observed")
        authority._search_literal_candidates.assert_called_once_with("Cedar owner", 64, prefetch=False)
        bsc._typed.assert_called_once_with(rows[-1])
        authority.inspect.assert_called_once_with(rows[-1]["id"])
        self.assertEqual(native["version"], sqlite["version"])
        self.assertEqual(sqlite["candidate_limit"], 64)
        self.assertEqual(native["candidate_limit"], sqlite["candidate_limit"])

    def test_function_word_only_literal_roles_match_sqlite_reference(self):
        # SQLite treats structured role values as literal data and switches to a
        # literal lookup when the pair carries no ordinary query signal. The
        # native literal control must not let ordinary preparation drop it.
        subject, relation, content = "the", "of", "the | of | Mira"
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
            store = Store(Path(directory) / "memory.db")
            remember_verified(store, content, "fixture")
            sqlite = store.bsc_association_recall(subject, relation)
        self.assertEqual(sqlite["retrieval_status"], "supported")
        self.assertEqual([row["value"] for row in sqlite["results"]], ["Mira"])
        self.assertEqual(sqlite["results"][0]["query_support_version"], "bsc-literal-support-v1")

        backend = OpenSearchFixture()
        authority = OpenSearchAuthority(backend, Embeddings(), "fixture", "synthetic")
        authority.initialize()
        fact = authority.remember(content, "fixture")
        bsc = OpenSearchBSC(authority)
        with patch.object(bsc, "_typed", return_value=_PROJECTION_ABSENT) as typed:
            native = bsc.recall_association(subject, relation)
        self.assertEqual(native["retrieval_status"], sqlite["retrieval_status"])
        self.assertEqual([row["value"] for row in native["results"]], ["Mira"])
        self.assertEqual(native["results"][0]["id"], fact["id"])
        self.assertEqual(native["abstention_reason"], None)
        self.assertEqual(native["candidate_limit"], sqlite["candidate_limit"])
        typed.assert_called_once()
        selected = typed.call_args.args[0]
        self.assertEqual((selected["namespace"], selected["workspace"], selected["id"],
                          selected["revision"], selected["content"]),
                         ("fixture", "synthetic", fact["id"], 1, content))

    def test_sequence_packet_reports_version_and_actual_candidate_limit(self):
        contents = [f"Cedar | step:{position} | {value}" for position, value in (
            (1, "start"), (3, "check"), (5, "finish"), (5, "pause"),
        )]
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
            store = Store(Path(directory) / "memory.db")
            for content in contents:
                remember_verified(store, content, "fixture")
            sqlite = store.bsc_sequence_recall("Cedar", limit=1, from_position=3)

        scope = {"namespace": "fixture", "workspace": "synthetic"}
        rows = [dict(scope, id=str(i), revision=1, content=content)
                for i, content in enumerate(contents)]
        authority = SimpleNamespace(
            **scope, backend=SimpleNamespace(index="offline-fixture"),
            _search_literal_candidates=Mock(return_value=rows),
            inspect=Mock(side_effect={row["id"]: row for row in rows}.__getitem__),
        )
        bsc = OpenSearchBSC(authority)

        def typed(source):
            parsed = parse(source["content"])
            assert parsed is not None
            binding, value = encode(*parsed)
            return dict(kind="sequence", bsc_version=SEQUENCE_VERSION, source_sha256="fixture"), binding, value

        bsc._typed = Mock(side_effect=typed)
        native = bsc.recall_sequence("Cedar", limit=1, from_position=3)
        for field in ("observed_positions", "missing_interior_positions", "ambiguous_positions",
                      "observed_result_count", "omitted_result_count", "exhaustive"):
            self.assertEqual(native[field], sqlite[field], field)
        self.assertEqual([r["value"] for r in native["results"]], ["check"])
        authority._search_literal_candidates.assert_called_once_with("Cedar step", 64, prefetch=False)
        self.assertEqual([call.args[0] for call in bsc._typed.call_args_list], rows[1:])
        self.assertEqual([call.args[0] for call in authority.inspect.call_args_list], ["1", "2", "3"])
        self.assertEqual(native["version"], sqlite["version"])
        self.assertEqual(sqlite["candidate_limit"], 64)
        self.assertEqual(native["candidate_limit"], sqlite["candidate_limit"])


class ProjectionHTTPTests(unittest.TestCase):
    def setUp(self):
        opener = patch('palimpsest.native_search_backends.urlopen')
        self.transport = opener.start()
        self.addCleanup(opener.stop)
        scope = {'namespace': 'fixture', 'workspace': 'synthetic'}
        backend = NativeOpenSearchVectorStore('http://127.0.0.1', 'offline-fixture', 2)
        self.authority = SimpleNamespace(**scope, scope=scope, backend=backend,
                                         _search_literal_candidates=Mock(), inspect=Mock())
        self.bsc = OpenSearchBSC(self.authority)
        self.mapping = {self.bsc.index: {'aliases': {}, 'mappings': self.bsc._mapping()['mappings']}}
        self.doc_miss = {'_index': self.bsc.index, '_id': self.bsc._key('current', 2), 'found': False}
        self.index_error = {'type': 'index_not_found_exception', 'index': self.bsc.index}

    def respond(self, *responses):
        self.transport.reset_mock()
        self.authority.inspect.reset_mock()
        self.transport.side_effect = [http_response(*response) for response in responses]

    def recalls(self):
        for kind, args, content in (
            ('association', ('Cedar', 'owner'), 'Cedar | owner | Mira'),
            ('sequence', ('Cedar',), 'Cedar | step:2 | Mira'),
        ):
            row = dict(self.authority.scope, id='current', revision=2, content=content)
            self.authority._search_literal_candidates.return_value = [row]
            self.authority.inspect.return_value = row
            recall = getattr(self.bsc, f'recall_{kind}')
            yield kind, partial(recall, *args)

    def assert_read_only(self, *paths):
        self.assertEqual([(call.args[0].get_method(), call.args[0].selector)
                          for call in self.transport.call_args_list],
                         [('GET', '/' + self.bsc.index + path) for path in paths])

    def test_only_real_scoped_vendor_404s_derive(self):
        vendor_error = dict(self.index_error, reason=f'no such index [{self.bsc.index}]',
                            index_uuid='_na_', **{'resource.type': 'index_or_alias', 'resource.id': self.bsc.index})
        for kind, recall in self.recalls():
            for responses in (
                ((404, {'status': 404, 'error': self.index_error}),),
                ((404, {'status': 404, 'error': dict(vendor_error, root_cause=[vendor_error])}),),
                ((200, self.mapping), (404, self.doc_miss)),
            ):
                with self.subTest(kind=kind, responses=responses):
                    self.respond(*responses)
                    self.assertEqual([row['value'] for row in recall()['results']], ['Mira'])
                    self.authority.inspect.assert_called_once_with('current')
                    self.assert_read_only(*(['', '/_doc/' + self.doc_miss['_id']] if len(responses) == 2 else ['']))

    def test_mapping_miss_refuses_conflicting_status_and_identity(self):
        exact = {'status': 404, 'error': self.index_error}
        for kind, recall in self.recalls():
            for case, status, body in (
                ('success-with-miss-body', 200, exact),
                ('404-with-success-body', 404, self.mapping),
                ('body-status', 404, dict(exact, status=403)),
                ('body-status-type', 404, dict(exact, status=404.0)),
                ('outer-identity', 404, dict(exact, _index='foreign')),
                ('unscoped', 404, dict(exact, error={'type': self.index_error['type']})),
                ('error-index', 404, dict(exact, error=dict(self.index_error, index='foreign'))),
                ('error-resource', 404, dict(exact, error=dict(self.index_error, **{'resource.id': 'foreign'}))),
                ('error-resource-type', 404, dict(exact, error=dict(self.index_error, **{'resource.type': 'document'}))),
                ('root-index', 404, dict(exact, error=dict(self.index_error, root_cause=[
                    self.index_error, dict(self.index_error, index='foreign')]))),
                ('root-resource', 404, dict(exact, error=dict(self.index_error, root_cause=[
                    dict(self.index_error, **{'resource.id': 'foreign'})]))),
                ('root-type', 404, dict(exact, error=dict(self.index_error, root_cause=[
                    dict(self.index_error, type='security_exception')]))),
                ('root-unscoped', 404, dict(exact, error=dict(self.index_error, root_cause=[
                    {'type': self.index_error['type']}]))),
                ('root-reason-type', 404, dict(exact, error=dict(self.index_error, root_cause=[
                    dict(self.index_error, reason=[])]))),
                ('outer-reason-type', 404, dict(exact, error=dict(self.index_error, reason={}))),
                ('root-shape', 404, dict(exact, error=dict(self.index_error, root_cause=self.index_error))),
                ('duplicate-index', 404, ('{"status":404,"error":{"type":"index_not_found_exception",'
                                          f'"index":"foreign","index":"{self.bsc.index}"}}}}').encode()),
            ):
                with self.subTest(kind=kind, case=case):
                    self.respond((status, body))
                    with (patch('palimpsest.opensearch_hms.association_atom') as atom,
                          patch('palimpsest.opensearch_hms.encode_sequence') as encode_binding,
                          self.assertRaises(ValueError)):
                        recall()
                    atom.assert_not_called()
                    encode_binding.assert_not_called()
                    self.authority.inspect.assert_not_called()
                    self.assert_read_only('')

    def test_document_miss_refuses_conflicting_status_and_identity(self):
        for kind, recall in self.recalls():
            for status, body in (
                (200, self.doc_miss),
                (404, dict(self.doc_miss, _index='foreign')),
                (404, dict(self.doc_miss, _id='foreign')),
                (404, dict(self.doc_miss, status=404)),
                (404, {'status': 404, 'error': self.index_error}),
            ):
                with self.subTest(kind=kind, status=status, body=body):
                    self.respond((200, self.mapping), (status, body))
                    with (patch('palimpsest.opensearch_hms.association_atom') as atom,
                          patch('palimpsest.opensearch_hms.encode_sequence') as encode_binding):
                        packet = recall()
                    self.assertEqual(packet['results'], [])
                    self.assertEqual(packet['retrieval_status'], 'insufficient_evidence')
                    atom.assert_not_called()
                    encode_binding.assert_not_called()
                    self.authority.inspect.assert_not_called()
                    self.assert_read_only('', '/_doc/' + self.doc_miss['_id'])

    def test_native_response_status_is_opt_in(self):
        request = self.bsc.backend._request
        for status, body, options in (
            (200, {'status': 404}, {}),
            (200, b'', {}),
            (404, self.doc_miss, {'allow_not_found': True}),
            (400, {'error': {'type': 'resource_already_exists_exception'}}, {'allow_already_exists': True}),
        ):
            with self.subTest(status=status, body=body):
                expected = None if body == b'' else body
                self.respond((status, body), (status, body))
                self.assertEqual(request('GET', '', **options), expected)
                result = request('GET', '', with_status=True, **options)
                self.assertEqual((result.status, result.body), (status, expected))


class ProjectionAbsenceTests(unittest.TestCase):
    cases = (
        ('association', ('Cedar', 'owner'), 'Cedar | owner | Mira', VERSION),
        ('sequence', ('Cedar',), 'Cedar | step:2 | Mira', SEQUENCE_VERSION),
    )

    def fixture(self, kind, args, content):
        scope = {'namespace': 'fixture', 'workspace': 'synthetic'}
        source = dict(scope, id='current', revision=2, content=content)
        request = Mock()
        authority = SimpleNamespace(
            **scope, scope=scope, backend=SimpleNamespace(index='offline-fixture', _request=request),
            _search_literal_candidates=Mock(return_value=[source]), inspect=Mock(return_value=source),
        )
        bsc = OpenSearchBSC(authority)
        key = bsc._key(source['id'], source['revision'])
        mapping = {bsc.index: {'aliases': {}, 'mappings': bsc._mapping()['mappings']}}
        missing = {'_index': bsc.index, '_id': key, 'found': False}
        return source, authority, request, bsc, mapping, missing, getattr(bsc, f'recall_{kind}')

    def test_invalid_projection_responses_never_fall_back(self):
        for kind, args, content, version in self.cases:
            source, authority, request, bsc, mapping, missing, recall = self.fixture(kind, args, content)
            # Checksummed, but not the vectors for this literal.
            vector = bsc._bytes(0)
            payload = dict(authority.scope, source_id=source['id'], source_revision=source['revision'],
                           source_sha256=hashlib.sha256(content.encode()).hexdigest(), kind=kind,
                           bsc_version=version, binding=vector, value_vector=vector,
                           payload_sha256=hashlib.sha256((vector + vector).encode()).hexdigest())
            present = dict(missing, found=True, _source=payload)
            misses = {
                'empty': None, 'no_identity': {}, 'not_boolean': dict(missing, found=0),
                'wrong_id': dict(missing, _id='wrong'), 'foreign': dict(missing, _index='foreign'),
                'error': dict(missing, error={'type': 'unavailable'}),
                'status': dict(missing, status=404),
                'unexpected_source': dict(missing, _source=payload),
                'index_lost_after_mapping': {'status': 404, 'error': {'type': 'index_not_found_exception'}},
                'missing_payload': dict(present, _source=None), 'wrong_vectors': present,
            }
            changes = dict(workspace='foreign', source_revision=1, source_sha256='wrong',
                           kind='wrong', bsc_version='wrong', binding='!', value_vector=bsc._bytes(1))
            misses.update({field: dict(present, _source=dict(payload, **{field: bad}))
                           for field, bad in changes.items()})
            for case, bad in misses.items():
                with self.subTest(kind=kind, case=case):
                    request.reset_mock()
                    request.side_effect = [(200, mapping), (200 if case in changes or case in (
                        'missing_payload', 'wrong_vectors') else 404, bad)]
                    packet = recall(*args)
                    self.assertEqual(packet['results'], [])
                    self.assertEqual(packet['retrieval_status'], 'insufficient_evidence')
                    self.assertEqual([c.args for c in request.call_args_list],
                                     [('GET', ''), ('GET', '/_doc/' + missing['_id'])])
            authority.inspect.assert_not_called()

    def test_mapping_and_transport_errors_do_not_fall_back(self):
        for kind, args, content, _ in self.cases:
            _, authority, request, bsc, mapping, _, recall = self.fixture(kind, args, content)
            for responses, error in (
                ([(200, {bsc.index: {'aliases': {}, 'mappings': {}}})], ValueError),
                ([(404, {'status': 404, 'error': {'type': 'index_not_found_exception', 'index': 'foreign'}})],
                 ValueError),
                ([RuntimeError('synthetic transport failure')], RuntimeError),
                ([(200, mapping), RuntimeError('synthetic transport failure')], RuntimeError),
            ):
                with self.subTest(kind=kind, responses=responses):
                    request.reset_mock()
                    request.side_effect = responses
                    with self.assertRaises(error):
                        recall(*args)
                    self.assertEqual(request.call_count, len(responses))
                    self.assertTrue(all(c.args[0] == 'GET' for c in request.call_args_list))
            authority.inspect.assert_not_called()

    def test_missing_projection_still_revalidates_exact_source(self):
        for kind, args, content, _ in self.cases:
            source, authority, request, _, mapping, missing, recall = self.fixture(kind, args, content)
            for current in (
                source, ValueError('memory not available'), dict(source, revision=3),
                dict(source, content=content + ' changed'), dict(source, namespace='foreign'),
                dict(source, workspace='foreign'),
            ):
                with self.subTest(kind=kind, current=current):
                    request.side_effect = [(200, mapping), (404, missing)]
                    authority.inspect.reset_mock()
                    authority.inspect.side_effect = [current]
                    packet = recall(*args, prefetch=True)
                    self.assertEqual([r['value'] for r in packet['results']], ['Mira'] if current is source else [])
                    authority.inspect.assert_called_once_with(source['id'])
            self.assertEqual(authority._search_literal_candidates.call_count, 6)
            self.assertTrue(all(c.args == (('Cedar owner' if kind == 'association' else 'Cedar step'), 64)
                                and c.kwargs == {'prefetch': True} for c in authority._search_literal_candidates.call_args_list))
