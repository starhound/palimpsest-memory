"""CI gate for explicit authorization/privacy coverage of writable settings."""
import unittest

from palimpsest.admin_settings import CAPABILITIES, TUNING
from scripts.admin_settings_inventory import render


class AdminSettingsInventoryTests(unittest.TestCase):
    def test_every_writable_field_has_reviewed_capability_and_privacy(self):
        self.assertEqual(set(TUNING), set(CAPABILITIES))
        for key, metadata in CAPABILITIES.items():
            with self.subTest(key=key):
                self.assertEqual(set(metadata), {
                    'capability', 'privacy', 'role', 'validation', 'cas', 'audit',
                })
                self.assertTrue(metadata['capability'].startswith('engine_settings.update.'))
                self.assertTrue(metadata['privacy'].strip())
                self.assertEqual(metadata['role'], 'admin')
                self.assertIn('expected_version', metadata['cas'])
                self.assertIn('engine_settings_update', metadata['audit'])

    def test_reviewed_document_matches_current_writable_fields(self):
        from pathlib import Path
        target = Path(__file__).resolve().parents[1] / 'docs/site/admin-settings-authorization.md'
        self.assertEqual(target.read_text(), render())


if __name__ == '__main__':
    unittest.main()
