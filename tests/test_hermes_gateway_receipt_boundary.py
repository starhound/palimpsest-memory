"""Opt-in, source-only probe of the isolated Hermes gateway receipt fixture."""

import ast
import os
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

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

    def test_installed_provider_keeps_gateway_and_tui_capture_ineligible(self):
        module = load_provider()
        registry, client = Mock(), Mock()
        module.register(registry)
        provider, = registry.register_memory_provider.call_args.args
        settings = SimpleNamespace(write_token_file=Path('synthetic-writer'))
        with (patch.object(provider, '_probe', return_value=(settings, '')),
              patch.object(module, 'build_authority_client', return_value=client),
              patch.object(module, '_build_turn_capture', wraps=module._build_turn_capture) as build):
            for platform in ('gateway', 'telegram', 'tui', None):
                with self.subTest(platform=platform):
                    provider.initialize('session', hermes_home='synthetic-profile',
                                        platform=platform, agent_context='primary')
                    provider.sync_turn('Remember that I prefer synthetic tea.',
                                       'Synthetic final reply.', session_id='session')
                    build.assert_not_called()
                    self.assertEqual(client.mock_calls, [])
            # Positive control: the same configuration can arm the existing CLI path.
            provider.initialize('session', hermes_home='synthetic-profile',
                                platform='cli', agent_context='primary')
            build.assert_called_once_with(client)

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

    def test_gateway_author_attribution_is_not_cli_capture_authorization(self):
        module = load_provider()
        capture, client = Mock(), Mock()
        provider = module.PalimpsestProvider()
        settings = SimpleNamespace(write_token_file=Path('synthetic-writer'))
        with (patch.object(provider, '_probe', return_value=(settings, '')),
              patch.object(module, 'build_authority_client', return_value=client),
              patch.object(module, '_build_turn_capture', return_value=capture)):
            provider.initialize('session', hermes_home='synthetic-profile',
                                platform='cli', agent_context='primary')
            user, reply = 'Remember that I prefer synthetic tea.', 'Synthetic final reply.'
            for author in ({'id': 'uid:1234', 'name': None, 'is_bot': False},
                           {'id': 'uid:1234', 'name': None, 'is_bot': True}, {}):
                with self.subTest(author=author):
                    provider.sync_turn(user, reply, session_id='session', turn_author=author)
                    capture.assert_not_called()
            provider.sync_turn(user, reply, session_id='session')
            capture.assert_called_once_with('session', user, reply)
