#!/usr/bin/env python3
"""Exercise project ingestion -> reviewed memory -> code link in a disposable repo.

No caller paths, production database, model calls, or repository code execution.
The statement is an explicit synthetic review fixture, not inferred architecture.
"""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def run_lab():
    # The lab owns its process. Never inherit live optional-provider activation.
    for key in tuple(os.environ):
        if key.startswith(('REMOTE_GPU_', 'PALIMPSEST_')):
            os.environ.pop(key)
    from contracts.operations import IdempotencyConflict
    from palimpsest.identity import Identity
    from palimpsest.service import Service
    from palimpsest.store import Store

    with tempfile.TemporaryDirectory(prefix='palimpsest-project-lab-') as directory:
        root = Path(directory)
        repo = root / 'cedar'
        repo.mkdir()

        def git(*args):
            return subprocess.check_output(['git', '-C', str(repo), *args],
                                           stderr=subprocess.DEVNULL, text=True).strip()

        git('init', '-q')
        source = 'def retry_budget():\n    return 3\n'
        (repo / 'policy.py').write_text(source)
        git('add', 'policy.py')
        git('-c', 'user.name=Lab', '-c', 'user.email=lab@example.invalid',
            'commit', '-qm', 'Synthetic policy')
        db = root / 'memory.sqlite3'
        owner = Identity('project-reviewer', 'lab', 'cedar')
        svc = Service(Store(db, namespace='lab', workspace='cedar'), require_principal=True)

        def call(op, **args):
            return svc.dispatch(op, args, principal=owner)

        indexed = call('code_index_repository', path=str(repo))
        revision = indexed['revision']
        statement = 'Cedar retry_budget returns a retry budget of three.'
        evidence = json.dumps({'repository': 'cedar', 'revision': revision,
                               'path': 'policy.py', 'line': 1,
                               'sha256': hashlib.sha256(source.encode()).hexdigest(),
                               'source_text': source}, sort_keys=True)
        policy = call('capture_consent_inspect')
        call('capture_consent_set', state='active', denied_categories=[], retention='durable',
             existing_history='retain', source='synthetic-lab-opt-in', expected_version=policy['version'])
        proposed = call('candidate_propose_batch', content=evidence,
                        source='project-lab:' + revision, facts=[statement], category='project')
        candidate = proposed['candidates'][0]['id']
        before = len(call('list_facts')['results'])
        refused = False
        try:
            call('candidate_approve', id=candidate)
        except PermissionError:
            refused = True
        wrong_refused = False
        try:
            call('candidate_review_approve', id=candidate,
                 confirmed_content_sha256=hashlib.sha256(b'wrong statement').hexdigest())
        except IdempotencyConflict:
            wrong_refused = True
        approval_args = {'id': candidate, 'confirmed_content_sha256': hashlib.sha256(statement.encode()).hexdigest()}
        approved = call('candidate_review_approve', **approval_args)
        replay = call('candidate_review_approve', **approval_args)
        memory_id = approved['memory_id']
        link = call('code_link_memory', memory_id=memory_id, repository=str(repo),
                    path='policy.py', line=1, revision=revision)
        fresh = Service(Store(db, namespace='lab', workspace='cedar'), require_principal=True)
        recalled = fresh.dispatch('search', {'query': 'Cedar retry_budget', 'limit': 5}, principal=owner)
        foreign = Service(Store(db, namespace='lab', workspace='other'), require_principal=True)
        foreign_rows = foreign.dispatch('search', {'query': 'Cedar retry_budget'},
                                        principal=Identity('project-reviewer', 'lab', 'other'))
        # Explicit re-index invalidates the source link. It does NOT pretend to
        # correct the human-approved statement or delete its immutable evidence.
        (repo / 'policy.py').write_text('def retry_budget():\n    return 5\n')
        call('code_refresh', repository=str(repo))
        links = call('code_memory_links', memory_id=memory_id)['results']
        changed = next(row for row in links if row['memory_id'] == memory_id)
        after = len(call('list_facts')['results'])
        current = call('inspect', id=memory_id)
        call('forget', id=memory_id)
        forgotten = call('search', query='Cedar retry_budget', limit=5)
        report = {'synthetic_only': True, 'network_used': False, 'production_db_used': False,
                  'facts_before_review': before, 'facts_after_review': after,
                  'unreviewed_approval_refused': refused, 'wrong_statement_refused': wrong_refused,
                  'review_replay_same_memory': replay['memory_id'] == memory_id,
                  'initial_link_status': link['status'], 'refreshed_link_status': changed['status'],
                  'fresh_session_recall': memory_id in json.dumps(recalled),
                  'foreign_workspace_empty': not foreign_rows['results'],
                  'after_forget_empty': not forgotten['results'],
                  'source_change_automatically_rewrites_memory': current['content'] != statement}
        return report


def main():
    print(json.dumps(run_lab(), indent=2))


if __name__ == '__main__':
    main()
