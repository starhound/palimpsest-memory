"""Transport-independent dispatch for the OpenSearch authority core.

This is a bounded backend-specific contract, not an adapter for SQLite's
``Service``. The caller must authenticate first and supply server-owned scope
and role out of band. Never construct a principal from request arguments.
"""

import time
from dataclasses import dataclass

from contracts.operations import (
    AuthorizationError,
    ContractError,
    ContractPermissionError,
    MissingArgument,
    UnknownOperation,
    UnsupportedArgument,
)

from .authority_usage import AuthorityUsage
from .opensearch_authority import SCHEMA, OpenSearchAuthority, WriteConflict


@dataclass(frozen=True)
class AuthorityPrincipal:
    """Authenticated invocation context supplied by a trusted host, not a credential."""

    namespace: str
    workspace: str
    role: str  # 'read' or 'write'; native credential adapters normalize to these roles.


class RevisionConflict(ContractError):
    code = 'revision_conflict'
    status = 409


class AuthorityUnavailable(RuntimeError):
    code = 'authority_unavailable'
    status = 503


# The SQLite registry is not an allowlist for this backend. In particular,
# scope, visibility, retrieval policies and mutation replay are not interchangeable.
# Each entry is (required fields, optional fields) with exact JSON value types.
_NULLABLE_TEXT = (str, type(None))
_ARGUMENTS = {
    'health': ({}, {}),
    'usage': ({}, {}),
    'search_hybrid': ({'query': str}, {'limit': int, 'prefetch': bool, 'as_of': _NULLABLE_TEXT,
                                      'overlap_start': _NULLABLE_TEXT, 'overlap_end': _NULLABLE_TEXT}),
    'browse': ({}, {'limit': int, 'offset': int}),
    'inspect': ({'id': str}, {}),
    'remember': ({'content': str, 'source': str}, {'category': str, 'request_id': _NULLABLE_TEXT,
                                                  't_valid': _NULLABLE_TEXT}),
    'correct': ({'id': str, 'content': str, 'source': str, 'expected_revision': int},
                {'t_valid': _NULLABLE_TEXT}),
    'forget': ({'id': str, 'expected_revision': int}, {}),
}
_WRITES = frozenset({'remember', 'correct', 'forget'})


def _arguments(operation, args):
    if not isinstance(args, dict):
        raise ContractError('args must be an object', code='invalid_args')
    required, optional = _ARGUMENTS[operation]
    fields = required | optional
    if args.keys() - fields.keys():
        raise UnsupportedArgument('unsupported argument in OpenSearch authority mode')
    if required.keys() - args.keys():
        raise MissingArgument('missing required argument in OpenSearch authority mode')
    for key, value in args.items():
        accepted = fields[key]
        if type(value) not in (accepted if isinstance(accepted, tuple) else (accepted,)):
            raise ContractError('invalid authority argument type', code='invalid_args')
    call_args = dict(args)
    if 'id' in call_args:
        call_args['ident'] = call_args.pop('id')
    return call_args


class OpenSearchService:
    """Serve one verified OpenSearch index and one exact namespace/workspace.

    Startup verifies and pins an existing authority; it never initializes one.
    Native operation names and their exact ``memory_`` spellings are accepted.
    Any other operation is refused without consulting a secondary backend.
    """

    def __init__(self, authority: OpenSearchAuthority):
        if not isinstance(authority, OpenSearchAuthority):
            raise TypeError('OpenSearchService requires an OpenSearchAuthority')
        self._authority = authority
        self._scope = (authority.namespace, authority.workspace)
        self._usage = AuthorityUsage()
        self._check_scope_binding()
        self._verify()

    def _check_scope_binding(self):
        namespace, workspace = self._scope
        if ((self._authority.namespace, self._authority.workspace) != self._scope
                or self._authority.scope != {'namespace': namespace, 'workspace': workspace}):
            raise AuthorizationError('authority scope binding changed')

    def _verify(self):
        try:
            self._authority.verify()
        except (RuntimeError, ValueError, OSError):
            raise AuthorityUnavailable('OpenSearch authority verification failed') from None

    def dispatch(self, operation, args, principal: AuthorityPrincipal | None = None):
        if not isinstance(principal, AuthorityPrincipal):
            raise ContractPermissionError('authenticated authority principal required')
        self._check_scope_binding()
        if (principal.namespace, principal.workspace) != self._scope or principal.role not in ('read', 'write'):
            raise AuthorizationError('authority scope or role not permitted')
        if not isinstance(operation, str):
            raise UnknownOperation('unknown OpenSearch authority operation')
        operation = operation.removeprefix('memory_')
        if operation not in _ARGUMENTS:
            raise UnknownOperation('unknown OpenSearch authority operation')
        if operation in _WRITES and principal.role != 'write':
            raise AuthorizationError('write credential required')
        call_args = _arguments(operation, args)

        if operation == 'usage':
            return self._usage.report()
        if operation == 'health':
            self._verify()
            namespace, workspace = self._scope
            return {'status': 'ok', 'engine': 'Palimpsest', 'memory_backend': 'opensearch',
                    'authoritative': True, 'schema': SCHEMA, 'namespace': namespace, 'workspace': workspace,
                    'embedding_dimension': self._authority.backend.dimension, 'credential_role': principal.role}

        metric = operation
        if operation == 'search_hybrid':
            metric = 'prefetch' if call_args.get('prefetch') else 'search'
        started = time.monotonic()
        outcome = 'error'
        try:
            if operation == 'search_hybrid':
                result = self._search(**call_args)
                outcome = 'ok' if result['results'] else 'empty'
            else:
                # The explicit allowlist above bounds this to the native core.
                result = getattr(self._authority, operation)(**call_args)
                outcome = 'ok'
            return result
        except WriteConflict:
            raise RevisionConflict('memory revision conflict; inspect before retrying') from None
        except ValueError:
            raise ContractError('memory unavailable or invalid arguments') from None
        except (RuntimeError, OSError):
            message = 'OpenSearch authority unavailable'
            if operation in _WRITES:
                message += ' or outcome unconfirmed; inspect before retrying'
            raise AuthorityUnavailable(message) from None
        finally:
            self._usage.record(metric, outcome, int((time.monotonic() - started) * 1000))

    def _search(self, query, limit=5, prefetch=False, as_of=None, overlap_start=None, overlap_end=None):
        if not 1 <= limit <= 20:
            raise ValueError('limit must be 1 through 20')
        rows = self._authority.search(query, min(8, limit) if prefetch else limit, as_of=as_of,
                                      overlap_start=overlap_start, overlap_end=overlap_end)
        return {'results': rows, 'retrieval_status': 'supported' if rows else 'insufficient_evidence',
                'abstention_reason': None if rows else 'no_eligible_evidence',
                'retrieval_metadata_version': 'opensearch-authority-v1', 'as_of': as_of}
