"""Startup-only MCP quotas through real authenticated protocol requests."""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PREFIX = "PALIMPSEST_MCP_EXECUTION_"


def configured_env(**limits):
    env = {k: v for k, v in os.environ.items() if not k.startswith(PREFIX)}
    env.update({PREFIX + k.upper(): str(v) for k, v in limits.items()})
    env["PYTHONPATH"] = "."
    return env


class McpExecutionConfigTests(unittest.TestCase):
    def test_nondefault_authenticated_write_quota(self):
        self.protocol("remember", 2)

    def test_nondefault_authenticated_read_quota(self):
        self.protocol("health", 3)

    def test_mixed_principal_read_write_shared_worker_ceiling(self):
        code = """
import unittest
from tests import test_mcp_execution_lanes as fixtures
class Aggregate(fixtures.McpExecutionLaneTests):
    async def runTest(self):
        await self._aggregate_shared_ceiling_spans_read_write_and_principals()
result = unittest.TextTestRunner(verbosity=2).run(unittest.TestSuite([Aggregate('runTest')]))
raise SystemExit(not result.wasSuccessful())
"""
        result = subprocess.run(
            [sys.executable, "-c", code],
            env=configured_env(workers=5, reads=3, writes=2),
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Ran 1 test", result.stderr)

    def protocol(self, operation, width):
        code = f"""
import unittest
from tests import test_mcp_execution_lanes as fixtures
class Configured(fixtures.McpExecutionLaneTests):
    async def runTest(self):
        await self._protocol_saturation({operation!r}, {width})
result = unittest.TextTestRunner(verbosity=2).run(unittest.TestSuite([Configured('runTest')]))
raise SystemExit(not result.wasSuccessful())
"""
        result = subprocess.run(
            [sys.executable, "-c", code],
            env=configured_env(workers=5, reads=3, writes=2),
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Ran 1 test", result.stderr)

    def test_invalid_startup_refuses_before_database_creation_without_value_echo(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "absent" / "memory.sqlite3"
            cases = [
                {"workers": "01", "reads": 1, "writes": 1},
                {"reads": "SENSITIVE-synthetic-invalid"},
                {"writes": ""},
                {"workers": "257"},
                {"reads": "0"},
                {"reads": "1.0"},
                {"writes": "+1"},
                {"workers": 1},
            ]
            for module in ("adapters.palimpsest_mcp", "adapters.palimpsest_mcp_http"):
                for values in cases:
                    with self.subTest(module=module, values=values):
                        result = subprocess.run(
                            [sys.executable, "-m", module, "--help", "--db", str(db)],
                            env=configured_env(**values),
                            capture_output=True,
                            text=True,
                            timeout=10,
                        )
                        self.assertNotEqual(result.returncode, 0)
                        self.assertIn("invalid MCP execution limits", result.stderr)
                        self.assertNotIn("SENSITIVE-synthetic-invalid", result.stderr)
                        self.assertFalse(db.parent.exists())

    def test_defaults_maximum_and_startup_snapshot(self):
        code = """
import os
from adapters.palimpsest_mcp import StrictFastMCP
from adapters.mcp_execution import execution_limits
assert execution_limits() == (32, 16, 4)
server = StrictFastMCP('startup-snapshot')
for name in ('WORKERS', 'READS', 'WRITES'):
    os.environ['PALIMPSEST_MCP_EXECUTION_' + name] = '256'
assert execution_limits() == (256, 256, 256)
for semaphore, expected in ((server._execution_slots, 32), (server._execution_reads, 16), (server._execution_writes, 4)):
    assert all(semaphore.acquire(blocking=False) for _ in range(expected))
    assert not semaphore.acquire(blocking=False)
    for _ in range(expected):
        semaphore.release()
"""
        result = subprocess.run(
            [sys.executable, "-c", code],
            env=configured_env(),
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
