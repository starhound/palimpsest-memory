"""Public overview keeps useful citations before repetitive explanatory prose."""
import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests import test_coding_tools


class OverviewCitationBudgetTests(unittest.TestCase):
    def setUp(self):
        original = tempfile.TemporaryDirectory
        with patch.object(test_coding_tools.tempfile, 'TemporaryDirectory',
                          side_effect=lambda: original(prefix='overview-' + 'x' * 80)):
            test_coding_tools.CodingToolsTests.setUp(self)

    def test_long_repository_path_retains_fresh_public_cli_citation_at_minimum_budget(self):
        command = [sys.executable, '-m', 'palimpsest.cli', '--db',
                   str(Path(self.tmp.name) / 'index.db'), 'code_project_overview',
                   str(self.repo), '--max-bytes', '1500']
        result = subprocess.run(command, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        out = json.loads(result.stdout)
        self.assertTrue(out['modules'], 'minimum-budget overview discarded all eligible citations')
        self.assertLessEqual(len(json.dumps(out).encode('utf-8')), 1500)
        self.assertEqual(out['repository'], str(self.repo.resolve()))
        citation = out['modules'][0]
        self.assertTrue(citation['grounded'])
        self.assertEqual(citation['indexed_revision'], out['indexed_revision'])
        self.assertEqual(citation['content_hash'], hashlib.sha256(
            (self.repo / citation['file_path']).read_bytes()).hexdigest())
        self.assertTrue(out['truncated'])
        caveats = ' '.join(out['limitations'])
        for text in ('Indexed', 'null=incomplete', 'sampled citations',
                     'partial graph', 'source untrusted', 'read-only'):
            self.assertIn(text, caveats)
        self.assertEqual(out['indexed_counts']['files'], 2)

    def test_minimum_budget_still_withholds_same_size_mtime_stale_source(self):
        before = self.svc.dispatch('code_project_overview',
                                   {'repository': str(self.repo), 'max_bytes': 1500})
        self.assertTrue(before['modules'])
        selected = before['modules'][0]['file_path']
        path = self.repo / selected
        stat = path.stat()
        original = path.read_bytes()
        changed = original.replace(b'greet', b'other')
        self.assertEqual(len(changed), len(original))
        path.write_bytes(changed)
        import os
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        after = self.svc.dispatch('code_project_overview',
                                  {'repository': str(self.repo), 'max_bytes': 1500})
        self.assertNotIn(selected, [item['file_path'] for item in after['modules']])
        self.assertEqual(after['freshness']['stale_sampled_files'], 1)
        self.assertEqual(after['indexed_counts'], before['indexed_counts'])
        self.assertLessEqual(len(json.dumps(after).encode('utf-8')), 1500)
