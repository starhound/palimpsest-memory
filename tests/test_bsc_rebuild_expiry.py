"""Rebuild must re-admit live time after deterministic projection work."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from palimpsest import holographic
from palimpsest.service import Service
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified


class RebuildExpiryTests(unittest.TestCase):
    def test_expiry_during_encoding_refuses_whole_batch_without_publishing(self):
        for public in (False, True):
            for warm in (False, True):
                with self.subTest(service=public, existing_projection=warm):
                    with tempfile.TemporaryDirectory() as tmp:
                        store = Store(Path(tmp) / "memory.db")
                        service = Service(store)
                        facts = [
                            remember_verified(
                                store,
                                content,
                                "fixture",
                                t_valid="2020-01-01T00:00:00Z",
                            )
                            for content in (
                                "Cedar | step:0 | Capture evidence",
                                "Cedar | owner | Reviewed operator",
                            )
                        ]
                        ids = [fact["id"] for fact in facts]
                        service.research.set_retention(ids[-1], "2030-01-01T00:00:00Z")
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
                        original = holographic.encode_text

                        def expires(content, original=original, clock=clock):
                            vector = original(content)
                            clock[0] = "2030-01-01T00:00:00Z"
                            return vector

                        with patch.object(
                            store,
                            "_now",
                            side_effect=lambda db=None, clock=clock: clock[0],
                        ):
                            with patch.object(
                                holographic, "encode_text", side_effect=expires
                            ):
                                with self.assertRaisesRegex(ValueError, "eligible"):
                                    if public:
                                        service.dispatch(
                                            "bsc_rebuild", {"fact_ids": ids}
                                        )
                                    else:
                                        store.bsc_rebuild(ids)
                            self.assertEqual(snapshot(), before)
                            self.assertEqual(
                                service.dispatch(
                                    "bsc_association_recall",
                                    {"subject": "Cedar", "relation": "owner"},
                                )["results"],
                                [],
                            )
                            self.assertEqual(
                                [
                                    row["position"]
                                    for row in service.dispatch(
                                        "bsc_sequence_recall", {"episode": "Cedar"}
                                    )["results"]
                                ],
                                [0],
                            )

    def test_authenticated_http_expiry_refusal_and_next_request_recovery(self):
        import threading
        from urllib.error import HTTPError
        from urllib.request import urlopen

        from adapters.global_http import serve
        from palimpsest.client import RemoteClient
        from palimpsest.identity import Identity

        with tempfile.TemporaryDirectory() as tmp:
            server = serve(
                Path(tmp) / "http.db", "127.0.0.1", 0, "synthetic-expiry-token"
            )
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
                    url, "synthetic-expiry-token", Identity("codex", "remote", "global")
                )
                fact = client.remember(
                    "Cedar | owner | Reviewed operator", "fixture:http"
                )
                client._request(
                    "provenance_repair", {"id": fact["id"], "user_confirmed": True}
                )
                store = server.RequestHandlerClass.service.store
                service = server.RequestHandlerClass.service
                service.research.set_retention(fact["id"], "2030-01-01T00:00:00Z")
                clock = ["2029-01-01T00:00:00Z"]
                original = holographic.encode_text

                def expires(content):
                    vector = original(content)
                    clock[0] = "2030-01-01T00:00:00Z"
                    return vector

                with patch.object(
                    store, "_now", side_effect=lambda db=None, clock=clock: clock[0]
                ):
                    with patch.object(holographic, "encode_text", side_effect=expires):
                        with self.assertRaises(HTTPError) as refused:
                            client._request("bsc_rebuild", {"fact_ids": [fact["id"]]})
                    self.assertEqual(refused.exception.code, 400)
                    refused.exception.close()
                    with store.read_connection() as db:
                        self.assertEqual(
                            db.execute(
                                "SELECT count(*) FROM sqlite_master WHERE name IN ('native_bsc_projection','native_bsa_projection','native_bsq_projection')"
                            ).fetchone()[0],
                            0,
                        )
                    self.assertEqual(
                        client._request(
                            "bsc_association_recall",
                            {"subject": "Cedar", "relation": "owner"},
                        )["results"],
                        [],
                    )
                    self.assertTrue(client._request("health", {}))
                    # A separate currently eligible fact still rebuilds successfully.
                    live = client.remember(
                        "Juniper | step:0 | Review evidence", "fixture:http"
                    )
                    client._request(
                        "provenance_repair", {"id": live["id"], "user_confirmed": True}
                    )
                    self.assertEqual(
                        client._request("bsc_rebuild", {"fact_ids": [live["id"]]})[
                            "projected"
                        ],
                        1,
                    )
                    rows = client._request(
                        "bsc_sequence_recall", {"episode": "Juniper"}
                    )["results"]
                    self.assertEqual(rows[0]["id"], live["id"])
                    self.assertEqual(rows[0]["citation"]["fact_id"], live["id"])
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)
            self.assertFalse(thread.is_alive())


if __name__ == "__main__":
    unittest.main()
