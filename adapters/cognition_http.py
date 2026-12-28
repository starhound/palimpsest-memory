"""Ingress adapters for the existing authenticated SQLite API and local dashboard."""
import hmac
import json
import re
import time
from dataclasses import dataclass
from http.cookies import SimpleCookie
from pathlib import Path
from time import monotonic

from palimpsest.cognition_lifecycle import (
    Engine,
    MaintenancePolicy,
    SQLiteWorkingSets,
    State,
    WorkingSetConflict,
    open_private_db,
)

from palimpsest import cognition
from palimpsest import cognition_bridge as bridge
from palimpsest.domains.cognition.materialization import Materializer

_READ_ACTIONS = frozenset({'status', 'preview', 'view', 'receipt'})
_LIFECYCLE_READS = frozenset({'lifecycle.status', 'lifecycle.history'})
_LIFECYCLE_WRITES = frozenset({'lifecycle.bind', 'lifecycle.recheck', 'lifecycle.forget', 'lifecycle.tick'})
# Every lifecycle action is private-operator only (separate management login, exact Origin).
_OPERATOR_ACTIONS = (frozenset({'bind', 'model.plan', 'model.rebuild', 'feedback', 'transition'})
                     | _LIFECYCLE_READS | _LIFECYCLE_WRITES)
_MAX_SETS = 256
_HISTORY_CANDIDATES = 100
_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,127}\Z')


@dataclass(frozen=True)
class Lifecycle:
    """Operator-provisioned engine wiring for the private management dashboard.

    ``state_dir`` is the engine's private 0700 state directory. ``policy`` is the
    operator-authored maintenance policy (None: maintenance never runs) and
    ``adjudicator`` the optional candidate adjudicator whose recorded decisions are
    shown. None of it is ever supplied by a browser request.
    """
    state_dir: Path
    policy: MaintenancePolicy | None = None
    adjudicator: object | None = None
    clock: object = time.time

    def __post_init__(self):
        object.__setattr__(self, 'state_dir', Path(self.state_dir))
        if self.policy is not None and not isinstance(self.policy, MaintenancePolicy):
            raise TypeError('a MaintenancePolicy is required')


def authority_request(handler, body):
    unavailable = {'status': 'selection_unavailable'}
    if (handler.client_address[0] != '127.0.0.1' or handler.server.server_address[0] != '127.0.0.1'
            or type(body) is not dict or set(body) != {'action', 'args', 'audience'}
            or not isinstance(body['action'], str) or body['action'] not in _READ_ACTIONS
            or not isinstance(body['audience'], str) or not re.fullmatch('[0-9a-f]{64}', body['audience'])):
        return unavailable
    if not bridge.enabled():
        return bridge.status('disabled')
    store = handler.service.store
    token = handler.headers.get('Authorization', '')[7:]

    def admitted():
        return handler.security.authenticate(token, store.workspace) == handler.principal

    source = cognition.Native(store, token)
    return handler.server.cognition.call(source, body['audience'], body['action'], body['args'], admitted)


def dashboard_request(handler, body):
    unavailable = {'status': 'selection_unavailable'}
    if (set(body) != {'action', 'args'} or not isinstance(body['action'], str)
            or body['action'] not in _READ_ACTIONS | _OPERATOR_ACTIONS or type(body['args']) is not dict):
        return handler.send(400, unavailable)
    if not bridge.enabled():
        return handler.send(200, bridge.status('disabled'))
    server = handler.server
    broker = server.cognition
    action = body['action']
    cookie = SimpleCookie(handler.headers.get('Cookie', '')).get('pm_session')
    if cookie is None or not handler.authorized():
        return handler.send(401, unavailable)
    sid = cookie.value
    audience = hmac.digest(server.cognition_audience_key, sid.encode(), 'sha256').hex()
    operator = broker is not None and getattr(handler, '_read_capability_key', None) is not None
    if action in _OPERATOR_ACTIONS:
        origin = f"{'https' if server.tls else 'http'}://{handler.headers.get('Host', '')}"
        if not operator or handler.headers.get('Origin') != origin:
            return handler.send(403, unavailable)
    if not server.slots.acquire(blocking=False):
        return handler.send(503, unavailable)
    try:
        if broker is not None:
            store = broker.writer_store
            backend = server.admin_backend if operator else server.backend
            token = backend.token
            source = cognition.Native(store, token)

            def admitted():
                if not handler.read_capability_valid():
                    return False
                actor = cognition.CredentialRegistry(store).authenticate(token, store.workspace)
                if operator and actor.role != 'admin':
                    return False
                with store.read_connection() as conn:
                    return conn.execute("SELECT 1 FROM sqlite_master WHERE name='protected_review_grants'").fetchone() is None

            if action in _LIFECYCLE_READS | _LIFECYCLE_WRITES:
                result = lifecycle_request(server, broker, source, audience, action, body['args'], admitted)
            else:
                result = broker.call(source, audience, action, body['args'], admitted)
            if action == 'status' and result.get('state') == 'available':
                if not operator:
                    result['can_bind'] = False
                result['lifecycle'] = bool(operator and getattr(server, 'cognition_lifecycle', None) is not None)
        else:
            # Always relay with the normal view credential, never a reviewer or
            # management bearer. Older/unconfigured backends are not retried.
            scoped = getattr(server.backend, 'scoped_cognition', None)
            forward = getattr(server.backend, 'cognition', None)
            if scoped is not None and server.oidc_only:
                result = scoped(audience, action, body['args'], handler.read_capability_valid)
            elif forward is not None:
                result = forward({**body, 'audience': audience})
            else:
                result = bridge.status('needs_configuration', 'source_not_supported')
        if not handler.read_capability_valid():
            return handler.send(401, unavailable)
        return handler.send(200, result if type(result) is dict else unavailable)
    except Exception:
        return handler.send(200, bridge.status('needs_configuration', 'source_unavailable'))
    finally:
        server.slots.release()


# -- operator working-set lifecycle ------------------------------------------------------
def _name(value):
    return isinstance(value, str) and _NAME.fullmatch(value) is not None


def _engine(life, source):
    """A request-local engine: its SQLite state belongs to the calling handler thread."""
    state = State(open_private_db(life.state_dir))
    try:
        return Engine(source, SQLiteWorkingSets(state), state, policy=life.policy,
                      adjudicator=life.adjudicator, clock=life.clock,
                      materializer=Materializer(life.state_dir))
    except BaseException:
        state.close()
        raise


def _sets(engine):
    owner = engine.owner()
    ids = [r[0] for r in engine.state.db.execute(
        'SELECT set_id FROM cog_lc_sets ORDER BY set_id LIMIT ?', (_MAX_SETS + 1,))]
    sets = []
    for set_id in ids[:_MAX_SETS]:
        record = engine.store.get(set_id)
        # A record owned by another source scope is invisible here, never summarized.
        if record is None or record.get('owner') != owner:
            continue
        schedule = engine.state.schedule(set_id)
        sets.append({
            'set_id': set_id, 'state': record['state'], 'generation': record['generation'],
            'refs': [{'id': r['id'], 'revision': r['revision']} for r in record['refs']],
            'invalid': record.get('invalid', []),
            'schedule': None if schedule is None else {
                key: schedule[key] for key in ('next_due', 'failures', 'last_status', 'last_checked')},
        })
    return sets, len(ids) > _MAX_SETS


def _maintenance(engine, life):
    policy, now = life.policy, life.clock()
    queued = engine.state.db.execute("SELECT count(*) FROM cog_lc_queue WHERE job='adjudicate'").fetchone()[0]
    value = {'configured': policy is not None, 'active': bool(policy and policy.active(now)),
             'adjudicator_configured': life.adjudicator is not None, 'queued_candidates': queued,
             'now': now}
    if policy is not None:
        value.update(authorized_by=policy.authorized_by, personal_owner=policy.personal_owner,
                     max_items=policy.max_items, interval_s=policy.interval_s, expires_at=policy.expires_at,
                     switches={name: getattr(policy, name) for name in (
                         'recheck', 'adjudicate', 'approve_unique', 'consolidate_duplicates', 'timeline',
                         'episodes', 'practice', 'transitions', 'prefetch')})
    # Only recorded scheduler cursors. The engine stores no tick report, so none is invented.
    for job in ('adjudicate', 'materialize'):
        cursor, due = engine.state.cursor(job)
        value[job] = {'resume_pending': cursor is not None, 'next_due': due or None}
    return value


def _history(engine, life):
    adjudicator = life.adjudicator
    if adjudicator is None:
        return {'state': 'not_configured', 'entries': []}
    held = adjudicator.service.aggregates
    if (held.namespace, held.workspace) != engine.scope():
        return {'state': 'scope_mismatch', 'entries': []}
    entries, cursor, seen, truncated = [], None, 0, False
    while True:
        page = adjudicator.service.list('all', limit=50, after=cursor)
        for item in page['candidates']:
            seen += 1
            record = adjudicator._record(item['id'])
            if record is None:
                continue
            intent = record['payload']
            outcome = intent.get('outcome')
            entry = {'candidate_id': item['id'], 'action': intent.get('action'),
                     'authorized_by': intent.get('authorized_by'), 'policy_version': intent.get('policy_version'),
                     'duplicate_of': intent.get('duplicate_of'), 'candidate_revision': intent.get('candidate_revision'),
                     'recorded_revision': record['revision'], 'outcome': None}
            if isinstance(outcome, dict):
                entry['outcome'] = {k: outcome[k] for k in ('decision', 'duplicate_of', 'authority_memory_id',
                                                            'authority_revision') if k in outcome}
                vector = outcome.get('vector')
                if isinstance(vector, dict):
                    entry['outcome']['vector'] = {k: vector.get(k) for k in ('model', 'dimension')}
            entries.append(entry)
        cursor = page['next_after']
        if cursor is None:
            break
        if seen >= _HISTORY_CANDIDATES:
            truncated = True
            break
    return {'state': 'ok', 'entries': entries, 'truncated': truncated}


def lifecycle_request(server, broker, source, audience, action, args, admitted):
    """Run one operator lifecycle action; the host re-checks admission around every step.

    Fails closed: any refusal, scope difference, engine/storage error or loss of the operator
    session before the reply is returned yields an unavailable status with no state.
    """
    unavailable = dict(bridge.UNAVAILABLE)
    life = getattr(server, 'cognition_lifecycle', None)
    if life is None:
        return bridge.status('needs_configuration', 'lifecycle_not_configured')
    mutation = action in _LIFECYCLE_WRITES
    shapes = {'lifecycle.status': set(), 'lifecycle.history': set(), 'lifecycle.tick': {'confirm'},
              'lifecycle.recheck': {'set_id', 'confirm'}, 'lifecycle.forget': {'set_id', 'request_id', 'confirm'},
              'lifecycle.bind': {'handle', 'set_id', 'request_id', 'confirm'}}
    if set(args) != shapes[action] or (mutation and args.get('confirm') is not True):
        return unavailable
    if any(field in args and not _name(args[field]) for field in ('set_id', 'request_id')):
        return unavailable
    lock = server.cognition_lifecycle_lock
    if not lock.acquire(timeout=5):
        return unavailable
    engine = None
    try:
        if not admitted() or not broker._same_writer(source):
            return unavailable
        broker._operator(source)
        engine = _engine(life, source)
        if not mutation:
            if action == 'lifecycle.status':
                sets, truncated = _sets(engine)
                result = {'status': 'ok', 'sets': sets, 'truncated': truncated,
                          'maintenance': _maintenance(engine, life)}
            else:
                result = {'status': 'ok', 'history': _history(engine, life)}
        else:
            result = _mutate(server, broker, engine, source, audience, action, args, admitted)
        json.dumps(result, allow_nan=False)
        # Delayed denial: logout, expiry, role loss or a revoked credential discards the result.
        if not admitted():
            return unavailable
        return result
    except WorkingSetConflict:
        return {'status': 'conflict'}
    except Exception:
        return unavailable
    finally:
        if engine is not None:
            engine.state.close()
        lock.release()


def _mutate(server, broker, engine, source, audience, action, args, admitted):
    store = broker.writer_store
    unavailable = dict(bridge.UNAVAILABLE)
    receipt = None
    if action == 'lifecycle.bind':
        receipt = broker._receipt(args['handle'], audience)
        if receipt is None:
            return unavailable
    # Same order as the sidecar bridge: writer reservation, reauthentication, then the host
    # lock (which logout also takes) held through the actual commit.
    with broker._writer, store.transaction(deadline=monotonic() + 2):
        broker._operator(source)
        with server.lock:
            if not admitted():
                return unavailable
            if action == 'lifecycle.bind':
                if broker._current(source, receipt, admitted) != {'status': 'ok'} or not receipt.reviewed:
                    return {'status': 'selection_changed'}
                ids = [ref['id'] for ref in receipt.selection['refs']]
                return engine.bind(args['set_id'], ids, confirm=True, request_id=args['request_id'],
                                   selection=receipt.selection)
            if action == 'lifecycle.forget':
                return engine.forget(args['set_id'], confirm=True, request_id=args['request_id'])
            if action == 'lifecycle.recheck':
                return engine.recheck(args['set_id'])
            return engine.tick()
