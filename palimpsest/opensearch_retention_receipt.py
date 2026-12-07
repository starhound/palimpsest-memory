"""Read request-scoped evidence of per-record authority retention writes."""
from __future__ import annotations

from .opensearch_authority import (
    _ID,
    _RETENTION_BATCH_MAX,
    _RETENTION_VERSION,
    _digest,
    _string,
)
from .temporal import STAMP

_SOURCE_FIELDS = ('namespace', 'workspace', 'state', 'revision', 'expires_at',
                  'retention_request_id', 'retention_receipt')


def _candidates(store, terms):
    response = store.backend._request('POST', '/_search?allow_partial_search_results=false', {
        'size': _RETENTION_BATCH_MAX + 1,
        '_source': False,
        'track_total_hits': False,
        'seq_no_primary_term': True,
        'query': {'bool': {'filter': [{'term': {key: value}} for key, value in terms.items()]}},
    })
    if not isinstance(response, dict):
        raise RuntimeError('OpenSearch retention receipt search was incomplete')
    shards, result = response.get('_shards'), response.get('hits')
    hits = result.get('hits') if isinstance(result, dict) else None
    if (response.get('timed_out') is not False or response.get('terminated_early', False) is not False
            or not isinstance(shards, dict) or type(shards.get('failed')) is not int
            or shards['failed'] != 0 or not isinstance(hits, list)):
        raise RuntimeError('OpenSearch retention receipt search was incomplete')
    if len(hits) > _RETENTION_BATCH_MAX:
        raise RuntimeError('OpenSearch retention receipt exceeds bounded batch')

    versions = {}
    for hit in hits:
        if not isinstance(hit, dict):
            raise RuntimeError('invalid OpenSearch retention receipt hit')
        ident, seq, term = hit.get('_id'), hit.get('_seq_no'), hit.get('_primary_term')
        if (hit.get('_index') != store.backend.index or not isinstance(ident, str) or not _ID.fullmatch(ident)
                or ident in versions or type(seq) is not int or seq < 0 or type(term) is not int or term < 1):
            raise RuntimeError('invalid OpenSearch retention receipt hit')
        versions[ident] = (seq, term)
    return versions


def retention_receipt(store, request_id):
    """Report observed tombstones in a verified OpenSearchAuthority scope.

    `partial` means fewer matching tombstones were observed than the count
    embedded in each tombstone; execution may still be in flight. `not_found`
    means no visible receipt, including for a zero-record execution. Neither
    result authorizes a retry. This is not a transactional batch or audit proof.
    """
    _string(request_id, 'request id', 256)
    store.verify()
    scope = dict(store.scope)
    token = _digest(store.namespace, store.workspace, request_id)
    versions = _candidates(store, {**scope, 'state': 'expired', 'retention_request_id': token})
    receipts = []
    digest, expected = None, None
    if versions:
        ids = sorted(versions)
        response = store.backend._request(
            'POST', '/_mget?realtime=true&_source_includes=' + ','.join(_SOURCE_FIELDS), {'ids': ids})
        docs = response.get('docs') if isinstance(response, dict) else None
        if not isinstance(docs, list) or len(docs) != len(ids):
            raise RuntimeError('OpenSearch retention receipt readback was incomplete')
        for ident, doc in zip(ids, docs, strict=True):
            row = doc.get('_source') if isinstance(doc, dict) else None
            if (not isinstance(row, dict) or 'error' in doc or row.get('state') != 'expired'
                    or row.get('retention_request_id') != token
                    or not store._current(doc, ident, active_only=False)
                    or (doc['_seq_no'], doc['_primary_term']) != versions[ident]):
                raise RuntimeError('invalid OpenSearch retention receipt readback')
            receipt = row['retention_receipt']
            if len(receipt['digest']) != 64 or not STAMP.fullmatch(row['expires_at']):
                raise RuntimeError('invalid OpenSearch retention receipt metadata')
            binding = (receipt['digest'], receipt['count'])
            if expected is None:
                digest, expected = binding
            if binding != (digest, expected) or len(ids) > expected:
                raise RuntimeError('inconsistent OpenSearch retention receipt binding or count')
            # Never forward even the entire inner receipt: it is an unindexed object.
            receipts.append({'id': ident, 'revision': row['revision'], 'expires_at': row['expires_at']})

    store.verify()
    observed = len(receipts)
    status = 'not_found' if expected is None else 'applied' if observed == expected else 'partial'
    return {'contract_version': _RETENTION_VERSION, 'scope': scope, 'request_id': request_id,
            'status': status, 'counts': {'tombstoned': observed, 'expected': expected},
            'receipt_digest': digest, 'receipts': receipts}
