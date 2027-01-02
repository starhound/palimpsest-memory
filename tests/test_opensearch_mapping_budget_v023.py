"""Live mapping verification must not search every legacy field combination."""

import copy
import unittest
from unittest.mock import patch

from palimpsest.opensearch_authority import OpenSearchAuthority

from tests.test_opensearch_authority import Embeddings, OpenSearchFixture


class MappingVerificationTests(unittest.TestCase):
    @staticmethod
    def fixture(**options):
        backend = OpenSearchFixture()
        store = OpenSearchAuthority(backend, Embeddings(), "bench", "scope", **options)
        backend.mapping = store._mapping()
        return store, backend

    def test_verification_does_not_enumerate_candidate_mappings(self):
        class CountedFields(dict):
            passes = 0

            def items(self):
                self.passes += 1
                return super().items()

        for omissions in ((), ("revision_retention_request", "expires_at")):
            with self.subTest(omissions=omissions):
                store, backend = self.fixture()
                for key in omissions:
                    del backend.mapping["properties"][key]
                observed = backend._request("GET", "")
                expected = store._mapping()
                fields = CountedFields(expected["properties"])
                expected["properties"] = fields
                with patch.object(store, "_mapping", return_value=expected):
                    identity, legacy = store._check_mapping(observed, allow_legacy=True)
                self.assertEqual(identity, backend.index_uuid)
                self.assertIs(legacy, bool(omissions))
                self.assertLessEqual(fields.passes, 1)

    def test_each_subset_of_optional_v1_fields_requires_explicit_upgrade(self):
        store, backend = self.fixture()
        optional = (
            "history",
            "temporal_history",
            "valid_from",
            "valid_to",
            "expires_at",
            "retention_request_id",
            "retention_receipt",
            "correction_events",
            "revision_retention",
            "revision_expiry",
            "revision_retention_request",
        )
        for mask in range(1, 1 << len(optional)):
            observed = backend._request("GET", "")
            props = observed[backend.index]["mappings"]["properties"]
            for position, name in enumerate(optional):
                if mask & (1 << position):
                    del props[name]
            self.assertEqual(
                store._check_mapping(observed, allow_legacy=True),
                (backend.index_uuid, True),
                mask,
            )
            with self.assertRaisesRegex(RuntimeError, "initialize-authority"):
                store._check_mapping(observed)

    def test_nested_legacy_omission_does_not_excuse_unrelated_schema_drift(self):
        for change in ("added", "missing", "wrong_type", "wrong_nested_type"):
            with self.subTest(change=change):
                store, backend = self.fixture()
                props = backend.mapping["properties"]
                nested = props["temporal_history"]["properties"]
                del nested["redacted"]
                if change == "added":
                    props["extra"] = {"type": "keyword"}
                elif change == "missing":
                    del props["workspace"]
                elif change == "wrong_type":
                    props["content"] = {"type": "keyword"}
                else:
                    nested["revision"] = {"type": "keyword"}
                before = copy.deepcopy(backend.mapping)
                with self.assertRaises(ValueError):
                    store.initialize()
                self.assertEqual(backend.mapping, before)

    def test_combined_legacy_omissions_still_upgrade_and_verify(self):
        store, backend = self.fixture()
        expected = store._mapping()
        props = backend.mapping["properties"]
        del props["retention_receipt"]
        del props["temporal_history"]["properties"]["content_sha256"]
        with self.assertRaisesRegex(RuntimeError, "initialize-authority"):
            store.verify()
        store.initialize()
        self.assertEqual(backend.mapping, expected)
        self.assertEqual(store.identity()["index_uuid"], backend.index_uuid)

    def test_non_v1_layouts_cannot_use_the_v1_omission_rule(self):
        for option in ("operational", "historical_lexical", "conflict_resolution"):
            for name in ("history", "temporal_history"):
                with self.subTest(option=option, name=name):
                    store, backend = self.fixture(**{option: True})
                    del backend.mapping["properties"][name]
                    with self.assertRaises(ValueError):
                        store.initialize()
                    self.assertNotIn(name, backend.mapping["properties"])

    def test_every_verification_still_fetches_the_mapping_and_cluster(self):
        store, backend = self.fixture()
        with patch.object(backend, "_request", wraps=backend._request) as requests:
            store.verify()
            store.verify()
            self.assertEqual(
                [call.args for call in requests.call_args_list],
                [("GET", ""), ("GET", "/")] * 2,
            )
            backend.index_uuid = "changed-index"
            with self.assertRaisesRegex(RuntimeError, "index or cluster changed"):
                store.verify()
