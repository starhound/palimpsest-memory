"""Future runtime metric wire contract, not an installed exporter (#48)."""

SCHEMA = 'privacy-safe-metrics-v2'
LABELS = {
    'retrieval_total': {'outcome': {'supported', 'abstained', 'error'}},
    'lifecycle_mutations_total': {'operation': {'remember', 'correct', 'forget', 'retention_execute'},
                                  'outcome': {'ok', 'error'}},
    'component_available': {'component': {'core_store', 'vector'}},
    'stale_suppressed_total': {'reason': {'stale_or_inactive', 'stale_superseded', 'stale_unverifiable'}},
}


def validate_metrics(payload):
    """Only enumerated, content/identifier-free aggregate series may cross this boundary.

    Scope is selected by the authenticated collector, never encoded as an arbitrary
    label. This validates the proposed wire contract; it does not emit live metrics.
    """
    if not isinstance(payload, dict) or set(payload) != {'schema_version', 'series'} or payload['schema_version'] != SCHEMA:
        raise ValueError('invalid metrics schema')
    if not isinstance(payload['series'], list) or not payload['series'] or len(payload['series']) > 100:
        raise ValueError('invalid metrics series')
    seen = set()
    for row in payload['series']:
        if not isinstance(row, dict) or set(row) != {'name', 'labels', 'value'} or row['name'] not in LABELS:
            raise ValueError('unknown metric')
        labels = LABELS[row['name']]
        if not isinstance(row['labels'], dict) or set(row['labels']) != set(labels):
            raise ValueError('invalid metric labels')
        if any(not isinstance(row['labels'][k], str) or row['labels'][k] not in values for k, values in labels.items()):
            raise ValueError('unbounded metric label')
        value = row['value']
        if type(value) is not int or value < 0 or (row['name'] == 'component_available' and value not in {0, 1}):
            raise ValueError('invalid aggregate value')
        key = (row['name'], tuple(sorted(row['labels'].items())))
        if key in seen:
            raise ValueError('duplicate metric series')
        seen.add(key)
    components = {r['labels']['component'] for r in payload['series'] if r['name'] == 'component_available'}
    if components != {'core_store', 'vector'}:
        raise ValueError('core and optional component health must be separate')
    return payload
