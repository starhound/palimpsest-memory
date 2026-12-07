"""Offline typed BSC policy tests with synthetic authority candidates."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from palimpsest import holographic
from palimpsest.bsc_association import VERSION, _atom
from palimpsest.bsc_sequence import VERSION as SEQUENCE_VERSION
from palimpsest.bsc_sequence import encode, parse
from palimpsest.opensearch_hms import OpenSearchBSC
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified


class LiteralRecallPolicyTests(unittest.TestCase):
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
            search=Mock(return_value=rows),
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
        authority.search.assert_called_once_with("Cedar owner", 20, prefetch=False)
        bsc._typed.assert_called_once_with(rows[-1])
        authority.inspect.assert_called_once_with(rows[-1]["id"])
        self.assertEqual(native["version"], sqlite["version"])
        self.assertEqual(sqlite["candidate_limit"], 64)
        self.assertEqual(native["candidate_limit"], 20)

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
            search=Mock(return_value=rows),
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
        authority.search.assert_called_once_with("Cedar step", 20, prefetch=False)
        self.assertEqual([call.args[0] for call in bsc._typed.call_args_list], rows[1:])
        self.assertEqual([call.args[0] for call in authority.inspect.call_args_list], ["1", "2", "3"])
        self.assertEqual(native["version"], sqlite["version"])
        self.assertEqual(sqlite["candidate_limit"], 64)
        self.assertEqual(native["candidate_limit"], 20)
