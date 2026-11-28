"""Reproducible synthetic diversity observations; never usefulness/entailment labels."""
import json
import os
from pathlib import Path
import tempfile
import uuid
from unittest.mock import patch

from .identity import Identity
from .service import Service
from .store import Store
from .result_diversity import DEFAULTS
from .negative_query_evaluation import run_negative_query_evaluation


def run_evaluation():
    report = {'version': 'diversity-evaluation-v2', 'policy': dict(DEFAULTS),
              'mode': 'isolated_synthetic_offline', 'usefulness': 'not_measured',
              'interfaces': {}}
    with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {
            'PALIMPSEST_EMBEDDING_ENABLED': '0', 'PALIMPSEST_MEMORY_BACKEND': 'deterministic',
            'LANGFUSE_ENABLED': '0'}):
        store = Store(Path(directory) / 'memory.db', namespace='eval', workspace='eval',
                      freshness_policy={'version': 'eval', 'rules': []})
        service = Service(store, require_principal=True)
        principal = Identity('reader', 'test', 'eval')
        labels = {}
        variants = [(engine, database) for engine in ('SQLite', 'sqlite3')
                    for database in ('db', 'database')]
        fixtures = [(f'Cedar backup uses {engine} durable local {database} replica' + '.' * (i + 1),
                     'source:a', 'sqlite-a') for i, (engine, database) in enumerate(variants * 2)]
        fixtures += [('Cedar backup uses SQLite durable local db replica', 'source:b', 'sqlite-b'),
                     ('Cedar backup uses PostgreSQL durable local database replica', 'source:a', 'postgres-a'),
                     ('Cedar backup recovery requires offline checksum validation', 'source:a', 'recovery-a')]
        # Stable real UUIDs make BM25 tie ordering reproducible, not mocked rows.
        for index, (text, source, label) in enumerate(fixtures, 1):
            with patch('palimpsest.store.uuid.uuid4', return_value=uuid.UUID(int=index)):
                row = store.remember(text, source, t_valid='2000-01-01T00:00:00Z')
            store.provenance_repair(row['id'], source_ref='evaluation:diversity-fixture')
            labels[row['id']] = label
        targets = set(labels.values())
        for interface in ('store.search', 'store.search_hybrid', 'service.search', 'service.search_hybrid'):
            def retrieve(query, policy=None, limit=4):
                args = dict(query=query, limit=limit)
                if policy is not None:
                    args['diversity_policy'] = policy
                if interface.startswith('service.'):
                    return service.dispatch(interface.split('.')[1], args, principal=principal)['results']
                return getattr(store, interface.split('.')[1])(**args, principal=principal)
            observations = {}
            for name, policy in (('baseline', None),
                                 ('legacy', {'version': 'result-diversity-v1'}), ('diverse', {})):
                rows = retrieve('Cedar backup', policy)
                recalled = {labels[r['id']] for r in rows}
                negative_queries = ['Cedar backup encryption key', 'Cedar backup azimuth', 'the and who']
                unsupported = sum(len(retrieve(q, policy)) for q in negative_queries)
                observations[name] = {
                    'recall': {'expected_evidence_groups': len(targets), 'recalled_evidence_groups': len(recalled),
                               'evidence_group_recall': len(recalled) / len(targets)},
                    'diversity': {'distinct_source_labels': len({r['source'] for r in rows}),
                                  'distinct_evidence_groups': len(recalled),
                                  'redundant_group_slots': len(rows) - len(recalled)},
                    'unsupported_results': {'negative_queries': len(negative_queries), 'returned': unsupported},
                    'returned_groups': [labels[r['id']] for r in rows], 'result_count': len(rows)}
            observations['delta'] = {
                'recall': observations['diverse']['recall']['evidence_group_recall'] - observations['baseline']['recall']['evidence_group_recall'],
                'diversity_source_labels': observations['diverse']['diversity']['distinct_source_labels'] - observations['baseline']['diversity']['distinct_source_labels'],
                'unsupported_results': observations['diverse']['unsupported_results']['returned'] - observations['baseline']['unsupported_results']['returned']}
            observations['legacy_delta'] = {
                'recall': observations['diverse']['recall']['evidence_group_recall'] - observations['legacy']['recall']['evidence_group_recall'],
                'diversity_source_labels': observations['diverse']['diversity']['distinct_source_labels'] - observations['legacy']['diversity']['distinct_source_labels'],
                'unsupported_results': observations['diverse']['unsupported_results']['returned'] - observations['legacy']['unsupported_results']['returned']}
            # A deliberately strict floor exposes recall loss rather than hiding it.
            strict = retrieve('Cedar backup', {'relevance_floor': 1.0}, limit=11)
            observations['strict_floor'] = {'result_count': len(strict),
                'evidence_group_recall': len({labels[r['id']] for r in strict}) / len(targets)}
            report['interfaces'][interface] = observations
        search, hybrid = Store.search, Store.search_hybrid
        def diverse_search(store, *args, **kwargs):
            kwargs.setdefault('diversity_policy', {})
            return search(store, *args, **kwargs)
        def diverse_hybrid(store, *args, **kwargs):
            kwargs.setdefault('diversity_policy', {})
            return hybrid(store, *args, **kwargs)
        with patch.object(Store, 'search', diverse_search), patch.object(Store, 'search_hybrid', diverse_hybrid):
            negative = run_negative_query_evaluation()
        report['unchanged_negative_corpus'] = {'passed': negative['passed'],
            'dataset_sha256': negative['dataset_sha256'],
            'interfaces': {key: {'negative_metrics': value['negative_metrics'], 'control_metrics': value['control_metrics']}
                           for key, value in negative['interfaces'].items()}}
    return report


if __name__ == '__main__':
    print(json.dumps(run_evaluation(), indent=2, sort_keys=True))
