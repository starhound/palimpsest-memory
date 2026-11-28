"""Deterministic fixture lifecycle regression, not a live vendor test."""
import threading
import unittest
from unittest.mock import patch

from tests import test_native_search_backends as fixtures


class NativeFixtureIsolationTests(unittest.TestCase):
    def test_timed_out_predecessor_put_cannot_overwrite_next_fixture(self):
        # A real timed-out request can still commit. Hold that request until
        # the next fixture has updated the same key; do not retry the write.
        class Cohort(fixtures.NativeSearchBackendTests):
            pass

        entered = threading.Event()
        release = threading.Event()
        finished = threading.Event()
        handler_errors = []
        Cohort.setUpClass()
        first = Cohort('test_upsert_get_delete_search_protocol_roundtrip')
        second = Cohort('test_upsert_get_delete_search_protocol_roundtrip')
        first.setUp()
        predecessor_server = first.server
        original_put = fixtures.SearchNode.do_PUT
        original_injected = fixtures.SearchNode._injected

        def injected(handler):
            if handler.server is predecessor_server and handler.command == 'PUT':
                handler._held_predecessor = True
                entered.set()
                if not release.wait(5):
                    handler_errors.append('predecessor release deadline')
                    return True
            return original_injected(handler)

        def put(handler):
            try:
                return original_put(handler)
            finally:
                if getattr(handler, '_held_predecessor', False):
                    finished.set()

        try:
            first.server.indexes = first.preset('opensearch')
            backend = first.backend('opensearch', timeout=0.05)
            with patch.object(fixtures.SearchNode, '_injected', injected), patch.object(
                fixtures.SearchNode, 'do_PUT', put
            ):
                with self.assertRaises(RuntimeError):
                    backend.upsert('fact-1', [1.0, 0.0], {'source': 'timed-out'})
                self.assertTrue(entered.wait(5), 'request must reach intended held PUT')
                second.setUp()
                second.server.indexes = second.preset('opensearch')
                current = second.backend('opensearch')
                # Avoid the hold for the current owner on the old shared server.
                with patch.object(fixtures.SearchNode, '_injected', original_injected):
                    current.upsert('fact-1', [-1.0, 0.0], {'source': 'revised'})
                # The predecessor has already entered the held function.
                release.set()
                self.assertTrue(finished.wait(5), 'late handler must actually complete')
                self.assertEqual(handler_errors, [])
                self.assertEqual(current.get('fact-1'),
                                 ([-1.0, 0.0], {'source': 'revised'}))
                self.assertEqual([m.key for m in current.search([1.0, 0.0])], ['fact-1'])
                current.delete('fact-1')
                self.assertIsNone(current.get('fact-1'))
        finally:
            release.set()
            finished.wait(5)
            second.doCleanups()
            first.doCleanups()
            Cohort.tearDownClass()
