"""Native BSC callers distinguish refused admission without replaying reads."""

import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from adapters.global_http import serve
from palimpsest.client import RemoteClient
from palimpsest.identity import Identity
from palimpsest.read_overload import RetryableReadOverload
from tests.retention_fixtures import remember_verified


class BSCReadOverloadTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.server = serve(
            Path(temporary.name) / "memory.db",
            "127.0.0.1",
            0,
            "synthetic-bsc-overload-token",
            max_read_workers=1,
            max_write_workers=1,
            agent="writer",
            deployment="fixture",
            workspace="global",
        )
        self.thread = threading.Thread(target=self.server.serve_forever)
        self.thread.start()
        self.addCleanup(self.stop)
        self.service = self.server.RequestHandlerClass.service
        self.client = RemoteClient(
            f"http://127.0.0.1:{self.server.server_port}",
            "synthetic-bsc-overload-token",
            Identity("writer", "fixture", "global"),
        )

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(5)
        self.assertFalse(self.thread.is_alive())

    def assert_refused_then_recovers(self, operation, arguments, source):
        import urllib.request

        fact = remember_verified(self.service.store, source, "explicit-fixture")

        def call():
            return getattr(self.client, operation)(*arguments)

        before = call()
        self.assertEqual([row["id"] for row in before["results"]], [fact["id"]])
        with patch.object(
            self.service, "dispatch", wraps=self.service.dispatch
        ) as dispatch:
            with self.server.dispatch_slot("search_hybrid"):
                with patch(
                    "urllib.request.urlopen", wraps=urllib.request.urlopen
                ) as send:
                    with self.assertRaises(HTTPError) as caught:
                        call()
                    send.assert_called_once()
                dispatch.assert_not_called()
        error = caught.exception
        error.close()
        self.assertIsInstance(error, RetryableReadOverload)
        self.assertEqual(error.code, 503)
        self.assertTrue(error.retry_safe)
        self.assertEqual(str(error), "read not admitted; caller may retry")
        recovered = call()
        self.assertEqual(recovered, before)
        self.assertEqual(recovered["results"][0]["citation"]["fact_id"], fact["id"])

    def test_association_refused_read_has_explicit_advice_and_recovers(self):
        self.assert_refused_then_recovers(
            "bsc_association_recall",
            ("Cedar", "next action"),
            "Cedar | next action | Review backup",
        )

    def test_sequence_refused_read_has_explicit_advice_and_recovers(self):
        self.assert_refused_then_recovers(
            "bsc_sequence_recall",
            ("Cedar",),
            "Cedar | step:0 | Review backup",
        )

    def test_bsc_auth_errors_remain_original_without_advice(self):
        denied = RemoteClient(
            self.client.endpoint, "wrong-synthetic", self.client.identity
        )
        for operation, arguments in (
            ("bsc_association_recall", ("Cedar", "next action")),
            ("bsc_sequence_recall", ("Cedar",)),
        ):
            with self.subTest(operation=operation):
                with self.assertRaises(HTTPError) as caught:
                    getattr(denied, operation)(*arguments)
                self.assertEqual(caught.exception.code, 401)
                self.assertNotIsInstance(caught.exception, RetryableReadOverload)
                caught.exception.close()

    def test_projection_mutation_refusal_is_not_classified_or_retried(self):
        import urllib.request

        with patch.object(
            self.service, "dispatch", wraps=self.service.dispatch
        ) as dispatch:
            with self.server.dispatch_slot("bsc_rebuild"):
                with patch(
                    "urllib.request.urlopen", wraps=urllib.request.urlopen
                ) as send:
                    with self.assertRaises(HTTPError) as caught:
                        self.client._request("bsc_rebuild", {"fact_ids": []})
                    send.assert_called_once()
                dispatch.assert_not_called()
        self.assertEqual(caught.exception.code, 503)
        self.assertNotIsInstance(caught.exception, RetryableReadOverload)
        caught.exception.close()
