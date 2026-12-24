"""The active memory provider owns `hermes palimpsest cognition`."""
import argparse
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from integrations.hermes import cli


class ProviderCLI(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.parser = argparse.ArgumentParser()
        cli.register_cli(self.parser)
        self.enterContext(patch.dict(os.environ, {'PALIMPSEST_COGNITION': '1'}))

    def call(self, *args, data=b'{}'):
        opts = self.parser.parse_args(['cognition', *args])
        return cli.invoke(opts, self.home, io.BytesIO(data))

    def test_status_never_provisions_storage_or_contacts_authority_when_disabled(self):
        with patch.dict(os.environ, {'PALIMPSEST_COGNITION': '0'}):
            self.assertEqual(self.call('status'), {'state': 'disabled'})
            with self.assertRaises(PermissionError):
                self.call('select')
        self.assertEqual(list(self.home.iterdir()), [])

    def test_confirmation_and_sidecar_guards_precede_runtime(self):
        for args in [('bind',), ('refs', '--confirm'), ('refs', '--set', '../other'), ('forget',)]:
            with self.subTest(args=args), self.assertRaises((ValueError, PermissionError)):
                self.call(*args)
        self.assertFalse((self.home / 'cognition-local').exists())

    def test_runtime_only_receives_active_scope_and_fixed_operations(self):
        with patch.object(cli, '_settings', return_value=('http://127.0.0.1:15301/mcp', 'demo', 'work', 'r'*32)), patch.object(cli.subprocess, 'run') as run:
            run.return_value.returncode = 0
            run.return_value.stdout = b'{"status":"ok","refs":[]}'
            self.assertEqual(self.call('select', data=b'{"query":"paper"}')['status'], 'ok')
            args, kwargs = run.call_args
            self.assertNotIn('r'*32, str(args))
            self.assertEqual(json.loads(kwargs['input'])['namespace'], 'demo')
            self.assertEqual(json.loads(kwargs['input'])['workspace'], 'work')
            self.assertNotIn('PALIMPSEST_COGNITION_TOKEN', kwargs['env'])
            with self.assertRaises(ValueError):
                self.call('select', data=b'{"query":"q","workspace":"other"}')
            self.assertEqual(run.call_count, 1)
