"""Opt-in, source-only probe of the isolated Hermes gateway receipt fixture."""

import ast
import os
import unittest
from pathlib import Path
from unittest.mock import Mock

from tests.test_hermes_turn_capture import load_provider


def _class_fields(root, relative_path, name):
    path = root / relative_path
    tree = ast.parse(path.read_text(encoding='utf-8'), filename=str(path))
    definition, = [node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == name]
    return {node.target.id for node in definition.body
            if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name)}


class GatewayReceiptBoundaryTests(unittest.TestCase):
    def test_fixture_completion_has_a_text_digest_not_original_input(self):
        fixture = os.environ.get('PALIMPSEST_HERMES_RECEIPT_FIXTURE')
        if not fixture:
            self.skipTest('set PALIMPSEST_HERMES_RECEIPT_FIXTURE to the isolated host checkout')
        root = Path(fixture)
        checkpoint = 'gateway/session_receipt_checkpoint.py'
        receipt = _class_fields(root, 'gateway/platforms/event.py', 'IngressReceipt')
        replay = _class_fields(root, checkpoint, 'ReceiptReplayIdentity')
        completion = _class_fields(root, checkpoint, 'LaunchCandidate')
        self.assertEqual(receipt, {'version', 'platform', 'sender_id', 'chat_id',
                                   'message_id', 'update_id', 'text_sha256'})
        self.assertEqual(replay, {'profile_id', 'admission_id', 'receipt'})
        self.assertEqual(completion, {'receipt', 'session_id', 'session_key', 'run_generation',
                                      'admission_id', 'owner_epoch', 'claim_generation', 'profile_id'})

    def test_cli_capture_hooks_do_not_accept_a_sole_gateway_completion_argument(self):
        provider_module = load_provider()
        service, consent, extractor = Mock(), Mock(), Mock()
        capture = provider_module.OpenSearchTurnCapture(service, consent, extractor)
        provider = provider_module.PalimpsestProvider(turn_capture_hook=capture)
        for callback in (capture, provider.sync_turn):
            with self.subTest(callback=callback), self.assertRaises(TypeError):
                callback(object())
        consent.assert_not_called()
        extractor.assert_not_called()
        self.assertEqual(service.mock_calls, [])
