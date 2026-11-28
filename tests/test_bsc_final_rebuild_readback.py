"""Final eligibility callbacks cannot invalidate already-verified rebuild writes."""

import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from adapters.global_http import serve
from palimpsest import bsc_sequence_projection
from palimpsest.client import RemoteClient
from palimpsest.identity import Identity
from tests.retention_fixtures import remember_verified


class FinalRebuildReadbackTests(unittest.TestCase):
    def test_http_final_clock_source_change_refuses_and_rolls_back(self):
        with tempfile.TemporaryDirectory() as directory:
            server = serve(
                Path(directory) / "memory.db",
                "127.0.0.1",
                0,
                "synthetic-final-readback-token",
            )
            store = server.RequestHandlerClass.service.store
            facts = [
                remember_verified(store, text, "fixture")
                for text in (
                    "Cedar | step:0 | Review evidence",
                    "Cedar | owner | Reviewed operator",
                )
            ]
            ids = [row["id"] for row in facts]
            self.assertEqual(store.bsc_rebuild(ids)["projected"], 2)

            def snapshot():
                with store.read_connection() as db:
                    return {
                        table: [
                            tuple(row)
                            for row in db.execute(f"SELECT * FROM {table} ORDER BY 1")
                        ]
                        for table in (
                            "memories",
                            "native_bsc_projection",
                            "native_bsa_projection",
                            "native_bsq_projection",
                        )
                    }

            before = snapshot()
            published = []
            injected = []
            publish = bsc_sequence_projection.publish
            clock = store.clock

            def arm(db, prepared):
                publish(db, prepared)
                published.append(True)

            def invalidate(db=None):
                now = clock(db)
                if published and not injected:
                    injected.append(True)
                    db.execute(
                        "UPDATE memories SET support_score=0.1 WHERE id=?", (ids[0],)
                    )
                return now

            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                client = RemoteClient(
                    f"http://127.0.0.1:{server.server_port}",
                    "synthetic-final-readback-token",
                    Identity("codex", "remote", "global"),
                )
                with patch.object(bsc_sequence_projection, "publish", side_effect=arm):
                    with patch.object(store, "clock", side_effect=invalidate):
                        with self.assertRaises(HTTPError) as refused:
                            client._request("bsc_rebuild", {"fact_ids": ids})
                with refused.exception as error:
                    self.assertEqual(error.code, 400)
                    self.assertIn(b"projection readback failed", error.read(1024))
                self.assertEqual(published, [True])
                self.assertEqual(injected, [True])
                self.assertEqual(snapshot(), before)
                self.assertEqual(
                    client._request("bsc_rebuild", {"fact_ids": ids})["projected"], 2
                )
                sequence = client.bsc_sequence_recall("Cedar")["results"]
                self.assertEqual([row["id"] for row in sequence], [ids[0]])
                self.assertEqual(sequence[0]["citation"]["fact_id"], ids[0])
                owner = client.bsc_association_recall("Cedar", "owner")["results"]
                self.assertEqual([row["id"] for row in owner], [ids[1]])
                self.assertEqual(owner[0]["citation"]["fact_id"], ids[1])
            finally:
                server.shutdown()
                server.server_close()
                thread.join(5)
            self.assertFalse(thread.is_alive())

    def test_final_clock_invalidated_batch_refuses_cold_warm_and_recovers(self):
        from palimpsest import bsc_projection
        from palimpsest.service import Service
        from palimpsest.store import Store

        for warm in (False, True):
            for public in (False, True):
                for target in (
                    "source",
                    "native_bsc_projection",
                    "native_bsa_projection",
                    "native_bsq_projection",
                ):
                    with self.subTest(warm=warm, service=public, target=target):
                        with tempfile.TemporaryDirectory() as directory:
                            store = Store(Path(directory) / "memory.db")
                            service = Service(store)
                            facts = [
                                remember_verified(store, text, "fixture")
                                for text in (
                                    "Cedar | step:0 | Review evidence",
                                    "Cedar | owner | Reviewed operator",
                                )
                            ]
                            ids = [row["id"] for row in facts]
                            if warm:
                                store.bsc_rebuild(ids)

                            def snapshot(store=store):
                                with store.read_connection() as db:
                                    names = [
                                        r[0]
                                        for r in db.execute(
                                            "SELECT name FROM sqlite_master WHERE type='table' AND "
                                            "name IN ('memories','native_bsc_projection','native_bsa_projection','native_bsq_projection') ORDER BY name"
                                        )
                                    ]
                                    return {
                                        name: [
                                            tuple(r)
                                            for r in db.execute(
                                                f"SELECT * FROM {name} ORDER BY 1"
                                            )
                                        ]
                                        for name in names
                                    }

                            before = snapshot()
                            armed = []
                            injected = []
                            publish = bsc_sequence_projection.publish
                            clock = store.clock

                            def arm(db, prepared, publish=publish, armed=armed):
                                publish(db, prepared)
                                armed.append(True)

                            def invalidate(
                                db=None,
                                clock=clock,
                                armed=armed,
                                injected=injected,
                                target=target,
                                ids=ids,
                            ):
                                now = clock(db)
                                if armed and not injected:
                                    injected.append(True)
                                    if target == "source":
                                        db.execute(
                                            "UPDATE memories SET support_score=0.1 WHERE id=?",
                                            (ids[0],),
                                        )
                                    else:
                                        db.execute(f"DELETE FROM {target}")
                                return now

                            with patch.object(
                                bsc_sequence_projection, "publish", side_effect=arm
                            ):
                                with patch.object(
                                    store, "clock", side_effect=invalidate
                                ):
                                    with self.assertRaisesRegex(
                                        ValueError, "projection readback failed"
                                    ):
                                        if public:
                                            service.dispatch(
                                                "bsc_rebuild", {"fact_ids": ids}
                                            )
                                        else:
                                            bsc_projection.rebuild(store, ids)
                            self.assertEqual(armed, [True])
                            self.assertEqual(injected, [True])
                            self.assertEqual(snapshot(), before)
                            result = service.dispatch("bsc_rebuild", {"fact_ids": ids})
                            self.assertEqual(result["projected"], 2)
                            with store.read_connection() as db:
                                for table, count in (
                                    ("native_bsc_projection", 2),
                                    ("native_bsa_projection", 2),
                                    ("native_bsq_projection", 1),
                                ):
                                    self.assertEqual(
                                        db.execute(
                                            f"SELECT count(*) FROM {table}"
                                        ).fetchone()[0],
                                        count,
                                    )
                            recalled = store.bsc_sequence_recall("Cedar")["results"]
                            self.assertEqual(recalled[0]["citation"]["fact_id"], ids[0])
