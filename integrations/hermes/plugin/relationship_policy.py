"""Bounds/metadata for Store's opt-in relationship traversal (not a graph backend)."""
import json

DEFAULTS = {'max_hops': 2, 'max_results': 32, 'max_expansions': 128,
            'max_work': 2048, 'max_sql_steps': 200000}
MAXIMA = {'max_hops': 3, 'max_results': 64, 'max_expansions': 128,
          'max_work': 4096, 'max_sql_steps': 200000}
RELATIONSHIP_VERSION = 'relationship-v1'
INTERVAL_VERSION = 'relationship-interval-v1'
MAX_SERIALIZED_EVIDENCE_BYTES = 262144
# OpenSearch current relationship-v1 wire bound; the discovery sentinel is not admitted.
OPENSEARCH_RELATIONSHIP_CANDIDATE_MAX = 25


def validate_policy(value, overlap_start=None, overlap_end=None):
    if not isinstance(value, dict):
        raise ValueError('relationship_policy must be an object')
    if set(value) - (set(DEFAULTS) | {'version'}):
        raise ValueError('unsupported relationship_policy field')
    version = value.get('version', RELATIONSHIP_VERSION)
    if not isinstance(version, str) or version not in {RELATIONSHIP_VERSION, INTERVAL_VERSION}:
        raise ValueError('unsupported relationship policy version')
    if version == INTERVAL_VERSION:
        if overlap_start is None and overlap_end is None:
            raise ValueError('relationship-interval-v1 requires an overlap bound')
        # Validate the interval grammar before opening a database snapshot.
        from .temporal import overlap_bounds
        overlap_bounds(overlap_start, overlap_end)
    elif overlap_start is not None or overlap_end is not None:
        raise ValueError('interval bounds require relationship-interval-v1')
    policy = dict(DEFAULTS, **{key: val for key, val in value.items() if key != 'version'})
    for key, val in policy.items():
        lower = 0 if key == 'max_hops' else 1
        if type(val) is not int or not lower <= val <= MAXIMA[key]:
            raise ValueError(f'{key} must be an integer between {lower} and {MAXIMA[key]}')
    policy['version'] = version
    return policy


def serialized_json_size(value, limit):
    """Bound text before materializing JSON; return None when it exceeds limit."""
    pending = [value]
    character_count = 0
    while pending:
        current = pending.pop()
        if isinstance(current, str):
            character_count += len(current)
            if character_count > limit:
                return None
        elif isinstance(current, dict):
            pending.extend(current.keys())
            pending.extend(current.values())
        elif isinstance(current, (list, tuple)):
            pending.extend(current)
    encoded = json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    return len(encoded) if len(encoded) <= limit else None


class RelationshipResults(list):
    def __init__(self, rows=(), metadata=None):
        super().__init__(rows)
        self.metadata = metadata


class Budget:
    def __init__(self, policy):
        self.version = policy['version']
        self.policy = {key: value for key, value in policy.items() if key != 'version'}
        self.work = 0
        self.sql_steps = 0
        self.expansions = 0
        self.serialized_evidence_bytes = 2  # enclosing JSON array brackets
        self.reasons = set()

    def truncate(self, reason):
        self.reasons.add(reason)

    def charge(self):
        if self.work >= self.policy['max_work']:
            self.truncate('work_limit')
            return False
        self.work += 1
        return True

    def progress(self):
        # Called per SQLite VM instruction, including candidate scans/sorts.
        if self.sql_steps >= self.policy['max_sql_steps']:
            self.truncate('sql_step_limit')
            return 1
        self.sql_steps += 1
        return 0

    def metadata(self):
        unsupported = ['predicate_entailment']
        if self.version == RELATIONSHIP_VERSION:
            unsupported.append('temporal_interval_join')
        return {'version': self.version, 'policy': dict(self.policy),
                'work': self.work, 'sql_steps': self.sql_steps, 'expansions': self.expansions,
                'serialized_evidence_bytes': self.serialized_evidence_bytes,
                'max_serialized_evidence_bytes': MAX_SERIALIZED_EVIDENCE_BYTES,
                'truncated': bool(self.reasons), 'truncation_reasons': sorted(self.reasons),
                'evidence_policy': 'lexical_chain_not_entailment',
                'unsupported_joins': unsupported,
                'fallback': 'deterministic_bounded_or_abstain'}
