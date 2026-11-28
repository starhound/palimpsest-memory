"""A rebuild acknowledgement must describe the rows SQLite actually retained."""

import tempfile
import unittest
from pathlib import Path

from palimpsest.service import Service
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified


class DerivedReadbackTests(unittest.TestCase):
    def test_late_derived_write_refuses_and_rolls_back(self):
        for public in (False, True):
            for table, action in (
                (
                    "native_bsa_projection",
                    "DELETE FROM native_bsa_projection WHERE fact_id<>NEW.fact_id;",
                ),
                (
                    "native_bsq_projection",
                    "DELETE FROM native_bsq_projection WHERE fact_id<>NEW.fact_id;",
                ),
                (
                    "native_bsq_projection",
                    "UPDATE native_bsa_projection SET binding=zeroblob(1024);",
                ),
                (
                    "native_bsq_projection",
                    "UPDATE native_bsa_projection SET identity='wrong';",
                ),
                (
                    "native_bsq_projection",
                    "UPDATE native_bsq_projection SET value_vector=zeroblob(1024) WHERE fact_id<>NEW.fact_id;",
                ),
                (
                    "native_bsq_projection",
                    "UPDATE native_bsq_projection SET payload_sha256='wrong' WHERE fact_id<>NEW.fact_id;",
                ),
            ):
                with self.subTest(service=public, action=action):
                    with tempfile.TemporaryDirectory() as tmp:
                        store = Store(Path(tmp) / "memory.db")
                        service = Service(store)
                        facts = [
                            remember_verified(store, text, "fixture")
                            for text in (
                                "Cedar | step:0 | Capture evidence",
                                "Cedar | step:1 | Review evidence",
                            )
                        ]
                        ids = [fact["id"] for fact in facts]
                        self.assertEqual(store.bsc_rebuild(ids)["projected"], 2)
                        with store.transaction() as db:

                            def snapshot():
                                return {
                                    name: [
                                        tuple(row)
                                        for row in db.execute(
                                            f"SELECT * FROM {name} ORDER BY fact_id"
                                        )
                                    ]
                                    for name in (
                                        "native_bsc_projection",
                                        "native_bsa_projection",
                                        "native_bsq_projection",
                                    )
                                }

                            before = snapshot()
                            db.execute(
                                f"CREATE TEMP TRIGGER fault AFTER INSERT ON main.{table} "
                                + "WHEN NEW.fact_id='"
                                + ids[-1]
                                + "' BEGIN "
                                + action
                                + " END"
                            )
                            try:
                                with self.assertRaisesRegex(
                                    ValueError, "projection readback failed"
                                ):
                                    if public:
                                        service.dispatch(
                                            "bsc_rebuild", {"fact_ids": ids}
                                        )
                                    else:
                                        store.bsc_rebuild(ids)
                                self.assertEqual(snapshot(), before)
                            finally:
                                db.execute("DROP TRIGGER temp.fault")
                        self.assertEqual(
                            service.dispatch("bsc_rebuild", {"fact_ids": ids})[
                                "projected"
                            ],
                            2,
                        )
                        rows = service.dispatch(
                            "bsc_sequence_recall", {"episode": "Cedar"}
                        )["results"]
                        self.assertEqual(rows[0]["id"], ids[0])
                        self.assertEqual(rows[0]["citation"]["fact_id"], ids[0])

    def test_authenticated_http_refuses_late_derived_damage_and_recovers(self):
        import threading
        from unittest.mock import patch
        from urllib.error import HTTPError
        from urllib.request import urlopen

        from adapters.global_http import serve
        from palimpsest import holographic
        from palimpsest.client import RemoteClient
        from palimpsest.identity import Identity

        with tempfile.TemporaryDirectory() as tmp:
            server = serve(
                Path(tmp) / "http.db", "127.0.0.1", 0, "synthetic-readback-token"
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
                    url,
                    "synthetic-readback-token",
                    Identity("codex", "remote", "global"),
                )
                fact = client.remember(
                    "Cedar | step:0 | Capture evidence", "fixture:http"
                )
                client._request(
                    "provenance_repair", {"id": fact["id"], "user_confirmed": True}
                )
                self.assertEqual(
                    client._request("bsc_rebuild", {"fact_ids": [fact["id"]]})[
                        "projected"
                    ],
                    1,
                )
                store = server.RequestHandlerClass.service.store

                def snapshot():
                    with store.read_connection() as db:
                        return {
                            name: [
                                tuple(row)
                                for row in db.execute(
                                    f"SELECT * FROM {name} ORDER BY fact_id"
                                )
                            ]
                            for name in (
                                "native_bsc_projection",
                                "native_bsa_projection",
                                "native_bsq_projection",
                            )
                        }

                before = snapshot()
                original = holographic.encode_text

                def discard(content):
                    with store.transaction() as db:
                        db.execute(
                            "CREATE TEMP TRIGGER IF NOT EXISTS fault AFTER INSERT ON main.native_bsq_projection "
                            "BEGIN DELETE FROM native_bsa_projection WHERE fact_id=NEW.fact_id; END"
                        )
                    return original(content)

                with patch.object(holographic, "encode_text", side_effect=discard):
                    with self.assertRaises(HTTPError) as refused:
                        client._request("bsc_rebuild", {"fact_ids": [fact["id"]]})
                self.assertEqual(refused.exception.code, 400)
                refused.exception.close()
                self.assertEqual(snapshot(), before)
                self.assertTrue(client._request("health", {}))
                self.assertEqual(
                    client._request("bsc_rebuild", {"fact_ids": [fact["id"]]})[
                        "projected"
                    ],
                    1,
                )
                rows = client._request("bsc_sequence_recall", {"episode": "Cedar"})[
                    "results"
                ]
                self.assertEqual(rows[0]["id"], fact["id"])
                self.assertEqual(rows[0]["citation"]["fact_id"], fact["id"])
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)
            self.assertFalse(thread.is_alive())


if __name__ == "__main__":
    unittest.main()
