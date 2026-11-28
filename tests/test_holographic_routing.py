"""Pin the shared native BSC path through Store and public Service retrieval."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from palimpsest import holographic
from palimpsest.service import Service
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified


class HolographicRoutingTests(unittest.TestCase):
    def test_direct_store_and_public_default_execute_same_bsc_core(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.dict(
                "os.environ",
                {
                    "PALIMPSEST_EMBEDDING_ENABLED": "0",
                    "PALIMPSEST_MEMORY_BACKEND": "deterministic",
                },
            ),
        ):
            store = Store(Path(directory) / "fixture.sqlite3")
            fact = remember_verified(
                store, "Cedar relay host is Atlas.", "synthetic:routing"
            )
            service = Service(store)
            service.research.vector_provider = None
            service.research.vector_store = None
            observed = []
            for retrieve in (
                lambda: store.search_hybrid("Cedar relay host"),
                lambda: service.dispatch(
                    "search_hybrid", {"query": "Cedar relay host"}
                )["results"],
            ):
                with patch.object(
                    holographic, "encode_text", wraps=holographic.encode_text
                ) as encoded:
                    rows = retrieve()
                self.assertEqual([row["id"] for row in rows], [fact["id"]])
                self.assertEqual(encoded.call_count, 2)
                self.assertEqual(
                    {call.args[0] for call in encoded.call_args_list},
                    {"Cedar relay host", fact["content"]},
                )
                self.assertEqual(rows[0]["native_hms_status"], "scored")
                self.assertEqual(rows[0]["native_hms_version"], "native-hms-v1")
                self.assertIn("holo_score", rows[0])
                observed.append(
                    (rows[0]["bsc_similarity"], rows[0]["holo_score"], rows[0]["score"])
                )
            self.assertEqual(observed[0], observed[1])
