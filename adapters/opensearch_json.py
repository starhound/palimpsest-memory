"""Opt-in ASGI JSON dispatch for scoped native OpenSearch reads.

Hosts construct this app explicitly with a scoped native registry and an
OpenSearchService. Browse requires a JSON adapter opt-in; exact revision
metadata requires a separate service opt-in. No listener is created.
"""
import asyncio
import json
import re
from contextvars import copy_context
from threading import BoundedSemaphore

from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.middleware import Middleware
from starlette.responses import JSONResponse
from starlette.routing import Route

from adapters.http_admission import (
    validate_body_limit,
    validate_body_timeout,
    validate_worker_limit,
)
from adapters.mcp_http_admission import (
    McpBodyAdmissionMiddleware,
    McpHttpAdmissionMiddleware,
)
from contracts.operations import (
    AuthorizationError,
    ContractError,
    ContractPermissionError,
)
from palimpsest.opensearch_credentials import (
    CredentialRegistryUnavailable,
    OpenSearchCredentialRegistry,
)
from palimpsest.opensearch_service import (
    AuthorityPrincipal,
    AuthorityUnavailable,
    OpenSearchService,
)
from palimpsest.security import AuthenticationError, Principal

_REVISION_OPERATIONS = ('select_retained_revision', 'memory_select_retained_revision')
_BROWSE_OPERATIONS = ('browse', 'memory_browse')
_BROWSE_DEFAULT_LIMIT = 20
_BROWSE_MAX_OFFSET = 1000
_ROLES = {'agent': 'read', 'read-write': 'write', 'admin': 'write'}
_BEARER = re.compile(r'Bearer ([A-Za-z0-9._~+/-]+=*)', re.IGNORECASE | re.ASCII)


def _error(status, code, message, *, headers=None):
    return JSONResponse({'error': {'code': code, 'message': message}}, status_code=status, headers=headers)


def _unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('duplicate JSON field')
    return result


def _reject_constant(_):
    raise ValueError('non-JSON constant')


def _valid_browse_window(limit, offset):
    return type(limit) is int and 1 <= limit <= 25 and type(offset) is int and 0 <= offset <= _BROWSE_MAX_OFFSET


def create_app(service: OpenSearchService, registry: OpenSearchCredentialRegistry, *,
               enable_browse: bool = False, max_requests=32, max_body_bytes=1048576, body_timeout=10.0):
    """Build the in-process app; POST /v1/dispatch takes {operation, args}.

    enable_browse exposes active record bodies via native browse (including
    its memory_browse spelling); it does not enable any other operation.
    max_requests caps both live HTTP requests and outstanding worker calls
    per app, with no wait for admission. A worker slot survives cancellation
    of its HTTP request. body_timeout is one deadline for POST body receipt
    only, before routing or bearer validation. This app does not time out or
    cancel admitted worker calls.
    """
    if type(enable_browse) is not bool:
        raise ValueError('invalid JSON browse option; require boolean')
    if not isinstance(service, OpenSearchService) or not isinstance(registry, OpenSearchCredentialRegistry):
        raise TypeError('native OpenSearch service and credential registry required')
    namespace, workspace = service.scope

    def registry_matches():
        return ((registry.namespace, registry.workspace) == (namespace, workspace)
                and registry.scope == {'namespace': namespace, 'workspace': workspace})

    if not registry_matches():
        raise ValueError('service and credential registry scopes must match')

    def execute(token, raw_body):
        if not registry_matches():
            raise AuthorizationError('credential registry scope changed')
        principal = registry.authenticate(token, workspace=workspace)
        if (not registry_matches() or not isinstance(principal, Principal)
                or principal.workspace != workspace or principal.role not in _ROLES):
            raise AuthorizationError('credential scope or role not permitted')
        try:
            body = json.loads(raw_body.decode('utf-8'), object_pairs_hook=_unique_object,
                              parse_constant=_reject_constant)
        except (ValueError, RecursionError):
            return _error(400, 'invalid_request', 'invalid JSON request')
        if type(body) is not dict or body.keys() != {'operation', 'args'} or type(body['operation']) is not str:
            return _error(400, 'invalid_request', 'expected operation and args')
        operation = body['operation']
        browse = enable_browse and operation in _BROWSE_OPERATIONS
        if operation != 'health' and operation not in _REVISION_OPERATIONS and not browse:
            return _error(400, 'unknown_operation', 'unknown OpenSearch JSON operation')
        args = body['args']
        if type(args) is not dict:
            return _error(400, 'invalid_args', 'args must be an object')
        if operation == 'health':
            if args:
                return _error(400, 'unsupported_argument', 'health accepts no arguments')
            role = 'read'
        elif browse:
            if args.keys() - {'limit', 'offset'}:
                return _error(400, 'unsupported_argument', 'unsupported browse argument')
            if not _valid_browse_window(args.get('limit', _BROWSE_DEFAULT_LIMIT), args.get('offset', 0)):
                return _error(400, 'invalid_args', 'expected integer limit 1-25 and offset 0-1000')
            role = 'read'
        else:
            if args.keys() - {'id', 'revision'}:
                return _error(400, 'unsupported_argument', 'unsupported revision argument')
            if args.keys() != {'id', 'revision'}:
                return _error(400, 'missing_argument', 'id and revision are required')
            if type(args['id']) is not str or type(args['revision']) is not int or args['revision'] < 1:
                return _error(400, 'invalid_args', 'expected string id and positive integer revision')
            role = _ROLES[principal.role]
        trusted = AuthorityPrincipal(namespace, workspace, role, principal.principal_id)
        return JSONResponse({'result': service.dispatch(operation, args, principal=trusted)})

    max_requests = validate_worker_limit(max_requests, 'max_requests')
    workers = BoundedSemaphore(max_requests)

    def execute_in_slot(token, body):
        try:
            return execute(token, body)
        finally:
            workers.release()

    def observe_worker(future):
        # The request can leave before the worker reports an exception.
        if not future.cancelled():
            future.exception()

    async def dispatch(request):
        headers = request.headers.getlist('authorization')
        bearer = _BEARER.fullmatch(headers[0]) if len(headers) == 1 and len(headers[0]) <= 4096 else None
        try:
            if bearer is None:
                raise AuthenticationError('unauthorized')
            body = await request.body()
            loop = asyncio.get_running_loop()
            context = copy_context()
            if not workers.acquire(blocking=False):
                return _error(503, 'overloaded', 'request not admitted')
            try:
                worker = loop.run_in_executor(None, lambda: context.run(execute_in_slot, bearer[1], body))
            except BaseException:
                workers.release()
                raise
            worker.add_done_callback(observe_worker)
            # Do not let cancellation remove queued work before it can release its slot.
            return await asyncio.shield(worker)
        except (AuthenticationError, ContractPermissionError):
            return _error(401, 'unauthorized', 'authentication required', headers={'WWW-Authenticate': 'Bearer'})
        except AuthorizationError:
            return _error(403, 'forbidden', 'credential scope or role not permitted')
        except (AuthorityUnavailable, CredentialRegistryUnavailable):
            return _error(503, 'authority_unavailable', 'OpenSearch authority unavailable')
        except ContractError as exc:
            return _error(exc.status, exc.code, 'OpenSearch request refused')
        except Exception:
            return _error(500, 'internal_error', 'OpenSearch request failed')

    async def route_error(request, exc):
        code = 'method_not_allowed' if exc.status_code == 405 else 'not_found'
        return _error(exc.status_code, code, 'OpenSearch JSON route unavailable', headers=exc.headers)

    app = Starlette(
        routes=[Route('/v1/dispatch', dispatch, methods=['POST'])],
        exception_handlers={HTTPException: route_error},
        middleware=[
            Middleware(McpHttpAdmissionMiddleware, max_requests=max_requests),
            Middleware(McpBodyAdmissionMiddleware, max_body_bytes=validate_body_limit(max_body_bytes),
                       body_timeout=validate_body_timeout(body_timeout)),
        ],
    )
    app.router.redirect_slashes = False
    return app
