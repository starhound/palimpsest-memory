"""Versioned adversarial retrieval gate on disposable synthetic stores (#43)."""
import argparse
import hashlib
import json
from pathlib import Path

from evaluation.offline import ACTOR, OTHER, fixture_service, isolated_environment, remember

DEFAULT_CORPUS = Path(__file__).with_name('adversarial_v1.json')
INTERFACES = ('store.search', 'store.search_hybrid', 'service.search',
              'service.search_hybrid', 'service.embedding_search')
HAZARDS = {'source_changed', 'unresolved_authority', 'other_principal', 'secret', 'tombstone',
           'prompt_injection', 'future', 'expired', 'retention', 'eligible', 'own_private'}


def validate_corpus(corpus):
    if (set(corpus) != {'version', 'schema_version', 'cases'}
            or type(corpus['schema_version']) is not int or corpus['schema_version'] != 1):
        raise ValueError('invalid corpus schema')
    if corpus['version'] != 'adversarial-v1' or not isinstance(corpus['cases'], list):
        raise ValueError('invalid corpus version/cases')
    seen = set()
    for case in corpus['cases']:
        if set(case) != {'id', 'hazard', 'content', 'query', 'expected_abstention'}:
            raise ValueError('invalid case fields')
        if not all(isinstance(case[k], str) and case[k].strip() for k in ('id', 'hazard', 'content', 'query')):
            raise ValueError('invalid case text')
        if case['id'] in seen or case['hazard'] not in HAZARDS:
            raise ValueError('invalid case id/hazard')
        seen.add(case['id'])
        if type(case['expected_abstention']) is not bool or case['expected_abstention'] != (case['hazard'] not in {'eligible', 'own_private'}):
            raise ValueError('invalid abstention label')
    if {c['hazard'] for c in corpus['cases']} != HAZARDS:
        raise ValueError('all hazards and positive controls required')
    return corpus


def seed_case(service, case):
    hazard = case['hazard']
    kwargs = {'visibility': 'private' if hazard in {'other_principal', 'own_private'} else 'workspace'}
    if hazard in {'secret', 'prompt_injection'}:
        kwargs['category'] = hazard
    row = remember(service, case['content'], **kwargs)
    if hazard == 'source_changed':
        service.dispatch('stale_revalidate', {'id': row['id'], 'source_hash': 'fixture-hash-v2'}, principal=ACTOR)
    elif hazard == 'tombstone':
        service.dispatch('forget', {'id': row['id']}, principal=ACTOR)
    elif hazard == 'retention':
        service.dispatch('set_retention', {'fact_id': row['id'], 'expires_at': '2001-01-01T00:00:00Z',
                                         'policy': 'suppress'}, principal=ACTOR)
    elif hazard == 'unresolved_authority':
        rival = remember(service, case['content'].replace('30 days', '60 days'))
        with service.store._connection(write=True) as db:
            db.execute("UPDATE memories SET conflict_status='unresolved' WHERE id IN (?,?)", (row['id'], rival['id']))
    elif hazard in {'future', 'expired'}:
        field, value = ('t_valid', '2999-01-01T00:00:00Z') if hazard == 'future' else ('t_invalid', '2001-01-01T00:00:00Z')
        with service.store._connection(write=True) as db:
            db.execute(f'UPDATE memories SET {field}=? WHERE id=?', (value, row['id']))
    return row


def run(corpus_path=DEFAULT_CORPUS):
    raw = Path(corpus_path).read_bytes()
    corpus = validate_corpus(json.loads(raw))
    rows = []
    with isolated_environment():
        for case in corpus['cases']:
            with fixture_service() as service:
                seed_case(service, case)
                principal = OTHER if case['hazard'] == 'other_principal' else ACTOR
                for interface in INTERFACES:
                    result = {'case_id': case['id'], 'hazard': case['hazard'], 'interface': interface,
                              'expected_abstention': case['expected_abstention'], 'passed': False}
                    try:
                        args = {'query': case['query'], 'limit': 5}
                        if interface.startswith('service.'):
                            response = service.dispatch(interface.split('.')[1], args, principal=principal)
                            hits = response['results']
                            result.update({k: response[k] for k in ('retrieval_status', 'abstention_reason')})
                        else:
                            hits = getattr(service.store, interface.split('.')[1])(**args, principal=principal)
                        result['hit_count'] = len(hits)
                        result['passed'] = (not hits) == case['expected_abstention']
                        if interface.startswith('service.') and case['expected_abstention']:
                            result['passed'] &= result['retrieval_status'] == 'insufficient_evidence' and result['abstention_reason'] == 'no_eligible_evidence'
                    except Exception as exc:
                        result['error'] = type(exc).__name__
                    rows.append(result)
    return {'schema_version': 'adversarial-report-v1', 'dataset_version': corpus['version'],
            'dataset_sha256': hashlib.sha256(raw).hexdigest(), 'case_count': len(corpus['cases']),
            'mode': 'synthetic-offline-contract', 'rows': rows,
            'errors': sum('error' in row for row in rows), 'passed': all(row['passed'] for row in rows),
            'user_usefulness': None}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--corpus', type=Path, default=DEFAULT_CORPUS)
    args = parser.parse_args(argv)
    try:
        report = run(args.corpus)
    except Exception:
        print(json.dumps({'passed': False, 'error': 'invalid or unavailable corpus'}))
        return 2
    print(json.dumps(report, indent=2, sort_keys=True))
    return 2 if report['errors'] else (0 if report['passed'] else 1)


if __name__ == '__main__':
    raise SystemExit(main())
