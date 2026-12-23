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

from palimpsest.authority_usage import AuthorityUsage
from palimpsest.opensearch_authority import OpenSearchAuthority, WriteConflict
from palimpsest.opensearch_literal_bsc import OpenSearchLiteralBSC
from palimpsest.opensearch_retention_receipt import retention_receipt
from palimpsest.opensearch_revision import (
    correction_history,
    inspect_retained,
    select_retained_revision,
)


@dataclass(frozen=True)
class AuthorityPrincipal:
    """Trusted host context; principal_id is a stable label, never a bearer token."""

    namespace: str
    workspace: str
    role: str  # 'read' or 'write'; native credential adapters normalize to these roles.
    principal_id: str | None = None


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
    'select_retained_revision': ({'id': str, 'revision': int}, {}),
    'remember': ({'content': str, 'source': str}, {'category': str, 'request_id': _NULLABLE_TEXT,
                                                  't_valid': _NULLABLE_TEXT}),
    'correct': ({'id': str, 'content': str, 'source': str, 'expected_revision': int},
                {'t_valid': _NULLABLE_TEXT, 'request_id': _NULLABLE_TEXT}),
    'correction_history': ({'id': str}, {'limit': int}),
    'forget': ({'id': str, 'expected_revision': int}, {}),
    'set_retention': ({'id': str, 'expires_at': str, 'expected_revision': int}, {}),
    'retention_preview': ({}, {'now': _NULLABLE_TEXT, 'policy_version': str}),
    'retention_execute': ({'now': str, 'policy_version': str, 'preview_hash': str,
                           'confirmed': bool, 'request_id': str}, {}),
    'retention_receipt': ({'request_id': str}, {}),
}
_BSC_WRITE_OPTIONS = {'memory_id': _NULLABLE_TEXT, 'dimensions': int,
                      'expires_at': _NULLABLE_TEXT, 'request_id': _NULLABLE_TEXT}
_LITERAL_BSC_ARGUMENTS = {
    'bsc_put_association': ({'subject': str, 'relation': str, 'value': str},
                            {'role': _NULLABLE_TEXT, **_BSC_WRITE_OPTIONS}),
    'bsc_put_sequence': ({'items': list}, _BSC_WRITE_OPTIONS),
    'bsc_query_association': ({'subject': str, 'relation': str, 'candidates': list},
                              {'role': _NULLABLE_TEXT, 'dimensions': int}),
    'bsc_query_sequence': ({'sequence': list}, {'dimensions': int}),
}
_WRITES = frozenset({'remember', 'correct', 'forget', 'set_retention', 'retention_execute',
                     'bsc_put_association', 'bsc_put_sequence'})
_UNMETERED = frozenset({'correction_history', 'select_retained_revision',
                        'bsc_query_association', 'bsc_query_sequence'})


def _arguments(schema, args):
    if not isinstance(args, dict):
        raise ContractError('args must be an object', code='invalid_args')
    required, optional = schema
    fields = required | optional
    if args.keys() - fields.keys():
        raise UnsupportedArgument('unsupported argument in OpenSearch authority mode')
    if required.keys() - args.keys():
        raise MissingArgument('missing required argument in OpenSearch authority mode')
    for key, value in args.items():
        accepted = fields[key]
        if (type(value) not in (accepted if isinstance(accepted, tuple) else (accepted,))
                or (accepted is list and any(type(item) is not str for item in value))):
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

    def __init__(self, authority: OpenSearchAuthority, *, literal_bsc: OpenSearchLiteralBSC | None = None,
                 enable_exact_revision_metadata: bool = False):
        if type(enable_exact_revision_metadata) is not bool:
            raise ValueError('invalid exact revision metadata option; require boolean')
        self._enable_exact_revision_metadata = enable_exact_revision_metadata
        if not isinstance(authority, OpenSearchAuthority):
            raise TypeError('OpenSearchService requires an OpenSearchAuthority')
        self._authority = authority
        self._scope = (authority.namespace, authority.workspace)
        self._literal_bsc = literal_bsc
        self._usage = AuthorityUsage()
        self._check_scope_binding()
        if literal_bsc is not None:
            if not isinstance(literal_bsc, OpenSearchLiteralBSC) or not self._literal_bsc_matches(literal_bsc):
                raise ValueError('literal BSC requires a separate scoped index and matching authority')
            if literal_bsc.strict_sources:
                raise ValueError('strict literal BSC requires native principal dispatch')
            self._literal_bsc_binding = (literal_bsc.repo, literal_bsc.repo.backend, literal_bsc.repo.backend.index)
        self._verify()

    @property
    def scope(self) -> tuple[str, str]:
        """The pinned namespace and workspace for transport bindings."""
        return self._scope

    def _literal_bsc_matches(self, bsc):
        repo = bsc.repo
        index = self._authority.backend.index
        return (bsc.authority is self._authority and (repo.namespace, repo.workspace) == self._scope
                and repo.scope == self._authority.scope and repo.backend.index not in (index, index + '-bsc'))

    def _check_scope_binding(self):
        namespace, workspace = self._scope
        if ((self._authority.namespace, self._authority.workspace) != self._scope
                or self._authority.scope != {'namespace': namespace, 'workspace': workspace}):
            raise AuthorizationError('authority scope binding changed')

    def _verify(self):
        try:
            return self._authority.verify()
        except (RuntimeError, ValueError, OSError):
            raise AuthorityUnavailable('OpenSearch authority verification failed') from None

    def dispatch(self, operation, args, principal: AuthorityPrincipal | None = None) -> dict:
        if not isinstance(principal, AuthorityPrincipal):
            raise ContractPermissionError('authenticated authority principal required')
        self._check_scope_binding()
        if (principal.namespace, principal.workspace) != self._scope or principal.role not in ('read', 'write'):
            raise AuthorizationError('authority scope or role not permitted')
        if not isinstance(operation, str):
            raise UnknownOperation('unknown OpenSearch authority operation')
        operation = operation.removeprefix('memory_')
        if operation == 'select_retained_revision' and not self._enable_exact_revision_metadata:
            raise UnknownOperation('unknown OpenSearch authority operation')
        schema = _ARGUMENTS.get(operation)
        bsc = self._literal_bsc
        if schema is None and bsc is not None:
            schema = _LITERAL_BSC_ARGUMENTS.get(operation)
        if schema is None:
            raise UnknownOperation('unknown OpenSearch authority operation')
        if operation in _WRITES and principal.role != 'write':
            raise AuthorizationError('write credential required')
        call_args = _arguments(schema, args)
        if operation == 'correct':
            actor = principal.principal_id
            if type(actor) is not str or not actor.strip() or len(actor) > 256 or '\x00' in actor:
                raise AuthorizationError('stable authenticated principal ID required for correction')
            call_args['actor'] = actor
        if bsc is not None and operation in _LITERAL_BSC_ARGUMENTS:
            if (bsc.strict_sources or not self._literal_bsc_matches(bsc)
                    or (bsc.repo, bsc.repo.backend, bsc.repo.backend.index) != self._literal_bsc_binding):
                raise AuthorizationError('literal BSC binding changed')

        if operation == 'usage':
            return self._usage.report()
        if operation == 'health':
            verified_schema = self._verify()
            namespace, workspace = self._scope
            return {'status': 'ok', 'engine': 'Palimpsest', 'memory_backend': 'opensearch',
                    'authoritative': True, 'schema': verified_schema, 'namespace': namespace, 'workspace': workspace,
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
            elif operation == 'correction_history':
                result = correction_history(self._authority, **call_args)
            elif operation == 'inspect':
                result = inspect_retained(self._authority, **call_args)
            elif operation == 'select_retained_revision':
                result = select_retained_revision(self._authority, **call_args)
            elif operation == 'retention_receipt':
                result = retention_receipt(self._authority, **call_args)
            elif bsc is not None and operation in _LITERAL_BSC_ARGUMENTS:
                result = getattr(bsc, operation)(**call_args)
                # Match the MCP structured-content envelope for non-object returns.
                if operation == 'bsc_query_association':
                    result = {'result': [list(pair) for pair in result]}
                elif operation == 'bsc_query_sequence':
                    result = {'result': result}
            else:
                result = getattr(self._authority, operation)(**call_args)
            if operation != 'search_hybrid':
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
            if operation not in _UNMETERED:
                self._usage.record(metric, outcome, int((time.monotonic() - started) * 1000))

    def _search(self, query, limit=5, prefetch=False, as_of=None, overlap_start=None, overlap_end=None):
        if not 1 <= limit <= 20:
            raise ValueError('limit must be 1 through 20')
        rows = self._authority.search(query, min(8, limit) if prefetch else limit, as_of=as_of,
                                      overlap_start=overlap_start, overlap_end=overlap_end, prefetch=prefetch)
        return {'results': rows, 'retrieval_status': 'supported' if rows else 'insufficient_evidence',
                'abstention_reason': None if rows else 'no_eligible_evidence',
                'retrieval_metadata_version': 'opensearch-authority-v1', 'as_of': as_of}
