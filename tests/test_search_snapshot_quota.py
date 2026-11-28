"""Principal-fair lexical snapshot admission through actual scoped dispatch."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from palimpsest import search_pagination as paging
from palimpsest.service import Service
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified


class SearchSnapshotQuotaTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(
            os.environ,
            {
                "PALIMPSEST_EMBEDDING_ENABLED": "0",
                "PALIMPSEST_MEMORY_BACKEND": "deterministic",
                "PALIMPSEST_SEARCH_PAGE_PRINCIPAL_LIMIT": "2",
            },
        )
        env.start()
        self.addCleanup(env.stop)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "memory.db"
        self.store = Store(self.path, namespace="quota", workspace="w")
        self.service = Service(self.store, require_principal=True)
        self.readers = []
        self.issued = []
        for i in range(3):
            issued = self.service.security.provision(
                f"reader-{i}", "synthetic", "w", "admin", token=f"QUOTA_TEST_TOKEN_{i}"
            )
            self.issued.append(issued)
            self.readers.append(self.service.security.authenticate(issued["token"]))
        for i in range(4):
            remember_verified(
                self.store,
                f"Cedar backup phase {i}",
                "QUOTA_PRIVATE_SOURCE",
                t_valid="2000-01-01T00:00:00Z",
            )
        self.args = {"query": "Cedar backup", "limit": 1}

    def page(self, reader=0, **changes):
        return self.service.dispatch(
            "search_page", {**self.args, **changes}, principal=self.readers[reader]
        )

    def test_one_principal_cannot_fill_or_evict_another_principals_capacity(self):
        first = self.page()
        self.page()
        with self.assertRaisesRegex(
            paging.CursorError, "snapshot capacity unavailable"
        ) as caught:
            self.page()
        self.assertNotIn("restart", caught.exception.as_error())
        other = self.page(1)
        self.assertTrue(other["next_cursor"])
        self.assertEqual(
            self.page(cursor=first["next_cursor"])["snapshot_transition"],
            "continuation",
        )
        with self.store._connection() as db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM search_page_snapshots").fetchone()[0],
                3,
            )

    def test_aggregate_full_refuses_without_evicting_another_owner(self):
        with patch.object(paging, "MAX_SNAPSHOTS", 3):
            first = self.page()
            self.page()
            other = self.page(1)
            with self.assertRaisesRegex(
                paging.CursorError, "snapshot capacity unavailable"
            ):
                self.page(1)
            self.assertTrue(self.page(cursor=first["next_cursor"])["results"])
            self.assertTrue(self.page(1, cursor=other["next_cursor"])["results"])
            with self.store._connection() as db:
                self.assertEqual(
                    db.execute("SELECT count(*) FROM search_page_snapshots").fetchone()[
                        0
                    ],
                    3,
                )

    def test_rotation_revocation_and_changed_query_do_not_reset_occupancy(self):
        from contracts.operations import AuthorizationError

        first = self.page()
        self.page(limit=2, resolve=False)
        rotated = self.service.security.rotate(
            self.issued[0]["credential_id"], actor=self.readers[0]
        )
        with self.assertRaises(AuthorizationError):
            self.page(cursor=first["next_cursor"])
        fresh = self.service.security.authenticate(rotated["token"])
        with self.assertRaisesRegex(
            paging.CursorError, "snapshot capacity unavailable"
        ):
            self.service.dispatch("search_page", self.args, principal=fresh)
        self.assertTrue(self.page(1)["next_cursor"])
        self.service.security.revoke(rotated["credential_id"], actor=fresh)
        with self.assertRaises(AuthorizationError):
            self.service.dispatch("search_page", self.args, principal=fresh)
        with self.store._connection() as db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM search_page_snapshots").fetchone()[0],
                3,
            )

    def test_expiry_releases_only_expired_occupancy_and_refusal_has_no_identity(self):
        import json

        old = self.page()
        with patch.object(
            paging.time, "time", return_value=old["snapshot_expires_at"] - 10
        ):
            other = self.page(1)
        self.page()
        with self.assertRaises(paging.CursorError) as caught:
            self.page()
        error = json.dumps(caught.exception.as_error())
        for forbidden in (
            "reader-",
            "QUOTA_TEST",
            "QUOTA_PRIVATE_SOURCE",
            "quota-v1",
            "count",
            "remaining",
            self.readers[0].principal_id,
        ):
            self.assertNotIn(forbidden, error)
        with patch.object(
            paging.time, "time", return_value=old["snapshot_expires_at"] + 1
        ):
            fresh = self.page()
            self.assertTrue(fresh["next_cursor"])
            self.assertTrue(self.page(1, cursor=other["next_cursor"])["results"])
        with self.store._connection() as db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM search_page_snapshots").fetchone()[0],
                2,
            )

    def test_configured_default_validation_and_single_page_bypass(self):
        with patch.dict(os.environ):
            os.environ.pop("PALIMPSEST_SEARCH_PAGE_PRINCIPAL_LIMIT", None)
            for _ in range(4):
                self.page()
            with self.assertRaisesRegex(
                paging.CursorError, "snapshot capacity unavailable"
            ):
                self.page()
        self.assertIsNone(self.page(limit=100)["next_cursor"])
        self.assertEqual(self.page(query="completely-absent-xylophone")["results"], [])
        for value in ("", "0", "17", "-1", "1.5", " 2", "02", "CONFIG_SECRET"):
            with (
                self.subTest(value=value),
                patch.dict(
                    os.environ, {"PALIMPSEST_SEARCH_PAGE_PRINCIPAL_LIMIT": value}
                ),
            ):
                with self.assertRaisesRegex(
                    ValueError, "must be an integer from 1 to 16"
                ) as caught:
                    self.page()
                if value == "CONFIG_SECRET":
                    self.assertNotIn(value, str(caught.exception))
        with self.store._connection() as db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM search_page_snapshots").fetchone()[0],
                4,
            )

    def test_trusted_local_identity_and_reopen_share_quota_without_plaintext_storage(
        self,
    ):
        import json

        from palimpsest.identity import Identity

        local = Identity("LOCAL_PRIVATE_AGENT", "synthetic", "w")
        for _ in range(2):
            paging.search_page(self.store, **self.args, principal=local)
        reopened = Store(self.path, namespace="quota", workspace="w", initialize=False)
        with self.assertRaisesRegex(
            paging.CursorError, "snapshot capacity unavailable"
        ):
            paging.search_page(reopened, **self.args, principal=local)
        self.assertTrue(paging.search_page(reopened, **self.args)["next_cursor"])
        self.assertTrue(paging.search_page(reopened, **self.args)["next_cursor"])
        with self.assertRaisesRegex(
            paging.CursorError, "snapshot capacity unavailable"
        ):
            paging.search_page(reopened, **self.args)
        with self.store._connection() as db:
            rows = [
                dict(row)
                for row in db.execute("SELECT binding,items FROM search_page_snapshots")
            ]
        encoded = json.dumps(rows)
        self.assertNotIn("LOCAL_PRIVATE_AGENT", encoded)
        self.assertNotIn("QUOTA_PRIVATE_SOURCE", encoded)
        self.assertNotIn("Cedar backup", encoded)
        self.assertTrue(all(row["binding"].startswith("quota-v1:") for row in rows))

    def test_concurrent_independent_connections_never_over_admit(self):
        import concurrent.futures
        import threading

        barrier = threading.Barrier(6)
        stores = [
            Store(self.path, namespace="quota", workspace="w", initialize=False)
            for _ in range(6)
        ]

        def attempt(index):
            barrier.wait(timeout=5)
            try:
                return paging.search_page(
                    stores[index], **self.args, principal=self.readers[index % 2]
                )
            except paging.CursorError as exc:
                self.assertEqual(
                    str(exc), "snapshot capacity unavailable; retry after expiry"
                )
                return None

        with (
            patch.object(paging, "MAX_SNAPSHOTS", 3),
            concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool,
        ):
            futures = [pool.submit(attempt, i) for i in range(6)]
            outcomes = [f.result(timeout=15) for f in futures]
        self.assertEqual(sum(result is not None for result in outcomes), 3)
        with self.store._connection() as db:
            counts = db.execute(
                "SELECT substr(binding,1,74),count(*) FROM search_page_snapshots GROUP BY 1"
            ).fetchall()
            self.assertEqual(sum(row[1] for row in counts), 3)
            self.assertTrue(all(row[1] <= 2 for row in counts))
        for i, result in enumerate(outcomes):
            if result:
                self.assertTrue(
                    self.page(i % 2, cursor=result["next_cursor"])["results"]
                )

    def test_unattributed_legacy_rows_hold_aggregate_capacity_until_expiry(self):
        first = self.page()
        with self.store.transaction() as db:
            db.execute("UPDATE search_page_snapshots SET binding=?", ("0" * 64,))
        with patch.object(paging, "MAX_SNAPSHOTS", 1):
            with self.assertRaisesRegex(
                paging.CursorError, "snapshot capacity unavailable"
            ):
                self.page(1)
            with patch.object(
                paging.time, "time", return_value=first["snapshot_expires_at"] + 1
            ):
                self.assertTrue(self.page(1)["next_cursor"])


class SearchSnapshotQuotaTransportTests(unittest.TestCase):
    def test_real_authenticated_mcp_http_refusal_and_other_caller_continuation(self):
        import json
        import threading
        import time
        from urllib.error import HTTPError
        from urllib.request import Request, urlopen

        from adapters.global_http import APIHandler, ThreadingHTTPServer
        from tests import test_hermes_bsc_sequence as sequence

        fixture = sequence.HermesSequenceTransportTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        quota = patch.dict(os.environ, {"PALIMPSEST_SEARCH_PAGE_PRINCIPAL_LIMIT": "1"})
        quota.start()
        self.addCleanup(quota.stop)
        fixture.service.security.provision(
            "other-reader", "synthetic", "pilot", "agent", token="other-fixture-reader"
        )
        for i in range(3):
            remember_verified(
                fixture.store,
                f"Cedar backup phase {i}",
                "QUOTA_PRIVATE_SOURCE",
                t_valid="2000-01-01T00:00:00Z",
            )
        provider = fixture.provider("quota-reader")
        self.assertTrue(provider._ready)
        self.assertIn(
            "memory_search_page",
            {t["name"] for t in provider._rpc("tools/list", {}, retry=False)["tools"]},
        )
        args = {"query": "Cedar backup", "limit": 1}

        def mcp(arguments):
            return json.loads(
                provider.handle_tool_call("memory_search_page", arguments)
            )

        first = mcp(args)
        self.assertTrue(first["next_cursor"])
        start = time.monotonic()
        refusal = mcp(args)["error"]
        refusal_ms = (time.monotonic() - start) * 1000
        self.assertEqual(
            refusal,
            {
                "code": "cursor_invalid",
                "message": "snapshot capacity unavailable; retry after expiry",
            },
        )
        handler = type(
            "QuotaHandler",
            (APIHandler,),
            {"service": fixture.service, "security": fixture.service.security},
        )
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()

        def stop():
            server.shutdown()
            thread.join(10)
            server.server_close()
            self.assertFalse(thread.is_alive())

        self.addCleanup(stop)

        def http(arguments, token):
            req = Request(
                f"http://127.0.0.1:{server.server_port}/v1/dispatch",
                data=json.dumps(
                    {"operation": "search_page", "args": arguments}
                ).encode(),
                headers={
                    "Authorization": "Bearer " + token,
                    "Content-Type": "application/json",
                },
            )
            try:
                with urlopen(req, timeout=5) as response:
                    return response.status, json.load(response)
            except HTTPError as exc:
                with exc:
                    return exc.code, json.load(exc)

        status, response = http(args, "fixture-reader")
        self.assertEqual(status, 409)
        self.assertEqual(response["error"], refusal)
        status, other = http(args, "other-fixture-reader")
        self.assertEqual(status, 200)
        self.assertTrue(other["result"]["next_cursor"])
        self.assertTrue(mcp({**args, "cursor": first["next_cursor"]})["results"])
        status, response = http({**args, "principal_limit": 16}, "fixture-reader")
        self.assertIn(status, (400, 403))
        self.assertNotIn("restart", response["error"])
        status, response = http(args, "wrong-fixture-reader")
        self.assertEqual(status, 401)
        self.assertNotIn("restart", response["error"])
        print(
            "SNAPSHOT_QUOTA_OBSERVATION "
            + json.dumps(
                {
                    "version": "search-snapshot-quota-v1",
                    "samples": 1,
                    "mcp_loopback_refusal_ms": round(refusal_ms, 3),
                    "other_principal_admitted": True,
                    "original_cursor_preserved": True,
                    "http_mcp_same_safe_refusal": True,
                    "model_task_gain_measured": False,
                },
                sort_keys=True,
            )
        )
