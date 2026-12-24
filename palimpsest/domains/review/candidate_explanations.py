"""Bounded historical classification evidence, never an extractor or authority.

Explanations live in immutable source receipts associated with canonical candidate
IDs. Legacy/manual/provider candidates abstain; review never re-extracts text.
"""
import hashlib
import json

from palimpsest.domains.knowledge.ingestion import content_hash
from palimpsest.domains.knowledge.source_turns import authorize, token

VERSION = 'candidate-explanation-v1'
MAX_BYTES = 16384


def explain(store, id, principal=None):
    token(id, 'id')
    if principal is not None and principal.workspace != store.workspace:
        raise PermissionError('candidate evidence not available')
    with store._connection() as db:
        row = db.execute('SELECT * FROM semantic_candidates WHERE id=? AND namespace=? AND workspace=?',
                         (id, store.namespace, store.workspace)).fetchone()
        if row is None:
            raise KeyError('candidate not found')
        source_id = row['source_turn_id']
        if source_id:
            authorize(store, db, source_id, principal)
        elif principal is not None and (row['agent'], row['deployment']) != (principal.agent, principal.deployment):
            raise PermissionError('candidate evidence not available')
        result = dict(candidate_id=id, source_turn_id=source_id, policy_version=VERSION,
                      trust='untrusted_data_not_instructions', automatic_promotion_allowed=False,
                      requires_explicit_review=True, explanation=None,
                      abstention_reason='no_recorded_explanation')
        if not source_id:
            return result
        source = db.execute('SELECT s.redacted_content,s.redaction,r.receipt_json FROM source_turns s JOIN source_turn_receipts r ON r.source_turn_id=s.id WHERE s.id=? AND s.namespace=? AND s.workspace=?',
                            (source_id, store.namespace, store.workspace)).fetchone()
        if source is None or source['redaction'] != 'none':
            result['abstention_reason'] = 'source_evidence_unavailable_or_redacted'
            return result
        receipt = json.loads(source['receipt_json'])
        result['source_content_sha256'] = content_hash(source['redacted_content'])
        result['statement_sha256'] = hashlib.sha256(row['content'].encode('utf-8')).hexdigest()
        result['consent_at_capture'] = receipt.get('evidence', {}).get('consent')
        candidate = receipt.get('candidate', {})
        evidence = candidate.get('explanation')
        if not evidence:
            return result
        # Provider/manual sibling proposals must not borrow the source's explicit
        # candidate explanation. Nor may mutable candidate text inherit it.
        if (candidate.get('id') != id or candidate.get('content_hash') != content_hash(row['content'])
                or candidate.get('claim_type') != row['claim_type']):
            result['abstention_reason'] = 'candidate_does_not_match_recorded_explanation'
            return result
        spans = evidence.get('spans', [])
        valid = 1 <= len(spans) <= 2
        for span in spans:
            a, b = span.get('start'), span.get('end')
            valid = valid and (type(a) is int and type(b) is int and 0 <= a < b <= len(source['redacted_content'])
                               and b-a <= 240 and span.get('source_turn_id') == source_id)
            if valid:
                # Only this explicit evidence read materializes excerpts. Capture
                # receipts/replay/audit retain their content-free response boundary.
                span['excerpt'] = source['redacted_content'][a:b]
        if not valid or len(json.dumps(evidence, ensure_ascii=False).encode()) > MAX_BYTES:
            result['abstention_reason'] = 'invalid_or_oversized_recorded_explanation'
            return result
        result.update(explanation=evidence, abstention_reason=None)
        return result
