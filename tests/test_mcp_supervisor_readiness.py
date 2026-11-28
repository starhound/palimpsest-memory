"""Delayed fixture startup must still reach the unchanged shutdown assertions."""
import io
import unittest
from pathlib import Path
from unittest.mock import patch

from tests import test_mcp_http_supervisor as fixtures


class SupervisorReadinessTests(unittest.TestCase):
    def test_slow_supervisor_start_still_exercises_real_orphan_reaping(self):
        original = Path.write_text
        injected = []

        def delayed_hook(path, data, *args, **kwargs):
            if path.name == "sitecustomize.py" and "SYNTHETIC_SERVER_PID" in data:
                # Delay only the parent, before imports/listen, beyond the old
                # eight-second fixture readiness window. Shutdown timing and
                # the original orphan/PID/process-group assertions stay intact.
                data = ("import sys,time\n"
                        "if '--_supervised-server-child' not in sys.argv: time.sleep(8.2)\n" + data)
                injected.append(path)
            return original(path, data, *args, **kwargs)

        output = io.StringIO()
        case = fixtures.McpHttpSupervisorTests("test_orphaned_server_child_terminates_with_supervisor")
        with patch.object(Path, "write_text", new=delayed_hook):
            result = unittest.TextTestRunner(stream=output).run(unittest.TestSuite([case]))
        self.assertEqual(len(injected), 1, output.getvalue())
        self.assertTrue(result.wasSuccessful(), output.getvalue())
