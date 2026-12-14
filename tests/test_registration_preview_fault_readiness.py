"""Real child startup delay must not masquerade as exercised fault coverage."""
import io
import os
import subprocess
import unittest
from unittest.mock import patch

from tests import test_local_ui_registration_preview as fixtures


class RegistrationFaultReadinessTests(unittest.TestCase):
    def test_slow_child_start_reaches_both_faults_and_reaps_children(self):
        original = subprocess.Popen
        starts = []

        def delayed_start(argv, **kwargs):
            if argv[:2] == ["/bin/sh", "-c"]:
                argv = [*argv]
                # Exceed the production test's 0.5s deadline before its marker.
                argv[2] = "/bin/sleep 0.6; " + argv[2]
                starts.append(argv)
            return original(argv, **kwargs)

        suite = unittest.TestSuite([
            fixtures.RegistrationPreviewTests(
                "test_revision_child_output_and_deadline_are_bounded_and_reaped"
            )
        ])
        output = io.StringIO()
        with patch.object(subprocess, "Popen", side_effect=delayed_start):
            result = unittest.TextTestRunner(stream=output).run(suite)
        self.assertEqual(len(starts), 2, output.getvalue())
        self.assertTrue(result.wasSuccessful(), output.getvalue())

    def test_child_readiness_handshake_works_with_inherited_high_descriptors(self):
        held = []
        try:
            # Full discovery can hold enough descriptors that the fixture's
            # handshake pipe is a two-digit descriptor.
            for _ in range(8):
                read_fd, write_fd = os.pipe()
                held.extend((read_fd, write_fd))
            self.assertGreaterEqual(max(held), 10)
            suite = unittest.TestSuite([
                fixtures.RegistrationPreviewTests(
                    "test_revision_child_output_and_deadline_are_bounded_and_reaped"
                )
            ])
            output = io.StringIO()
            result = unittest.TextTestRunner(stream=output).run(suite)
            self.assertTrue(result.wasSuccessful(), output.getvalue())
        finally:
            for descriptor in held:
                os.close(descriptor)
