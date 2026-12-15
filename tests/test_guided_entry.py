import contextlib
import io
import json
import unittest
from unittest.mock import patch

from palimpsest import installer
from tests import test_sqlite_authority_import as fixtures


class GuidedEntry(unittest.TestCase):
    def test_setup(self):
        with patch('palimpsest.setup_cli.main', return_value=0) as setup:
            self.assertEqual(installer.main(['setup']), 0)
            setup.assert_called_once_with([])

    def test_migration(self):
        fixture = fixtures.ImportTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        before = fixture.source.read_bytes()
        args = ['migrate', 'sqlite-to-opensearch', '--source-db', str(fixture.source),
                '--checkpoint', str(fixture.checkpoint), '--namespace', 'n', '--workspace', 'w']
        def run(*flags, expected=0):
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(installer.main(args + list(flags)), expected)
            self.assertNotIn('Copper Orchid', output.getvalue())
            return json.loads(output.getvalue())
        with patch.object(fixtures.OpenSearchAuthority, 'from_environment', return_value=fixture.authority):
            plan = run()
            self.assertEqual(plan['planned_count'], 2)
            run('--apply', 'wrong', '--writers-stopped', expected=1)
            run('--apply', plan['plan_id'], expected=1)
            self.assertFalse(fixture.checkpoint.exists())
            self.assertEqual(fixture.backend.next_sequence, 0)
            for _ in range(2):
                result = run('--apply', plan['plan_id'], '--writers-stopped')
                self.assertEqual(result['verified_count'], 2)
            self.assertEqual(fixture.backend.next_sequence, 2)
            self.assertEqual(fixture.source.read_bytes(), before)
