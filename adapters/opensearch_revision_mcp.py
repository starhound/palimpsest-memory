"""Read-only MCP correction history for the OpenSearch authority.

The response has SQLite's public correction-history keys, not its event-ledger
semantics. Both fact IDs name the same authority document; event IDs identify
derived edges, and actor and request ID are not recorded by this store. Content
hashes describe the verified readback, not independent historical attestations.
Effective times use stored OpenSearch spellings. Legacy snapshots with missing
validity cannot yield a complete field diff, and a successor's commit time may
be lost to a retention edit. There is no event ledger to consult after a
payload is forgotten or expired.
"""
from __future__ import annotations

import hashlib
from itertools import pairwise
from typing import Annotated, Any

from mcp.types import ToolAnnotations
from pydantic import Field

from palimpsest.correction_diff import field_diff
from palimpsest.opensearch_authority import _digest
from palimpsest.temporal import instant_value

_POLICY = 'opensearch-correction-readback-v1'


def _read_retained(authority, ident):
    # _read checks concrete index, ID, scope, CAS token and document shape.
    try:
        doc = authority._read(ident)
    except TypeError:
        raise RuntimeError('invalid OpenSearch revision readback') from None
    if doc is None or doc['_source']['state'] != 'active':
        raise ValueError('memory not available')
    if '_shards' in doc:
        shards = doc['_shards']
        if not isinstance(shards, dict) or type(shards.get('failed')) is not int or shards['failed'] != 0:
            raise RuntimeError('incomplete OpenSearch revision readback')
    if not authority._not_expired(doc['_source']):
        raise ValueError('memory not available')
    return doc


def _confirm_retained(authority, ident, original):
    # Check again before releasing a prepared payload. This is a per-document
    # readback guard, not a lock against writes after that readback.
    current = _read_retained(authority, ident)
    authority.verify()
    if current != original:
        raise RuntimeError('OpenSearch revision changed during readback')
    if not authority._not_expired(current['_source']):
        raise ValueError('memory not available')


def inspect_retained(authority, ident):
    """Expiry-aware replacement for the authority app's history-bearing inspect."""
    authority.verify()
    doc = _read_retained(authority, ident)
    row = doc['_source']
    result = {**authority._public(ident, row), 'history': list(row.get('history', []))}
    _confirm_retained(authority, ident, doc)
    return result


def _revisions(row):
    history = row.get('history', [])
    temporal = {item['revision']: item for item in row.get('temporal_history', [])}
    revisions = []
    previous = 0
    for snapshot in [*history, row]:
        revision = snapshot['revision']
        if revision <= previous or snapshot['category'] != row['category']:
            raise RuntimeError('invalid OpenSearch revision order or category')
        previous = revision
        tip = snapshot is row
        times = row if tip else temporal.get(revision, {})
        start, end = times.get('valid_from'), times.get('valid_to')
        start_value, end_value = instant_value(start), instant_value(end)
        if ((start is not None and start_value is None) or (end is not None and end_value is None)
                or (not tip and times and end is None)
                or (start_value is not None and end_value is not None and end_value < start_value)):
            raise RuntimeError('invalid OpenSearch revision interval')
        revisions.append({'revision': revision, 'updated_at': snapshot['updated_at'],
                          'content': snapshot['content'], 'source': snapshot['source'],
                          'category': snapshot['category'], 'status': 'active' if tip else 'superseded',
                          't_valid': start, 't_invalid': end})
    return revisions


def correction_history(authority, ident, limit=50):
    """Project retained snapshots in causal order; CAS version gaps are not edges."""
    if type(limit) is not int or not 1 <= limit <= 500:
        raise ValueError('limit must be between 1 and 500')
    authority.verify()
    doc = _read_retained(authority, ident)
    scope = dict(authority.scope)
    revisions = _revisions(doc['_source'])
    events = []
    for i, (before, after) in enumerate(pairwise(revisions)):
        closed, opened = before['t_invalid'], after['t_valid']
        if closed is not None and opened is not None and instant_value(closed) != instant_value(opened):
            raise RuntimeError('inconsistent OpenSearch correction boundary')
        if i >= limit:
            continue
        # Retention edits replace the successor's revision/updated_at without
        # adding an edge. Don't report that timestamp as the correction time.
        created_at = after['updated_at'] if after['revision'] == before['revision'] + 1 else None
        if instant_value(created_at) is None:
            created_at = None
        events.append({
            'event_id': _digest(_POLICY, scope['namespace'], scope['workspace'], ident, before['revision']),
            **scope, 'old_fact_id': ident, 'new_fact_id': ident,
            'old_source': before['source'], 'source_ref': after['source'],
            'old_content_sha256': hashlib.sha256(before['content'].encode('utf-8')).hexdigest(),
            'new_content_sha256': hashlib.sha256(after['content'].encode('utf-8')).hexdigest(),
            'actor': None, 'request_id': None, 'policy_version': _POLICY,
            'effective_at': opened or closed, 'created_at': created_at,
            'field_diff': field_diff(before, after, retained=closed is not None and opened is not None),
        })
    event_count = len(revisions) - 1
    _confirm_retained(authority, ident, doc)
    return {'contract_version': 'correction-lineage-v1', 'fact_id': ident, 'chain_root': ident,
            'scope': scope, 'events': events, 'event_count': event_count, 'truncated': event_count > limit}


def register_revision_tools(server, authority, *, invoke):
    """Call with AuthorityToolServer, its scoped store and authenticated run hook.

    Register before serving MCP. If the history-bearing ``memory_inspect`` is
    exposed, change its existing binding to
    ``await invoke(inspect_retained, authority, id, operation='inspect')``.
    This registrar does not replace existing tools or install auth middleware.
    History omits the operation keyword because the base usage counter has no
    history dimension.
    """
    @server.tool(annotations=ToolAnnotations.model_validate({'readOnlyHint': True}))
    async def memory_correction_history(
        id: str, limit: Annotated[int, Field(ge=1, le=500, strict=True)] = 50,
    ) -> dict[str, Any]:
        """Read retained correction edges in the current authority scope."""
        return await invoke(correction_history, authority, id, limit)
