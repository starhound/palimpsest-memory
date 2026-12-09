"""Explicit cross-authority attribution receipt migration, not silent rebinding.

A restored receipt index stays bound to its source authority. Ordinary startup
must keep refusing it. Only an explicit inventory of verified source receipts,
read through the source-bound recovery view, may produce fresh target-bound
copies in a separately initialized target receipt index.
"""
import copy
import hashlib
import hmac
import json
import unittest
from unittest.mock import patch

from palimpsest.identity import Identity
from palimpsest.opensearch_attribution import (
    AttributionRecoveryBinding,
    OpenSearchRetrievalAttribution,
    resolve_attribution_revision,
)
from palimpsest.opensearch_attribution_recovery import (
    CONTRACT_VERSION,
    AttributionMigrationIncomplete,
    AttributionMigrationRefused,
    apply,
    plan,
)
from palimpsest.opensearch_authority import OpenSearchAuthority
from tests.test_opensearch_attribution import (
    CONTENT,
    KEY,
    QUERY,
    SOURCE,
    AttributionFixture,
)
from tests.test_opensearch_authority import Embeddings, OpenSearchFixture


class _MigrationFixture(unittest.TestCase):
    as_of = '2099-01-15T00:00:00Z'

    def setUp(self):
        self.memory = OpenSearchFixture()
        self.source_authority = OpenSearchAuthority(self.memory, Embeddings(), 'n', 'w')
        self.source_authority.initialize()
        self.source_receipts = AttributionFixture()
        self.source = OpenSearchRetrievalAttribution(self.source_authority, self.source_receipts, key=KEY)
        self.source.initialize()
        self.actor = Identity('fixture-agent', 'fixture-deployment', 'w')
        self.row = self.source_authority.remember(CONTENT, SOURCE, 'fact', request_id='migrate-fact')
        item, = self.source.retrieve(QUERY, as_of=self.as_of, principal=self.actor)['attributions']
        self.event_id = item['attribution']['id']
        self.claim = self.source.attribution_feedback(
            self.event_id, usefulness=.75, factuality=1.0,
            request_id='migrate-feedback', principal=self.actor)

        # Copied rows under a different authority identity: same cluster,
        # different concrete index UUID, no snapshot semantics implied.
        target_memory = copy.deepcopy(self.memory)
        target_memory.index_uuid = 'target-authority'
        self.target_authority = OpenSearchAuthority(target_memory, Embeddings(), 'n', 'w')
        self.target_authority.verify()
        self.restored_receipts = copy.deepcopy(self.source_receipts)
        self.restored_receipts.index = 'restored-attribution'
        self.restored_receipts.index_uuid = 'restored-receipts'
        for doc in self.restored_receipts.documents.values():
            doc['_index'] = self.restored_receipts.index
        src_cluster, src_uuid = self.source_authority._pin
        dst_cluster, dst_uuid = self.target_authority._pin
        self.binding = AttributionRecoveryBinding(
            (src_cluster, src_uuid), self.source_receipts.index,
            (dst_cluster, dst_uuid), (dst_cluster, self.restored_receipts.index_uuid))
        self.recovery = OpenSearchRetrievalAttribution.for_recovery(
            self.target_authority, self.restored_receipts, key=KEY, binding=self.binding)

        # Fresh target receipt index, explicitly provisioned with target pins.
        self.target_receipts = AttributionFixture()
        self.target_receipts.index = 'migrated-attribution'
        self.target_receipts.index_uuid = 'migrated-receipts'
        self.live = OpenSearchRetrievalAttribution(self.target_authority, self.target_receipts, key=KEY)
        self.live.initialize()
        self.target_pin = self.live._index._pin
        self.inventory = {
            'events': [{'id': self.event_id, 'agent': self.actor.agent,
                        'deployment': self.actor.deployment}],
            'feedback': [{'id': self.claim['id'], 'attribution_id': self.event_id,
                          'agent': self.actor.agent, 'deployment': self.actor.deployment}],
        }

    def make_plan(self, inventory='default', *, recovery=None, live=None, target_pin=None):
        chosen = self.inventory if inventory == 'default' else inventory
        return plan(recovery or self.recovery, live or self.live,
                    inventory=chosen,
                    target_receipts=self.target_pin if target_pin is None else target_pin)


class AttributionReceiptMigrationPlanTests(_MigrationFixture):
    def test_plan_reads_verified_source_receipts_without_writing(self):
        before_source = copy.deepcopy(self.restored_receipts.documents)
        before_target = copy.deepcopy(self.target_receipts.documents)
        result = self.make_plan()

        self.assertEqual(result['contract_version'], CONTRACT_VERSION)
        self.assertEqual(result['status'], 'ready')
        self.assertEqual(result['counts'], {'events': 1, 'feedback': 1, 'create': 2,
                                            'unchanged': 0})
        self.assertEqual(result['source_identity'], list(self.binding.source_authority))
        self.assertEqual(result['source_receipts'], self.binding.source_receipts_name)
        self.assertEqual(result['target_identity'], list(self.binding.target_authority))
        self.assertEqual(result['recovered_receipts'], list(self.binding.target_receipts))
        self.assertEqual(result['target_receipts'], list(self.live._index._pin))
        self.assertNotEqual(result['target_receipts'], result['recovered_receipts'])
        event, = result['events']
        self.assertEqual(event['id'], self.event_id)
        self.assertEqual(event['action'], 'create')
        self.assertRegex(event['source_digest'], r'^[0-9a-f]{64}$')
        self.assertRegex(event['owner_binding'], r'^[0-9a-f]{64}$')
        feedback, = result['feedback']
        self.assertEqual((feedback['id'], feedback['attribution_id']), (self.claim['id'], self.event_id))
        self.assertEqual(feedback['action'], 'create')
        # The operator inventory names owners; the durable plan report does not.
        self.assertNotIn(self.actor.agent, json.dumps(result))
        self.assertNotIn(self.actor.deployment, json.dumps(result))
        self.assertNotIn(KEY.hex(), json.dumps(result))
        for private in (QUERY, CONTENT, SOURCE):
            self.assertNotIn(private, json.dumps(result))
        self.assertEqual(self.restored_receipts.documents, before_source)
        self.assertEqual(self.target_receipts.documents, before_target)

        again = self.make_plan(copy.deepcopy(self.inventory))
        self.assertEqual(again, result)
        changed = copy.deepcopy(self.inventory)
        changed['events'][0]['agent'] = 'other-agent'
        with self.assertRaisesRegex(AttributionMigrationRefused, 'receipt not found'):
            self.make_plan(changed)

    def test_plan_requires_both_views_and_exact_identity_binding(self):
        with self.assertRaisesRegex(AttributionMigrationRefused, 'recovery view'):
            self.make_plan(recovery=self.live)
        with self.assertRaisesRegex(AttributionMigrationRefused, 'live target'):
            self.make_plan(recovery=self.recovery, live=self.recovery)

        wrong_target = copy.deepcopy(self.target_receipts)
        wrong_target.index_uuid = 'different-target-receipts'
        live = OpenSearchRetrievalAttribution(self.target_authority, wrong_target, key=KEY)
        with self.assertRaisesRegex(AttributionMigrationRefused, 'declared pin'):
            self.make_plan(live=live)
        with self.assertRaisesRegex(AttributionMigrationRefused, 'key'):
            self.make_plan(live=OpenSearchRetrievalAttribution(
                self.target_authority, self.target_receipts, key=b'X' * 32))
        other_memory = copy.deepcopy(self.memory)
        other_memory.index_uuid = 'unrelated-authority'
        other = OpenSearchAuthority(other_memory, Embeddings(), 'n', 'w')
        with self.assertRaisesRegex(AttributionMigrationRefused, 'authority'):
            self.make_plan(live=OpenSearchRetrievalAttribution(
                other, self.target_receipts, key=KEY))

    def test_plan_refuses_malformed_or_unverifiable_inventory(self):
        cases = {
            'inventory': None,
            'bounded': {'events': [], 'feedback': []},
            'duplicate event': {'events': [self.inventory['events'][0], self.inventory['events'][0]],
                                'feedback': self.inventory['feedback']},
            'missing event': {'events': [{'id': 'f' * 64, 'agent': self.actor.agent,
                                          'deployment': self.actor.deployment}],
                              'feedback': []},
            'unknown field': {'events': [{**self.inventory['events'][0], 'extra': True}],
                              'feedback': []},
            'bad owner': {'events': [{**self.inventory['events'][0], 'agent': ''}], 'feedback': []},
            'orphan feedback': {'events': [],
                                'feedback': [dict(self.inventory['feedback'][0], attribution_id='a' * 64)]},
            'duplicate feedback': {'events': self.inventory['events'],
                                   'feedback': [self.inventory['feedback'][0], self.inventory['feedback'][0]]},
            'wrong parent': {'events': self.inventory['events'],
                             'feedback': [dict(self.inventory['feedback'][0], attribution_id='b' * 64)]},
        }
        for label, inventory in cases.items():
            with self.subTest(label=label), self.assertRaises(AttributionMigrationRefused):
                self.make_plan(inventory)
        # Tampering with the source seal refuses before producing a plan.
        doc = next(d for d in self.restored_receipts.documents.values()
                   if d['_source']['payload'].get('memory_id') == self.row['id'])
        original = doc['_source']['payload']['seal']
        doc['_source']['payload']['seal'] = '0' * 64
        with self.assertRaises(AttributionMigrationRefused):
            self.make_plan()
        doc['_source']['payload']['seal'] = original
        self.assertEqual(self.target_receipts.documents, {})


class AttributionMigrationApplyTests(_MigrationFixture):
    def make_apply(self, plan_value=None, *, recovery=None, live=None):
        return apply(self.make_plan() if plan_value is None else plan_value,
                     recovery or self.recovery, live or self.live,
                     target_receipts=self.target_pin)

    def source_public(self, feedback=False):
        if feedback:
            return self.recovery.feedback_receipt(self.event_id, self.claim['id'], principal=self.actor)
        return self.recovery.attribution_receipt(self.event_id, principal=self.actor)

    def test_apply_writes_target_bound_copies_and_enables_live_reads(self):
        before_source = copy.deepcopy(self.restored_receipts.documents)
        before_target = copy.deepcopy(self.target_receipts.documents)
        # No silent rebinding: the handle is not live on the target before the
        # explicit migration, and the source-bound view stays read-only.
        with self.assertRaisesRegex(ValueError, 'not found'):
            self.live.attribution_receipt(self.event_id, principal=self.actor)
        with self.assertRaisesRegex(ValueError, 'read-only'):
            self.recovery.attribution_feedback(self.event_id, usefulness=1, principal=self.actor)
        with self.assertRaisesRegex(ValueError, 'read-only'):
            resolve_attribution_revision(self.recovery, self.event_id, principal=self.actor)
        result = self.make_apply()

        self.assertEqual(result['status'], 'applied')
        self.assertEqual(result['counts'], {'events': 1, 'feedback': 1, 'created': 2,
                                            'unchanged': 0, 'pending': 0})
        self.assertTrue(result['source_unchanged'])
        self.assertEqual(self.restored_receipts.documents, before_source)
        self.assertEqual(self.target_receipts.documents, {
            **before_target, **self.target_receipts.documents})
        self.assertEqual(len(self.target_receipts.documents), 2)
        # Live, target-bound reads now work for the migrated handles.
        self.assertEqual(self.live.attribution_receipt(self.event_id, principal=self.actor),
                         self.source_public())
        self.assertEqual(self.live.feedback_receipt(self.event_id, self.claim['id'], principal=self.actor),
                         self.source_public(feedback=True))
        # The receipt commits to the restored memory revision and can be resolved live.
        metadata = resolve_attribution_revision(self.live, self.event_id, principal=self.actor)
        self.assertEqual((metadata['id'], metadata['revision']), (self.row['id'], 1))
        # A fresh feedback claim on the migrated parent is writable on the target.
        follow_up = self.live.attribution_feedback(self.event_id, usefulness=.5,
                                                   request_id='target-follow-up', principal=self.actor)
        self.assertEqual(self.live.feedback_receipt(self.event_id, follow_up['id'],
                                                    principal=self.actor), follow_up)
        self.assertEqual(self.restored_receipts.documents, before_source)

        # Exact replay: plan reports noop and apply writes nothing.
        replay = self.make_plan()
        self.assertEqual(replay['status'], 'noop')
        self.assertEqual(replay['counts']['unchanged'], 2)
        saved = copy.deepcopy(self.target_receipts.documents)
        again = self.make_apply(replay)
        self.assertEqual(again['status'], 'noop')
        self.assertEqual(again['counts']['created'], 0)
        self.assertEqual(self.target_receipts.documents, saved)

    def test_apply_refuses_plan_tampering_and_source_or_target_drift(self):
        from palimpsest.opensearch_attribution_recovery import (
            _digest, _source_fields, _target_digest, _target_fields,
        )
        planned = self.make_plan()
        tampered = copy.deepcopy(planned)
        tampered['events'][0]['fields']['memory_revision'] = 2
        with self.assertRaisesRegex(AttributionMigrationRefused, 'plan digest'):
            self.make_apply(tampered)
        self.assertEqual(self.target_receipts.documents, {})

        # A re-digested plan cannot redirect an item to another owner's valid receipt.
        # The plan has no owner names, so the authenticator must bind its hidden
        # owner commitment and inventory-derived key to the receipt ID.
        other_actor = Identity('other-agent', 'other-deployment', 'w')
        other_items = self.source.retrieve(QUERY, principal=other_actor, as_of=self.as_of)['attributions']
        other_event = next(item['attribution'] for item in other_items
                           if item['attribution']['memory_id'] == self.row['id'])
        self.restored_receipts.documents = copy.deepcopy(self.source_receipts.documents)
        for doc in self.restored_receipts.documents.values():
            doc['_index'] = self.restored_receipts.index
        other_key = self.recovery._storage_key(
            'event', [other_actor.agent, other_actor.deployment], other_event['id'])

        def redigest(value):
            value['plan_digest'] = _digest({key: item for key, item in value.items()
                                            if key != 'plan_digest'})
            return value

        redirected = copy.deepcopy(planned)
        event = redirected['events'][0]
        event['source_key'] = other_key
        source_fields, event['source_digest'] = _source_fields(self.recovery, event)
        event['fields'] = _target_fields(event, source_fields)
        event['target_digest'] = _target_digest(event, event['fields'])
        redigest(redirected)
        with self.assertRaises(AttributionMigrationRefused):
            self.make_apply(redirected)
        self.assertEqual(self.target_receipts.documents, {})

        redirected_target = copy.deepcopy(planned)
        event = redirected_target['events'][0]
        other_id = 'f' * 64 if event['id'] != 'f' * 64 else 'e' * 64
        event['target_key'] = self.live._storage_key(
            'event', [self.actor.agent, self.actor.deployment], other_id)
        event['target_digest'] = _target_digest(event, event['fields'])
        redigest(redirected_target)
        with self.assertRaises(AttributionMigrationRefused):
            self.make_apply(redirected_target)
        self.assertEqual(self.target_receipts.documents, {})

        changed_owner = copy.deepcopy(planned)
        changed_owner['events'][0]['owner_binding'] = '0' * 64
        redigest(changed_owner)
        with self.assertRaises(AttributionMigrationRefused):
            self.make_apply(changed_owner)
        self.assertEqual(self.target_receipts.documents, {})

        # A fully re-digested plan still cannot change the source-derived binding.
        rewound = copy.deepcopy(planned)
        event = rewound['events'][0]
        event['fields']['memory_revision'] = 2
        event['target_digest'] = _digest([CONTRACT_VERSION, 'event', event['target_key'],
                                          event['fields']])
        rewound['plan_digest'] = _digest({k: v for k, v in rewound.items()
                                          if k not in ('plan_digest', 'plan_authenticator')})
        with self.assertRaisesRegex(AttributionMigrationRefused, 'authentication'):
            self.make_apply(rewound)
        self.assertEqual(self.target_receipts.documents, {})

        # Source drift after planning refuses before any target write.
        from palimpsest.opensearch_aggregate import _digest as aggregate_digest
        doc = next(d for d in self.restored_receipts.documents.values()
                   if d['_source']['payload'].get('memory_id') == self.row['id'])
        original_payload = copy.deepcopy(doc['_source']['payload'])
        original_create_digest = doc['_source']['create_digest']
        fields = {key: value for key, value in original_payload.items() if key != 'seal'}
        changed = {**fields, 'memory_revision': 2}
        doc['_source']['payload'] = {**changed, 'seal': self.recovery._seal(
            doc['_source']['resource_id'], changed)}
        doc['_source']['create_digest'] = aggregate_digest(doc['_source']['payload'])
        with self.assertRaisesRegex(AttributionMigrationRefused, 'receipt changed after planning'):
            self.make_apply(planned)
        self.assertEqual(self.target_receipts.documents, {})
        doc['_source']['payload'] = original_payload
        doc['_source']['create_digest'] = original_create_digest

        # A conflicting, valid target-bound row refuses instead of overwriting.
        event = planned['events'][0]
        conflict = {**event['fields'], 'event': 'cited'}
        self.live._create_receipt(event['target_key'], conflict)
        with self.assertRaisesRegex(AttributionMigrationRefused, 'conflicts'):
            self.make_plan()
        self.assertEqual(len(self.target_receipts.documents), 1)

    def test_partial_apply_is_reported_and_retry_completes_without_source_writes(self):
        before_source = copy.deepcopy(self.restored_receipts.documents)
        planned = self.make_plan()
        original = self.live._create_receipt
        calls = []

        def fail_on_feedback(storage_key, fields):
            calls.append(storage_key)
            if len(calls) == 2:
                raise RuntimeError('synthetic transient target failure')
            return original(storage_key, fields)

        with (patch.object(self.live, '_create_receipt', side_effect=fail_on_feedback),
              self.assertRaises(AttributionMigrationIncomplete) as caught):
            self.make_apply(planned)
        report = caught.exception.report
        self.assertEqual(report['status'], 'partial')
        self.assertEqual(report['counts'], {'events': 1, 'feedback': 1, 'created': 1,
                                            'unchanged': 0, 'pending': 1})
        self.assertEqual(len(self.target_receipts.documents), 1)
        self.assertEqual(self.restored_receipts.documents, before_source)

        completed = self.make_apply(planned)
        self.assertEqual(completed['status'], 'applied')
        self.assertEqual(completed['counts'], {'events': 1, 'feedback': 1, 'created': 1,
                                               'unchanged': 1, 'pending': 0})
        self.assertEqual(len(self.target_receipts.documents), 2)
        self.assertEqual(self.restored_receipts.documents, before_source)
        self.assertEqual(self.live.attribution_receipt(self.event_id, principal=self.actor),
                         self.source_public())
        self.assertEqual(self.live.feedback_receipt(self.event_id, self.claim['id'], principal=self.actor),
                         self.source_public(feedback=True))


if __name__ == '__main__':
    unittest.main()
