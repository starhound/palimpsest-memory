"""Read-only revision-scope preflight for SQLite retention migration.

SQLite retention applies to one fact ID. The native OpenSearch authority keeps
one deadline for a record and every retained revision. A record-wide deadline is
equivalent only when the whole correction chain carries the same deadline and
policy; otherwise translating it would suppress a revision SQLite still keeps.

This module never writes to the source or to a destination. It returns an
explicit, content-free plan with per-fact receipts, reports every divergent
chain as a boundary, and refuses malformed or ambiguous state. A refused plan
must not be fed to a migration; ``require_representable`` enforces that.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

from palimpsest.domains.storage.sqlite_opensearch_migration import _REQUIRED_META, deterministic_id
from palimpsest.domains.retrieval.temporal import instant_value

CONTRACT_VERSION = 'revision-retention-scope-v1'
NATIVE_CONTRACT_VERSION = 'revision-retention-native-target-v1'
NATIVE_READBACK_VERSION = 'revision-retention-native-readback-v1'
SUPPORTED_POLICIES = frozenset({'delete', 'suppress'})
_TARGET_KEYS = frozenset({'cluster_name', 'cluster_uuid', 'index', 'index_uuid'})


class RetentionScopeRefused(ValueError):
    """The source cannot be described without violating revision scope."""


def _canonical(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(',', ':'), allow_nan=False)


def _digest(value):
    return hashlib.sha256(_canonical(value).encode()).hexdigest()


def _target_identity(value):
    if value is None:
        return None
    if (not isinstance(value, dict) or set(value) != _TARGET_KEYS
            or any(not isinstance(item, str) or not item for item in value.values())):
        raise RetentionScopeRefused('target identity must bind the exact cluster and index')
    return dict(value)


def _check_layout(db):
    """Require the exact retention/lineage columns this contract reads."""
    layouts = {
        'memories': {'id', 'namespace', 'workspace', 'parent_id', 'superseded_by',
                     'chain_root', 'status', 'conflict_status'},
        'retention': {'fact_id', 'expires_at', 'policy'},
        'correction_events': {'old_fact_id', 'new_fact_id'},
    }
    for table, required in layouts.items():
        columns = {row[1]: row for row in db.execute(f'PRAGMA table_xinfo({table})')}
        if not required.issubset(columns):
            raise RetentionScopeRefused(f'source {table} layout is unsupported')
        if any(str(columns[name][2]).upper() != 'TEXT' for name in required):
            raise RetentionScopeRefused(f'source {table} column types are unsupported')
    if any(row[3] != 1 for row in db.execute('PRAGMA table_xinfo(memories)')
           if row[1] in {'namespace', 'workspace'}):
        raise RetentionScopeRefused('source record identity columns are nullable')


def _read(path, namespace, workspace):
    path = Path(path)
    if not path.is_file():
        raise RetentionScopeRefused('source database is missing')
    db = None
    try:
        db = sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True,
                             isolation_level=None, timeout=5)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {'schema_meta', 'memories', 'retention', 'correction_events'}.issubset(tables):
            raise RetentionScopeRefused('source retention or lineage layout is unsupported')
        meta = dict(db.execute('SELECT key,value FROM schema_meta'))
        if any(meta.get(key) != value for key, value in _REQUIRED_META.items()):
            raise RetentionScopeRefused('source schema version is unsupported')
        database_id = meta.get('database_id')
        if not isinstance(database_id, str) or not database_id:
            raise RetentionScopeRefused('source database identity is missing')
        _check_layout(db)
        members = {}
        for row in db.execute(
                'SELECT id,namespace,workspace,parent_id,superseded_by,chain_root,status,conflict_status '
                'FROM memories WHERE namespace=? AND workspace=? ORDER BY id', (namespace, workspace)):
            item = dict(row)
            ident = item['id']
            if not isinstance(ident, str) or not ident or ident in members:
                raise RetentionScopeRefused('source record identity is missing or duplicated')
            members[ident] = item
        events = {}
        for row in db.execute(
                'SELECT old_fact_id,new_fact_id FROM correction_events '
                'WHERE namespace=? AND workspace=? ORDER BY old_fact_id,new_fact_id',
                (namespace, workspace)):
            edge = (row['old_fact_id'], row['new_fact_id'])
            if edge in events:
                raise RetentionScopeRefused('source correction lineage is ambiguous')
            events[edge] = True
        retention = {}
        for row in db.execute('SELECT fact_id,expires_at,policy FROM retention'):
            fact_id = row['fact_id']
            if fact_id not in members:
                target = db.execute('SELECT 1 FROM memories WHERE id=?', (fact_id,)).fetchone()
                if target is None:
                    raise RetentionScopeRefused('retention target is missing from the source')
                continue  # another namespace/workspace, outside this plan
            retention[fact_id] = {'expires_at': row['expires_at'], 'policy': row['policy']}
        return {'database_id': database_id,
                'schema_version': meta['schema_version'],
                'migration_id': meta['migration_id']}, members, events, retention
    except RetentionScopeRefused:
        raise
    except (sqlite3.Error, KeyError, TypeError, ValueError) as exc:
        raise RetentionScopeRefused('source could not be safely inspected') from exc
    finally:
        if db is not None:
            try:
                db.rollback()
                db.close()
            except sqlite3.Error:
                pass


def _roots(members, events):
    parents = {}
    for ident, row in members.items():
        parent, successor = row['parent_id'], row['superseded_by']
        if parent is not None:
            if not isinstance(parent, str) or parent not in members:
                raise RetentionScopeRefused('lineage names a record outside the source scope')
            if members[parent]['superseded_by'] != ident or (parent, ident) not in events:
                raise RetentionScopeRefused('lineage edges disagree with the correction history')
            parents[ident] = parent
        if successor is not None:
            if not isinstance(successor, str) or successor not in members:
                raise RetentionScopeRefused('lineage names a record outside the source scope')
            if members[successor]['parent_id'] != ident or (ident, successor) not in events:
                raise RetentionScopeRefused('lineage edges disagree with the correction history')
    for edge in events:
        if edge[0] not in members or edge[1] not in members:
            raise RetentionScopeRefused('lineage history names a record outside the source scope')
        if members[edge[1]]['parent_id'] != edge[0]:
            raise RetentionScopeRefused('lineage history is not represented by record links')
    root_of = {}

    def resolve(ident):
        path, current = set(), ident
        while current in parents:
            if current in path:
                raise RetentionScopeRefused('lineage contains a cycle')
            path.add(current)
            current = parents[current]
        return current

    for ident, row in members.items():
        root = resolve(ident)
        root_of[ident] = root
        stamped = row['chain_root']
        if stamped is not None and stamped != root:
            raise RetentionScopeRefused('lineage chain root disagrees with the recorded root')
    return root_of


def _classify(members, fact_ids, retention):
    targeted = sorted(ident for ident in fact_ids if ident in retention)
    unscoped = sorted(ident for ident in fact_ids if ident not in retention)
    inactive = sorted(ident for ident in fact_ids
                      if members[ident]['conflict_status'] in {'retention_purged', 'forgotten'}
                      or members[ident]['status'] not in {'active', 'superseded'})
    if inactive:
        return targeted, unscoped, inactive, [], 'inactive_member'
    normalized = {}
    for ident in targeted:
        row = retention[ident]
        expiry = row['expires_at']
        instant = instant_value(expiry) if isinstance(expiry, str) else None
        policy = row['policy']
        if instant is None or not isinstance(policy, str) or not policy:
            return targeted, unscoped, [], [], 'malformed_retention'
        if policy not in SUPPORTED_POLICIES:
            return targeted, unscoped, [], [], 'policy_not_representable'
        normalized[ident] = (instant, policy)
    differing = sorted(targeted) if len(set(normalized.values())) > 1 else []
    if unscoped:
        return targeted, unscoped, [], differing, 'chain_partial_retention'
    if differing:
        return targeted, unscoped, [], differing, 'chain_retention_differs'
    return targeted, unscoped, [], [], None


def _chains(members):
    """Return each chain root mapped to its exact root-to-tip order."""
    children = {}
    for ident, row in members.items():
        parent = row['parent_id']
        if parent is not None:
            children.setdefault(parent, []).append(ident)
    if any(len(values) != 1 for values in children.values()):
        raise RetentionScopeRefused('lineage has more than one successor')
    chains = {}
    for ident in members:
        if members[ident]['parent_id'] is not None:
            continue
        order, current = [], ident
        while current is not None:
            order.append(current)
            current = children.get(current, [None])[0]
        if len(order) != len(set(order)):
            raise RetentionScopeRefused('lineage contains a cycle')
        chains[ident] = order
    return chains


def plan(source_path, *, namespace, workspace, target_identity=None):
    """Describe scoped retention without writing; boundary plans stay inspectable."""
    if not isinstance(namespace, str) or not namespace or not isinstance(workspace, str) or not workspace:
        raise RetentionScopeRefused('source scope is required')
    target = _target_identity(target_identity)
    source, members, events, retention = _read(source_path, namespace, workspace)
    root_of = _roots(members, events)
    chains = _chains(members)
    groups = {}
    for ident in retention:
        groups.setdefault(root_of[ident], []).append(ident)
    items = []
    for root in sorted(groups):
        fact_ids = sorted(ident for ident in members if root_of[ident] == root)
        targeted, unscoped, inactive, differing, reason = _classify(members, fact_ids, retention)
        item = {
            'chain_root': root,
            'chain_order': chains[root],
            'fact_ids': fact_ids,
            'targeted_fact_ids': targeted,
            'unscoped_fact_ids': unscoped,
            'inactive_fact_ids': inactive,
            'differing_fact_ids': differing,
            'policies': {ident: retention[ident]['policy'] for ident in targeted},
            'deadlines': {ident: retention[ident]['expires_at'] for ident in targeted},
            'classification': 'record_wide_equivalent' if reason is None else 'revision_scoped_boundary',
            'reason': reason,
        }
        if reason is None:
            item['record_wide_deadline'] = {
                'expires_at': retention[targeted[0]]['expires_at'],
                'policy': retention[targeted[0]]['policy'],
            }
        else:
            item['record_wide_deadline'] = None
        item['fact_receipts'] = {
            ident: _digest([CONTRACT_VERSION, source['database_id'], namespace, workspace, root,
                            ident,
                            [retention[ident]['expires_at'], retention[ident]['policy']]
                            if ident in retention else None,
                            item['classification']])
            for ident in fact_ids
        }
        items.append(item)
    boundaries = [item for item in items if item['classification'] == 'revision_scoped_boundary']
    report = {
        'contract_version': CONTRACT_VERSION,
        'scope': {'namespace': namespace, 'workspace': workspace},
        'source': source,
        'target_identity': target,
        'counts': {'scoped_rows': len(retention), 'chains': len(items),
                   'representable_chains': len(items) - len(boundaries),
                   'boundary_chains': len(boundaries)},
        'status': 'representable' if not boundaries else 'refused',
        'items': items,
        'boundaries': boundaries,
        'erasure_scope': 'recall_suppression_scope_only',
        'automatic_migration': False,
    }
    report['plan_digest'] = _digest(report)
    return report


def verify_plan(report):
    """Recompute the plan digest and every fact receipt without trusting input."""
    if not isinstance(report, dict) or report.get('contract_version') != CONTRACT_VERSION:
        raise RetentionScopeRefused('retention plan is not a supported contract')
    payload = {key: value for key, value in report.items() if key != 'plan_digest'}
    if report.get('plan_digest') != _digest(payload):
        raise RetentionScopeRefused('retention plan digest mismatch')
    source = report.get('source') or {}
    scope = report.get('scope') or {}
    for item in report.get('items') or []:
        deadlines = item.get('deadlines') or {}
        policies = item.get('policies') or {}
        order = item.get('chain_order')
        if (not isinstance(order, list) or not order
                or len(order) != len(set(order)) or set(order) != set(item.get('fact_ids') or [])
                or order[0] != item.get('chain_root')):
            raise RetentionScopeRefused('retention plan chain order is unsupported')
        for ident, receipt in (item.get('fact_receipts') or {}).items():
            bound = [deadlines[ident], policies[ident]] if ident in deadlines and ident in policies else None
            expected = _digest([CONTRACT_VERSION, source.get('database_id'), scope.get('namespace'),
                                scope.get('workspace'), item.get('chain_root'), ident, bound,
                                item.get('classification')])
            if receipt != expected:
                raise RetentionScopeRefused('retention fact receipt mismatch')
    return report


def _native_identity(authority):
    identity = authority.identity()
    if (not isinstance(identity, dict) or set(identity) != _TARGET_KEYS
            or any(not isinstance(value, str) or not value for value in identity.values())):
        raise RetentionScopeRefused('target identity must bind the exact cluster and index')
    return dict(identity)


def native_plan(report, *, authority):
    """Bind each source chain to exact native record revisions.

    The source plan stays authoritative for what SQLite retains. This contract
    only maps each fact ID to the concrete native record and revision the
    importer writes, so a later readback can prove the target state. It is not
    a record-wide translation: a boundary plan is representable natively
    because each fact has its own retained revision.
    """
    verify_plan(report)
    identity = _native_identity(authority)
    target = report.get('target_identity')
    if target is not None and target != identity:
        raise RetentionScopeRefused('target identity does not match the verified authority')
    scope = report.get('scope') or {}
    source = report.get('source') or {}
    database_id = source.get('database_id')
    if not isinstance(database_id, str) or not database_id:
        raise RetentionScopeRefused('source database identity is missing')
    items = []
    for item in report.get('items') or []:
        order = item.get('chain_order')
        deadlines = item.get('deadlines') or {}
        policies = item.get('policies') or {}
        revisions = []
        for position, fact_id in enumerate(order, 1):
            entry = {'fact_id': fact_id, 'revision': position}
            if fact_id in deadlines or fact_id in policies:
                deadline, policy = deadlines.get(fact_id), policies.get(fact_id)
                if (not isinstance(deadline, str) or instant_value(deadline) is None
                        or policy not in SUPPORTED_POLICIES):
                    raise RetentionScopeRefused('source retention is not natively representable')
                entry.update(expires_at=deadline, policy=policy)
            revisions.append(entry)
        items.append({
            'chain_root': item['chain_root'],
            'native_id': deterministic_id(database_id, scope.get('namespace'),
                                          scope.get('workspace'), item['chain_root']),
            'revisions': revisions,
        })
    native = {'contract_version': NATIVE_CONTRACT_VERSION,
              'plan_digest': report['plan_digest'],
              'scope': dict(scope), 'source': dict(source), 'target': identity,
              'items': items, 'automatic_migration': False}
    native['native_plan_digest'] = _digest(native)
    return native


def verify_native_plan(native):
    """Recompute the native binding digest without trusting supplied state."""
    if (not isinstance(native, dict)
            or native.get('contract_version') != NATIVE_CONTRACT_VERSION):
        raise RetentionScopeRefused('native retention plan is not a supported contract')
    payload = {key: value for key, value in native.items() if key != 'native_plan_digest'}
    if native.get('native_plan_digest') != _digest(payload):
        raise RetentionScopeRefused('native retention plan digest mismatch')
    if (not isinstance(native.get('target'), dict)
            or set(native['target']) != _TARGET_KEYS):
        raise RetentionScopeRefused('native retention target identity is unverified')
    for item in native.get('items') or []:
        revisions = item.get('revisions')
        if (not isinstance(revisions, list) or not revisions
                or [entry.get('revision') for entry in revisions] != list(range(1, len(revisions) + 1))
                or len({entry.get('fact_id') for entry in revisions}) != len(revisions)):
            raise RetentionScopeRefused('native retention revision binding is unsupported')
    return native


def read_native_target(native, authority):
    """Read exact native per-revision state and refuse any divergence.

    This is the target-side half of the migration contract: a source plan and
    an operator-supplied destination cannot prove parity on their own.
    """
    verify_native_plan(native)
    identity = _native_identity(authority)
    if identity != native.get('target'):
        raise RetentionScopeRefused('native readback identity does not match the plan target')
    readback_items = []
    for item in native.get('items') or []:
        native_id = item.get('native_id')
        if not isinstance(native_id, str):
            raise RetentionScopeRefused('native retention record identity is missing')
        try:
            doc = authority._read(native_id)
        except (TypeError, ValueError, RuntimeError) as exc:
            raise RetentionScopeRefused('native retention record readback is invalid') from exc
        if doc is None:
            raise RetentionScopeRefused('native retention record is missing from the target')
        row = doc['_source']
        revisions = item['revisions']
        if row.get('state') != 'active' or row.get('revision') != len(revisions):
            raise RetentionScopeRefused('native retention chain does not match the source revisions')
        if row.get('expires_at') is not None:
            # A record-wide deadline would over-suppress a partial chain.
            raise RetentionScopeRefused('native target carries a record-wide deadline')
        policies = {entry['revision']: entry for entry in row.get('revision_retention', [])}
        readback = []
        for entry in revisions:
            policy = policies.pop(entry['revision'], None)
            if 'policy' in entry:
                if policy is None:
                    raise RetentionScopeRefused('native target retention diverges from the source plan')
                if (policy.get('policy') != entry['policy']
                        or instant_value(policy.get('expires_at')) != instant_value(entry['expires_at'])
                        or policy.get('status') not in {'pending', 'suppressed', 'deleted'}):
                    raise RetentionScopeRefused('native target retention diverges from the source plan')
                readback.append({**entry, 'status': policy['status'],
                                 'readback_digest': _digest([NATIVE_READBACK_VERSION,
                                                             native['native_plan_digest'],
                                                             entry['fact_id'], entry['revision'],
                                                             entry['expires_at'], entry['policy'],
                                                             policy['status']])})
            else:
                if policy is not None:
                    raise RetentionScopeRefused('native target over-retention for an unscoped fact')
                readback.append({**entry, 'status': 'none'})
        if policies:
            raise RetentionScopeRefused('native target over-retention for an unscoped fact')
        readback_items.append({'native_id': native_id, 'chain_root': item['chain_root'],
                               'revisions': readback})
    result = {'contract_version': NATIVE_READBACK_VERSION,
              'native_plan_digest': native['native_plan_digest'],
              'plan_digest': native['plan_digest'], 'target': identity,
              'status': 'verified', 'items': readback_items}
    result['readback_digest'] = _digest(result)
    return result


def require_representable(report):
    """Refuse a migration plan that would collapse a revision-scoped boundary."""
    verify_plan(report)
    if report['status'] != 'representable':
        roots = ', '.join(item['chain_root'] for item in report['boundaries'])
        raise RetentionScopeRefused(
            'revision-scoped retention cannot be translated to one record deadline: ' + roots)
    return report
