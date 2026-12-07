import os
import sys
import tempfile
import unittest
from io import StringIO
from pathlib import Path
from unittest.mock import MagicMock, patch

from adapters import palimpsest_mcp_http as cli


class AuditCliTests(unittest.TestCase):
    def test_private_key_file_refuses_shared_permissions_and_links(self):
        with tempfile.TemporaryDirectory() as directory:
            key = Path(directory) / 'private'
            key.write_bytes(b'synthetic key fixture')
            key.chmod(0o644)
            with self.assertRaises(ValueError):
                cli._read_audit_key_file(key, private=True)
            key.chmod(0o600)
            self.assertEqual(cli._read_audit_key_file(key, private=True), b'synthetic key fixture')
            link = Path(directory) / 'link'
            link.symlink_to(key)
            with self.assertRaises(OSError):
                cli._read_audit_key_file(link, private=True)

    def test_collision_rejected_before_any_initialize(self):
        store = MagicMock()
        store.backend.index = 'authority'
        store.namespace, store.workspace = 'ns', 'ws'
        argv = ['server', '--storage-backend', 'opensearch', '--initialize-authority',
                '--authority-audit-index', 'authority']
        with patch.object(sys, 'argv', argv), patch('sys.stderr', new_callable=StringIO) as err, patch('palimpsest.opensearch_authority.OpenSearchAuthority.from_environment', return_value=store), self.assertRaises(SystemExit):
            cli.main()
        self.assertIn('distinct audit', err.getvalue())
        store.initialize.assert_not_called()

    def test_all_reserved_indexes_rejected_before_initialize(self):
        store = MagicMock()
        store.backend.index = 'authority'
        store.namespace, store.workspace = 'ns', 'ws'
        for options, collision in [([], 'authority-bsc'),
                                   (['--authority-candidate-index', 'candidate'], 'candidate'),
                                   (['--authority-evidence-index', 'evidence'], 'evidence'),
                                   (['--credential-registry-index', 'registry'], 'registry')]:
            with self.subTest(collision=collision):
                argv = ['server', '--storage-backend', 'opensearch', '--initialize-authority',
                        '--authority-audit-index', collision, *options]
                with patch.object(sys, 'argv', argv), patch('sys.stderr', new_callable=StringIO) as err, patch('palimpsest.opensearch_authority.OpenSearchAuthority.from_environment', return_value=store), self.assertRaises(SystemExit):
                    cli.main()
                self.assertIn('distinct audit', err.getvalue())
                store.initialize.assert_not_called()

    def test_missing_or_mismatched_keys_fail_closed(self):
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        private = Ed25519PrivateKey.generate()
        other = Ed25519PrivateKey.generate()
        with tempfile.TemporaryDirectory() as directory:
            private_path = os.path.join(directory, 'private')
            public_path = os.path.join(directory, 'public')
            with open(private_path, 'wb') as f:
                f.write(private.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
            with open(public_path, 'wb') as f:
                f.write(other.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))
            for env in ({}, {'PALIMPSEST_AUDIT_SIGNING_KEY': private_path, 'PALIMPSEST_AUDIT_VERIFY_KEY': public_path}):
                with patch.dict(os.environ, env, clear=True), self.assertRaisesRegex(ValueError, 'matching operator-owned'):
                    cli._audit_callbacks(MagicMock())


if __name__ == '__main__':
    unittest.main()
