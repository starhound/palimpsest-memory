"""#48 content-safe metric schema plus actual existing diagnostics/trace boundary."""
import copy
import json
from types import SimpleNamespace
import unittest

from evaluation.metrics_contract import SCHEMA, validate_metrics
from evaluation.offline import ACTOR, fixture_service, isolated_environment, remember
from palimpsest.tracing import NativeTracer
from palimpsest.security import Principal


def metric_fixture():
    return {'schema_version': SCHEMA, 'series': [
        {'name': 'retrieval_total', 'labels': {'outcome': 'abstained'}, 'value': 1},
        {'name': 'lifecycle_mutations_total', 'labels': {'operation': 'forget', 'outcome': 'ok'}, 'value': 1},
        *[{'name': 'component_available', 'labels': {'component': c}, 'value': int(c == 'core_store')}
          for c in ('core_store', 'vector')]]}


class PrivacyMetricContractTests(unittest.TestCase):
    def test_contract_health_is_independent_and_labels_are_bounded(self):
        value = metric_fixture()
        self.assertEqual(validate_metrics(value), value)
        value['series'] = value['series'][:-1]
        with self.assertRaises(ValueError):
            validate_metrics(value)

    def test_content_identifiers_unknown_keys_and_invalid_counts_are_rejected(self):
        for label in ('query', 'content', 'namespace', 'workspace', 'principal', 'fact_id', 'source'):
            value = metric_fixture(); value['series'][0]['labels'][label] = 'PRIVATE_MARKER'
            with self.subTest(label=label), self.assertRaises(ValueError):
                validate_metrics(value)
        for count in (True, -1, 1.0, float('nan'), '1', None):
            value = metric_fixture(); value['series'][0]['value'] = count
            with self.subTest(count=count), self.assertRaises(ValueError):
                validate_metrics(value)
        value = metric_fixture(); value['series'][0]['labels']['outcome'] = 'PRIVATE_MARKER'
        with self.assertRaises(ValueError): validate_metrics(value)
        value = metric_fixture(); value['series'].append(copy.deepcopy(value['series'][0]))
        with self.assertRaises(ValueError): validate_metrics(value)
        value = metric_fixture(); value['series'][0]['content'] = 'PRIVATE_MARKER'
        with self.assertRaises(ValueError): validate_metrics(value)

    def test_existing_scoped_diagnostics_are_counts_not_content_or_identity(self):
        with isolated_environment(), fixture_service() as service:
            row = remember(service, 'PRIVATE_METRIC_MARKER Cedar gateway owner is Mira', visibility='workspace')
            remember(service, 'PRIVATE_METRIC_MARKER Cedar incident owner is Nora', visibility='private')
            admin = Principal('PRIVATE_PRINCIPAL', ACTOR.agent, ACTOR.deployment, ACTOR.workspace, 'admin', 'PRIVATE_CREDENTIAL')
            before = service.dispatch('retrieval_diagnostics', {}, principal=admin)
            with service.store._connection(write=True) as db:
                db.execute("UPDATE memories SET conflict_status='unresolved' WHERE id=?", (row['id'],))
            after = service.dispatch('retrieval_diagnostics', {}, principal=admin)
            self.assertEqual(after['policy_eligible'], before['policy_eligible'] - 1)
            self.assertEqual(after['stages']['support']['rejected'], 1)
            for marker in ('PRIVATE_METRIC_MARKER', 'PRIVATE_PRINCIPAL', 'PRIVATE_CREDENTIAL', row['id'], ACTOR.agent):
                self.assertNotIn(marker, json.dumps(after))
            self.assertEqual(service.store.health()['status'], 'ok')
            self.assertIsNone(service.research.vector_provider)
            # Core health being OK does not prove optional provider availability.
            self.assertNotIn('vector_available', service.store.health())

    def test_actual_redacted_tracer_boundary_omits_raw_text_identifiers_and_error_message(self):
        captured = []
        with isolated_environment(), fixture_service() as service:
            tracer = NativeTracer(enabled=True)
            original = tracer.record
            tracer.record = lambda *args, **kwargs: captured.append(original(*args, **kwargs))
            service.tracer = tracer
            remember(service, 'PRIVATE_TRACE_MARKER Cedar queue owner is Mira', visibility='workspace')
            response = service.dispatch('search', {'query': 'Cedar queue owner'}, principal=ACTOR)
            self.assertTrue(response['results'])
            tracer.record('search', 1.0, args={'query': 'PRIVATE_QUERY_MARKER', 'limit': 5, 'principal': ACTOR},
                          error=RuntimeError('PRIVATE_ERROR_MARKER'))
            self.assertEqual(len(captured), 2)
            payload = json.dumps(captured)
            for marker in ('PRIVATE_TRACE_MARKER', 'PRIVATE_QUERY_MARKER', 'PRIVATE_ERROR_MARKER', ACTOR.agent,
                           response['results'][0]['id']):
                self.assertNotIn(marker, payload)
            self.assertEqual(captured[-1]['error_type'], 'RuntimeError')
            self.assertEqual(captured[-1]['limit'], 5)
            self.assertNotIn('task_success', payload)


if __name__ == '__main__':
    unittest.main()
