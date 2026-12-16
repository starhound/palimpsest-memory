"""Ingress adapters for the existing authenticated SQLite API and local dashboard."""
import hmac
from http.cookies import SimpleCookie
import re

from palimpsest import cognition, cognition_bridge as bridge

_READ_ACTIONS = frozenset({'status', 'preview', 'view'})
_OPERATOR_ACTIONS = frozenset({'bind', 'model.plan', 'model.rebuild', 'feedback', 'transition'})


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

            result = broker.call(source, audience, action, body['args'], admitted)
            if action == 'status' and not operator and result.get('state') == 'available':
                result['can_bind'] = False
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
