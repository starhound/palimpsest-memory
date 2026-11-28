"""Regression probes for the independent context/attribution security review."""
import json
import os
from pathlib import Path
import sqlite3
import unittest
import uuid

from palimpsest.identity import Identity
from tests import test_attribution_privacy as privacy
from tests import test_hermes_runtime_hooks as runtime


class AttributionReviewTests(unittest.TestCase):
    setUp = privacy.AttributionPrivacyTests.setUp
    remember = privacy.AttributionPrivacyTests.remember
    retrieve = privacy.AttributionPrivacyTests.retrieve
    rows = privacy.AttributionPrivacyTests.rows

    def test_multi_result_expansion_keeps_only_versioned_persisted_metadata(self):
        from tests.test_query_expansion import POLICY, QUERY
        facts = [self.remember('Cedar postgresql database record %d' % n) for n in range(3)]
        result = self.service.dispatch('retrieval_attribution', {
            'query': QUERY, 'expansion_policy': POLICY}, principal=self.principal)
        self.assertEqual({r['id'] for r in result['attributions']}, {r['id'] for r in facts})
        self.assertTrue(all(r['expansion_retrieval']['original_query'] == QUERY
                            for r in result['attributions']))
        rows = self.rows()
        self.assertEqual(len(rows), 3)
        for row in rows:
            metadata = json.loads(row['query'])
            self.assertEqual(metadata['policy_version'], 'retrieval-attribution-v2')
            self.assertEqual(metadata['result_count'], 3)
            self.assertNotIn(QUERY, row['query'])
        self.assertEqual(self.service.dispatch('retrieval_attribution', {
            'query': QUERY, 'expansion_policy': POLICY}, principal=self.principal), result)
        self.assertEqual(self.rows(), rows)

    def test_legacy_unbound_id_cannot_become_another_callers_receipt(self):
        fact = self.remember()
        aid = str(uuid.uuid5(uuid.NAMESPACE_URL, 'n/w/Cedar budget/' + fact['id'] + '/supplied'))
        with self.store._connection(write=True) as db:
            db.execute('INSERT INTO attribution_events(id,namespace,workspace,memory_id,query,event,usefulness,factuality,request_key,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)',
                       (aid, 'n', 'w', fact['id'], 'Cedar budget', 'supplied', None, None,
                        aid + ':supplied', self.store._now()))
        before = self.rows()[0]
        first = self.retrieve()['attributions'][0]['attribution']['id']
        second = self.service.dispatch('retrieval_attribution', {'query': 'Cedar budget'},
            principal=Identity('other', 'deploy', 'w'))['attributions'][0]['attribution']['id']
        self.assertEqual(len({aid, first, second}), 3)
        self.assertEqual(next(r for r in self.rows() if r['id'] == aid), before)
        for principal in (self.principal, Identity('other', 'deploy', 'w')):
            with self.assertRaisesRegex(ValueError, 'replay conflict'):
                self.service.dispatch('retrieval_attribution', {'query': 'Cedar budget',
                    'attribution_id': aid}, principal=principal)

    def test_unsafe_and_malformed_keys_fail_closed_without_attribution_writes(self):
        self.remember()
        self.retrieve()
        before = self.rows()
        path = Path(self.store._path + '.attribution-key')
        original = path.read_bytes()
        for content in (b'', b'x' * 31, b'x' * 33):
            path.write_bytes(content)
            with self.assertRaisesRegex(ValueError, 'key unavailable'):
                self.retrieve()
            self.assertEqual(self.rows(), before)
        path.write_bytes(original)
        path.chmod(0o644)
        with self.assertRaisesRegex(ValueError, 'key unavailable'):
            self.retrieve()
        path.chmod(0o600)
        path.rename(str(path) + '.saved')
        path.symlink_to(str(path) + '.saved')
        with self.assertRaisesRegex(ValueError, 'key unavailable'):
            self.retrieve()
        self.assertEqual(Path(str(path) + '.saved').read_bytes(), original)
        path.unlink()
        os.link(str(path) + '.saved', path)
        with self.assertRaisesRegex(ValueError, 'key unavailable'):
            self.retrieve()
        self.assertEqual(self.rows(), before)

    def test_purge_rolls_back_linked_metadata_if_attribution_delete_fails(self):
        self.remember()
        aid = self.retrieve()['attributions'][0]['attribution']['id']
        self.service.improvements.attribution_feedback(aid, usefulness=1, request_id='typed')
        self.service.improvements.usefulness_feedback(aid, usefulness=0, request_id='learning')
        tables = ('attribution_events', 'attribution_feedback',
                  'usefulness_feedback_events', 'learning_events', 'memories')
        def snapshot():
            with self.store._connection() as db:
                return {table: [tuple(row) for row in db.execute('SELECT * FROM ' + table)]
                        for table in tables}
        before = snapshot()
        with self.store._connection(write=True) as db:
            db.execute("CREATE TRIGGER refuse_attribution_delete BEFORE DELETE ON attribution_events "
                       "BEGIN SELECT RAISE(ABORT,'injected purge failure'); END")
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'purge failure'):
            self.service.improvements.attribution_purge('9999-01-01T00:00:00Z')
        self.assertEqual(snapshot(), before)

    def test_purge_retains_unparseable_timestamps_and_rejects_invalid_cutoff(self):
        self.remember()
        self.retrieve()
        with self.store._connection(write=True) as db:
            db.execute("UPDATE attribution_events SET created_at='historical-unknown'")
        before = self.rows()
        for cutoff in (None, '', 'not-a-timestamp'):
            with self.assertRaisesRegex(ValueError, 'cutoff'):
                self.service.improvements.attribution_purge(cutoff)
            self.assertEqual(self.rows(), before)
        result = self.service.improvements.attribution_purge('9999-01-01T00:00:00Z')
        self.assertTrue(all(count == 0 for count in result['removed'].values()))
        self.assertEqual(self.rows(), before)

    def test_missing_key_in_another_namespace_cannot_regenerate_shared_database_key(self):
        from palimpsest.attribution_key import query_commitment
        from palimpsest.store import Store
        self.remember()
        self.retrieve()
        before = self.rows()
        keyfile = Path(self.store._path + '.attribution-key')
        keyfile.unlink()
        other = Store(self.store._path, namespace='other', workspace='w')
        with self.assertRaisesRegex(ValueError, 'key unavailable'):
            query_commitment(other, 'synthetic other namespace', self.principal)
        self.assertEqual(keyfile.stat().st_size, 0)
        self.assertEqual(self.rows(), before)


class RuntimeReviewTests(runtime.RuntimeFixture):
    def test_feedback_retention_failure_cannot_commit_partial_metadata(self):
        self.start()
        self.send(self.assemble())
        delivery = self.deliveries()[0]
        self.now[0] += 5
        with self.db:
            self.db.execute("CREATE TRIGGER refuse_feedback_clamp BEFORE UPDATE ON runtime_hook_records "
                            "WHEN OLD.kind='feedback' BEGIN SELECT RAISE(ABORT,'injected retention failure'); END")
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'retention failure'):
            self.ledger.feedback(delivery['id'], request_id='atomic', event='cited')
        self.assertEqual([r for r in self.ledger.records() if r['kind'] == 'feedback'], [])

    def test_nonfinite_metadata_is_not_persistable(self):
        for number in (float('inf'), float('-inf'), float('nan')):
            with self.subTest(number=number):
                with self.assertRaisesRegex(ValueError, 'metadata'):
                    self.ledger.record('session', 'turn', 'nonfinite', {'byte_estimate': number})
        self.assertEqual(self.ledger.records(), [])

    def test_duplicate_reviewed_call_identity_refuses_model_handoff(self):
        self.start()
        request = self.assemble([{'role': 'assistant', 'tool_calls': [
            {'id': 'same', 'function': {'name': 'memory_context_packet', 'arguments': '{}'}},
            {'id': 'same', 'function': {'name': 'memory_context_packet', 'arguments': '{"query":"other"}'}}]},
            {'role': 'tool', 'tool_call_id': 'same', 'content': 'context'}])
        with self.assertRaisesRegex(ValueError, 'ambiguous'):
            self.send(request)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.deliveries(), [])

    def test_unsupported_prompt_container_cannot_bypass_system_frame_budget(self):
        self.start()
        assembled = self.assemble()
        frame = assembled['messages'][-1]['content']
        self.hooks.max_bytes = 256
        for name in ('system', 'instructions'):
            with self.subTest(name=name):
                with self.assertRaisesRegex(ValueError, 'prompt container'):
                    self.send({'input': 'original user text', name: frame * 100}, ident=name)
                self.assertEqual(self.sent, [])
        self.assertEqual(self.deliveries(), [])
