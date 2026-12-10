"""Shared SQLite/authority evidence for genuine conflict resolution.

SQLite records a reviewed decision and then withholds the losing claim from
recall. A recording-only ledger is not resolution, so these tests require the
same observable outcome on both backends: the winner stays recallable, the
alternative is suppressed, and an exact replay returns the original decision.
"""
import os
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from palimpsest.authority_client import AuthorityClient, AuthorityClientError
from palimpsest.identity import Identity
from palimpsest.native_search_backends import NativeOpenSearchVectorStore
from palimpsest.opensearch_authority import OpenSearchAuthority
from palimpsest.opensearch_conflict_resolution import OpenSearchConflictResolution
from palimpsest.service import Service
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified
from tests.test_opensearch_authority import Embeddings, OpenSearchFixture

LEFT = 'Cedar Observatory dome height is 12 metres'
RIGHT = 'Cedar Observatory dome height is 15 metres'
QUERY = 'Cedar Observatory dome height'
VALID = '2026-01-01T00:00:00Z'
POINT = '2026-06-01T00:00:00Z'
INTERVAL = ('2026-01-01T00:00:00Z', '2026-07-01T00:00:00Z')
REASON = 'Fixture survey is authoritative'
CITATIONS = ['doc:fixture-survey']


def decision(**overrides):
    values = dict(winner='winner', authority='survey-of-record', confirmed=True,
                  reason=REASON, citations=list(CITATIONS), request_id='resolve-fixture-1')
    values.update(overrides)
    return values


class ConflictResolutionContract:
    """Backend adapters below expose claims as ``winner``/``alternative``."""

    def recall(self, **selectors) -> list[str]:
        raise NotImplementedError

    def explain(self) -> dict:
        raise NotImplementedError

    def reference_evidence(self):
        """SQLite's own reviewed evidence tokens, keyed by SQLite claim ID."""
        explanation = self.service.dispatch(
            'conflict_explain', {'left': self.claims['winner'],
                                 'right': self.claims['alternative']},
            principal=self.principal)
        return {ident: row['evidence_hash']
                for ident, row in explanation['source_evidence'].items()}

    def invalid_requests(self):
        pairs = ((self.claims, self.reference_evidence()),
                 (self.native_claims, self.evidence()))
        cases = []
        for claims, hashes in pairs:
            ids = [claims['winner'], claims['alternative']]
            cases.extend([
                (claims, dict(winner=ids[0], source_hashes={**hashes, ids[0]: '0' * 64})),
                (claims, dict(winner=ids[0], source_hashes=hashes, confirmed=False)),
                (claims, dict(winner=ids[0], source_hashes=hashes, citations=[])),
                (claims, dict(winner='missing', source_hashes=hashes)),
                (claims, dict(winner=ids[0], source_hashes={ids[0]: hashes[ids[0]],
                                                           ids[1]: hashes[ids[0]]})),
            ])
        return cases

    def resolve(self, **overrides) -> dict:
        raise NotImplementedError

    def refuse(self, claims, overrides):
        raise NotImplementedError

    def inspect(self, claim: str) -> dict:
        raise NotImplementedError

    def evidence(self) -> dict:
        """Native reviewed evidence tokens, keyed by native claim ID."""
        explanation = self.explain()['source_evidence']
        return {ident: explanation[ident]['evidence_hash']
                for ident in self.native_claims.values()}

    def assert_two_claims(self):
        self.assertEqual(sorted(self.recall()), ['alternative', 'winner'])

    def assert_resolved_recall(self):
        self.assertEqual(self.recall(), ['winner'])
        self.assertEqual(self.recall(as_of=POINT), ['winner'])
        self.assertEqual(self.recall(overlap_start=INTERVAL[0], overlap_end=INTERVAL[1]),
                         ['winner'])

    def assert_decision(self, result, *, winner, alternatives):
        self.assertEqual(result['status'], 'resolved')
        self.assertEqual(result['winner'], winner)
        self.assertEqual(result['alternatives'], alternatives)
        self.assertEqual((result['authority'], result['reason'], result['citations']),
                         ('survey-of-record', REASON, CITATIONS))
        self.assertIs(result['automatic_selection'], False)
        self.assertTrue(result['conflict_group'])
        self.assertTrue(result['event_id'])

    def assert_review_state(self):
        explanation = self.explain()
        self.assertEqual((explanation['status'], explanation['decision']), ('resolved', 'resolved'))
        self.assertEqual(explanation['recommended_action'], 'use_resolved_winner')
        self.assertIs(explanation['automatic_selection'], False)
        self.assertEqual(self.inspect('alternative')['conflict_status'], 'resolved_alternative')
        self.assertEqual(self.inspect('winner')['conflict_status'], 'resolved_winner')

    def test_resolution_suppresses_the_alternative_in_current_point_and_interval_recall(self):
        self.assert_two_claims()
        result = self.resolve(**decision(), source_hashes=self.evidence())
        self.assert_decision(result, winner=self.claims['winner'],
                             alternatives=[self.claims['winner'], self.claims['alternative']])
        self.assert_resolved_recall()
        self.assert_review_state()

    def test_resolution_decision_replays_idempotently(self):
        hashes = self.evidence()
        first = self.resolve(**decision(), source_hashes=hashes)
        second = self.resolve(**decision(), source_hashes=hashes)
        self.assertEqual(second['event_id'], first['event_id'])
        self.assertEqual(second['conflict_group'], first['conflict_group'])
        self.assert_resolved_recall()

    def test_resolution_refuses_stale_evidence_and_ineligible_requests(self):
        for claims, overrides in self.invalid_requests():
            with self.subTest(case=sorted(overrides), backend='native' if claims is self.native_claims else 'sqlite'):
                with self.assertRaises(ValueError):
                    self.refuse(claims, overrides)
        self.assert_two_claims()
        self.assertEqual(self.explain()['status'], 'unresolved')


class FixtureConflictResolutionTests(ConflictResolutionContract, unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.local = Store(Path(directory.name) / 'memory.db', namespace='vm', workspace='default',
                           freshness_policy={'version': 'disabled-test', 'rules': []})
        self.service = Service(self.local, require_principal=True)
        self.principal = Identity('agent', 'deployment', 'default')
        self.authority = OpenSearchAuthority(OpenSearchFixture(), Embeddings(), 'vm', 'default',
                                             conflict_resolution=True)
        self.authority.initialize()
        left = remember_verified(self.local, LEFT, 'survey-a', category='fact', t_valid=VALID)
        right = remember_verified(self.local, RIGHT, 'survey-b', category='fact', t_valid=VALID)
        self.claims = {'winner': left['id'], 'alternative': right['id']}
        native_left = self.authority.remember(LEFT, 'survey-a', 'fact', t_valid=VALID)
        native_right = self.authority.remember(RIGHT, 'survey-b', 'fact', t_valid=VALID)
        self.native_claims = {'winner': native_left['id'], 'alternative': native_right['id']}
        self.native = OpenSearchConflictResolution(self.authority)

    def recall(self, **selectors):
        sqlite = self.service.dispatch('search_hybrid', {'query': QUERY, **selectors},
                                       principal=self.principal)['results']
        candidate = self.authority.search(QUERY, **selectors)
        local = sorted(claim for claim, ident in self.claims.items()
                       if any(row['id'] == ident for row in sqlite))
        remote = sorted(claim for claim, ident in self.native_claims.items()
                        if any(row['id'] == ident for row in candidate))
        self.assertEqual(remote, local)
        return local

    def explain(self):
        sqlite = self.service.dispatch('conflict_explain',
                                       {'left': self.claims['winner'],
                                        'right': self.claims['alternative']},
                                       principal=self.principal)
        native = self.native.explain(self.native_claims['winner'],
                                     self.native_claims['alternative'])
        for field in ('status', 'decision', 'recommended_action', 'automatic_selection'):
            self.assertEqual(native[field], sqlite[field], field)
        return {**{field: sqlite[field] for field in
                   ('status', 'decision', 'recommended_action', 'automatic_selection')},
                'source_evidence': native['source_evidence']}

    def resolve(self, **arguments):
        native_arguments = dict(arguments,
                                left=self.native_claims['winner'],
                                right=self.native_claims['alternative'],
                                winner=self.native_claims[arguments['winner']])
        sqlite = self.service.dispatch(
            'conflict_resolve',
            dict(arguments, left=self.claims['winner'], right=self.claims['alternative'],
                 winner=self.claims[arguments['winner']],
                 source_hashes=self.reference_evidence()),
            principal=self.principal)
        native = self.native.resolve(actor='agent:deployment', **native_arguments)
        for field in ('status', 'authority', 'reason', 'citations', 'automatic_selection'):
            self.assertEqual(native[field], sqlite[field], field)
        self.assertEqual([claim for claim in ('winner', 'alternative')
                          if self.native_claims[claim] in native['alternatives']],
                         ['winner', 'alternative'])
        self.assert_decision(native, winner=self.native_claims['winner'],
                             alternatives=[self.native_claims['winner'],
                                           self.native_claims['alternative']])
        return sqlite

    def refuse(self, claims, overrides):
        values = dict(left=claims['winner'], right=claims['alternative'],
                      authority='survey-of-record', reason=REASON, citations=list(CITATIONS),
                      request_id='refused-fixture-1', confirmed=True)
        values.update(overrides)
        if claims is self.claims:
            self.service.dispatch('conflict_resolve', values, principal=self.principal)
        else:
            self.native.resolve(actor='agent:deployment', **values)

    def inspect(self, claim):
        sqlite = self.service.dispatch('inspect', {'id': self.claims[claim]},
                                       principal=self.principal)
        native = self.authority.inspect(self.native_claims[claim])
        self.assertEqual(native.get('conflict_status'), sqlite.get('conflict_status'))
        return sqlite


_PORT = os.environ.get('PALIMPSEST_TEST_OPENSEARCH_PORT')


def live_index(case):
    if not _PORT or not _PORT.isascii() or not _PORT.isdecimal() or not 1 <= int(_PORT) <= 65535:
        case.fail('PALIMPSEST_TEST_OPENSEARCH_PORT must be a TCP port')
    name = 'palimpsest-conflict-' + uuid.uuid4().hex
    backend = NativeOpenSearchVectorStore(f'http://127.0.0.1:{int(_PORT)}', name, 2, auth_mode='none')
    root = backend._request('GET', '/', root=True)
    case.assertEqual(root['cluster_name'], 'palimpsest-authority-contract-test')
    case.assertEqual(root['name'], 'disposable-contract-node')
    template = '/_index_template/' + name
    case.addCleanup(backend._request, 'DELETE', template, root=True, allow_not_found=True)
    case.assertTrue(backend._request('PUT', template, {
        'index_patterns': [name], 'template': {'settings': {'number_of_replicas': 0}},
    }, root=True)['acknowledged'])
    case.addCleanup(backend._request, 'DELETE', '', allow_not_found=True)
    return backend


class ConflictToolContractTests(unittest.TestCase):
    """Both surfaces must advertise the same conflict input contracts."""

    def test_conflict_and_normalize_tools_publish_the_sqlite_input_contract(self):
        import asyncio

        from adapters.palimpsest_mcp import mcp as public_mcp
        from scripts.backend_parity_inventory import _collect_authority_tools

        public = {tool.name: tool.inputSchema for tool in asyncio.run(public_mcp.list_tools())}
        authority = {tool.name: tool.inputSchema for tool in _collect_authority_tools(opt_in=True)}
        for name in ('memory_conflict_explain', 'memory_conflict_review',
                     'memory_conflict_history', 'memory_conflict_resolve',
                     'memory_temporal_normalize'):
            with self.subTest(tool=name):
                self.assertIn(name, public)
                self.assertEqual(authority.get(name), public[name])


@unittest.skipUnless(_PORT, 'requires a verified disposable loopback OpenSearch node')
class LiveConflictResolutionTests(ConflictResolutionContract, unittest.TestCase):
    def setUp(self):
        self.authority = OpenSearchAuthority(live_index(self), Embeddings(),
                                             'conflict-test', 'synthetic', conflict_resolution=True)
        self.authority.initialize()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.local = Store(Path(directory.name) / 'memory.db', namespace='conflict-test',
                           workspace='synthetic',
                           freshness_policy={'version': 'disabled-test', 'rules': []})
        self.service = Service(self.local, require_principal=True)
        self.principal = Identity('agent', 'deployment', 'synthetic')
        left = remember_verified(self.local, LEFT, 'survey-a', category='fact', t_valid=VALID)
        right = remember_verified(self.local, RIGHT, 'survey-b', category='fact', t_valid=VALID)
        self.claims = {'winner': left['id'], 'alternative': right['id']}
        with self.no_sqlite():
            native_left = self.authority.remember(LEFT, 'survey-a', 'fact', t_valid=VALID)
            native_right = self.authority.remember(RIGHT, 'survey-b', 'fact', t_valid=VALID)
        self.native_claims = {'winner': native_left['id'], 'alternative': native_right['id']}
        self.native = OpenSearchConflictResolution(self.authority)

    @staticmethod
    def no_sqlite():
        return patch('sqlite3.connect', side_effect=AssertionError('SQLite fallback forbidden'))

    def recall(self, **selectors):
        sqlite = self.service.dispatch('search_hybrid', {'query': QUERY, **selectors},
                                       principal=self.principal)['results']
        with self.no_sqlite():
            candidate = self.authority.search(QUERY, **selectors)
        local = sorted(claim for claim, ident in self.claims.items()
                       if any(row['id'] == ident for row in sqlite))
        remote = sorted(claim for claim, ident in self.native_claims.items()
                        if any(row['id'] == ident for row in candidate))
        self.assertEqual(remote, local)
        return local

    def explain(self):
        with self.no_sqlite():
            native = self.native.explain(self.native_claims['winner'],
                                         self.native_claims['alternative'])
        sqlite = self.service.dispatch('conflict_explain',
                                       {'left': self.claims['winner'],
                                        'right': self.claims['alternative']},
                                       principal=self.principal)
        for field in ('status', 'decision', 'recommended_action', 'automatic_selection'):
            self.assertEqual(native[field], sqlite[field], field)
        return {**{field: sqlite[field] for field in
                   ('status', 'decision', 'recommended_action', 'automatic_selection')},
                'source_evidence': native['source_evidence']}

    def resolve(self, **arguments):
        native_arguments = dict(arguments,
                                left=self.native_claims['winner'],
                                right=self.native_claims['alternative'],
                                winner=self.native_claims[arguments['winner']])
        with self.no_sqlite():
            native = self.native.resolve(actor='agent:deployment', **native_arguments)
        sqlite = self.service.dispatch(
            'conflict_resolve',
            dict(arguments, left=self.claims['winner'], right=self.claims['alternative'],
                 winner=self.claims[arguments['winner']],
                 source_hashes=self.reference_evidence()),
            principal=self.principal)
        for field in ('status', 'authority', 'reason', 'citations', 'automatic_selection'):
            self.assertEqual(native[field], sqlite[field], field)
        self.assert_decision(native, winner=self.native_claims['winner'],
                             alternatives=[self.native_claims['winner'],
                                           self.native_claims['alternative']])
        return sqlite

    def inspect(self, claim):
        with self.no_sqlite():
            native = self.authority.inspect(self.native_claims[claim])
        sqlite = self.service.dispatch('inspect', {'id': self.claims[claim]},
                                       principal=self.principal)
        self.assertEqual(native.get('conflict_status'), sqlite.get('conflict_status'))
        return sqlite

    def refuse(self, claims, overrides):
        values = dict(left=claims['winner'], right=claims['alternative'],
                      authority='survey-of-record', reason=REASON, citations=list(CITATIONS),
                      request_id='refused-live-1', confirmed=True)
        values.update(overrides)
        if claims is self.claims:
            self.service.dispatch('conflict_resolve', values, principal=self.principal)
        else:
            with self.no_sqlite():
                self.native.resolve(actor='agent:deployment', **values)

    def test_authenticated_resolution_requires_the_write_role_and_changes_recall(self):
        import uvicorn

        from adapters.opensearch_authority_mcp import AuthorityCredentials, create_authority_app
        from tests.test_authority_client import native_authority_listener

        reader, writer = 'r' * 32, 'w' * 32
        app = create_authority_app(self.authority, AuthorityCredentials(reader, writer, 'synthetic'))
        hashes = self.evidence()
        arguments = dict(winner=self.native_claims['winner'], authority='survey-of-record',
                         confirmed=True, reason=REASON, citations=CITATIONS,
                         source_hashes=hashes, request_id='authenticated-resolve-1')
        with native_authority_listener(app, uvicorn) as url:
            read_only = AuthorityClient(url, 'conflict-test', 'synthetic', reader)
            write = AuthorityClient(url, 'conflict-test', 'synthetic', reader, writer)
            with self.assertRaises(AuthorityClientError):
                read_only.resolve_conflict(self.native_claims['winner'],
                                           self.native_claims['alternative'], **arguments)
            result = write.resolve_conflict(self.native_claims['winner'],
                                            self.native_claims['alternative'], **arguments)
        self.assertEqual(result['status'], 'resolved')
        self.assertEqual(result['winner'], self.native_claims['winner'])
        with self.no_sqlite():
            rows = self.authority.search(QUERY)
        self.assertEqual([row['id'] for row in rows], [self.native_claims['winner']])
