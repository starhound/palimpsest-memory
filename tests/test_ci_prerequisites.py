"""CI must provision the dependencies and pinned source required by discovery."""
from pathlib import Path
import unittest
import re
ROOT = Path(__file__).resolve().parents[1]
PIN = 'eb8421ba9864cd58b0cf246cdffc6d45f6949372'
class CIPrerequisiteTests(unittest.TestCase):
    def test_discovery_jobs_install_extras_and_pinned_hermes(self):
        for name in ('pull-request.yml', 'release-gates.yml'):
            with self.subTest(workflow=name):
                text = (ROOT / '.github/workflows' / name).read_text()
                self.assertIn('PALIMPSEST_HERMES_SOURCE:', text)
                self.assertIn('repository: NousResearch/hermes-agent', text)
                self.assertIn('ref: ' + PIN, text)
                self.assertIn('path: .ci-hermes-source', text)
                groups = re.findall(r'--extras\s+([a-z,_-]+)', text)
                required = {'mcp', 'audit', 'code', 'documents'}
                self.assertTrue(any(required <= set(group.split(',')) for group in groups),
                                'full discovery must install locked transport, parser and document extras')
                self.assertIn('import mcp, httpx', text)
                self.assertLess(text.index('ref: ' + PIN), text.index('unittest discover'))
