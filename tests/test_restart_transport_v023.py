"""A direct restart cannot satisfy the installed relay gate."""

import unittest

from tests import test_installed_hermes_admission_v023 as admission


class RestartTransport(unittest.TestCase):
    def test_require_distinct_child_on_expected_transport(self):
        for pin in admission.HOST_TREES:
            queued = pin == admission.CONTEXT_BOUND_DISPATCH_COMMIT
            expected = "dashboard-queue" if queued else "session-relay"
            other = "session-relay" if queued else "dashboard-queue"
            direct = {"fresh_host_processes": [11, 12, 13, 14], "relay_child": None}
            admission.check_restart_transport(direct, pin, False)
            valid = dict(direct, relay_child={"transport": expected, "pid": 15})
            admission.check_restart_transport(valid, pin, True)
            with self.assertRaises(AssertionError):
                admission.check_restart_transport(valid, pin, False)
            for child in (
                None,
                {"transport": other, "pid": 15},
                {"transport": expected, "pid": 12},
                {"transport": expected, "pid": True},
            ):
                with (
                    self.subTest(pin=pin, child=child),
                    self.assertRaises(AssertionError),
                ):
                    admission.check_restart_transport(
                        dict(direct, relay_child=child), pin, True
                    )
