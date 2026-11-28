"""Protect the published operation inventory against canonical-contract drift."""
import importlib.util
from pathlib import Path
import re
import subprocess
import sys
import unittest
from dataclasses import replace
from unittest.mock import patch
from contracts.operations import REGISTRY
ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('docs_reference_generator', ROOT / 'scripts/generate_docs_reference.py')
generator = importlib.util.module_from_spec(spec)
spec.loader.exec_module(generator)

class DocumentationReferenceTests(unittest.TestCase):
    def test_published_reference_matches_current_contract(self):
        self.assertEqual((ROOT/'docs/site/reference/operations.md').read_text(), generator.generate())
        headings = re.findall(r'^## `([^`]+)`$', generator.generate(), re.M)
        self.assertEqual(headings, sorted(REGISTRY))
        self.assertEqual(len(headings), len(set(headings)))

    def test_metadata_and_required_optional_partition_are_complete(self):
        document = generator.generate()
        for name, operation in REGISTRY.items():
            with self.subTest(operation=name):
                section = document.split('## `' + name + '`\n', 1)[1].split('\n## ', 1)[0]
                self.assertIn('Permission: `' + operation.permission + '`', section)
                required = ', '.join('`'+v+'`' for v in sorted(operation.required)) or 'none'
                optional = ', '.join('`'+v+'`' for v in sorted(operation.args-operation.required)) or 'none'
                self.assertIn('- Required arguments: '+required+'.', section)
                self.assertIn('- Optional arguments: '+optional+'.', section)
                self.assertIn('mutating: **'+str(operation.mutating).lower()+'**', section)
                self.assertIn('request replay contract: **'+str(operation.idempotent).lower()+'**', section)

    def test_added_argument_cannot_silently_match_published_reference(self):
        changed = dict(REGISTRY)
        operation = changed['search']
        changed['search'] = replace(operation, args=operation.args | {'documentation_sentinel'})
        with patch.object(generator, 'REGISTRY', changed):
            self.assertNotEqual(generator.generate(), (ROOT/'docs/site/reference/operations.md').read_text())
            self.assertIn('`documentation_sentinel`', generator.generate())

    def test_check_entrypoint_passes_without_optional_docs_dependencies(self):
        result = subprocess.run([sys.executable, str(ROOT/'scripts/generate_docs_reference.py'), '--check'],
                                cwd=ROOT, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
