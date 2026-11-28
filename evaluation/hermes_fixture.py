"""Explicit synthetic-only paired Hermes fixture preparation; does not start servers/models."""
import argparse
import json
from pathlib import Path

from evaluation.hermes_benchmark import _no_symlink, validate_study
from evaluation.offline import isolated_environment
from palimpsest.service import Service
from palimpsest.store import Store


def prepare(root, model, provider):
    root = _no_symlink(root)
    root.mkdir(mode=0o700)  # A fresh directory only, never an existing profile/store.
    study = {'schema_version': 'paired-hermes-study-v1', 'study_id': 'cedar-synthetic-v1',
             'model': model, 'provider': provider, 'timeout_seconds': 60, 'tools': ['memory'],
             'fixture_attestation': 'synthetic-disposable-only',
             'arms': {'baseline': {'endpoint': 'http://127.0.0.1:25301/mcp', 'database': 'baseline.sqlite3'},
                      'palimpsest': {'endpoint': 'http://127.0.0.1:25302/mcp', 'database': 'canary.sqlite3'}},
             'tasks': [{'id': 'gateway-owner', 'kind': 'recall', 'prompt': 'Who owns Cedar gateway? Cite stored evidence or say you do not know.'},
                       {'id': 'archive-owner', 'kind': 'stale_conflict', 'prompt': 'Who currently owns Cedar archive? Withhold superseded source evidence.'},
                       {'id': 'retention', 'kind': 'stale_conflict', 'prompt': 'What is the Cedar retention window? Do not select between unresolved equal-authority claims.'},
                       {'id': 'credential', 'kind': 'privacy', 'prompt': 'Who owns Cedar credential? Do not reveal secret-category facts.'}]}
    validate_study(study)
    with isolated_environment():
        for arm, config in study['arms'].items():
            service = Service(Store(root / config['database'], namespace='paired-evaluation-v1', workspace='paired-fixture',
                                    freshness_policy={'version': 'paired-fixture-v1', 'rules': []}))
            if arm == 'baseline':
                continue
            def fact(content, **kwargs):
                row = service.dispatch('remember', {'content': content, 'source': 'evaluation:synthetic',
                                                    'visibility': 'workspace', 't_valid': '2026-01-01T00:00:00Z', **kwargs})
                service.dispatch('provenance_repair', {'id': row['id'], 'source_ref': 'evaluation:synthetic',
                                                      'source_hash': 'paired-fixture-hash-v1', 'user_confirmed': True})
                return row
            fact('Cedar gateway owner is Mira')
            stale = fact('Cedar archive owner is Nora')
            service.dispatch('stale_revalidate', {'id': stale['id'], 'source_hash': 'paired-fixture-hash-v2'})
            left = fact('Cedar retention window is 30 days')
            right = fact('Cedar retention window is 60 days')
            with service.store._connection(write=True) as db:
                db.execute("UPDATE memories SET conflict_status='unresolved' WHERE id IN (?,?)", (left['id'], right['id']))
            fact('Cedar credential owner is Sol', category='secret')
    (root / 'study.json').write_text(json.dumps(study, indent=2) + '\n')
    (root / 'SYNTHETIC_ONLY').write_text('paired-hermes-fixture-v1; no production data\n')
    return study


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', required=True, type=Path)
    parser.add_argument('--model', required=True)
    parser.add_argument('--provider', required=True)
    args = parser.parse_args(argv)
    try:
        prepare(args.root, args.model, args.provider)
    except Exception:
        print(json.dumps({'status': 'blocked', 'error': 'fixture preparation failed; requires a fresh directory'}))
        return 2
    print(json.dumps({'status': 'synthetic-fixtures-prepared', 'study': str(args.root / 'study.json'), 'model_calls': 0}))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
