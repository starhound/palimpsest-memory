"""Explicit receipt-bound candidate capture (native replacement for Mem0).

The caller supplies the source turn *and* the explicit statements it wants
proposed as candidates.  There is no model, no semantic parser and no network:
Palimpsest does not guess what a turn means.  Every statement is redacted,
bound to the immutable source-turn receipt, consent-gated under the receipt's
owner, replay-protected and enqueued strictly as a reviewable proposal.
Approval remains a separate, audited operation.
"""
import hashlib
import json
from typing import Any, Dict, List, Optional

from palimpsest.redaction import redact, safe_metadata

EXTRACTOR_VERSION = 'explicit-batch-v1'
MAX_CONTENT = 32768
MAX_FACTS = 100


def _blocked(policy, why, replay_protected=True):
    return dict(status='blocked', extracted_count=0, enqueued_count=0, candidates=[], model_used='none',
                blocker_reason=why, consent_version=policy['version'], replay_protected=replay_protected)


def propose_candidates(store, content: str, source: str, facts: List[str], category: str = 'general',
                       agent: Optional[str] = None, deployment: Optional[str] = None, session: Optional[str] = None,
                       principal=None) -> Dict[str, Any]:
    if principal is not None:
        agent, deployment = principal.agent, principal.deployment
    from .capture_consent import inspect, owner_key, reason
    owner = owner_key(store, principal, agent or 'anonymous')

    def consent_block():
        with store._connection() as db:
            policy = inspect(store, db, owner)
            why = reason(policy, category)
        return _blocked(policy, why) if why else None

    denied = consent_block()
    if denied:
        return denied
    # 1. Bounds before any persistence.
    if not isinstance(content, str) or not 1 <= len(content) <= MAX_CONTENT:
        raise ValueError(f'content length must be between 1 and {MAX_CONTENT} characters')
    if not isinstance(source, str) or not 1 <= len(source) <= 512:
        raise ValueError('source must be a string between 1 and 512 characters')
    if not isinstance(category, str) or not 1 <= len(category) <= 64:
        raise ValueError('category must be a string between 1 and 64 characters')
    if not isinstance(facts, (list, tuple)) or not 1 <= len(facts) <= MAX_FACTS:
        raise ValueError(f'facts must be a list of 1 to {MAX_FACTS} explicit statements')
    for fact in facts:
        if not isinstance(fact, str) or not fact.strip() or len(fact) > MAX_CONTENT:
            raise ValueError('each fact must be nonempty bounded text')
    safe_metadata(source=source, category=category, agent=agent, deployment=deployment, session=session)

    # 2. Immutable source evidence through the Store receipt API (redacts itself).
    conversation_id, turn_id = source.split(':', 1) if ':' in source else ('explicit', source)
    session_id = session or 'explicit-default'
    turn = store.ingest_turn(conversation_id=conversation_id, session_id=session_id, turn_id=turn_id, content=content,
                             actor=agent or 'anonymous', extractor_version=EXTRACTOR_VERSION, principal=principal)
    if turn['status'] == 'blocked':
        with store._connection() as db:
            policy = inspect(store, db, owner)
        return _blocked(policy, turn['reason'])
    source_turn_id = turn['source_turn_id']
    source_hash = turn['evidence']['content_hash']

    # 3. Proposals commit atomically against the latest consent version.
    with store.transaction():
        denied = consent_block()
        if denied:
            return denied
        enqueued = []
        skipped_redacted = 0
        for fact in facts:
            redacted_fact, hit = redact(fact)
            if hit:
                # A statement that itself carries a secret is never proposed, even redacted.
                skipped_redacted += 1
                continue
            fact_hash = hashlib.sha256(redacted_fact.encode('utf-8')).hexdigest()[:16]
            provenance = json.dumps({'source': source, 'source_hash': source_hash, 'source_turn_id': source_turn_id,
                                     'extractor': EXTRACTOR_VERSION, 'scope': f'{store.namespace}/{store.workspace}',
                                     'principal': agent or 'anonymous'}, sort_keys=True)
            request_id = hashlib.sha256(
                f'explicit:{store.namespace}:{store.workspace}:{session_id}:{source}:{source_hash}:{fact_hash}'.encode()).hexdigest()
            enqueued.append(store.candidate_enqueue(content=redacted_fact, source=f'explicit:{source}', category=category,
                                                    agent=agent, deployment=deployment, session=session_id,
                                                    provenance=provenance, request_id=request_id,
                                                    source_turn_id=source_turn_id))
    return {'status': 'ok', 'extracted_count': len(facts), 'enqueued_count': len(enqueued), 'skipped_redacted': skipped_redacted,
            'candidates': enqueued, 'model_used': 'none', 'extractor': EXTRACTOR_VERSION, 'source_turn_id': source_turn_id,
            'blocker_reason': None, 'replay_protected': True, 'durable_facts_created': 0}
