"""Regression: receipt-aware initialization must preserve the v0.20 mapping."""
import copy
import json
from pathlib import Path
import unittest

from palimpsest.opensearch_authority import OpenSearchAuthority
from tests.test_opensearch_authority import Embeddings, OpenSearchFixture


class ForgetV020MappingTest(unittest.TestCase):
    def test_mapping_matches_v020_source_snapshot(self):
        # Generated from v0.20.0 commit f5cd46f60208def8cf497d86649e249b78d938f9.
        expected = json.loads(Path(__file__).with_name('v020-mapping.json').read_text())
        store = OpenSearchAuthority(OpenSearchFixture(), Embeddings(), 'vm', 'default')
        self.assertEqual(store._mapping(), expected)

    def test_initialize_does_not_add_forget_mapping_fields(self):
        backend = OpenSearchFixture()
        store = OpenSearchAuthority(backend, Embeddings(), 'vm', 'default')
        mapping = copy.deepcopy(store._mapping())
        mapping['properties'].pop('forget_request_id', None)
        mapping['properties'].pop('forget_receipt', None)
        backend.mapping = mapping
        before = copy.deepcopy(mapping)
        store.initialize()
        self.assertEqual(backend.mapping, before)
        self.assertEqual(store.verify(), 'palimpsest-authority-v1')
