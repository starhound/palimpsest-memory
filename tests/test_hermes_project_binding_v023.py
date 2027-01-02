"""Project hints are operator configuration, not model-supplied authority scope."""
import importlib.util
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from integrations.hermes import cli


def load_store():
    spec = importlib.util.spec_from_file_location(
        '_project_store', Path(cli.__file__).with_name('authority_store.py'))
    store = importlib.util.module_from_spec(spec)
    modules = {name: types.ModuleType(name) for name in (
        'tools', 'tools.memory_tool_store', 'tools.threat_patterns')}
    modules['tools.memory_tool_store'].MemoryStore = object
    modules['tools.memory_tool_store'].ENTRY_DELIMITER = '\n'
    modules['tools.threat_patterns'].scan_for_threats = lambda *args: []
    with patch.dict(sys.modules, {**modules, spec.name: store}):
        spec.loader.exec_module(store)
    return store


class ProjectBinding(unittest.TestCase):
    def setUp(self):
        self.store = load_store()
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.identity = dict(provider='basic', issuer='', user_id='operator')
        self.admission = types.SimpleNamespace(**self.identity, session_id='private-123')
        token = self.home / 'reader'
        token.write_text('r' * 40)
        token.chmod(0o600)
        settings = types.SimpleNamespace(hermes_home=self.home, endpoint='http://127.0.0.1:19123/mcp',
                                         namespace='demo', workspace='desk', read_token_file=token)
        self.enterContext(patch.object(self.store, 'load_authority_settings', return_value=settings))
        self.enterContext(patch.object(cli, '_settings', return_value=(
            settings.endpoint, settings.namespace, settings.workspace, token.read_text())))
        self.fields = dict(project='Amber Library', session_id='private-123')

    def test_operator_binding_resolves_only_for_the_admitted_session(self):
        cli._grant('grant-chat', self.home, dict(self.identity, **self.fields))
        raw, _, _ = self.store._cognition_binding(self.home, self.admission)
        self.assertEqual(self.store._project_query('This project', raw), 'Amber Library')
        self.assertEqual(self.store._project_query('Why was this project delayed?', raw),
                         'Why was Amber Library delayed?')
        self.assertEqual(self.store._project_query('this projection', raw), 'this projection')
        self.admission.session_id = 'different'
        with self.assertRaises(PermissionError):
            self.store._cognition_binding(self.home, self.admission)

    def test_evidence_checks_session_and_budget_before_search_and_rechecks_rotation(self):
        class Admission:
            session_id = 'private-123'
            provider, issuer, user_id = 'basic', '', 'operator'

            def current(self):
                return True

        admission = Admission()
        grant = dict(self.identity, **self.fields)
        cli._grant('grant-chat', self.home, grant)
        store = self.store
        self.enterContext(patch.object(store, '_cognition_gate', return_value=None))
        self.enterContext(patch.dict(sys.modules, {'palimpsest.cognition_bridge': None}))
        managed = self.enterContext(patch.object(store, 'managed_private_read'))

        def ask(**args):
            return store.cognition_evidence(self.home, admission, args)

        self.assertEqual(ask(query='this project', project='Other'), {'status': 'invalid_request'})
        self.assertEqual(ask(query='this project ' + 'a' * 499), {'status': 'invalid_request'})
        admission.session_id = 'other'
        self.assertEqual(ask(query='this project')['reason'], 'owner_grant_required')
        managed.assert_not_called()
        admission.session_id = 'private-123'

        def rotate(settings, token, query, evidence, admitted):
            self.assertEqual(query, 'Amber Library')
            self.assertTrue(admitted())
            cli._grant('revoke-chat', self.home, {})
            cli._grant('grant-chat', self.home, dict(grant, project='Other'))
            self.assertFalse(admitted())
            return {'status': 'ok', 'evidence': [], 'read_only': True}

        managed.side_effect = rotate
        self.assertEqual(ask(query='this project'), {'status': 'selection_unavailable'})
        managed.assert_called_once()

    def test_overview_uses_the_bound_project_without_erasing_specific_constraints(self):
        raw = json.dumps(self.fields).encode()
        for query in ('What did we decide about this project, why, and what changed since?',
                      'What did we decide about this project?',
                      'What was decided for Amber Library and why?',
                      'What did we decide on this project and what has changed since then?'):
            with self.subTest(query=query):
                self.assertEqual(self.store._project_query(query, raw), 'Amber Library')
                self.assertEqual(self.store._project_query(query, b'{}'), query)
        for query in ('What did we decide about this project\u2019s payroll?',
                      'What did we decide about this project in March?',
                      'What did we decide about this project and who approved it?',
                      'What did we decide about Amber Library West?',
                      'Why did we choose local-only storage for this project?',
                      'What did we decide about this project, why, and what changed since 2025?'):
            with self.subTest(query=query):
                self.assertEqual(self.store._project_query(query, raw),
                                 query.replace('this project', 'Amber Library'))

    def test_history_requires_separate_session_permission_and_overview(self):
        query = 'What did we decide about this project and why?'
        grant = dict(self.identity, **self.fields)
        for bad in (dict(self.identity, history='previous'), dict(grant, history='all'),
                    dict(grant, history=True)):
            with self.assertRaises(ValueError):
                cli._grant('grant-chat', self.home, bad)
        self.assertIsNone(self.store._history_project(query, json.dumps(grant)))
        cli._grant('grant-chat', self.home, dict(grant, history='previous'))
        raw, _, _ = self.store._cognition_binding(self.home, self.admission)
        self.assertEqual(self.store._history_project(query, raw), 'Amber Library')
        for other in ('Amber Library', 'this project', 'What did we decide about this project in May?'):
            self.assertIsNone(self.store._history_project(other, raw))
        self.admission.session_id = 'different'
        with self.assertRaises(PermissionError):
            self.store._cognition_binding(self.home, self.admission)

    def test_history_is_separate_bounded_and_rechecked(self):
        from unittest.mock import Mock

        source = Mock()
        current = [{'id': 'a', 'revision': 'now', 'content': 'Amber Library'}]
        previous = dict(id='a', revision='then', content='Amber Library before', status='superseded',
                        t_valid='2025-01-01T00:00:00Z', t_invalid='2025-05-01T00:00:00Z')
        source.project_predecessor.return_value = previous
        source.snapshot.return_value = (None, current)
        lookup = self.store._overview_history
        self.assertEqual(lookup(source, current, 'Amber Library', 100, lambda: True), [previous])
        self.assertEqual(lookup(source, current, 'Amber Library', 4095, lambda: True), [])
        self.assertEqual(lookup(source, current * 8, 'Amber Library', 0, lambda: True), [])
        with self.assertRaises(PermissionError):
            lookup(source, current, 'Amber Library', 100, lambda: False)
        source.snapshot.return_value = (None, [])
        with self.assertRaises(PermissionError):
            lookup(source, current, 'Amber Library', 100, lambda: True)

    def test_ordinary_grant_never_guesses_project(self):
        cli._grant('grant-chat', self.home, self.identity)
        raw, _, _ = self.store._cognition_binding(self.home, self.admission)
        self.assertEqual(self.store._project_query('this project', raw), 'this project')

    def test_invalid_project_binding_cannot_provision_or_be_read(self):
        for extra in ({'project': 'A'}, {'session_id': 'private-123'},
                      dict(self.fields, project='A\nB'), dict(self.fields, project='A' * 97),
                      dict(self.fields, session_id=''), dict(self.fields, project=None)):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                cli._grant('grant-chat', self.home, dict(self.identity, **extra))
        cli._grant('grant-chat', self.home, self.identity)
        path = self.home / 'cognition-chat.json'
        path.write_text(json.dumps(dict(json.loads(path.read_text()), project='Amber Library')))
        with self.assertRaises(PermissionError):
            self.store._cognition_binding(self.home, self.admission)
