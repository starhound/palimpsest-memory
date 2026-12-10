"""SQLite/authority parity for the explicit temporal-expression proposal.

The authority accepts only explicit ISO timestamps, so an agent that can ask
SQLite to resolve "yesterday" or "from X to Y" has no equivalent on the native
surface. These tests require the same read-only proposal tool, schema and
output on both shipped MCP surfaces, and prove it performs no index I/O.
"""
import asyncio
import contextlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import uvicorn

from adapters.opensearch_authority_mcp import AuthorityCredentials, create_authority_app
from palimpsest.authority_client import AuthorityClient, AuthorityClientError
from palimpsest.identity import Identity
from palimpsest.opensearch_authority import OpenSearchAuthority
from palimpsest.service import Service
from palimpsest.store import Store
from tests.test_authority_client import native_authority_listener
from tests.test_opensearch_authority import Embeddings, OpenSearchFixture

# One case per grammar branch: explicit instant, caller-zoned range, legacy day
# relative to an explicit reference, inclusive transition rule, unresolved prose.
# Every case pins `now`: an omitted reference echoes the caller's clock, so byte
# equality is only meaningful with an explicit reference.
CASES = (
    {'value': '2026-02-01T00:00:00Z', 'now': '2026-03-05T12:00:00Z'},
    {'value': 'from 2026-01-01 to 2026-02-01', 'timezone': 'UTC', 'now': '2026-03-05T12:00:00Z'},
    {'value': 'yesterday', 'now': '2026-03-05T12:00:00Z'},
    {'value': 'transition at 2026-02-01T00:00:00+02:00', 'now': '2026-03-05T12:00:00Z'},
    {'value': 'quarterly review happened', 'now': '2026-03-05T12:00:00Z'},
)
CLOCK_CASE = '2026-02-01T00:00:00Z'


class TemporalNormalizeParityTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.local = Store(Path(directory.name) / 'memory.db', namespace='normalize',
                           workspace='synthetic')
        self.service = Service(self.local, require_principal=True)
        self.authority = OpenSearchAuthority(OpenSearchFixture(), Embeddings(),
                                             'normalize', 'synthetic')
        self.authority.initialize()
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        app = create_authority_app(self.authority,
                                   AuthorityCredentials('r' * 32, 'w' * 32, 'synthetic'))
        url = stack.enter_context(native_authority_listener(app, uvicorn))
        self.client = AuthorityClient(url, 'normalize', 'synthetic', 'r' * 32)

    def reference(self, **arguments):
        return self.service.dispatch('temporal_normalize', dict(arguments))

    def candidate(self, **arguments):
        with patch('sqlite3.connect', side_effect=AssertionError('SQLite fallback forbidden')):
            return self.client.temporal_normalize(**arguments)

    def test_authority_normalizes_the_supported_grammar_like_sqlite(self):
        for arguments in CASES:
            with self.subTest(arguments=arguments):
                self.assertEqual(self.candidate(**arguments), self.reference(**arguments))

    def test_authority_refuses_invalid_references_and_zones_like_sqlite(self):
        for arguments in ({'value': 'from 2026-01-01 to 2026-02-01', 'timezone': 'Mars/Olympus'},
                          {'value': 'yesterday', 'now': 'yesterday'},
                          {'value': '   '}):
            with self.subTest(arguments=arguments):
                with self.assertRaises(ValueError):
                    self.reference(**arguments)
                with self.assertRaises(AuthorityClientError):
                    self.candidate(**arguments)

    def test_authority_normalize_performs_no_index_read(self):
        with patch.object(self.authority.backend, '_request',
                          side_effect=AssertionError('normalize must not touch the index')):
            self.assertEqual(self.candidate(value=CLOCK_CASE, now='2026-03-05T12:00:00Z'),
                             self.reference(value=CLOCK_CASE, now='2026-03-05T12:00:00Z'))

    def test_omitted_reference_still_echoes_the_caller_clock(self):
        reference = self.reference(value=CLOCK_CASE)
        candidate = self.candidate(value=CLOCK_CASE)
        for payload in (reference, candidate):
            self.assertTrue(payload['reference'].endswith('Z'))
        stable = ('input', 'resolved', 'normalized', 'kind', 'start', 'end', 'bounds',
                  'policy_version', 'deterministic', 'inferred')
        self.assertEqual({key: candidate[key] for key in stable},
                         {key: reference[key] for key in stable})

    def test_authority_advertises_the_sqlite_read_only_contract(self):
        from adapters.palimpsest_mcp import mcp as public_mcp

        public = {tool.name: tool for tool in asyncio.run(public_mcp.list_tools())}
        app = create_authority_app(self.authority,
                                   AuthorityCredentials('r' * 32, 'w' * 32, 'synthetic'))
        authority = {tool.name: tool for tool
                     in asyncio.run(app.state.authority_mcp_server.list_tools())}
        self.assertIn('memory_temporal_normalize', public)
        self.assertIn('memory_temporal_normalize', authority)
        self.assertEqual(authority['memory_temporal_normalize'].inputSchema,
                         public['memory_temporal_normalize'].inputSchema)
        self.assertIs(authority['memory_temporal_normalize'].annotations.readOnlyHint, True)
