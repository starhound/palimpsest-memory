"""Bounded authenticated MCP surface for the OpenSearch-authoritative core."""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import time
from contextvars import ContextVar
from functools import partial
from ipaddress import ip_address
from typing import Annotated, Any, Literal
from uuid import uuid4

import anyio
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import CallToolRequest, CallToolResult, ServerResult, ToolAnnotations
from pydantic import Field, StrictBool, StrictInt, TypeAdapter
from starlette.responses import JSONResponse

from palimpsest.authority_usage import AuthorityUsage
from palimpsest.opensearch_authority import SCHEMA, WriteConflict
from palimpsest.opensearch_credentials import CredentialRegistryUnavailable
from palimpsest.relationship_policy import RELATIONSHIP_VERSION
from palimpsest.security import AuthenticationError, SecurityError
from contracts.operations import RequestDenied

from .http_admission import (
    validate_body_limit,
    validate_body_timeout,
    validate_worker_limit,
)
from .mcp_execution import validate_drain_timeout
from .mcp_http_admission import (
    McpBodyAdmissionMiddleware,
    McpHttpAdmissionMiddleware,
    ShutdownAdmissionFlag,
    install_lifespan_drain,
)
from .opensearch_credential_integration import (
    OpenSearchAuthorityCredentialAdapter,
    register_credential_management_tools,
)

_AUDIT = logging.getLogger('palimpsest.authority.audit')
LiteralBSCDimensions = Annotated[StrictInt, Field(ge=256, le=65536)]
LiteralBSCLabel = Annotated[str, Field(min_length=1, max_length=256)]
LiteralBSCOption = Annotated[str, Field(min_length=1, max_length=128)]
LiteralBSCValue = Annotated[str, Field(min_length=1, max_length=4096)]
LiteralBSCValues = Annotated[list[LiteralBSCValue], Field(min_length=1, max_length=256)]
LiteralBSCRecallLimit = Annotated[StrictInt, Field(ge=1, le=32)]


class AuthorityCredentials:
    """One operator-managed credential per role, both bound to one scope."""

    def __init__(self, read_token, write_token, workspace, *, writer_label='authority-writer',
                 maintenance_read_token=None, maintenance_write_token=None):
        for token in (read_token, write_token):
            if (not isinstance(token, str) or not 32 <= len(token) <= 8192
                    or any(not 33 <= ord(c) <= 126 for c in token)):
                raise ValueError('authority requires separate read and write tokens of at least 32 ASCII characters')
        if read_token == write_token:
            raise ValueError('authority read and write tokens must differ')
        maintenance = (maintenance_read_token, maintenance_write_token)
        if (maintenance[0] is None) != (maintenance[1] is None):
            raise ValueError('maintenance read and write tokens must be configured together')
        for token in maintenance:
            if token is not None and (not isinstance(token, str) or not 32 <= len(token) <= 8192
                                      or any(not 33 <= ord(c) <= 126 for c in token)):
                raise ValueError('invalid maintenance credential')
        all_tokens = (read_token, write_token, *maintenance)
        configured = [token for token in all_tokens if token is not None]
        if len(set(configured)) != len(configured):
            raise ValueError('authority credentials must all differ')
        if not re.fullmatch(r'[a-zA-Z0-9_.-]{1,64}', writer_label):
            raise ValueError('invalid authority writer credential label')
        self.writer_label = writer_label
        self.workspace = workspace
        self._read, self._write = (hashlib.sha256(t.encode()).digest() for t in (read_token, write_token))
        self._maintenance_read = (hashlib.sha256(maintenance_read_token.encode()).digest()
                                  if maintenance_read_token is not None else None)
        self._maintenance_write = (hashlib.sha256(maintenance_write_token.encode()).digest()
                                   if maintenance_write_token is not None else None)
        self.has_maintenance_credentials = maintenance_read_token is not None

    def authenticate(self, token, workspace=None):
        if not isinstance(token, str) or not 32 <= len(token) <= 8192 or workspace != self.workspace:
            raise AuthenticationError('unauthorized')
        digest = hashlib.sha256(token.encode()).digest()
        if self._maintenance_write is not None and hmac.compare_digest(digest, self._maintenance_write):
            return 'maintenance-write'
        if self._maintenance_read is not None and hmac.compare_digest(digest, self._maintenance_read):
            return 'maintenance-read'
        if hmac.compare_digest(digest, self._write):
            return 'write'
        if hmac.compare_digest(digest, self._read):
            return 'read'
        raise AuthenticationError('unauthorized')


class LoopbackOnly:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope['type'] == 'http':
            client = scope.get('client')
            try:
                local = client is not None and ip_address(client[0]).is_loopback
            except ValueError:
                local = False
            if not local:
                await JSONResponse({'error': 'loopback transport required'}, status_code=403)(scope, receive, send)
                return
        await self.app(scope, receive, send)


class _CursorRefused(Exception):
    """Internal signal for an authenticated paging refusal."""


_CURSOR_REFUSAL: ContextVar[bool] = ContextVar('opensearch_cursor_refusal', default=False)
_CURRENT_TOOL: ContextVar[tuple[str, bool] | None] = ContextVar('opensearch_authority_current_tool', default=None)
_REQUEST_PRINCIPAL: ContextVar[Any] = ContextVar('opensearch_authority_request_principal', default=None)
_MCP_SERVER_RESULT = TypeAdapter(ServerResult)

_PROTECTED_PROPOSER_TOOLS = frozenset({
    'candidate_capture', 'candidate_capture_automatic', 'candidate_inspect', 'candidate_list',
    'capture_consent_inspect', 'capture_consent_history', 'capture_consent_set',
    'memory_proposal_submit', 'memory_proposal_inspect', 'memory_proposal_list',
    'memory_health', 'memory_usage',
})
_PROTECTED_REVIEWER_TOOLS = frozenset({
    'candidate_inspect', 'candidate_list', 'candidate_review_preview',
    'candidate_review_approve', 'candidate_approve', 'candidate_recover', 'candidate_reject',
    'memory_proposal_inspect', 'memory_proposal_list', 'memory_proposal_preview',
    'memory_proposal_decide', 'memory_proposal_confirm',
    'memory_health', 'memory_usage',
})
_PROTECTED_RECEIPT_TOOLS = frozenset({
    'memory_proposal_receipt', 'candidate_decision_receipt', 'memory_health', 'memory_usage',
})
_PROTECTED_PROPOSAL_TOOLS = frozenset({
    'memory_proposal_submit', 'memory_proposal_inspect', 'memory_proposal_list',
    'memory_proposal_preview', 'memory_proposal_decide', 'memory_proposal_receipt',
    'memory_proposal_confirm', 'candidate_decision_receipt',
})
_PROTECTED_ADMIN_TOOLS = frozenset({
    'credential_create', 'credential_list', 'credential_rotate', 'credential_revoke',
})
_PROTECTED_DECISIONS = frozenset({'candidate_review_approve', 'candidate_reject', 'proposal_decide'})


class AuthorityToolServer(FastMCP):
    def __init__(self, *args, shutdown_event=None, **kwargs):
        super().__init__(*args, **kwargs)
        self._shutdown_event = shutdown_event
        self._active_calls = 0

    def _setup_handlers(self):
        super()._setup_handlers()
        handlers = self._mcp_server.request_handlers
        standard_call = handlers[CallToolRequest]

        async def call(request):
            if request.params.name != 'memory_search_hybrid_page':
                return await standard_call(request)
            marker = _CURSOR_REFUSAL.set(False)
            try:
                ordinary = await standard_call(request)
                if not _CURSOR_REFUSAL.get():
                    return ordinary
                return _MCP_SERVER_RESULT.validate_python(CallToolResult.model_validate({
                    'isError': True,
                    'content': [{'type': 'text', 'text': (
                        'Discard previous pages and explicitly restart the search without a cursor.')}],
                    'structuredContent': {'error': {'code': 'cursor_invalid', 'restart': {
                        'version': 'cursor-restart-v1', 'action': 'restart_search',
                        'discard_previous_results': True, 'automatic_retry': False,
                    }}},
                }))
            finally:
                _CURSOR_REFUSAL.reset(marker)

        handlers[CallToolRequest] = call

    async def drain_execution(self, *, timeout_ms):
        if self._shutdown_event is not None:
            self._shutdown_event.set()
        with anyio.move_on_after(timeout_ms / 1000, shield=True):
            while self._active_calls:
                await anyio.sleep(0.01)
            return True
        return False

    async def list_tools(self):
        tools = [tool.model_copy(deep=True) for tool in await super().list_tools()]
        for tool in tools:
            tool.inputSchema = dict(tool.inputSchema, additionalProperties=False)
        return tools

    async def call_tool(self, name, arguments):
        known = next((tool for tool in await self.list_tools() if tool.name == name), None)
        if known is None or not isinstance(arguments, dict) or set(arguments) - set(known.inputSchema.get('properties', {})):
            raise ToolError('unsupported memory operation or arguments in OpenSearch authority mode')
        if name == 'memory_browse' and 'sources' in arguments:
            sources = arguments['sources']
            if not isinstance(sources, list) or not 1 <= len(sources) <= 2 or not all(
                    isinstance(source, str) and source.strip() for source in sources):
                raise ToolError('invalid browse sources')
        if name == 'memory_retrieve_with_attribution' and any(
                arguments.get(key) is not None for key in ('as_of', 'overlap_start', 'overlap_end')):
            from palimpsest.temporal import overlap_bounds

            # FastMCP can decode the string "null" into an omitted selector.
            # Refuse malformed raw input before it can trigger a write.
            try:
                if arguments.get('as_of') is not None:
                    from palimpsest.temporal import aware_timestamp

                    aware_timestamp(arguments['as_of'], 'as_of')
                overlap_bounds(arguments.get('overlap_start'), arguments.get('overlap_end'),
                               as_of=arguments.get('as_of'))
            except (ValueError, OverflowError) as exc:
                raise ToolError(str(exc)) from None
        if name == 'memory_search_hybrid' and arguments.get('relationship_policy') is not None:
            # FastMCP can decode JSON-looking strings before the tool sees them.
            # Validate the opt-in at the raw boundary without changing legacy recall.
            if not isinstance(arguments['relationship_policy'], dict):
                raise ToolError('relationship_policy must be a JSON object or null')
            if any(arguments.get(bound) is not None for bound in ('as_of', 'overlap_start', 'overlap_end')):
                raise ToolError('relationship_policy is current-only; omit as_of, overlap_start and overlap_end')
            if type(arguments.get('prefetch', False)) is not bool:
                raise ToolError('prefetch must be a boolean for relationship recall')
            if not isinstance(arguments.get('query'), str):
                raise ToolError('query must be a string for relationship recall')
        if name == 'memory_search_hybrid' and arguments.get('typo_policy') is not None:
            policy = arguments['typo_policy']
            if not isinstance(policy, dict):
                raise ToolError('typo_policy must be a JSON object or null')
            if set(policy) - {'version', 'terms', 'candidate_limit', 'max_work'}:
                raise ToolError('unsupported typo_policy fields')
            terms = policy.get('terms')
            if (not isinstance(terms, list) or len(terms) != 1
                    or not isinstance(terms[0], str) or not re.fullmatch(r'[a-z]{5,24}', terms[0])):
                raise ToolError('typo_policy.terms must contain one lowercase ASCII token')
            if 'version' in policy and policy['version'] != 'typo-fallback-v1':
                raise ToolError('unsupported typo_policy version')
            for key, low, high in (('candidate_limit', 1, 64), ('max_work', 1, 2000000)):
                if key in policy and (type(policy[key]) is not int or not low <= policy[key] <= high):
                    raise ToolError(f'invalid typo_policy {key}')
            if any(arguments.get(bound) is not None for bound in ('as_of', 'overlap_start', 'overlap_end')):
                raise ToolError('typo_policy is current-only; omit as_of and overlap bounds')
            if arguments.get('relationship_policy') is not None:
                raise ToolError('typo_policy cannot combine with relationship_policy')
            if type(arguments.get('prefetch', False)) is not bool:
                raise ToolError('prefetch must be a boolean for typo recall')
            if not isinstance(arguments.get('query'), str):
                raise ToolError('query must be a string for typo recall')
        annotations = getattr(known, 'annotations', None)
        read_only = bool(annotations is not None and getattr(annotations, 'readOnlyHint', False) is True)
        tool_marker = _CURRENT_TOOL.set((name, read_only))
        try:
            if self._shutdown_event is None:
                return await self._call_validated_tool(name, arguments)
            if self._shutdown_event.is_set():
                raise ToolError('server shutting down; no tool invocation')
            self._active_calls += 1
            try:
                return await self._call_validated_tool(name, arguments)
            finally:
                self._active_calls -= 1
        finally:
            _CURRENT_TOOL.reset(tool_marker)

    async def _call_validated_tool(self, name, arguments):
        try:
            return await super().call_tool(name, arguments)
        except (ToolError, _CursorRefused) as exc:
            if name != 'memory_search_hybrid_page' or not (
                    isinstance(exc, _CursorRefused) or isinstance(exc.__cause__, _CursorRefused)):
                raise
            # Older SDKs cannot pass a typed error through the tool converter.
            _CURSOR_REFUSAL.set(True)
            raise ToolError('cursor refused') from None


def create_authority_app(store, credentials, *, max_requests=32, max_body_bytes=1048576,
                         body_timeout=10., shutdown_event=None, candidate_service=None,
                         provenance_service=None, audit_chain=None,
                         audit_checkpoint_signer=None, audit_checkpoint_verifier=None,
                         attribution_service=None, literal_bsc=None, document_runtime=None,
                         memory_documents=None,
                         drain_on_exit=False, drain_timeout_ms=1000, enable_exact_revision_metadata=False,
                         enable_relationship_recall=False, enable_native_typo_recall=False,
                         protected_review=False):
    from .palimpsest_mcp_http import RegistryAuthMiddleware, _request_authorization

    if type(enable_exact_revision_metadata) is not bool:
        raise ValueError('invalid exact revision metadata option; require boolean')
    if type(enable_relationship_recall) is not bool:
        raise ValueError('invalid relationship recall option; require boolean')
    if type(enable_native_typo_recall) is not bool:
        raise ValueError('invalid native typo recall option; require boolean')
    if type(protected_review) is not bool:
        raise ValueError('invalid protected review option; require boolean')

    validate_worker_limit(max_requests, 'max_requests')
    validate_body_limit(max_body_bytes)
    validate_body_timeout(body_timeout)
    if type(drain_on_exit) is not bool:
        raise ValueError('invalid MCP drain option; require boolean')
    validate_drain_timeout(drain_timeout_ms)
    if drain_on_exit and shutdown_event is None:
        shutdown_event = ShutdownAdmissionFlag()
    # The existing middleware expects the service to expose these two attributes.
    from types import SimpleNamespace
    service = SimpleNamespace(store=store, security=credentials)
    server = AuthorityToolServer('palimpsest-opensearch', stateless_http=True, json_response=True,
                                 shutdown_event=shutdown_event if drain_on_exit else None)
    limiter = anyio.CapacityLimiter(max_requests)
    usage = AuthorityUsage()
    paging_enabled = isinstance(credentials, OpenSearchAuthorityCredentialAdapter)
    if protected_review and getattr(credentials, 'has_maintenance_credentials', False):
        raise ValueError('static maintenance credentials are unavailable with protected review')
    if protected_review:
        registry = getattr(credentials, 'registry', None)
        if (not paging_enabled or registry is None
                or getattr(registry, 'protected_review', False) is not True
                or not callable(getattr(credentials, 'authenticate_principal', None))):
            raise ValueError('protected review requires a native credential registry initialized with protected review')
        if candidate_service is None:
            raise ValueError('protected review requires a dedicated candidate proposal index')

    async def authenticate(token):
        return await anyio.to_thread.run_sync(partial(credentials.authenticate, workspace=store.workspace),
                                              token, limiter=limiter)
    if audit_chain is not None:
        if (audit_chain.namespace, audit_chain.workspace) != (store.namespace, store.workspace):
            raise ValueError('audit chain scope must match authority scope')
        if audit_chain.backend.index == store.backend.index:
            raise ValueError('audit chain must use a separate index')
    if audit_chain is None and (audit_checkpoint_signer is not None or audit_checkpoint_verifier is not None):
        raise ValueError('audit callbacks require an audit chain')
    if any(callback is not None and not callable(callback) for callback in (audit_checkpoint_signer, audit_checkpoint_verifier)):
        raise ValueError('audit callbacks must be callable')

    def reauthenticate(method, *args, **kwargs):
        # Translate only authentication failures, before any tool side effects.
        try:
            return method(*args, **kwargs)
        except CredentialRegistryUnavailable:
            raise ToolError('credential registry unavailable') from None
        except AuthenticationError:
            raise ToolError('unauthorized') from None

    def authenticate_role(token):
        return reauthenticate(credentials.authenticate, token, workspace=store.workspace)

    def authenticate_principal(token):
        return reauthenticate(credentials.authenticate_principal, token, store.workspace)

    def live_protected(principal, capability):
        registry = getattr(credentials, 'registry', None)
        if registry is None or getattr(registry, 'protected_review', False) is not True:
            raise RequestDenied('protected review unavailable')
        return registry.require_live_protected_capability(principal, capability)

    def claim_protected_decision(principal, decision_id):
        from palimpsest.opensearch_protected_review import ProtectedReviewRefusal
        registry = getattr(credentials, 'registry', None)
        if registry is None or getattr(registry, 'protected_review', False) is not True:
            raise ProtectedReviewRefusal('request_denied')
        try:
            return registry.claim_protected_review_decision(
                principal, 'proposal_review', decision_id=decision_id)
        except Exception:
            raise ProtectedReviewRefusal('request_denied') from None

    def protected_principal_now():
        principal = _REQUEST_PRINCIPAL.get()
        if principal is not None:
            return principal
        context = _request_authorization.get()
        if context is None or context[0] is not service:
            raise ToolError('unauthorized')
        return authenticate_principal(context[1])

    def protected_audit_details(result):
        details = {}
        if not isinstance(result, dict):
            return details
        digest = result.get('review_envelope_sha256')
        if isinstance(digest, str) and re.fullmatch(r'[0-9a-f]{64}', digest):
            details['review_envelope_sha256'] = digest
        event = result.get('review_event')
        if isinstance(event, dict):
            event_id = event.get('id')
            if (isinstance(event_id, str) and event_id and len(event_id) <= 256
                    and not any(char.isspace() for char in event_id)):
                details['review_event_id'] = event_id
        for field, key in (('candidate_id', 'candidate_id'), ('authority_memory_id', 'memory_id'),
                           ('memory_id', 'memory_id'), ('id', 'candidate_id'),
                           ('proposal_id', 'proposal_id')):
            value = result.get(field)
            if (key not in details and isinstance(value, str) and value
                    and len(value) <= 256 and not any(char.isspace() for char in value)):
                details[key] = value
        receipt = result.get('operation_receipt')
        if isinstance(receipt, dict):
            for field, key in (('operation', 'proposal_operation_id'),
                               ('decision', 'proposal_decision_id'),
                               ('target', 'proposal_target_id'),
                               ('decision_gate_epoch', 'decision_gate_epoch_count')):
                value = receipt.get(field)
                if (isinstance(value, str) and value and len(value) <= 256
                        and not any(char.isspace() for char in value)):
                    details[key] = value
                elif key.endswith('_count') and type(value) is int:
                    details[key] = value
        return details

    async def run(method, *args, write=False, operation=None, report_role=False, correction_actor=False,
                  bind_actor=False, require_write=False, protected_request_id=None):
        context = _request_authorization.get()
        if context is None or context[0] is not service:
            raise ToolError('unauthorized')
        audit_write = write and operation not in (
            None, 'candidate_inspect', 'evidence_read', 'evidence_verify', 'proposal_confirm')
        principal = credentials.writer_label
        actor = None
        capability_authorized = False
        if protected_review:
            try:
                actor = await anyio.to_thread.run_sync(authenticate_principal, context[1], limiter=limiter)
            except ToolError:
                raise
            except Exception:
                raise ToolError('unauthorized') from None
            principal = actor.principal_id
            capabilities = tuple(getattr(actor, 'capabilities', ()) or ())
            role = ('write' if actor.role in ('admin', 'read-write')
                    or any(cap in capabilities for cap in ('proposal_submit', 'proposal_review', 'proposal_receipt'))
                    else 'read')
            tool_name, read_only = _CURRENT_TOOL.get() or (None, False)
            if any(cap not in ('proposal_submit', 'proposal_review', 'proposal_receipt')
                   for cap in capabilities) or len(capabilities) > 1:
                raise ToolError('request_denied')
            if 'proposal_submit' in capabilities and 'proposal_review' in capabilities:
                raise ToolError('request_denied')
            if 'proposal_submit' in capabilities:
                if tool_name not in _PROTECTED_PROPOSER_TOOLS:
                    raise ToolError('request_denied')
                try:
                    await anyio.to_thread.run_sync(partial(live_protected, actor, 'proposal_submit'),
                                                   limiter=limiter)
                except Exception:
                    raise ToolError('request_denied') from None
                capability_authorized = True
            elif 'proposal_review' in capabilities:
                if tool_name not in _PROTECTED_REVIEWER_TOOLS:
                    raise ToolError('request_denied')
                try:
                    await anyio.to_thread.run_sync(partial(live_protected, actor, 'proposal_review'),
                                                   limiter=limiter)
                except Exception:
                    raise ToolError('request_denied') from None
                capability_authorized = True
            elif 'proposal_receipt' in capabilities:
                if tool_name not in _PROTECTED_RECEIPT_TOOLS:
                    raise ToolError('request_denied')
                try:
                    await anyio.to_thread.run_sync(partial(live_protected, actor, 'proposal_receipt'),
                                                   limiter=limiter)
                except Exception:
                    raise ToolError('request_denied') from None
                capability_authorized = True
            elif actor.role == 'admin' and tool_name in _PROTECTED_ADMIN_TOOLS:
                pass
            elif read_only and tool_name not in _PROTECTED_PROPOSAL_TOOLS:
                pass
            else:
                raise ToolError('request_denied')
            if not capability_authorized and (write or require_write) and role != 'write':
                raise ToolError('write credential required')
        else:
            if ((correction_actor or bind_actor or (audit_write and audit_chain is not None))
                    and hasattr(credentials, 'authenticate_principal')):
                actor = await anyio.to_thread.run_sync(authenticate_principal, context[1], limiter=limiter)
                principal = actor.principal_id
                role = 'write' if actor.role in ('admin', 'read-write') else 'read'
            else:
                role = await anyio.to_thread.run_sync(authenticate_role, context[1], limiter=limiter)
            tool_name, _ = _CURRENT_TOOL.get() or (None, False)
            if role.startswith('maintenance-'):
                read_tools = {'memory_health', 'memory_browse', 'memory_inspect',
                              'memory_select_retained_revision'}
                write_tools = {'memory_health', 'candidate_list', 'candidate_inspect',
                               'candidate_approve', 'candidate_reject'}
                allowed = read_tools if role == 'maintenance-read' else write_tools
                if tool_name not in allowed:
                    raise ToolError('maintenance credential scope denied')
                role = 'write' if role == 'maintenance-write' else 'read'
            if (write or require_write) and role != 'write':
                raise ToolError('write credential required')
        if correction_actor or bind_actor:
            method = partial(method, actor=principal)
        start = time.monotonic()
        outcome = 'error'
        audit = None
        write_confirmed = False
        if audit_write:
            if (protected_review and operation in _PROTECTED_DECISIONS
                    and isinstance(protected_request_id, str) and protected_request_id):
                event_id = hashlib.sha256(json.dumps([
                    'opensearch-protected-review-audit-v1', store.namespace, store.workspace,
                    operation, principal, protected_request_id,
                ], separators=(',', ':'), ensure_ascii=True).encode()).hexdigest()
            else:
                event_id = uuid4().hex
            audit = {'event_id': event_id, 'credential': principal,
                     'namespace': store.namespace, 'workspace': store.workspace, 'operation': operation}
            _AUDIT.warning('%s', json.dumps({**audit, 'phase': 'started'}))
        principal_token = _REQUEST_PRINCIPAL.set(actor) if protected_review else None
        try:
            try:
                result = await anyio.to_thread.run_sync(method, *args, limiter=limiter)
            except Exception as exc:
                skip_not_confirmed = (protected_review and (
                    isinstance(exc, (ToolError, SecurityError, RequestDenied))
                    or type(exc).__name__ == 'ProtectedReviewRefusal'
                    or operation in _PROTECTED_DECISIONS))
                if audit is not None and audit_chain is not None and not skip_not_confirmed:
                    try:
                        await anyio.to_thread.run_sync(audit_chain.append, {
                            'request_id': audit['event_id'], 'principal': principal,
                            'operation': operation, 'resource': 'authority',
                            'outcome': 'not_confirmed', 'details': {}}, limiter=limiter)
                    except Exception:
                        raise ToolError('write outcome unconfirmed and audit append failed; inspect before retrying') from None
                raise
            write_confirmed = audit_write
            if audit is not None and audit_chain is not None:
                details = protected_audit_details(result) if protected_review else {}
                event_principal = principal
                try:
                    audit_request_id = audit['event_id']
                    if (protected_review and operation == 'proposal_decide'
                            and isinstance(result, dict)):
                        from palimpsest.opensearch_proposal_review import confirmation_audit_event
                        confirmation = confirmation_audit_event(
                            store.namespace, store.workspace, result.get('proposal_id'),
                            result.get('operation_receipt'), result.get('review_event'))
                        audit_request_id = confirmation['event']['request_id']
                        event_principal = confirmation['decision_actor']
                        details = confirmation['event']['details']
                        audit['event_id'] = audit_request_id
                        audit['credential'] = event_principal
                    elif operation == 'forget' and isinstance(result, dict):
                        receipt = result.get('receipt')
                        digest = receipt.get('digest') if isinstance(receipt, dict) else None
                        if isinstance(digest, str) and re.fullmatch(r'[a-f0-9]{64}', digest):
                            # Audit chain append deduplicates this stable operation key
                            # under its own CAS, including concurrent exact replays.
                            audit_request_id = 'forget-confirmed-' + digest
                    event_record = {
                        'request_id': audit_request_id, 'principal': event_principal,
                        'operation': operation, 'resource': 'authority',
                        'outcome': 'confirmed', 'details': details}
                    await anyio.to_thread.run_sync(audit_chain.append, event_record, limiter=limiter)
                    if protected_review and operation == 'proposal_decide':
                        # Do not report a confirmed decision on an append
                        # return alone: prove the exact event is in the chain
                        # and the chain still verifies before success.
                        events = await anyio.to_thread.run_sync(audit_chain.read, limiter=limiter)
                        matches = [saved for saved in events if isinstance(saved, dict)
                                   and saved.get('request_id') == audit_request_id]
                        if len(matches) != 1 or any(
                                matches[0].get(key) != event_record[key]
                                for key in ('request_id', 'principal', 'operation',
                                            'resource', 'outcome', 'details')):
                            raise RuntimeError('confirmation audit proof missing')
                        report = await anyio.to_thread.run_sync(audit_chain.verify, limiter=limiter)
                        if not isinstance(report, dict) or report.get('valid') is not True:
                            raise RuntimeError('audit chain verification failed')
                except Exception:
                    raise ToolError('write confirmed but audit append failed or unconfirmed; inspect before retrying') from None
            results = result.get('results') if isinstance(result, dict) else result
            outcome = 'empty' if operation in ('prefetch','search') and not results else 'ok'
            if audit is not None:
                confirmed = {**audit, 'phase': 'confirmed'}
                # Attribution result IDs are private receipt handles, not audit record IDs.
                if operation not in ('retrieve_attribution', 'attribution_feedback') and isinstance(result, dict):
                    if isinstance(result.get('id'), str):
                        confirmed['record_id'] = result['id']
                    if type(result.get('revision')) is int:
                        confirmed['revision'] = result['revision']
                _AUDIT.warning('%s', json.dumps(confirmed))
            return {**result, 'credential_role': role} if report_role else result
        except WriteConflict:
            raise ToolError('memory revision conflict; inspect before retrying') from None
        except ValueError:
            raise ToolError('memory unavailable or invalid arguments') from None
        except RuntimeError:
            raise ToolError('OpenSearch authority unavailable or outcome unconfirmed; inspect before retrying') from None
        finally:
            if principal_token is not None:
                _REQUEST_PRINCIPAL.reset(principal_token)
            if audit is not None and outcome == 'error':
                phase = 'write_confirmed_audit_not_confirmed' if write_confirmed else 'not_confirmed'
                _AUDIT.warning('%s', json.dumps({**audit, 'phase': phase}))
            if operation is not None:
                usage.record(operation, outcome, int((time.monotonic()-start)*1000))

    def check_health():
        if enable_exact_revision_metadata:
            pin = store.identity()
        else:
            store.verify()
            pin = None
        status = {'status': 'ok', 'engine': 'Palimpsest', 'memory_backend': 'opensearch',
                  'authoritative': True, 'schema': SCHEMA, **store.scope, 'embedding_dimension': store.backend.dimension}
        status['browse_sources'] = True
        if pin is not None:
            status['cognition_authority_id'] = hashlib.sha256(json.dumps([
                'palimpsest-cognition-authority-v1', pin['cluster_uuid'], pin['index_uuid'],
            ], separators=(',', ':')).encode()).hexdigest()
        if paging_enabled:
            status['search_hybrid_page_prefetch'] = True
        status['protected_review'] = protected_review  # Absence is not permission.
        if protected_review:
            status['proposal_contract'] = 'opensearch-memory-proposal-v1'
        if attribution_service is not None:
            status['attribution_point_in_time'] = True
            status['attribution_interval'] = True
        if provenance_service is not None:
            status['temporal_evidence_references'] = True
        return status

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    async def memory_health() -> dict:
        """Verify the authoritative OpenSearch index mapping, scope, and caller's credential role."""
        return await run(check_health, report_role=True)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    async def memory_usage() -> dict:
        """Report bounded, content-free operation counters for this service process."""
        return await run(usage.report)

    async def search_hybrid(query, limit, prefetch, as_of, overlap_start, overlap_end, *,
                            relationship_policy=None, typo_policy=None,
                            include_evidence_references=False):
        if not 1 <= limit <= 20:
            raise ToolError('limit must be 1 through 20')
        if prefetch:
            limit = min(8, limit)
        if type(include_evidence_references) is not bool:
            raise ToolError('include_evidence_references must be a boolean')
        if include_evidence_references:
            if as_of is None and overlap_start is None and overlap_end is None:
                raise ToolError('include_evidence_references requires as_of, overlap_start or overlap_end')
            if relationship_policy is not None or typo_policy is not None:
                raise ToolError('include_evidence_references is temporal-only; omit relationship_policy '
                                'and typo_policy')
            if provenance_service is None:
                raise ToolError('include_evidence_references requires source provenance')
        if relationship_policy is not None and any(bound is not None for bound in (as_of, overlap_start, overlap_end)):
            raise ToolError('relationship_policy is current-only; omit as_of, overlap_start and overlap_end')
        if typo_policy is not None and (relationship_policy is not None or any(
                bound is not None for bound in (as_of, overlap_start, overlap_end))):
            raise ToolError('typo_policy is current-only and cannot combine with relationship_policy or temporal bounds')

        def recall():
            if relationship_policy is not None:
                # The authority validates policy before discovery and returns only final-read projections.
                # Do not enrich witnesses (including via the ordinary source provenance path).
                packet = store._search_relationship_packet(query, limit, policy=relationship_policy, prefetch=prefetch)
                return {'results': list(packet.rows), 'retrieval_status': packet.retrieval_status,
                        'abstention_reason': packet.abstention_reason,
                        'retrieval_metadata_version': 'opensearch-authority-v1', 'as_of': None,
                        'relationship_retrieval': {
                            'version': RELATIONSHIP_VERSION, 'evidence_policy': 'lexical_chain_not_entailment',
                            'chains': [[{'id': selector.id, 'revision': selector.revision} for selector in chain]
                                       for chain in packet.chains],
                            'truncated': bool(packet.truncation_reasons),
                            'truncation_reasons': list(packet.truncation_reasons),
                        }}
            if typo_policy is not None:
                rows = store._search_typo_current(query, typo_policy, limit=limit, prefetch=prefetch)
                return {'results': rows, 'retrieval_status': 'supported' if rows else 'insufficient_evidence',
                        'abstention_reason': None if rows else 'no_eligible_evidence',
                        'retrieval_metadata_version': 'opensearch-authority-v1', 'as_of': None,
                        'typo_policy_applied': 'typo-fallback-v1'}
            rows = store.search(query, limit, as_of=as_of, overlap_start=overlap_start,
                                overlap_end=overlap_end, prefetch=prefetch)
            response = {'results': rows, 'retrieval_status': 'supported' if rows else 'insufficient_evidence',
                        'abstention_reason': None if rows else 'no_eligible_evidence',
                        'retrieval_metadata_version': 'opensearch-authority-v1', 'as_of': as_of}
            if provenance_service is not None and as_of is None and overlap_start is None and overlap_end is None:
                response['source_provenance'] = provenance_service.recall_graph(store, rows)
            service = provenance_service if include_evidence_references else None
            if service is not None:
                response['temporal_evidence_references'] = service.recall_temporal_evidence_references(
                    store, rows, as_of=as_of, overlap_start=overlap_start, overlap_end=overlap_end)
            return response

        return await run(recall, operation='prefetch' if prefetch else 'search')

    def register_relationship_search():
        if enable_native_typo_recall:
            @server.tool(annotations=ToolAnnotations.model_validate({'readOnlyHint': True}))
            async def memory_search_hybrid(query: str, limit: StrictInt = 5, prefetch: bool = False,
                                           as_of: str | None = None, overlap_start: str | None = None,
                                           overlap_end: str | None = None,
                                           relationship_policy: dict[str, Any] | None = None,
                                           typo_policy: dict[str, Any] | None = None,
                                           include_evidence_references: StrictBool = False) -> dict:
                return await search_hybrid(query, limit, prefetch, as_of, overlap_start, overlap_end,
                                           relationship_policy=relationship_policy, typo_policy=typo_policy,
                                           include_evidence_references=include_evidence_references)
            return
        @server.tool(annotations=ToolAnnotations.model_validate({'readOnlyHint': True}))
        async def memory_search_hybrid(query: str, limit: StrictInt = 5, prefetch: bool = False,
                                       as_of: str | None = None, overlap_start: str | None = None,
                                       overlap_end: str | None = None,
                                       relationship_policy: dict[str, Any] | None = None,
                                       include_evidence_references: StrictBool = False) -> dict:
            """Recall memories; ordinary current recall includes evidence references if configured.

            Use relationship_policy={} for bounded current-only lexical chains, not predicate proof.
            Supports relationship-v1 and max_hops, max_results, max_expansions and max_work.
            Do not combine with as_of or overlap bounds. Chains contain ordered ID/revision selectors.
            """
            return await search_hybrid(query, limit, prefetch, as_of, overlap_start, overlap_end,
                                       relationship_policy=relationship_policy,
                                       include_evidence_references=include_evidence_references)

    def register_typo_search():
        @server.tool(annotations=ToolAnnotations.model_validate({'readOnlyHint': True}))
        async def memory_search_hybrid(query: str, limit: StrictInt = 5, prefetch: bool = False,
                                       as_of: str | None = None, overlap_start: str | None = None,
                                       overlap_end: str | None = None,
                                       typo_policy: dict[str, Any] | None = None,
                                       include_evidence_references: StrictBool = False) -> dict:
            """Recall current OpenSearch results with an explicit bounded typo fallback policy."""
            return await search_hybrid(query, limit, prefetch, as_of, overlap_start, overlap_end,
                                       typo_policy=typo_policy,
                                       include_evidence_references=include_evidence_references)

    if enable_relationship_recall and enable_native_typo_recall:
        register_relationship_search()
    elif enable_relationship_recall:
        register_relationship_search()
    elif enable_native_typo_recall:
        register_typo_search()
    else:
        @server.tool(annotations=ToolAnnotations.model_validate({'readOnlyHint': True}))
        async def memory_search_hybrid(query: str, limit: StrictInt = 5, prefetch: bool = False,
                                       as_of: str | None = None, overlap_start: str | None = None,
                                       overlap_end: str | None = None,
                                       include_evidence_references: StrictBool = False) -> dict:
            """Recall memories; current recall includes evidence references if configured."""
            return await search_hybrid(query, limit, prefetch, as_of, overlap_start, overlap_end,
                                       include_evidence_references=include_evidence_references)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    async def memory_browse(limit: StrictInt = 20, offset: StrictInt = 0, sources: list[str] | None = None) -> dict:
        """List active memories, optionally restricted to one or two exact sources within this scope."""
        if sources is None:
            return await run(store.browse, limit, offset, operation='browse')
        return await run(lambda: store.browse(limit, offset, sources=sources), operation='browse')

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    async def memory_inspect(id: str, retention_only: StrictBool = False) -> dict:
        """Read an active memory, or check retention without returning any content."""
        if retention_only:
            if not enable_exact_revision_metadata:
                raise ToolError('retention check unavailable')

            def retained():
                from palimpsest.opensearch_revision import NotRetained
                try:
                    inspect_retained(store, id)
                except NotRetained:
                    store.verify()
                    return {'id': id, 'retained': False}
                return {'id': id, 'retained': True}

            return await run(retained, operation='inspect')
        return await run(inspect_retained, store, id, operation='inspect')

    @server.tool(annotations=ToolAnnotations.model_validate({'readOnlyHint': True}))
    async def memory_temporal_normalize(value: str, now: str = None,
                                        timezone: str | None = None) -> dict:
        """Propose explicit period/transition bounds; no memory or index read."""
        from palimpsest.temporal import normalize

        # A pure grammar proposal: the credential is still checked by the
        # transport, but a degraded index must not make this unanswerable.
        return await run(partial(normalize, value=value, now=now, timezone=timezone),
                         operation='temporal_normalize')

    @server.tool(annotations=ToolAnnotations(readOnlyHint=False))
    async def memory_remember(content: str, source: str, category: str = 'general', request_id: str | None = None,
                              t_valid: str | None = None) -> dict:
        """Commit one memory with its embedding; use request_id to make initial creation retryable."""
        return await run(partial(store.remember, t_valid=t_valid), content, source, category, request_id,
                         write=True, operation='remember')

    @server.tool(annotations=ToolAnnotations(readOnlyHint=False))
    async def memory_correct(id: str, content: str, source: str, expected_revision: StrictInt,
                             t_valid: str | None = None, request_id: str | None = None) -> dict:
        """Replace the current content and vector only if the inspected revision still matches."""
        return await run(partial(store.correct, t_valid=t_valid, request_id=request_id), id, content, source, expected_revision,
                         write=True, operation='correct', correction_actor=True)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=False))
    async def memory_forget(id: str, expected_revision: StrictInt,
                            request_id: str | None = None) -> dict:
        """Tombstone the current version; an optional request_id binds a replayable receipt."""
        return await run(partial(store.forget, request_id=request_id), id, expected_revision,
                         write=True, operation='forget', bind_actor=True)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    async def memory_forget_receipt(id: str, expected_revision: StrictInt, request_id: str) -> dict:
        """Read an exact actor-bound forget receipt without changing memory.

        Missing, legacy, malformed or mismatched receipts are refused; this
        never tombstones memory and never appends a mutation audit event.
        """
        return await run(store.forget_receipt, id, expected_revision, request_id,
                         require_write=True, operation='forget_receipt', bind_actor=True)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=False))
    async def memory_set_retention(id: str, expires_at: str, expected_revision: StrictInt) -> dict:
        """Set expiry only on the exact current revision."""
        return await run(partial(store.set_retention, expected_revision=expected_revision), id, expires_at,
                         write=True, operation='set_retention')

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    async def memory_retention_preview(now: str | None = None, policy_version: str = 'opensearch-retention-v1') -> dict:
        """Preview a bounded scoped expiry batch without returning record contents."""
        return await run(store.retention_preview, now, policy_version, operation='retention_preview')

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    async def memory_retention_receipt(request_id: str) -> dict:
        """Read verified, content-free tombstone receipts for a scoped request."""
        from palimpsest.opensearch_retention_receipt import retention_receipt

        return await run(retention_receipt, store, request_id, operation='retention_receipt')

    @server.tool(annotations=ToolAnnotations(readOnlyHint=False))
    async def memory_retention_execute(now: str, policy_version: str, preview_hash: str,
                                       confirmed: bool, request_id: str) -> dict:
        """Apply the exact reviewed preview and report confirmed tombstones."""
        return await run(store.retention_execute, now, policy_version, preview_hash, confirmed, request_id,
                         write=True, operation='retention_execute')

    def bsc():
        from palimpsest.opensearch_hms import OpenSearchBSC
        return OpenSearchBSC(store)

    def project_source(ident):
        return bsc().write(ident)

    def association(subject, relation, limit, prefetch):
        return bsc().recall_association(subject, relation, limit, prefetch=prefetch)

    def sequence(episode, limit, prefetch, from_position):
        return bsc().recall_sequence(episode, limit, prefetch=prefetch, from_position=from_position)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=False))
    async def memory_bsc_project_source(id: str) -> dict:
        """Materialize the BSC projection of an existing authoritative revision."""
        return await run(project_source, id, write=True, operation='bsc_project_source')

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    async def memory_bsc_association_recall(subject: LiteralBSCLabel, relation: LiteralBSCLabel,
                                            limit: LiteralBSCRecallLimit = 5,
                                            prefetch: bool = False) -> dict:
        """Recall an explicit, current association without requiring a stored BSC projection."""
        return await run(association, subject, relation, limit, prefetch)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    async def memory_bsc_sequence_recall(episode: LiteralBSCLabel, limit: LiteralBSCRecallLimit = 32,
                                         prefetch: bool = False,
                                         from_position: Annotated[int, Field(ge=0, le=255, strict=True)] = 0) -> dict:
        """Recall explicit, current sequence steps without requiring stored BSC projections."""
        return await run(sequence, episode, limit, prefetch, from_position)

    if audit_chain is not None:
        @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
        async def memory_audit_verify(checkpoint: dict | None = None) -> dict:
            """Verify the scoped audit chain; anchors use server-configured trust."""
            if checkpoint is not None:
                if audit_checkpoint_verifier is None:
                    raise ToolError('trusted checkpoint verifier not configured')
                return await run(audit_checkpoint_verifier, checkpoint)
            return await run(audit_chain.verify)

        @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
        async def memory_audit_checkpoint() -> dict:
            """Sign the scoped audit head using server-owned signing configuration."""
            context = _request_authorization.get()
            if context is None or context[0] is not service:
                raise ToolError('unauthorized')
            if not hasattr(credentials, 'authenticate_principal'):
                raise ToolError('admin credential required')
            actor = authenticate_principal(context[1])
            if actor.role != 'admin' or actor.workspace != store.workspace:
                raise ToolError('admin credential required')
            if audit_checkpoint_signer is None:
                raise ToolError('checkpoint signer not configured')
            return await run(audit_checkpoint_signer)

    from .opensearch_revision_mcp import (
        inspect_retained,
        register_exact_revision_tool,
        register_revision_tools,
    )

    register_revision_tools(server, store, invoke=run)
    if enable_exact_revision_metadata:
        register_exact_revision_tool(server, store, invoke=run)
    if literal_bsc is not None:
        if (literal_bsc.authority is not store or literal_bsc.repo.scope != store.scope
                or literal_bsc.repo.backend.index in (store.backend.index, store.backend.index + '-bsc')):
            raise ValueError('literal BSC requires a separate scoped index and matching authority')

        if literal_bsc.strict_sources and not callable(getattr(credentials, 'authenticate_principal', None)):
            raise ValueError('strict BSC sources require authenticated scoped principals')

        async def projection_actor():
            context = _request_authorization.get()
            if context is None or context[0] is not service:
                raise ToolError('unauthorized')
            if not hasattr(credentials, 'authenticate_principal'):
                return None
            return await anyio.to_thread.run_sync(authenticate_principal, context[1], limiter=limiter)

        if literal_bsc.strict_sources:
            @server.tool(annotations=ToolAnnotations(readOnlyHint=False))
            async def memory_bsc_set_source_policy(memory_id: str, policy: dict[str, Any] | None,
                                                    expected_source_revision: StrictInt, expected_revision: StrictInt,
                                                    request_id: str) -> dict[str, Any]:
                """Admin only: attest a linked source revision. Use policy revision 0 to create, or null policy to revoke.

                Policy fields: visibility, owner_agent, owner_deployment, support_score, provenance_complete,
                provenance_status, stale_status, conflict_status. Private/agent policy requires both owner fields;
                global/workspace policy is limited to the authority scope and requires null owners.
                """
                actor = await projection_actor()
                if actor is None or actor.role != 'admin' or actor.workspace != store.workspace:
                    raise ToolError('admin credential required')
                return await run(partial(literal_bsc.set_source_policy, principal=actor, request_id=request_id,
                                         expected_source_revision=expected_source_revision, expected_revision=expected_revision),
                                 memory_id, policy, write=True, operation='bsc_set_source_policy')

        @server.tool(annotations=ToolAnnotations.model_validate({'readOnlyHint': False}))
        async def memory_bsc_put_association(subject: LiteralBSCLabel, relation: LiteralBSCLabel,
                                             value: LiteralBSCValue, role: LiteralBSCLabel | None = None,
                                             memory_id: LiteralBSCOption | None = None, dimensions: LiteralBSCDimensions = 8192,
                                             expires_at: LiteralBSCOption | None = None,
                                             request_id: LiteralBSCOption | None = None) -> dict[str, Any]:
            return await run(partial(literal_bsc.bsc_put_association, principal=await projection_actor()),
                             subject, relation, value, role, memory_id, dimensions, expires_at, request_id,
                             write=True, operation='bsc_put_association')

        @server.tool(annotations=ToolAnnotations.model_validate({'readOnlyHint': False}))
        async def memory_bsc_put_sequence(items: LiteralBSCValues, memory_id: LiteralBSCOption | None = None,
                                          dimensions: LiteralBSCDimensions = 8192, expires_at: LiteralBSCOption | None = None,
                                          request_id: LiteralBSCOption | None = None) -> dict[str, Any]:
            return await run(partial(literal_bsc.bsc_put_sequence, principal=await projection_actor()),
                             items, memory_id, dimensions, expires_at, request_id,
                             write=True, operation='bsc_put_sequence')

        @server.tool(annotations=ToolAnnotations.model_validate({'readOnlyHint': True}))
        async def memory_bsc_query_association(subject: LiteralBSCLabel, relation: LiteralBSCLabel,
                                               candidates: LiteralBSCValues, role: LiteralBSCLabel | None = None,
                                               dimensions: LiteralBSCDimensions = 8192) -> list[tuple[str, float]]:
            return await run(partial(literal_bsc.bsc_query_association, principal=await projection_actor()),
                             subject, relation, candidates, role, dimensions)

        @server.tool(annotations=ToolAnnotations.model_validate({'readOnlyHint': True}))
        async def memory_bsc_query_sequence(sequence: LiteralBSCValues, dimensions: LiteralBSCDimensions = 8192) -> list[dict[str, Any]]:
            return await run(partial(literal_bsc.bsc_query_sequence, principal=await projection_actor()), sequence, dimensions)
    if candidate_service is not None:
        from .opensearch_candidate_mcp import register_candidate_tools

        def candidate_actor():
            if protected_review:
                return protected_principal_now().principal_id
            context = _request_authorization.get()
            if context is None or context[0] is not service:
                raise ToolError('unauthorized')
            if hasattr(credentials, 'authenticate_principal'):
                principal = authenticate_principal(context[1])
                if principal.role not in ('admin', 'read-write'):
                    raise ToolError('write credential required')
                return principal.principal_id
            role = authenticate_role(context[1])
            if role not in ('write', 'maintenance-write'):
                raise ToolError('write credential required')
            return credentials.writer_label

        register_candidate_tools(server, candidate_service, aggregate_store=candidate_service.aggregates,
                                 authority_store=store, invoke=run, actor=candidate_actor,
                                 protected_review=protected_review,
                                 principal=protected_principal_now if protected_review else None,
                                 live_check=live_protected if protected_review else None,
                                 claim_decision=claim_protected_decision if protected_review else None)
        if protected_review:
            from .opensearch_proposal_mcp import register_proposal_tools
            confirm_methods = None
            if audit_chain is not None:
                confirm_methods = (
                    lambda event: audit_chain.append(dict(event)),
                    audit_chain.read,
                    audit_chain.verify,
                )
            register_proposal_tools(
                server, candidate_service.aggregates, store, invoke=run,
                principal=protected_principal_now, live_check=live_protected,
                claim_decision=claim_protected_decision,
                confirm_methods=confirm_methods)
    if provenance_service is not None:
        from .opensearch_provenance_mcp import register_provenance_tools
        register_provenance_tools(server, provenance_service, store, invoke=run)
    from .opensearch_conflict_mcp import register_conflict_tools
    register_conflict_tools(server, store, invoke=run,
                            resolutions=getattr(store, '_conflict_resolution', False))
    if memory_documents is not None and (
        not paging_enabled or memory_documents.namespace != store.namespace
        or memory_documents.workspace != store.workspace
        or memory_documents.backend.index == store.backend.index
    ):
        raise ValueError('memory documents require a separate native index and matching credential scope')
    if memory_documents is not None:
        if not hasattr(credentials, 'authenticate_principal'):
            raise ValueError('memory document tools require owner-bound native credentials')
        # Serving never creates the authority index. Provision it explicitly,
        # then verify its concrete identity before tools become discoverable.
        memory_documents.verify()

        def memory_document_principal(write=False):
            context = _request_authorization.get()
            if context is None or context[0] is not service:
                raise ToolError('unauthorized')
            actor = authenticate_principal(context[1])
            if write and actor.role not in ('admin', 'read-write'):
                raise ToolError('write credential required')
            return actor

        @server.tool(annotations=ToolAnnotations.model_validate({'readOnlyHint': True}))
        async def memory_document(name: Literal['MEMORY.md', 'USER.md']) -> dict[str, Any] | None:
            actor = memory_document_principal()
            return await run(partial(memory_documents.document, principal=actor), name, operation='document')

        @server.tool(annotations=ToolAnnotations.model_validate({'readOnlyHint': False}))
        async def memory_doc_sync(name: Literal['MEMORY.md', 'USER.md'], content_b64: str,
                                  sha256: str, expected_revision: Annotated[StrictInt, Field(ge=0)]) -> dict[str, Any]:
            actor = memory_document_principal(write=True)
            return await run(partial(memory_documents.sync, principal=actor), name, content_b64,
                             sha256, expected_revision, write=True, operation='doc_sync')

    if document_runtime is not None and (
        not paging_enabled or document_runtime.scope != (store.namespace, store.workspace)
    ):
        raise ValueError('document tools require matching native credentials and authority scope')
    if paging_enabled:
        registry = credentials.registry
        if (registry.namespace, registry.workspace) != (store.namespace, store.workspace):
            raise ValueError('credential registry scope must match authority scope')

        def current_principal():
            context = _request_authorization.get()
            if context is None or context[0] is not service:
                raise AuthenticationError('unauthorized')
            return authenticate_principal(context[1])

        register_credential_management_tools(server, registry, current_principal, workspace=store.workspace)
        if document_runtime is not None:
            from .opensearch_document_mcp import register_opensearch_document_tools

            async def run_document_reader(reader):
                try:
                    return await anyio.to_thread.run_sync(reader, limiter=limiter)
                except (AuthenticationError, PermissionError, ValueError, LookupError, RuntimeError, OSError):
                    raise ToolError('source or document unavailable') from None

            expose_sync_status = getattr(document_runtime, 'expose_sync_status', False) is True
            expose_sync_history = getattr(document_runtime, 'expose_sync_history', False) is True
            register_opensearch_document_tools(
                server, resolve_source=document_runtime.resolve_source,
                read_documents=document_runtime.read_documents, read_document=document_runtime.read_document,
                current_principal=current_principal, invoke=run_document_reader,
                read_sync_status=(partial(document_runtime.read_sync_status, require_existing_lock=True)
                                  if expose_sync_status else None),
                read_sync_history=(partial(document_runtime.read_sync_history, require_existing_lock=True)
                                   if expose_sync_history else None),
            )

        from palimpsest.opensearch_retrieval_controls import OpenSearchRetrievalControls
        from palimpsest.search_pagination import CursorError

        controls = OpenSearchRetrievalControls(store)

        @server.tool(annotations=ToolAnnotations.model_validate({'readOnlyHint': True}))
        async def memory_search_hybrid_page(query: str, limit: StrictInt = 20, cursor: str | None = None,
                                            negative: list[str] | None = None,
                                            prefetch: StrictBool = False) -> dict[str, Any]:
            """Read a bounded current-result page. Repeat the same prefetch setting on continuation."""
            principal = current_principal()

            def read_page():
                try:
                    page = controls.search_page(query, limit, cursor, principal=principal,
                                                negative=negative, prefetch=prefetch)
                except CursorError:
                    if cursor is None:
                        raise
                    raise _CursorRefused() from None
                return {**page, 'prefetch_applied': True} if prefetch else page

            return await run(read_page)

    if attribution_service is not None:
        from palimpsest.identity import Identity

        if not isinstance(credentials, OpenSearchAuthorityCredentialAdapter) or attribution_service.authority is not store:
            raise ValueError('attribution requires matching authority and native credentials')
        attribution_service._require_live()

        def attribution_principal(*, write=False):
            actor = current_principal()
            if write and actor.role not in ('admin', 'read-write'):
                raise ToolError('write credential required')
            return Identity(actor.agent, actor.deployment, actor.workspace)

        @server.tool(annotations=ToolAnnotations.model_validate({'readOnlyHint': False}))
        async def memory_retrieve_with_attribution(query: str, limit: StrictInt = 5,
                                                   negative: list[str] | None = None,
                                                   event: str = 'supplied', as_of: str | None = None,
                                                   overlap_start: str | None = None,
                                                   overlap_end: str | None = None) -> dict[str, Any]:
            """Retrieve current, point-in-time or interval evidence and record scoped attribution receipts."""
            principal = attribution_principal(write=True)
            return await run(partial(attribution_service.retrieve, principal=principal,
                                     negative=negative, event=event, as_of=as_of,
                                     overlap_start=overlap_start, overlap_end=overlap_end), query, limit,
                             write=True, operation='retrieve_attribution')

        @server.tool(annotations=ToolAnnotations.model_validate({'readOnlyHint': True}))
        async def memory_attribution_receipt(attribution_id: str) -> dict[str, Any]:
            """Read an owned attribution receipt without exposing query or evidence contents."""
            return await run(partial(attribution_service.attribution_receipt,
                                     principal=attribution_principal()), attribution_id)

        from palimpsest.opensearch_attribution import resolve_attribution_revision

        if enable_exact_revision_metadata:
            @server.tool(annotations=ToolAnnotations.model_validate({'readOnlyHint': True}))
            async def memory_attribution_revision(attribution_id: str) -> dict[str, Any]:
                """Resolve an owned attribution handle to exact body-free retained revision metadata."""
                principal = attribution_principal()
                return await run(partial(resolve_attribution_revision, attribution_service,
                                         principal=principal), attribution_id)

        @server.tool(annotations=ToolAnnotations.model_validate({'readOnlyHint': False}))
        async def memory_attribution_feedback(attribution_id: str, usefulness: float | None = None,
                                              factuality: float | None = None, note: str = '',
                                              request_id: str | None = None) -> dict[str, Any]:
            """Record feedback for an owned event; an exact request replay returns the same receipt."""
            return await run(partial(attribution_service.attribution_feedback,
                                     principal=attribution_principal(write=True)),
                             attribution_id, usefulness, factuality, note, request_id,
                             write=True, operation='attribution_feedback')

        @server.tool(annotations=ToolAnnotations.model_validate({'readOnlyHint': True}))
        async def memory_attribution_feedback_receipt(attribution_id: str, feedback_id: str) -> dict[str, Any]:
            """Read metadata for an owned feedback receipt."""
            return await run(partial(attribution_service.feedback_receipt,
                                     principal=attribution_principal()), attribution_id, feedback_id)

    app = server.streamable_http_app()
    if drain_on_exit:
        install_lifespan_drain(app, drain_timeout_ms=drain_timeout_ms, drain_execution=server.drain_execution,
                               logger=logging.getLogger(__name__))
    # Expose the exact registered server for local schema inventory; this does
    # not start the server or alter request handling.
    app.state.authority_mcp_server = server
    app.add_middleware(McpBodyAdmissionMiddleware, max_body_bytes=max_body_bytes, body_timeout=body_timeout)
    app.add_middleware(RegistryAuthMiddleware, service=service, authenticate_async=authenticate)
    app.add_middleware(McpHttpAdmissionMiddleware, max_requests=max_requests, shutdown_event=shutdown_event)
    app.add_middleware(LoopbackOnly)
    return app
