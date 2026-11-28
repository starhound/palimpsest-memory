"""A successful rebuild must not certify sources expired during publication."""

import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import urlopen

from adapters.global_http import serve
from palimpsest import bsc_association_projection, bsc_sequence_projection
from palimpsest.client import RemoteClient
from palimpsest.identity import Identity
from tests.retention_fixtures import remember_verified


class PublicationExpiryTests(unittest.TestCase):
    def test_http_publication_expiry_rolls_back_cold_and_warm_mixed_batches(self):
        for warm in (False, True):
            for publisher in (bsc_association_projection, bsc_sequence_projection):
                with self.subTest(warm=warm, publisher=publisher.TABLE):
                    with tempfile.TemporaryDirectory() as directory:
                        server = serve(
                            Path(directory) / "memory.db",
                            "127.0.0.1",
                            0,
                            "synthetic-publication-token",
                        )
                        service = server.RequestHandlerClass.service
                        store = service.store
                        facts = [
                            remember_verified(
                                store,
                                content,
                                "fixture",
                                t_valid="2020-01-01T00:00:00Z",
                            )
                            for content in (
                                "Cedar | step:0 | Review evidence",
                                "Cedar | owner | Reviewed operator",
                            )
                        ]
                        ids = [row["id"] for row in facts]
                        # An early mixed-batch source expires; the last source stays live.
                        service.research.set_retention(ids[0], "2030-01-01T00:00:00Z")
                        if warm:
                            self.assertEqual(store.bsc_rebuild(ids)["projected"], 2)

                        def snapshot(store=store):
                            with store.read_connection() as db:
                                names = [
                                    row[0]
                                    for row in db.execute(
                                        "SELECT name FROM sqlite_master WHERE type='table' AND name IN "
                                        "('native_bsc_projection','native_bsa_projection','native_bsq_projection') ORDER BY name"
                                    )
                                ]
                                return {
                                    name: [
                                        tuple(row)
                                        for row in db.execute(
                                            f"SELECT * FROM {name} ORDER BY fact_id"
                                        )
                                    ]
                                    for name in names
                                }

                        before = snapshot()
                        clock = ["2029-01-01T00:00:00Z"]
                        original = publisher.publish
                        published = []

                        def expires(
                            db,
                            prepared,
                            original=original,
                            published=published,
                            clock=clock,
                        ):
                            original(db, prepared)
                            published.append(len(prepared))
                            clock[0] = "2030-01-01T00:00:00Z"

                        thread = threading.Thread(target=server.serve_forever)
                        thread.start()
                        try:
                            url = f"http://127.0.0.1:{server.server_port}"
                            with self.assertRaises(HTTPError) as denied:
                                with urlopen(url + "/v1/health", timeout=5):
                                    self.fail("unauthenticated health admitted")
                            self.assertEqual(denied.exception.code, 401)
                            denied.exception.close()
                            client = RemoteClient(
                                url,
                                "synthetic-publication-token",
                                Identity("codex", "remote", "global"),
                            )
                            with patch.object(
                                store,
                                "_now",
                                side_effect=lambda db=None, clock=clock: clock[0],
                            ):
                                with patch.object(
                                    publisher, "publish", side_effect=expires
                                ):
                                    with self.assertRaises(HTTPError) as refused:
                                        client._request(
                                            "bsc_rebuild", {"fact_ids": ids}
                                        )
                                with refused.exception as error:
                                    self.assertEqual(error.code, 400)
                                    self.assertIn(b"eligible", error.read(1024))
                                self.assertEqual(
                                    published,
                                    [
                                        2
                                        if publisher is bsc_association_projection
                                        else 1
                                    ],
                                )
                                self.assertEqual(snapshot(), before)
                                self.assertEqual(
                                    client.bsc_sequence_recall("Cedar")["results"], []
                                )
                                live = client.bsc_association_recall("Cedar", "owner")[
                                    "results"
                                ]
                                self.assertEqual([row["id"] for row in live], [ids[1]])
                                self.assertEqual(live[0]["citation"]["fact_id"], ids[1])
                                self.assertEqual(
                                    client._request(
                                        "bsc_rebuild", {"fact_ids": [ids[1]]}
                                    )["projected"],
                                    1,
                                )
                                self.assertTrue(client._request("health", {}))
                        finally:
                            server.shutdown()
                            server.server_close()
                            thread.join(5)
                        self.assertFalse(thread.is_alive())

    def test_direct_store_and_service_refuse_final_time_boundary(self):
        from palimpsest.service import Service
        from palimpsest.store import Store

        for public in (False, True):
            with self.subTest(service=public):
                with tempfile.TemporaryDirectory() as directory:
                    store = Store(Path(directory) / "memory.db")
                    service = Service(store)
                    fact = remember_verified(
                        store,
                        "Cedar | step:0 | Review evidence",
                        "fixture",
                        t_valid="2020-01-01T00:00:00Z",
                    )
                    service.research.set_retention(fact["id"], "2030-01-01T00:00:00Z")
                    original = bsc_sequence_projection.publish
                    clock = ["2029-01-01T00:00:00Z"]

                    def expires(db, prepared, original=original, clock=clock):
                        original(db, prepared)
                        clock[0] = "2030-01-01T00:00:00Z"

                    with patch.object(
                        store, "_now", side_effect=lambda db=None, clock=clock: clock[0]
                    ):
                        with patch.object(
                            bsc_sequence_projection, "publish", side_effect=expires
                        ):
                            with self.assertRaisesRegex(ValueError, "eligible"):
                                if public:
                                    service.dispatch(
                                        "bsc_rebuild", {"fact_ids": [fact["id"]]}
                                    )
                                else:
                                    store.bsc_rebuild([fact["id"]])
                        with store.read_connection() as db:
                            self.assertEqual(
                                db.execute(
                                    "SELECT count(*) FROM sqlite_master WHERE name IN "
                                    "('native_bsc_projection','native_bsa_projection','native_bsq_projection')"
                                ).fetchone()[0],
                                0,
                            )
                        self.assertEqual(
                            store.bsc_sequence_recall("Cedar")["results"], []
                        )
