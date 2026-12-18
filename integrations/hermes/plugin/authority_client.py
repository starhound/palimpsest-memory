"""Bounded loopback MCP client for the Palimpsest OpenSearch authority."""
from __future__ import annotations

import hashlib
import ipaddress
import json
import math
import os
import re
import secrets
from datetime import datetime, timezone
from http.client import HTTPException, IncompleteRead
from typing import Literal, TypedDict, cast
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

if __package__:
    from .relationship_policy import (
        OPENSEARCH_RELATIONSHIP_CANDIDATE_MAX,
        RELATIONSHIP_VERSION,
        validate_policy,
    )
else:  # Historical bare-module load of the vendored Hermes assets.
    from relationship_policy import (
        OPENSEARCH_RELATIONSHIP_CANDIDATE_MAX,
        RELATIONSHIP_VERSION,
        validate_policy,
    )


class AuthorityClientError(RuntimeError):
    """Authority could not be identified or the requested operation did not complete."""


class _ForgetResponseInterrupted(AuthorityClientError):
    """A guarded forget lost its response body after HTTP admission."""


class AuthorityCursorError(AuthorityClientError):
    """A continuation was refused; a caller may explicitly start a new search."""

    code = 'cursor_invalid'

    def __init__(self):
        super().__init__('Discard previous pages and explicitly restart the search without a cursor.')
        self.restart = {
            'version': 'cursor-restart-v1', 'action': 'restart_search',
            'discard_previous_results': True, 'automatic_retry': False,
        }


def _is_cursor_refusal(envelope: dict, result: dict) -> bool:
    if (envelope.keys() != {'jsonrpc', 'id', 'result'}
            or result.keys() != {'isError', 'content', 'structuredContent'} or result['isError'] is not True):
        return False
    parts = result['content']
    if (not isinstance(parts, list) or len(parts) != 1 or not isinstance(parts[0], dict)
            or parts[0].keys() != {'type', 'text'} or parts[0]['type'] != 'text'
            or not isinstance(parts[0]['text'], str)):
        return False
    data = result['structuredContent']
    error = data['error'] if isinstance(data, dict) and data.keys() == {'error'} else None
    if not isinstance(error, dict) or error.keys() != {'code', 'restart'} or error['code'] != 'cursor_invalid':
        return False
    restart = error['restart']
    return (isinstance(restart, dict) and restart.keys() == {
        'version', 'action', 'discard_previous_results', 'automatic_retry',
    } and restart['version'] == 'cursor-restart-v1' and restart['action'] == 'restart_search'
        and restart['discard_previous_results'] is True and restart['automatic_retry'] is False)


class RetainedRevisionSelector(TypedDict):
    id: str
    revision: int


class AttributionRevision(TypedDict):
    attribution_id: str
    namespace: str
    workspace: str
    id: str
    revision: int
    updated_at: str
    category: str
    status: Literal['active', 'superseded']
    t_valid: str | None
    t_invalid: str | None
    content_sha256: str


AttributionEvent = Literal['supplied', 'used', 'cited', 'contradicted']


class AttributionCitation(TypedDict):
    namespace: str
    workspace: str
    memory_id: str
    revision: int


class PointAttributionReceipt(AttributionCitation):
    id: str
    event: AttributionEvent
    as_of: str


class PointAttributionRow(TypedDict):
    id: str
    content: str
    source: str
    category: str
    score: float
    citation: AttributionCitation
    attribution: PointAttributionReceipt


class PointAttributionResult(TypedDict):
    as_of: str
    attributions: list[PointAttributionRow]
    abstained: bool
    abstention_type: Literal['unsupported'] | None
    lifecycle_events: list[AttributionEvent]


class IntervalAttributionReceipt(AttributionCitation):
    id: str
    event: AttributionEvent
    overlap_start: str | None
    overlap_end: str | None


class IntervalAttributionRow(TypedDict):
    id: str
    content: str
    source: str
    category: str
    score: float
    citation: AttributionCitation
    attribution: IntervalAttributionReceipt


class IntervalAttributionResult(TypedDict):
    overlap_start: str | None
    overlap_end: str | None
    attributions: list[IntervalAttributionRow]
    abstained: bool
    abstention_type: Literal['unsupported'] | None
    lifecycle_events: list[AttributionEvent]


class RelationshipRecallPolicy(TypedDict, total=False):
    version: Literal['relationship-v1']
    max_hops: int
    max_results: int
    max_expansions: int
    max_work: int


class _NativeTypoRecallOptions(TypedDict, total=False):
    version: Literal['typo-fallback-v1']
    candidate_limit: int
    max_work: int


class NativeTypoRecallPolicy(_NativeTypoRecallOptions):
    terms: list[str]


class NativeTypoRecallResult(TypedDict):
    results: list[dict]
    retrieval_status: Literal['supported', 'insufficient_evidence']
    abstention_reason: Literal['no_eligible_evidence'] | None
    retrieval_metadata_version: Literal['opensearch-authority-v1']
    as_of: None
    typo_policy_applied: Literal['typo-fallback-v1']


class RelationshipRecallRow(RetainedRevisionSelector):
    namespace: str
    workspace: str
    updated_at: str
    content: str
    source: str
    category: str
    entities: list[str]
    status: Literal['active']


class RelationshipRecallMetadata(TypedDict):
    version: Literal['relationship-v1']
    evidence_policy: Literal['lexical_chain_not_entailment']
    chains: list[list[RetainedRevisionSelector]]
    truncated: bool
    truncation_reasons: list[str]


class RelationshipRecallResult(TypedDict):
    results: list[RelationshipRecallRow]
    retrieval_status: Literal['supported', 'insufficient_evidence']
    abstention_reason: Literal['no_eligible_evidence'] | None
    retrieval_metadata_version: Literal['opensearch-authority-v1']
    as_of: None
    relationship_retrieval: RelationshipRecallMetadata


class CorrectionEdge(TypedDict):
    contract_version: Literal['correction-edge-v1']
    event_id: str
    before: RetainedRevisionSelector
    after: RetainedRevisionSelector


class SourceSyncStatus(TypedDict):
    source_id: str
    confirmed_target_commit: str | None


class SourceSyncReceipt(TypedDict):
    binding: str
    base: str | None
    target: str
    plan: str


class SourceSyncHistory(TypedDict):
    source_id: str
    completed: list[SourceSyncReceipt]


_READ_TOOLS = frozenset({'memory_health', 'memory_usage', 'memory_search_hybrid',
                         'memory_browse', 'memory_inspect', 'memory_correction_history',
                         'memory_retention_preview', 'memory_retention_receipt',
                         'memory_audit_verify', 'memory_conflict_explain', 'memory_conflict_history',
                         'memory_attribution_receipt',
                         'memory_attribution_feedback_receipt',
                         'memory_evidence_list', 'source_document', 'source_documents',
                         'memory_temporal_normalize'})
_WRITE_TOOLS = frozenset({'memory_remember', 'memory_correct', 'memory_forget',
                          'memory_set_retention', 'memory_retention_execute',
                          'memory_bsc_put_association', 'memory_bsc_put_sequence',
                          'memory_audit_checkpoint', 'memory_evidence_verify',
                          'memory_attribution_feedback', 'memory_conflict_resolve',
                          'candidate_inspect', 'candidate_list', 'candidate_approve',
                          'candidate_reject', 'candidate_recover',
                          'candidate_review_preview', 'candidate_review_approve',
                          'memory_proposal_submit',
                          'capture_consent_inspect', 'capture_consent_history',
                          'capture_consent_set'})
# Authority tools without a typed client method. Each needs a principal-bound
# source binding, an admin credential, or the confirmed gateway capture
# consumer; a generic retry helper would weaken those contracts.
RAW_ONLY_AUTHORITY_TOOLS = frozenset({
    'candidate_capture', 'candidate_capture_automatic',
    'credential_create', 'credential_list', 'credential_revoke', 'credential_rotate',
    'memory_document', 'memory_doc_sync',
    'memory_evidence_append', 'memory_evidence_read', 'memory_evidence_revalidate',
    'memory_evidence_review', 'memory_evidence_close',
})
# Every other registered authority tool has one typed method below. The set is
# asserted against the live registration inventory so a new tool cannot appear
# without either a method or an explicit raw-only reason.
TYPED_AUTHORITY_TOOLS = frozenset({
    'candidate_approve', 'candidate_inspect', 'candidate_list', 'candidate_recover',
    'candidate_reject', 'capture_consent_history', 'capture_consent_inspect',
    'capture_consent_set', 'memory_attribution_feedback',
    'memory_attribution_feedback_receipt', 'memory_attribution_receipt',
    'memory_attribution_revision', 'memory_audit_checkpoint', 'memory_audit_verify',
    'memory_browse', 'memory_bsc_association_recall', 'memory_bsc_project_source',
    'memory_bsc_put_association', 'memory_bsc_put_sequence',
    'memory_bsc_query_association', 'memory_bsc_query_sequence',
    'memory_bsc_sequence_recall', 'memory_conflict_explain', 'memory_conflict_history',
    'memory_conflict_resolve', 'memory_conflict_review',
    'memory_correct', 'memory_correction_history', 'memory_evidence_list',
    'memory_evidence_verify', 'memory_forget', 'memory_forget_receipt', 'memory_health', 'memory_inspect',
    'memory_remember', 'memory_retention_execute', 'memory_retention_preview',
    'memory_retention_receipt', 'memory_retrieve_with_attribution',
    'memory_search_hybrid', 'memory_search_hybrid_page', 'memory_temporal_normalize',
    'memory_select_correction_edge', 'memory_select_retained_revision',
    'memory_set_retention', 'memory_usage', 'source_document', 'source_documents',
    'source_sync_history', 'source_sync_status',
})
_MAX_RESPONSE_BYTES = 1_048_576
# Wire bounds for the shipped confirmed Git journal receipt contract.
_MAX_SYNC_RECEIPTS = 4
_GIT_OID = re.compile(r'[0-9a-f]{40}|[0-9a-f]{64}')
_SYNC_DIGEST = re.compile(r'[0-9a-f]{64}')
_MEMORY_ID = re.compile(r'[0-9a-f]{32,64}')
_ATTRIBUTION_EVENTS = ['supplied', 'used', 'cited', 'contradicted']
# This module also ships as an isolated Hermes asset. Keep the selector grammar
# aligned with temporal.STAMP without importing the engine from installed copies.
_ATTRIBUTION_STAMP = re.compile(r'\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d{1,6})?)?(?:Z|[+-]\d{2}:?\d{2})')


def _attribution_interval(start, end):
    invalid = 'Interval attribution requires explicit-offset bounds with overlap_start before overlap_end.'
    if start is None and end is None:
        raise AuthorityClientError(invalid)
    try:
        left = _attribution_point(start) if start is not None else None
        right = _attribution_point(end) if end is not None else None
    except AuthorityClientError:
        raise AuthorityClientError(invalid) from None
    if left is not None and right is not None and left >= right:
        raise AuthorityClientError(invalid)
    return left, right


def _attribution_point(value: str) -> str:
    invalid = 'Point attribution requires a valid as_of timestamp with an explicit UTC offset.'
    if not isinstance(value, str) or not _ATTRIBUTION_STAMP.fullmatch(value):
        raise AuthorityClientError(invalid)
    try:
        text = value.replace('Z', '+00:00')
        if text[-5:-4] in ('+', '-') and text[-4:].isascii() and text[-4:].isdigit():
            text = text[:-2] + ':' + text[-2:]
        return datetime.fromisoformat(text).astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')
    except (ValueError, OverflowError):
        raise AuthorityClientError(invalid) from None


_TYPO_TERM = re.compile(r'[a-z]{5,24}')
# Match the producer's word boundaries, including composite paths and tokens.
_TYPO_QUERY_WORD = re.compile(r'/?[\w\u0300-\u036f\u3099\u309a]+(?:[./-][\w\u0300-\u036f\u3099\u309a]+)*')


def _advertises_relationship_recall(tool_list: dict) -> bool:
    return _advertises_search_policy(tool_list, 'relationship_policy')


def _advertises_search_policy(tool_list: dict, name: str) -> bool:
    tools = tool_list.get('tools')
    if not isinstance(tools, list) or any(not isinstance(tool, dict) for tool in tools):
        return False
    search = [tool for tool in tools if tool.get('name') == 'memory_search_hybrid']
    if len(search) != 1:
        return False
    schema = search[0].get('inputSchema')
    properties = schema.get('properties') if isinstance(schema, dict) and schema.get('type') == 'object' else None
    policy = properties.get(name) if isinstance(properties, dict) else None
    if not isinstance(policy, dict):
        return False
    # FastMCP advertises a plain object or an object branch in a nullable union.
    # An outer type restriction and an anyOf must both permit objects.
    kind = policy.get('type')
    if 'type' in policy and kind != 'object' and not (isinstance(kind, list) and 'object' in kind):
        return False
    if 'anyOf' not in policy:
        return 'type' in policy
    variants = policy['anyOf']
    return isinstance(variants, list) and any(
        isinstance(variant, dict) and variant.get('type') == 'object' for variant in variants
    )


def _is_selector(data: dict) -> bool:
    revision = data.get('revision')
    return _matches(_MEMORY_ID, data.get('id')) and type(revision) is int and revision > 0


def _is_string_list(data: object) -> bool:
    return isinstance(data, list) and all(isinstance(item, str) for item in data)


def _relationship_result(result: dict, namespace: str, workspace: str, *, row_limit: int,
                         chain_limit: int, work_limit: int, expansion_limit: int) -> RelationshipRecallResult:
    invalid = 'Authority did not confirm a valid current relationship-v1 result.'
    witness_limit = min(OPENSEARCH_RELATIONSHIP_CANDIDATE_MAX, work_limit)
    if (result.keys() != RelationshipRecallResult.__required_keys__ or result['as_of'] is not None
            or result['retrieval_metadata_version'] != 'opensearch-authority-v1'):
        raise AuthorityClientError(invalid)
    rows, metadata = result['results'], result['relationship_retrieval']
    if (not isinstance(rows, list) or len(rows) > row_limit
            or result['retrieval_status'] != ('supported' if rows else 'insufficient_evidence')
            or result['abstention_reason'] != (None if rows else 'no_eligible_evidence')):
        raise AuthorityClientError(invalid)
    if (not isinstance(metadata, dict) or metadata.keys() != RelationshipRecallMetadata.__required_keys__
            or metadata['version'] != RELATIONSHIP_VERSION
            or metadata['evidence_policy'] != 'lexical_chain_not_entailment'
            or not _is_string_list(metadata['truncation_reasons'])
            or metadata['truncated'] is not bool(metadata['truncation_reasons'])
            or not isinstance(metadata['chains'], list)):
        raise AuthorityClientError(invalid)
    projected: dict[str, int] = {}
    for row in rows:
        if (not isinstance(row, dict) or row.keys() != RelationshipRecallRow.__required_keys__
                or not _is_selector(row) or row['id'] in projected
                or row['namespace'] != namespace or row['workspace'] != workspace or row['status'] != 'active'
                or not all(isinstance(row[key], str) for key in ('updated_at', 'content', 'source', 'category'))
                or not _is_string_list(row['entities'])):
            raise AuthorityClientError(invalid)
        projected[row['id']] = row['revision']

    witnesses: dict[str, int] = {}
    expansion_prefixes: set[tuple[str, ...]] = set()
    traversal_roots: set[str] = set()
    for chain in metadata['chains']:
        if not isinstance(chain, list) or not 1 <= len(chain) <= chain_limit:
            raise AuthorityClientError(invalid)
        contributes = False
        path: list[str] = []
        for selector in chain:
            if (not isinstance(selector, dict) or selector.keys() != RetainedRevisionSelector.__required_keys__
                    or not _is_selector(selector)):
                raise AuthorityClientError(invalid)
            ident, revision = selector['id'], selector['revision']
            if (ident in path or witnesses.setdefault(ident, revision) != revision
                    or len(witnesses) > witness_limit):
                raise AuthorityClientError(invalid)
            path.append(ident)
            if len(path) > 1:
                # Every distinct non-root prefix requires at least one expansion.
                expansion_prefixes.add(tuple(path))
                if len(expansion_prefixes) > expansion_limit:
                    raise AuthorityClientError(invalid)
            if projected.get(ident) == revision:
                contributes = True
        # Retained chains each support a projected row, but may also name omitted witnesses.
        if not contributes:
            raise AuthorityClientError(invalid)
        if len(path) > 1:
            traversal_roots.add(path[0])
    # Lower bound on producer work, not backend operations: one intake per
    # witness, at least one charged neighbor inspection per queued non-root
    # prefix, then a pop per traversed prefix (including each root). Singleton
    # chains can be kept during intake, so they don't imply a pop by themselves.
    if len(witnesses) + 2 * len(expansion_prefixes) + len(traversal_roots) > work_limit:
        raise AuthorityClientError(invalid)
    if any(witnesses.get(ident) != revision for ident, revision in projected.items()):
        raise AuthorityClientError(invalid)
    return cast(RelationshipRecallResult, result)


def _validate_source_id(source_id: str) -> None:
    # Match the configured source ID contract without normalizing the identifier.
    if (not isinstance(source_id, str) or not 1 <= len(source_id) <= 256 or not source_id.strip()
            or any(ord(c) < 32 or 127 <= ord(c) < 160 or 0xD800 <= ord(c) <= 0xDFFF for c in source_id)):
        raise AuthorityClientError('Invalid configured source ID.')


def _matches(pattern: re.Pattern[str], value: object) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError('duplicate JSON key')
    return obj


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _endpoint(value: str) -> str:
    try:
        parsed = urlsplit(value)
        host = ipaddress.ip_address(parsed.hostname or '')
        port = parsed.port
        valid = (parsed.scheme == 'http' and host.is_loopback and port is not None
                 and 0 < port <= 65535 and parsed.path == '/mcp' and value.isascii()
                 and parsed.username is None and parsed.password is None
                 and not any(c.isspace() or c in '#?\\' for c in value))
    except (ValueError, TypeError, AttributeError):
        valid = False
    if not valid:
        raise AuthorityClientError('Authority endpoint must be an explicit loopback HTTP /mcp URL.')
    return value


def _credential(value: str) -> str:
    if not isinstance(value, str) or not 32 <= len(value) <= 8192 or any(not 33 <= ord(c) <= 126 for c in value):
        raise AuthorityClientError('A valid dedicated authority credential is required.')
    return value


def cognition_access_enabled() -> bool:
    """A shared local switch; absent is on, invalid or explicit off stays off."""
    return os.environ.get('PALIMPSEST_COGNITION', '1') in ('1', 'true', 'on')


def cognition_status(state, reason=None):
    return {'state': state, **({'reason': reason} if reason else {})}


class AuthorityClient:
    def __init__(self, endpoint: str, namespace: str, workspace: str, read_token: str,
                 write_token: str | None = None, *, timeout: float = 4.):
        self.endpoint = _endpoint(endpoint)
        if any(not isinstance(part, str) or not part or len(part) > 256
               or part.strip() != part for part in (namespace, workspace)):
            raise AuthorityClientError('An exact authority namespace and workspace are required.')
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or not 0 < timeout <= 30:
            raise AuthorityClientError('Authority timeout must be greater than zero and at most 30 seconds.')
        self.namespace, self.workspace = namespace, workspace
        self._read_token = _credential(read_token)
        self._write_token = None if write_token is None else _credential(write_token)
        if self._write_token is not None and secrets.compare_digest(self._read_token, self._write_token):
            raise AuthorityClientError('Authority read and write credentials must differ.')
        self._timeout = timeout
        self._opener = build_opener(ProxyHandler({}), _NoRedirect())

    def health(self, *, write: bool = False) -> dict:
        token = self._write_token if write else self._read_token
        if token is None:
            raise AuthorityClientError('This client has no authority write credential.')
        status = self._rpc('memory_health', {}, token)
        dimension = status.get('embedding_dimension')
        if (status.get('status') != 'ok' or status.get('engine') != 'Palimpsest'
                or status.get('memory_backend') != 'opensearch' or status.get('authoritative') is not True
                or status.get('namespace') != self.namespace or status.get('workspace') != self.workspace
                or type(dimension) is not int or dimension < 1):
            raise AuthorityClientError('The server did not confirm the configured OpenSearch authority scope.')
        if status.get('credential_role') != ('write' if write else 'read'):
            raise AuthorityClientError('The server did not confirm the dedicated credential role.')
        return status

    def cognition_identity(self) -> str | None:
        """Read-role scope and exact-metadata discovery; never inspect a record."""
        state = self.health()
        ident = state.get('cognition_authority_id')
        if not isinstance(ident, str) or re.fullmatch('[0-9a-f]{64}', ident) is None:
            return None
        payload = self._request('tools/list', {}, self._read_token)
        tools = payload.get('tools') if isinstance(payload, dict) else None
        if not isinstance(tools, list) or payload.get('nextCursor') is not None:
            return None
        exact = [tool for tool in tools if isinstance(tool, dict)
                 and tool.get('name') == 'memory_select_retained_revision']
        if len(exact) != 1:
            return None
        schema = exact[0].get('inputSchema')
        fields = schema.get('properties') if isinstance(schema, dict) else None
        revision = fields.get('revision') if isinstance(fields, dict) else None
        record = fields.get('id') if isinstance(fields, dict) else None
        required = schema.get('required') if isinstance(schema, dict) else None
        if (not isinstance(revision, dict) or revision.get('type') != 'integer'
                or type(revision.get('minimum')) is not int or revision['minimum'] != 1
                or not isinstance(record, dict) or record.get('type') != 'string'
                or not isinstance(required, list) or len(required) != 2
                or not all(isinstance(k, str) for k in required) or set(required) != {'id', 'revision'}):
            return None
        return ident

    def call(self, tool: str, arguments: dict) -> dict:
        if not isinstance(arguments, dict):
            raise AuthorityClientError('Invalid memory tool arguments.')
        if tool == 'memory_health' and not arguments:
            return self.health()
        if tool in _WRITE_TOOLS:
            if self._write_token is None:
                raise AuthorityClientError('This client has no authority write credential.')
            health = self.health(write=True)  # Confirm scope with the credential that sends the mutation.
            protected = health.get('protected_review') is True
            if (tool == 'memory_proposal_submit' and
                    (not protected or health.get('proposal_contract') != 'opensearch-memory-proposal-v1')):
                raise AuthorityClientError('The authority did not confirm the protected memory proposal contract.')
            if protected and tool in {'memory_remember', 'memory_correct', 'memory_forget'}:
                raise AuthorityClientError('Direct memory mutations are unavailable in protected review.')
            return self._rpc(tool, arguments, self._write_token)
        if tool == 'memory_search_hybrid_page':
            arguments = dict(arguments)
            prefetch = arguments.pop('prefetch', False)
            if type(prefetch) is not bool:
                raise AuthorityClientError('Prefetch must be boolean.')
            status = self.health()  # Verify scope and role with the same read credential as the page call.
            if prefetch:
                if status.get('search_hybrid_page_prefetch') is not True:
                    raise AuthorityClientError('Authority did not advertise prefetch paging support.')
                arguments['prefetch'] = True
            page = self._rpc(tool, arguments, self._read_token)
            if prefetch and page.get('prefetch_applied') is not True:
                raise AuthorityClientError('Authority did not confirm prefetch paging on this result.')
            return page
        if tool == 'memory_attribution_revision':
            if (arguments.keys() != {'attribution_id'} or not isinstance(arguments['attribution_id'], str)
                    or not re.fullmatch(r'[0-9a-f]{64}', arguments['attribution_id'])):
                raise ValueError('invalid attribution id')
            self.health()
            result = self._rpc(tool, arguments, self._read_token)
            expected = AttributionRevision.__required_keys__
            valid = (isinstance(result, dict) and result.keys() == expected
                     and result['attribution_id'] == arguments['attribution_id']
                     and result['namespace'] == self.namespace and result['workspace'] == self.workspace
                     and _matches(_MEMORY_ID, result['id'])
                     and type(result['revision']) is int and result['revision'] > 0
                     and all(isinstance(result[key], str) for key in ('updated_at', 'category'))
                     and result['status'] in ('active', 'superseded')
                     and all(result[key] is None or isinstance(result[key], str) for key in ('t_valid', 't_invalid'))
                     and isinstance(result['content_sha256'], str)
                     and re.fullmatch(r'[0-9a-f]{64}', result['content_sha256']) is not None)
            if not valid:
                raise AuthorityClientError('Authority returned invalid attribution revision metadata.')
            return result
        if tool in ('memory_bsc_query_association', 'memory_bsc_query_sequence',
                    'memory_bsc_association_recall', 'memory_bsc_sequence_recall',
                    'memory_bsc_project_source', 'memory_select_retained_revision'):
            self.health()  # Confirm the configured authority before requesting evidence.
            return self._rpc(tool, arguments, self._read_token)
        if tool == 'memory_search_hybrid' and arguments.get('relationship_policy') is not None:
            return cast(dict, self._search_relationships(arguments))
        if tool in _READ_TOOLS and tool != 'memory_health':
            return self._rpc(tool, arguments, self._read_token)
        raise AuthorityClientError('Unsupported authority memory operation.')

    def conflict_explain(self, left: str, right: str) -> dict:
        """Compare two exact scoped claims and report any recorded decision."""
        return cast(dict, self.call('memory_conflict_explain', {'left': left, 'right': right}))

    def conflict_history(self, left: str, right: str, *, limit: int = 50) -> dict:
        """Read scoped decision events for one claim pair in recorded order."""
        if type(limit) is not int or not 1 <= limit <= 500:
            raise ValueError('limit must be between 1 and 500')
        return cast(dict, self.call('memory_conflict_history',
                                    {'left': left, 'right': right, 'limit': limit}))

    def resolve_conflict(self, left: str, right: str, *, winner: str, authority: str,
                         confirmed: bool, reason: str, citations: list[str],
                         source_hashes: dict[str, str], request_id: str) -> dict:
        """Record one reviewed decision; the losing claim is withheld from recall.

        Requires the authority write credential. Both claims are updated
        independently, so this is not a cross-document transaction.
        """
        if (not all(isinstance(value, str) and value.strip() for value in (left, right, winner,
                                                                          authority, reason, request_id))
                or left == right or winner not in (left, right) or confirmed is not True
                or not isinstance(citations, list) or not citations
                or not all(isinstance(item, str) and item.strip() for item in citations)
                or not isinstance(source_hashes, dict) or set(source_hashes) != {left, right}
                or not all(isinstance(value, str) and re.fullmatch(r'[0-9a-f]{64}', value)
                           for value in source_hashes.values())):
            raise AuthorityClientError('Invalid conflict resolution arguments.')
        token = self._write_token
        if token is None:
            raise AuthorityClientError('This client has no authority write credential.')
        result = self._rpc('memory_conflict_resolve', {
            'left': left, 'right': right, 'winner': winner, 'authority': authority,
            'confirmed': confirmed, 'reason': reason, 'citations': list(citations),
            'source_hashes': dict(source_hashes), 'request_id': request_id}, token)
        if (not isinstance(result, dict) or result.get('status') != 'resolved'
                or result.get('winner') != winner
                or not isinstance(result.get('alternatives'), list)
                or sorted(result['alternatives']) != sorted([left, right])
                or result.get('authority') != authority
                or result.get('automatic_selection') is not False
                or not isinstance(result.get('conflict_group'), str)
                or not isinstance(result.get('event_id'), str)):
            raise AuthorityClientError('Authority did not confirm a valid conflict resolution.')
        return cast(dict, result)

    def temporal_normalize(self, value: str, *, now: str | None = None,
                           timezone: str | None = None) -> dict:
        """Propose explicit bounds for one temporal expression; no memory or index I/O.

        The proposal is uncalibrated and never changes a memory's validity. An
        unsupported or ambiguous expression returns an unresolved proposal
        rather than raising; malformed arguments raise.
        """
        if (not isinstance(value, str) or not value.strip() or '\x00' in value
                or len(value.encode('utf-8')) > 4096
                or (now is not None and (not isinstance(now, str) or '\x00' in now))
                or (timezone is not None and (not isinstance(timezone, str) or '\x00' in timezone))):
            raise AuthorityClientError('Invalid temporal expression.')
        try:
            value.encode('utf-8')
        except UnicodeEncodeError:
            raise AuthorityClientError('Invalid temporal expression.') from None
        # The advertised contract types `now` as a string, so omit unset
        # optional arguments rather than sending an explicit null.
        arguments = {'value': value}
        if now is not None:
            arguments['now'] = now
        if timezone is not None:
            arguments['timezone'] = timezone
        result = self._rpc('memory_temporal_normalize', arguments, self._read_token)
        if not isinstance(result, dict) or not all(
                key in result for key in ('input', 'resolved', 'normalized', 'policy_version')):
            raise AuthorityClientError('Authority returned an invalid temporal proposal.')
        return cast(dict, result)

    def search_hybrid(self, query: str, *, limit: int = 5, prefetch: bool = False,
                      as_of: str | None = None, overlap_start: str | None = None,
                      overlap_end: str | None = None,
                      include_evidence_references: bool = False) -> dict:
        """Search current, point-in-time, or half-open interval authority evidence.

        ``include_evidence_references`` is a default-off temporal grant: it returns
        reference IDs for evidence bound to a revision this caller already recalled.
        Bodies remain behind the exact-current ``memory_evidence_read`` surface.
        """
        if type(include_evidence_references) is not bool:
            raise AuthorityClientError('include_evidence_references must be a boolean.')
        arguments = {
            'query': query, 'limit': limit, 'prefetch': prefetch, 'as_of': as_of,
            'overlap_start': overlap_start, 'overlap_end': overlap_end,
        }
        if not include_evidence_references:
            return self.call('memory_search_hybrid', arguments)
        if as_of is None and overlap_start is None and overlap_end is None:
            raise AuthorityClientError(
                'include_evidence_references requires a temporal selector.')
        arguments['include_evidence_references'] = True
        result = self.call('memory_search_hybrid', arguments)
        references = result.get('temporal_evidence_references') if isinstance(result, dict) else None
        if (not isinstance(references, dict) or references.get('bodies') is not False
                or set(references) != {'version', 'policy', 'bodies', 'edges', 'truncated'}
                or references.get('version') != 'opensearch-temporal-evidence-references-v1'
                or references.get('policy') != 'already-recalled-revision-v1'
                or type(references.get('truncated')) is not bool
                or not isinstance(references.get('edges'), list)
                or any(not isinstance(edge, dict)
                       or set(edge) != {'record', 'evidence'}
                       or not isinstance(edge['record'], dict) or not isinstance(edge['evidence'], dict)
                       or set(edge['record']) != {'id', 'revision', 'content_sha256'}
                       or set(edge['evidence']) != {'id', 'revision', 'stale_status', 'review_status'}
                       or edge['evidence']['stale_status'] not in ('current', 'revalidated')
                       or edge['evidence']['review_status'] not in ('unreviewed', 'approved')
                       or not isinstance(edge['evidence'].get('id'), str)
                       or type(edge['evidence'].get('revision')) is not int
                       or not isinstance(edge['record'].get('id'), str)
                       or type(edge['record'].get('revision')) is not int
                       or not isinstance(edge['record'].get('content_sha256'), str)
                       for edge in references.get('edges', []))):
            raise AuthorityClientError('Authority returned invalid temporal evidence references.')
        return cast(dict, result)

    def search_relationships(self, query: str, *, limit: int = 5, prefetch: bool = False,
                             policy: RelationshipRecallPolicy | None = None) -> RelationshipRecallResult:
        """Recall current lexical chains, or raise if the authority cannot confirm this mode.

        An omitted policy requests the server's default relationship bounds, not ordinary recall.
        """
        return self._search_relationships({
            'query': query, 'limit': limit, 'prefetch': prefetch,
            'relationship_policy': {} if policy is None else policy,
        })

    def search_typos(self, query: str, *, policy: NativeTypoRecallPolicy,
                     limit: int = 5, prefetch: bool = False) -> NativeTypoRecallResult:
        """Request native typo recall with a scoped read and a per-response mode confirmation."""
        invalid = 'Invalid current native typo recall arguments.'
        if (not isinstance(query, str) or not query.strip() or type(limit) is not int or not 1 <= limit <= 20
                or type(prefetch) is not bool or not isinstance(policy, dict)
                or set(policy) - {'version', 'terms', 'candidate_limit', 'max_work'}
                or ('version' in policy and policy['version'] != 'typo-fallback-v1')):
            raise AuthorityClientError(invalid)
        try:
            query_size = len(query.encode('utf-8'))
        except UnicodeEncodeError:
            raise AuthorityClientError(invalid) from None
        terms = policy.get('terms')
        if (query_size > 2048 or not isinstance(terms, list) or len(terms) != 1
                or not _matches(_TYPO_TERM, terms[0])
                or not any(word.group() == terms[0] for word in _TYPO_QUERY_WORD.finditer(query))):
            raise AuthorityClientError(invalid)
        # Use the producer's exact substantive-token and clause grammar. Deployed
        # clients resolve only their sibling asset; older copies without it can
        # still perform ordinary operations but cannot send typed typo requests.
        if not __package__:
            raise AuthorityClientError('Native typo recall validation is not installed.')
        try:
            from .retrieval import query_support_clauses, query_support_tokens
        except ImportError:
            raise AuthorityClientError('Native typo recall validation is not installed.') from None
        if (len(query_support_tokens(terms[0])) != 1 or len(query_support_tokens(query)) > 32
                or len(query_support_clauses(query)) != 1):
            raise AuthorityClientError(invalid)
        for key, maximum in (('candidate_limit', 64), ('max_work', 2_000_000)):
            value = dict(policy).get(key, maximum)
            if type(value) is not int or not 1 <= value <= maximum:
                raise AuthorityClientError(invalid)
        self.health()
        if not _advertises_search_policy(self._request('tools/list', {}, self._read_token), 'typo_policy'):
            raise AuthorityClientError('Authority did not advertise native typo recall support.')
        result = self._rpc('memory_search_hybrid', {'query': query, 'limit': limit,
                           'prefetch': prefetch, 'typo_policy': policy}, self._read_token)
        rows = result.get('results')
        max_rows = min(limit, 8 if prefetch else 20, policy.get('candidate_limit', 64))
        if (result.keys() != NativeTypoRecallResult.__required_keys__
                or result['typo_policy_applied'] != 'typo-fallback-v1'
                or result['retrieval_metadata_version'] != 'opensearch-authority-v1'
                or result['as_of'] is not None or not isinstance(rows, list) or len(rows) > max_rows
                or result['retrieval_status'] != ('supported' if rows else 'insufficient_evidence')
                or result['abstention_reason'] != (None if rows else 'no_eligible_evidence')):
            raise AuthorityClientError('Authority did not confirm a valid native typo recall result.')
        method = None
        seen = set()
        for row in rows:
            if (not isinstance(row, dict) or not _is_selector(row) or row['id'] in seen
                    or row.get('namespace') != self.namespace or row.get('workspace') != self.workspace
                    or row.get('status') != 'active' or not isinstance(row.get('content'), str)
                    or row.get('retrieval_method') not in ('exact', 'bounded-typo-fallback')
                    or (method is not None and row['retrieval_method'] != method)):
                raise AuthorityClientError('Authority returned invalid native typo recall evidence.')
            metadata = row.get('typo_retrieval')
            method = row['retrieval_method']
            if (not isinstance(metadata, dict) or metadata.get('version') != 'typo-fallback-v1'
                    or metadata.get('terms') != terms or metadata.get('method') != method
                    or metadata.get('fallback_attempted') is not (method == 'bounded-typo-fallback')):
                raise AuthorityClientError('Authority did not confirm native typo recall for this evidence.')
            seen.add(row['id'])
        return cast('NativeTypoRecallResult', result)

    def _search_relationships(self, arguments: dict) -> RelationshipRecallResult:
        # Match native defaults for validation without rewriting raw arguments.
        query, limit, prefetch = arguments.get('query'), arguments.get('limit', 5), arguments.get('prefetch', False)
        if (not isinstance(query, str) or type(limit) is not int or not 1 <= limit <= 20 or type(prefetch) is not bool
                or any(arguments.get(bound) is not None for bound in ('as_of', 'overlap_start', 'overlap_end'))):
            raise AuthorityClientError('Invalid current relationship recall arguments.')
        requested = arguments['relationship_policy']
        try:
            bounds = validate_policy(requested)
            if bounds['version'] != RELATIONSHIP_VERSION or 'max_sql_steps' in requested:
                raise ValueError('unsupported authority policy')
        except ValueError:
            raise AuthorityClientError('Invalid current relationship recall policy.') from None
        self.health()
        # The producer advertises this feature in the tool schema, not in memory_health.
        if not _advertises_relationship_recall(self._request('tools/list', {}, self._read_token)):
            raise AuthorityClientError('Authority did not advertise current relationship recall support.')
        result = self._rpc('memory_search_hybrid', arguments, self._read_token)
        return _relationship_result(result, self.namespace, self.workspace,
                                    row_limit=min(min(limit, 8) if prefetch else limit, bounds['max_results']),
                                    chain_limit=bounds['max_hops'] + 1, work_limit=bounds['max_work'],
                                    expansion_limit=bounds['max_expansions'])

    def search_hybrid_page(self, query: str, *, limit: int = 20, cursor: str | None = None,
                           negative: list[str] | None = None, prefetch: bool = False) -> dict:
        """Read a native current-result page; repeat the same options with the cursor."""
        return self.call('memory_search_hybrid_page', {
            'query': query, 'limit': limit, 'cursor': cursor, 'negative': negative, 'prefetch': prefetch,
        })

    def conflict_review(self, *, limit: int = 50) -> list[dict]:
        """Nominate scoped claim pairs for review; never choose a winner."""
        if type(limit) is not int or not 1 <= limit <= 200:
            raise ValueError('conflict review limit must be between 1 and 200')
        self.health()
        # FastMCP mirrors a typed list as individual content parts; use the
        # result wrapper instead of interpreting those parts as claim pairs.
        packet = self._rpc('memory_conflict_review', {'limit': limit}, self._read_token)
        rows = packet.get('result')
        if packet.keys() != {'result'} or not isinstance(rows, list) or len(rows) > limit:
            raise AuthorityClientError('Authority returned invalid conflict review results.')
        seen: set[tuple[str, str]] = set()
        for row in rows:
            if (not isinstance(row, dict) or row.keys() != {
                    'left', 'right', 'shared_entities', 'similarity', 'left_content', 'right_content'}
                    or not _matches(_MEMORY_ID, row['left']) or not _matches(_MEMORY_ID, row['right'])
                    or row['left'] == row['right'] or type(row['similarity']) not in (int, float)
                    or not 0.18 <= row['similarity'] <= 1
                    or not isinstance(row['shared_entities'], list) or not row['shared_entities']
                    or not all(isinstance(value, str) and value for value in row['shared_entities'])
                    or not all(isinstance(row[key], str) and row[key] for key in ('left_content', 'right_content'))
                    or row['left_content'] == row['right_content']):
                raise AuthorityClientError('Authority returned invalid conflict review results.')
            pair = (min(row['left'], row['right']), max(row['left'], row['right']))
            if pair in seen:
                raise AuthorityClientError('Authority returned invalid conflict review results.')
            seen.add(pair)
        return rows

    def audit_verify(self, *, checkpoint: dict | None = None) -> dict:
        """Verify the scoped audit chain; a checkpoint is anchored by server trust."""
        result = self.call('memory_audit_verify', {} if checkpoint is None else {'checkpoint': checkpoint})
        if (not isinstance(result, dict) or result.get('valid') not in (True, False)
                or type(result.get('event_count')) is not int):
            raise AuthorityClientError('Authority returned invalid audit verification.')
        return result

    def audit_checkpoint(self) -> dict:
        """Sign the scoped audit head with the server-owned admin key."""
        result = self.call('memory_audit_checkpoint', {})
        if not isinstance(result, dict) or 'payload' not in result or 'signature' not in result:
            raise AuthorityClientError('Authority returned invalid audit checkpoint.')
        return result

    def conflict_explain(self, left: str, right: str) -> dict:
        """Compare two exact scoped claims; the authority never selects a winner."""
        if not _matches(_MEMORY_ID, left) or not _matches(_MEMORY_ID, right) or left == right:
            raise ValueError('two distinct memory IDs are required')
        result = self.call('memory_conflict_explain', {'left': left, 'right': right})
        if (not isinstance(result, dict) or result.get('decision') != 'abstain'
                or result.get('automatic_selection') is not False):
            raise AuthorityClientError('Authority returned an invalid conflict explanation.')
        return result

    def attribution_receipt(self, attribution_id: str) -> dict:
        """Read an owned attribution receipt without query or evidence content."""
        if not _matches(_SYNC_DIGEST, attribution_id):
            raise ValueError('invalid attribution id')
        result = self.call('memory_attribution_receipt', {'attribution_id': attribution_id})
        if not isinstance(result, dict) or result.get('id') != attribution_id:
            raise AuthorityClientError('Authority returned an invalid attribution receipt.')
        return result

    def attribution_feedback(self, attribution_id: str, *, usefulness: float | None = None,
                             factuality: float | None = None, note: str = '',
                             request_id: str | None = None) -> dict:
        """Record writer-scoped feedback for one owned attribution receipt."""
        if not _matches(_SYNC_DIGEST, attribution_id):
            raise ValueError('invalid attribution id')
        for value, name in ((usefulness, 'usefulness'), (factuality, 'factuality')):
            if value is not None and (type(value) not in (int, float) or not 0 <= value <= 1):
                raise ValueError(f'{name} must be between 0 and 1')
        if not isinstance(note, str) or not isinstance(request_id, (str, type(None))):
            raise ValueError('invalid feedback arguments')
        result = self.call('memory_attribution_feedback', {
            'attribution_id': attribution_id, 'usefulness': usefulness,
            'factuality': factuality, 'note': note, 'request_id': request_id,
        })
        if (not isinstance(result, dict) or result.get('attribution_id') != attribution_id
                or not isinstance(result.get('id'), str) or not result['id']):
            raise AuthorityClientError('Authority returned an invalid feedback receipt.')
        return result

    def attribution_feedback_receipt(self, attribution_id: str, feedback_id: str) -> dict:
        """Read metadata for one owned attribution feedback receipt."""
        if not _matches(_SYNC_DIGEST, attribution_id) or not isinstance(feedback_id, str) or not feedback_id:
            raise ValueError('invalid attribution feedback selector')
        result = self.call('memory_attribution_feedback_receipt', {
            'attribution_id': attribution_id, 'feedback_id': feedback_id,
        })
        if (not isinstance(result, dict) or result.get('id') != feedback_id
                or result.get('attribution_id') != attribution_id):
            raise AuthorityClientError('Authority returned an invalid feedback receipt.')
        return result

    def evidence_list(self, *, limit: int = 50, after: str | None = None,
                      include_ineligible: bool = False) -> dict:
        """List scoped evidence metadata; bodies and source locators stay withheld."""
        if type(limit) is not int or not 1 <= limit <= 500 or type(include_ineligible) is not bool:
            raise ValueError('invalid evidence list arguments')
        if after is not None and (not isinstance(after, str) or not after):
            raise ValueError('invalid evidence cursor')
        result = self.call('memory_evidence_list', {
            'limit': limit, 'after': after, 'include_ineligible': include_ineligible,
        })
        if (not isinstance(result, dict) or not isinstance(result.get('results'), list)
                or result.get('content_included') is not False):
            raise AuthorityClientError('Authority returned an invalid evidence list.')
        return result

    def evidence_verify(self) -> dict:
        """Verify scoped evidence records without returning their bodies."""
        result = self.call('memory_evidence_verify', {})
        if not isinstance(result, dict):
            raise AuthorityClientError('Authority returned an invalid evidence verification.')
        return result

    def candidate_inspect(self, candidate_id: str) -> dict:
        """Inspect one candidate; content requires the write credential."""
        if not isinstance(candidate_id, str) or not candidate_id:
            raise ValueError('invalid candidate id')
        return self.call('candidate_inspect', {'candidate_id': candidate_id})

    def candidate_list(self, *, state: str = 'pending', limit: int = 20,
                       after: str | None = None) -> dict:
        """List candidate metadata without plaintext under the write credential."""
        if state not in ('pending', 'approved', 'rejected', 'failed', 'expired'):
            raise ValueError('invalid candidate state')
        if type(limit) is not int or not 1 <= limit <= 50:
            raise ValueError('candidate limit must be between 1 and 50')
        return self.call('candidate_list', {'state': state, 'limit': limit, 'after': after})

    def candidate_approve(self, candidate_id: str, confirmed_content_sha256: str,
                          *, request_id: str, review_envelope_sha256: str | None = None,
                          expected_revision: int | None = None) -> dict:
        """Approve only the exact content confirmed by its SHA-256 digest."""
        if not isinstance(candidate_id, str) or not candidate_id:
            raise ValueError('invalid candidate id')
        if not _matches(_SYNC_DIGEST, confirmed_content_sha256):
            raise ValueError('invalid confirmed content digest')
        if not isinstance(request_id, str) or not request_id:
            raise ValueError('request_id is required')
        arguments = {'candidate_id': candidate_id,
                     'confirmed_content_sha256': confirmed_content_sha256,
                     'request_id': request_id}
        if review_envelope_sha256 is not None:
            if not _matches(_SYNC_DIGEST, review_envelope_sha256):
                raise ValueError('invalid review envelope digest')
            arguments['review_envelope_sha256'] = review_envelope_sha256
        if expected_revision is not None:
            if type(expected_revision) is not int or expected_revision < 1:
                raise ValueError('expected_revision must be a positive integer')
            arguments['expected_revision'] = expected_revision
        return self.call('candidate_approve', arguments)

    def candidate_review_preview(self, candidate_id: str, *,
                                 operation: str = 'candidate_review_approve') -> dict:
        """Persist one exact protected-review envelope for a later decision."""
        if not isinstance(candidate_id, str) or not candidate_id:
            raise ValueError('invalid candidate id')
        if operation not in ('candidate_review_approve', 'candidate_review_reject',
                             'approve', 'reject'):
            raise ValueError('invalid review operation')
        return self.call('candidate_review_preview', {
            'candidate_id': candidate_id, 'operation': operation,
        })

    def candidate_review_approve(self, candidate_id: str, confirmed_content_sha256: str,
                                 *, request_id: str, review_envelope_sha256: str,
                                 expected_revision: int) -> dict:
        """Approve one exact previewed candidate after independent review."""
        if not isinstance(candidate_id, str) or not candidate_id:
            raise ValueError('invalid candidate id')
        if not _matches(_SYNC_DIGEST, confirmed_content_sha256):
            raise ValueError('invalid confirmed content digest')
        if not _matches(_SYNC_DIGEST, review_envelope_sha256):
            raise ValueError('invalid review envelope digest')
        if type(expected_revision) is not int or expected_revision < 1:
            raise ValueError('expected_revision must be a positive integer')
        if not isinstance(request_id, str) or not request_id:
            raise ValueError('request_id is required')
        return self.call('candidate_review_approve', {
            'candidate_id': candidate_id,
            'confirmed_content_sha256': confirmed_content_sha256,
            'review_envelope_sha256': review_envelope_sha256,
            'expected_revision': expected_revision,
            'request_id': request_id,
        })

    def candidate_reject(self, candidate_id: str, *, request_id: str,
                         review_envelope_sha256: str | None = None,
                         expected_revision: int | None = None, reason: str | None = None) -> dict:
        """Reject one pending candidate without promoting it into recall."""
        if not isinstance(candidate_id, str) or not candidate_id:
            raise ValueError('invalid candidate id')
        if not isinstance(request_id, str) or not request_id:
            raise ValueError('request_id is required')
        arguments = {'candidate_id': candidate_id, 'request_id': request_id}
        if review_envelope_sha256 is not None:
            if not _matches(_SYNC_DIGEST, review_envelope_sha256):
                raise ValueError('invalid review envelope digest')
            arguments['review_envelope_sha256'] = review_envelope_sha256
        if expected_revision is not None:
            if type(expected_revision) is not int or expected_revision < 1:
                raise ValueError('expected_revision must be a positive integer')
            arguments['expected_revision'] = expected_revision
        if reason is not None:
            if not isinstance(reason, str):
                raise ValueError('invalid rejection reason')
            arguments['reason'] = reason
        return self.call('candidate_reject', arguments)

    def candidate_recover(self, candidate_id: str, confirmed_content_sha256: str,
                          *, request_id: str, review_envelope_sha256: str | None = None,
                          expected_revision: int | None = None) -> dict:
        """Resume an uncertain promotion using its original review request id."""
        if not isinstance(candidate_id, str) or not candidate_id:
            raise ValueError('invalid candidate id')
        if not _matches(_SYNC_DIGEST, confirmed_content_sha256):
            raise ValueError('invalid confirmed content digest')
        if not isinstance(request_id, str) or not request_id:
            raise ValueError('request_id is required')
        arguments = {'candidate_id': candidate_id,
                     'confirmed_content_sha256': confirmed_content_sha256,
                     'request_id': request_id}
        if review_envelope_sha256 is not None:
            if not _matches(_SYNC_DIGEST, review_envelope_sha256):
                raise ValueError('invalid review envelope digest')
            arguments['review_envelope_sha256'] = review_envelope_sha256
        if expected_revision is not None:
            if type(expected_revision) is not int or expected_revision < 1:
                raise ValueError('expected_revision must be a positive integer')
            arguments['expected_revision'] = expected_revision
        return self.call('candidate_recover', arguments)

    def capture_consent_inspect(self) -> dict:
        """Inspect capture policy for the configured reviewer identity."""
        return self.call('capture_consent_inspect', {})

    def capture_consent_history(self, *, limit: int = 50) -> dict:
        """Read append-only capture consent receipts without source content."""
        if type(limit) is not int or not 1 <= limit <= 500:
            raise ValueError('consent history limit must be between 1 and 500')
        return self.call('capture_consent_history', {'limit': limit})

    def capture_consent_set(self, *, state: str, denied_categories: list[str],
                            retention: str, existing_history: str, source: str,
                            expected_version: int) -> dict:
        """Replace capture policy with an optimistic version check."""
        if state not in ('active', 'paused', 'revoked'):
            raise ValueError('invalid consent state')
        if retention not in ('durable', 'no_capture'):
            raise ValueError('invalid retention mode')
        if existing_history not in ('retain', 'separate_erasure'):
            raise ValueError('invalid existing history mode')
        if type(expected_version) is not int or expected_version < 0:
            raise ValueError('invalid expected version')
        return self.call('capture_consent_set', {
            'state': state, 'denied_categories': list(denied_categories),
            'retention': retention, 'existing_history': existing_history,
            'source': source, 'expected_version': expected_version,
        })

    def source_documents(self, source_id: str) -> dict:
        """List current, visible documents for one authorized source."""
        if not isinstance(source_id, str) or not source_id:
            raise ValueError('invalid source id')
        result = self.call('source_documents', {'source_id': source_id})
        if not isinstance(result, dict) or not isinstance(result.get('documents'), list):
            raise AuthorityClientError('Authority returned an invalid document list.')
        return result

    def source_document(self, source_id: str, document_id: str) -> dict:
        """Read one current document after source and document ACL checks."""
        if not isinstance(source_id, str) or not source_id:
            raise ValueError('invalid source id')
        if not isinstance(document_id, str) or not document_id:
            raise ValueError('invalid document id')
        return self.call('source_document', {'source_id': source_id, 'document_id': document_id})

    def bsc_association_recall(self, subject: str, relation: str, *, limit: int = 5,
                               prefetch: bool = False) -> dict:
        """Return the scoped literal-association evidence and abstention envelope."""
        return self.call('memory_bsc_association_recall', {
            'subject': subject, 'relation': relation, 'limit': limit, 'prefetch': prefetch,
        })

    def bsc_sequence_recall(self, episode: str, *, limit: int = 32, prefetch: bool = False,
                            from_position: int = 0) -> dict:
        """Recall current literal sequence evidence from an inclusive native position (0-255)."""
        return self.call('memory_bsc_sequence_recall', {
            'episode': episode, 'limit': limit, 'prefetch': prefetch, 'from_position': from_position,
        })

    def bsc_put_association(self, subject: str, relation: str, value: str, *, role: str | None = None,
                            memory_id: str | None = None, dimensions: int = 8192,
                            expires_at: str | None = None, request_id: str | None = None) -> dict:
        """Store a literal association when enabled on the configured authority."""
        return self.call('memory_bsc_put_association', {
            'subject': subject, 'relation': relation, 'value': value, 'role': role,
            'memory_id': memory_id, 'dimensions': dimensions, 'expires_at': expires_at, 'request_id': request_id,
        })

    def bsc_query_association(self, subject: str, relation: str, candidates: list[str], *,
                              role: str | None = None, dimensions: int = 8192) -> dict:
        """Query enabled literal associations, returning the native result envelope."""
        return self.call('memory_bsc_query_association', {
            'subject': subject, 'relation': relation, 'candidates': candidates, 'role': role, 'dimensions': dimensions,
        })

    def bsc_put_sequence(self, items: list[str], *, memory_id: str | None = None,
                         dimensions: int = 8192, expires_at: str | None = None,
                         request_id: str | None = None) -> dict:
        """Store a literal sequence when enabled on the configured authority."""
        return self.call('memory_bsc_put_sequence', {
            'items': items, 'memory_id': memory_id, 'dimensions': dimensions,
            'expires_at': expires_at, 'request_id': request_id,
        })

    def bsc_query_sequence(self, sequence: list[str], *, dimensions: int = 8192) -> dict:
        """Query enabled literal sequences, returning the native result envelope."""
        return self.call('memory_bsc_query_sequence', {'sequence': sequence, 'dimensions': dimensions})

    def usage(self) -> dict:
        """Read bounded, content-free operation counters for the authority process."""
        return self.call('memory_usage', {})

    def bsc_project_source(self, ident: str) -> dict:
        """Read the current authorized source binding for a literal BSC projection."""
        return self.call('memory_bsc_project_source', {'id': ident})

    def browse(self, *, limit: int = 20, offset: int = 0) -> dict:
        """List active memories in the configured authority scope."""
        return self.call('memory_browse', {'limit': limit, 'offset': offset})

    def inspect(self, ident: str) -> dict:
        """Read one active memory and its current revision."""
        return self.call('memory_inspect', {'id': ident})

    def attribution_revision(self, attribution_id: str) -> AttributionRevision:
        """Resolve an owned receipt to its exact retained, body-free revision metadata."""
        if not isinstance(attribution_id, str) or re.fullmatch(r'[0-9a-f]{64}', attribution_id) is None:
            raise ValueError('invalid attribution id')
        return cast(AttributionRevision, self.call('memory_attribution_revision', {
            'attribution_id': attribution_id,
        }))

    def retrieve_attribution_at(self, query: str, *, as_of: str, limit: int = 5,
                                negative: list[str] | None = None,
                                event: AttributionEvent = 'supplied') -> PointAttributionResult:
        """Retrieve point-in-time evidence and write scoped receipts, without retries or fallback."""
        selector = _attribution_point(as_of)
        if (not isinstance(query, str) or not query.strip() or len(query) > 4096 or '\x00' in query
                or type(limit) is not int or not 1 <= limit <= 20 or event not in _ATTRIBUTION_EVENTS
                or (negative is not None and (type(negative) is not list or len(negative) > 16
                    or any(not isinstance(term, str) or not term.strip() or len(term) > 256
                           or '\x00' in term for term in negative)))):
            raise AuthorityClientError('Invalid point attribution arguments.')
        try:
            query.encode('utf-8')
            for term in negative or ():
                term.encode('utf-8')
        except UnicodeEncodeError:
            raise AuthorityClientError('Invalid point attribution arguments.') from None
        token = self._write_token
        if token is None:
            raise AuthorityClientError('This client has no authority write credential.')
        if self.health(write=True).get('attribution_point_in_time') is not True:
            raise AuthorityClientError('Authority did not advertise point-in-time attribution support.')
        result = self._rpc('memory_retrieve_with_attribution', {'query': query, 'as_of': selector,
                           'limit': limit, 'negative': negative, 'event': event}, token)
        invalid = 'Authority did not confirm a valid point-in-time attribution result.'
        rows = result.get('attributions')
        if (result.keys() != PointAttributionResult.__required_keys__ or result['as_of'] != selector
                or not isinstance(rows, list) or len(rows) > limit or result['abstained'] is not (not rows)
                or result['abstention_type'] != (None if rows else 'unsupported')
                or result['lifecycle_events'] != _ATTRIBUTION_EVENTS):
            raise AuthorityClientError(invalid)
        seen = set()
        receipts = set()
        for row in rows:
            if not isinstance(row, dict) or row.keys() != PointAttributionRow.__required_keys__:
                raise AuthorityClientError(invalid)
            citation, receipt, ident, score = row['citation'], row['attribution'], row['id'], row['score']
            if (not _matches(_MEMORY_ID, ident) or not isinstance(citation, dict)
                    or citation.keys() != AttributionCitation.__required_keys__
                    or citation['namespace'] != self.namespace or citation['workspace'] != self.workspace
                    or citation['memory_id'] != ident or type(citation['revision']) is not int or citation['revision'] < 1
                    or ident in seen or not isinstance(receipt, dict)
                    or receipt.keys() != PointAttributionReceipt.__required_keys__
                    or any(type(receipt[key]) is not type(value) or receipt[key] != value for key, value in citation.items())
                    or not isinstance(receipt['id'], str) or not re.fullmatch(r'[0-9a-f]{64}', receipt['id'])
                    or receipt['id'] in receipts
                    or receipt['event'] != event or receipt['as_of'] != selector
                    or not all(isinstance(row[key], str) for key in ('content', 'source', 'category'))
                    or type(score) not in (float, int) or not -1. <= score <= 1.):
                raise AuthorityClientError(invalid)
            seen.add(ident)
            receipts.add(receipt['id'])
        return cast(PointAttributionResult, result)

    def retrieve_attribution_interval(self, query: str, *, overlap_start: str | None = None,
                                      overlap_end: str | None = None, limit: int = 5,
                                      negative: list[str] | None = None,
                                      event: AttributionEvent = 'supplied') -> IntervalAttributionResult:
        """Retrieve interval evidence and write scoped receipts, without retries or fallback."""
        start, end = _attribution_interval(overlap_start, overlap_end)
        if (not isinstance(query, str) or not query.strip() or len(query) > 4096 or '\x00' in query
                or type(limit) is not int or not 1 <= limit <= 20 or event not in _ATTRIBUTION_EVENTS
                or (negative is not None and (type(negative) is not list or len(negative) > 16
                    or any(not isinstance(term, str) or not term.strip() or len(term) > 256
                           or '\x00' in term for term in negative)))):
            raise AuthorityClientError('Invalid interval attribution arguments.')
        try:
            query.encode('utf-8')
            for term in negative or ():
                term.encode('utf-8')
        except UnicodeEncodeError:
            raise AuthorityClientError('Invalid interval attribution arguments.') from None
        token = self._write_token
        if token is None:
            raise AuthorityClientError('This client has no authority write credential.')
        if self.health(write=True).get('attribution_interval') is not True:
            raise AuthorityClientError('Authority did not advertise interval attribution support.')
        result = self._rpc('memory_retrieve_with_attribution', {
            'query': query, 'overlap_start': start, 'overlap_end': end,
            'limit': limit, 'negative': negative, 'event': event}, token)
        invalid = 'Authority did not confirm a valid interval attribution result.'
        rows = result.get('attributions')
        if (result.keys() != IntervalAttributionResult.__required_keys__
                or result['overlap_start'] != start or result['overlap_end'] != end
                or not isinstance(rows, list) or len(rows) > limit or result['abstained'] is not (not rows)
                or result['abstention_type'] != (None if rows else 'unsupported')
                or result['lifecycle_events'] != _ATTRIBUTION_EVENTS):
            raise AuthorityClientError(invalid)
        seen = set()
        receipts = set()
        for row in rows:
            if not isinstance(row, dict) or row.keys() != IntervalAttributionRow.__required_keys__:
                raise AuthorityClientError(invalid)
            citation, receipt, ident, score = row['citation'], row['attribution'], row['id'], row['score']
            if (not _matches(_MEMORY_ID, ident) or not isinstance(citation, dict)
                    or citation.keys() != AttributionCitation.__required_keys__
                    or citation['namespace'] != self.namespace or citation['workspace'] != self.workspace
                    or citation['memory_id'] != ident or type(citation['revision']) is not int
                    or citation['revision'] < 1 or ident in seen or not isinstance(receipt, dict)
                    or receipt.keys() != IntervalAttributionReceipt.__required_keys__
                    or any(type(receipt[key]) is not type(value) or receipt[key] != value
                           for key, value in citation.items())
                    or not isinstance(receipt['id'], str) or not re.fullmatch(r'[0-9a-f]{64}', receipt['id'])
                    or receipt['id'] in receipts or receipt['event'] != event
                    or receipt['overlap_start'] != start or receipt['overlap_end'] != end
                    or not all(isinstance(row[key], str) for key in ('content', 'source', 'category'))
                    or type(score) not in (float, int) or not -1. <= score <= 1.):
                raise AuthorityClientError(invalid)
            seen.add(ident)
            receipts.add(receipt['id'])
        return cast(IntervalAttributionResult, result)

    def select_retained_revision(self, ident: str, *, revision: int) -> dict:
        """Read body-free metadata for one exact revision when enabled by the authority."""
        return self.call('memory_select_retained_revision', {'id': ident, 'revision': revision})

    def select_correction_edge(self, ident: str, *, event_id: str) -> CorrectionEdge:
        """Read the exact retained endpoints of a committed correction, without bodies."""
        if not all(isinstance(value, str) and re.fullmatch(r'[0-9a-f]{32,64}', value)
                   for value in (ident, event_id)):
            raise ValueError('invalid correction edge selector')
        self.health()
        result = self._rpc('memory_select_correction_edge', {'id': ident, 'event_id': event_id}, self._read_token)
        if (result.keys() == CorrectionEdge.__required_keys__
                and result['contract_version'] == 'correction-edge-v1'
                and isinstance(result['event_id'], str) and result['event_id'] == event_id):
            before, after = result['before'], result['after']
            if (all(isinstance(selector, dict) and selector.keys() == RetainedRevisionSelector.__required_keys__
                    and isinstance(selector['id'], str) and selector['id'] == ident
                    and type(selector['revision']) is int and selector['revision'] > 0
                    for selector in (before, after)) and after['revision'] == before['revision'] + 1):
                return cast(CorrectionEdge, result)
        raise AuthorityClientError('Authority returned an invalid correction edge.')

    def correction_history(self, ident: str, *, limit: int = 50) -> dict:
        """Read committed correction events for a retained memory."""
        return self.call('memory_correction_history', {'id': ident, 'limit': limit})

    def submit_memory_proposal(self, *, operation: str, intent: str, request_id: str,
                               target: str | None = None, expected_revision: int | None = None,
                               content: str | None = None, source: str | None = None,
                               category: str | None = None) -> dict:
        """Submit one exact add/edit/forget proposal for independent protected review.

        Uses the write (proposer) credential; the authority authenticates actor and
        scope from that credential and refuses direct memory mutations.
        """
        if operation not in ('add', 'edit', 'forget'):
            raise ValueError('operation must be add, edit or forget')
        if not isinstance(intent, str) or not intent.strip() or len(intent) > 1000 or '\x00' in intent:
            raise ValueError('intent must be non-empty bounded text')
        if not isinstance(request_id, str) or not request_id.strip() or len(request_id) > 256 or '\x00' in request_id:
            raise ValueError('request_id must be non-empty bounded text')
        arguments = {
            'operation': operation, 'intent': intent, 'request_id': request_id,
            'target': target, 'expected_revision': expected_revision,
            'content': content, 'source': source, 'category': category,
        }
        return self.call('memory_proposal_submit', arguments)

    def remember(self, content: str, source: str, *, category: str = 'general',
                 request_id: str | None = None, t_valid: str | None = None) -> dict:
        """Commit a memory to the configured authority."""
        return self.call('memory_remember', {
            'content': content, 'source': source, 'category': category,
            'request_id': request_id, 't_valid': t_valid,
        })

    def correct(self, ident: str, content: str, source: str, *, expected_revision: int,
                t_valid: str | None = None, request_id: str | None = None) -> dict:
        """Replace a memory only if its current revision matches."""
        return self.call('memory_correct', {
            'id': ident, 'content': content, 'source': source,
            'expected_revision': expected_revision, 't_valid': t_valid, 'request_id': request_id,
        })

    def forget(self, ident: str, *, expected_revision: int,
               request_id: str | None = None) -> dict:
        """Tombstone a memory only if its current revision matches.

        Supplying ``request_id`` binds a durable receipt to the tombstone so an
        authorized identical replay confirms the committed operation without a
        second mutation. Older authorities receive the legacy payload when no
        request ID is supplied.
        """
        arguments = {'id': ident, 'expected_revision': expected_revision}
        if request_id is not None:
            arguments['request_id'] = request_id
        return self.call('memory_forget', arguments)

    def forget_with_receipt(self, ident: str, *, expected_revision: int, request_id: str) -> dict:
        """Confirm one Hermes forget; recover an interrupted response read-only."""
        if (not _matches(_MEMORY_ID, ident) or type(expected_revision) is not int or expected_revision < 1
                or not isinstance(request_id, str) or not re.fullmatch('[0-9a-f]{32}', request_id)):
            raise AuthorityClientError('Invalid receipt-bearing forget identity.')
        token = self._write_token
        if token is None:
            raise AuthorityClientError('This client has no authority write credential.')
        arguments = {'id': ident, 'expected_revision': expected_revision, 'request_id': request_id}

        def discover():
            if self.health(write=True).get('protected_review') is True:
                raise AuthorityClientError('Direct memory mutations are unavailable in protected review.')
            listing = self._request('tools/list', {}, token)
            tools = listing.get('tools') if isinstance(listing, dict) else None
            candidates = ([t for t in tools if isinstance(t, dict) and t.get('name') == 'memory_forget']
                          if isinstance(tools, list) else [])
            schema = candidates[0].get('inputSchema') if len(candidates) == 1 else None
            fields = schema.get('properties') if isinstance(schema, dict) else None
            required = schema.get('required') if isinstance(schema, dict) else None
            if (not isinstance(listing, dict) or listing.get('nextCursor') is not None
                    or not isinstance(fields, dict)
                    or not isinstance(required, list) or len(required) != 2
                    or sorted(map(str, required)) != ['expected_revision', 'id']
                    or fields.keys() != {'id', 'expected_revision', 'request_id'}
                    or not isinstance(fields['request_id'], dict)
                    or fields['request_id'].get('anyOf') != [{'type': 'string'}, {'type': 'null'}]):
                raise AuthorityClientError('Authority did not advertise receipt-bearing forget.')
            reconciliations = ([t for t in tools if isinstance(t, dict)
                                and t.get('name') == 'memory_forget_receipt']
                               if isinstance(tools, list) else [])
            reconcile = reconciliations[0] if len(reconciliations) == 1 else None
            annotations = reconcile.get('annotations') if isinstance(reconcile, dict) else None
            rschema = reconcile.get('inputSchema') if isinstance(reconcile, dict) else None
            rfields = rschema.get('properties') if isinstance(rschema, dict) else None
            rrequired = rschema.get('required') if isinstance(rschema, dict) else None
            if (not isinstance(annotations, dict) or annotations.get('readOnlyHint') is not True
                    or not isinstance(rschema, dict)
                    or rschema.get('additionalProperties') is not False
                    or not isinstance(rfields, dict)
                    or rfields.keys() != {'id', 'expected_revision', 'request_id'}
                    or not isinstance(rrequired, list) or len(rrequired) != 3
                    or sorted(map(str, rrequired)) != ['expected_revision', 'id', 'request_id']
                    or not isinstance(rfields['id'], dict) or rfields['id'].get('type') != 'string'
                    or not isinstance(rfields['expected_revision'], dict)
                    or rfields['expected_revision'].get('type') != 'integer'
                    or not isinstance(rfields['request_id'], dict)
                    or rfields['request_id'].get('type') != 'string'):
                raise AuthorityClientError(
                    'Authority did not advertise read-only forget receipt reconciliation.')

        def forget_once():
            # Both capabilities and the write role must be confirmed before the single mutation.
            discover()
            return self._rpc('memory_forget', arguments, token)

        def reconcile_once():
            # Read-only: never sends a second memory_forget or any other mutation.
            discover()
            return self._rpc('memory_forget_receipt', arguments, token)

        try:
            result = forget_once()
        except _ForgetResponseInterrupted:
            # No re-plan by text, revision refresh, newly generated ID or second
            # mutating RPC. A missing/invalid receipt remains unconfirmed.
            result = reconcile_once()

        error = 'Authority did not confirm the matching forget receipt.'
        revision = expected_revision + 1
        if (result.keys() != {'id', 'status', 'revision', 'request_id', 'receipt'}
                or result['id'] != ident or result['status'] != 'deleted'
                or type(result['revision']) is not int or result['revision'] != revision
                or result['request_id'] != request_id):
            raise AuthorityClientError(error)
        receipt = result['receipt']
        actor = receipt.get('actor') if isinstance(receipt, dict) else None
        if not isinstance(actor, str) or not actor.strip() or len(actor) > 256 or '\x00' in actor:
            raise AuthorityClientError(error)

        def digest(*fields):
            return hashlib.sha256(json.dumps(fields, ensure_ascii=True, separators=(',', ':')).encode()).hexdigest()

        version = 'opensearch-forget-v1'
        request_token = digest(self.namespace, self.workspace, request_id)
        expected = {'contract_version': version, 'operation': 'forget',
                    'scope': {'namespace': self.namespace, 'workspace': self.workspace},
                    'target': ident, 'expected_revision': expected_revision, 'revision': revision,
                    'actor': actor, 'digest': digest(version, 'forget', self.namespace, self.workspace,
                                                    ident, expected_revision, revision, actor, request_token)}
        if (receipt != expected or type(receipt['expected_revision']) is not int
                or type(receipt['revision']) is not int):
            raise AuthorityClientError(error)
        return result

    def forget_receipt(self, ident: str, *, expected_revision: int, request_id: str) -> dict:
        """Read an exact actor-bound forget receipt without mutating the authority."""
        if (not _matches(_MEMORY_ID, ident) or type(expected_revision) is not int or expected_revision < 1
                or not isinstance(request_id, str) or not request_id.strip()
                or len(request_id) > 256 or '\x00' in request_id):
            raise AuthorityClientError('Invalid forget receipt identity.')
        token = self._write_token
        if token is None:
            raise AuthorityClientError('This client has no authority write credential.')
        self.health(write=True)
        return self._rpc('memory_forget_receipt', {
            'id': ident, 'expected_revision': expected_revision, 'request_id': request_id,
        }, token)

    def set_retention(self, ident: str, *, expires_at: str, expected_revision: int) -> dict:
        """Set soft expiry on the exact current revision."""
        return self.call('memory_set_retention', {
            'id': ident, 'expires_at': expires_at, 'expected_revision': expected_revision,
        })

    def retention_preview(self, *, now: str | None = None,
                          policy_version: str = 'opensearch-retention-v1') -> dict:
        """Preview bounded expiry candidates without returning their contents."""
        return self.call('memory_retention_preview', {'now': now, 'policy_version': policy_version})

    def retention_execute(self, *, now: str, policy_version: str, preview_hash: str,
                          confirmed: bool, request_id: str) -> dict:
        """Apply a confirmed, exact native retention preview."""
        return self.call('memory_retention_execute', {
            'now': now, 'policy_version': policy_version, 'preview_hash': preview_hash,
            'confirmed': confirmed, 'request_id': request_id,
        })

    def retention_receipt(self, request_id: str) -> dict:
        """Read scoped, content-free tombstone receipts for a request."""
        return self.call('memory_retention_receipt', {'request_id': request_id})

    def source_sync_status(self, source_id: str) -> SourceSyncStatus:
        """Read the opt-in confirmed Git target, not sync history or live document state."""
        result = self._source_sync_read('source_sync_status', source_id)
        if (result.keys() == SourceSyncStatus.__required_keys__
                and isinstance(result['source_id'], str) and result['source_id'] == source_id):
            commit = result['confirmed_target_commit']
            if commit is None or _matches(_GIT_OID, commit):
                return cast(SourceSyncStatus, result)
        raise AuthorityClientError('Authority returned an invalid source sync status.')

    def source_sync_history(self, source_id: str) -> SourceSyncHistory:
        """Read retained confirmed Git plan receipts in journal order, not live index state."""
        result = self._source_sync_read('source_sync_history', source_id, require_structured=True)
        invalid = 'Authority returned an invalid source sync history.'
        if result.keys() != SourceSyncHistory.__required_keys__ or result['source_id'] != source_id:
            raise AuthorityClientError(invalid)
        completed = result['completed']
        if not isinstance(completed, list) or len(completed) > _MAX_SYNC_RECEIPTS:
            raise AuthorityClientError(invalid)

        binding = None
        seen = set()
        for receipt in completed:
            if not isinstance(receipt, dict) or receipt.keys() != SourceSyncReceipt.__required_keys__:
                raise AuthorityClientError(invalid)
            bound, base, target, plan = (receipt[key] for key in ('binding', 'base', 'target', 'plan'))
            if (not _matches(_SYNC_DIGEST, bound) or not _matches(_SYNC_DIGEST, plan)
                    or not _matches(_GIT_OID, target) or (base is not None and not _matches(_GIT_OID, base))
                    or (binding is not None and bound != binding)):
                raise AuthorityClientError(invalid)
            identity = (base, target, plan)
            if identity in seen:
                raise AuthorityClientError(invalid)
            seen.add(identity)
            binding = bound
        return cast(SourceSyncHistory, result)

    def _source_sync_read(self, tool: str, source_id: str, *, require_structured: bool = False) -> dict:
        _validate_source_id(source_id)
        token = self._write_token
        if token is None:
            raise AuthorityClientError('This client has no authority write credential.')
        self.health(write=True)
        return self._rpc(tool, {'source_id': source_id}, token, require_structured=require_structured)

    def _rpc(self, tool: str, arguments: dict, token: str, *, require_structured: bool = False) -> dict:
        return self._request('tools/call', {'name': tool, 'arguments': arguments}, token,
                             require_structured=require_structured)

    def _request(self, method: Literal['tools/call', 'tools/list'], params: dict, token: str, *,
                 require_structured: bool = False) -> dict:
        request_id = secrets.token_hex(16)
        try:
            body = json.dumps({'jsonrpc': '2.0', 'id': request_id, 'method': method,
                               'params': params}, allow_nan=False).encode()
            request = Request(self.endpoint, data=body, headers={
                'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json',
                'Accept': 'application/json, text/event-stream',
            })
            with self._opener.open(request, timeout=self._timeout) as response:
                if response.status != 200 or response.headers.get_content_type() != 'application/json':
                    raise ValueError('unexpected transport response')
                receipt_forget = (method == 'tools/call' and params.get('name') == 'memory_forget'
                                  and isinstance(params.get('arguments', {}).get('request_id'), str))
                length = getattr(response, 'length', None) if receipt_forget else None
                if length is not None and length > _MAX_RESPONSE_BYTES:
                    raise ValueError('response exceeds bounds')
                try:
                    raw = response.read(_MAX_RESPONSE_BYTES + 1)
                except (IncompleteRead, OSError):
                    if receipt_forget:
                        raise _ForgetResponseInterrupted('Authority forget response was interrupted.') from None
                    raise
                # Bounded HTTPResponse.read can return early EOF rather than raise.
                if length is not None and len(raw) < length and len(raw) <= _MAX_RESPONSE_BYTES:
                    raise _ForgetResponseInterrupted('Authority forget response was interrupted.')
            if len(raw) > _MAX_RESPONSE_BYTES:
                raise ValueError('response exceeds bounds')
            envelope = json.loads(raw, object_pairs_hook=_unique_object)
            if envelope['jsonrpc'] != '2.0' or envelope['id'] != request_id or 'error' in envelope:
                raise ValueError('invalid RPC response')
            result = envelope['result']
            paging = method == 'tools/call' and params.get('name') == 'memory_search_hybrid_page'
            if (isinstance(result, dict) and paging and isinstance(params['arguments'].get('cursor'), str)
                    and _is_cursor_refusal(envelope, result)):
                raise AuthorityCursorError()
            if not isinstance(result, dict) or result.get('isError', False) is not False:
                raise ValueError('tool rejected request')
            if method == 'tools/list':
                return result
            data = result.get('structuredContent')
            if require_structured or (receipt_forget and 'structuredContent' in result):
                if (envelope.keys() != {'jsonrpc', 'id', 'result'}
                        or result.keys() - {'structuredContent', 'content', 'isError'}):
                    raise ValueError('unexpected response fields')
                # FastMCP may mirror structured data in one JSON text part.
                # It is never an alternate source of confirmed receipts.
                parts = result.get('content', [])
                if not isinstance(parts, list) or (parts and (
                    len(parts) != 1 or not isinstance(parts[0], dict)
                    or parts[0].keys() != {'type', 'text'} or parts[0]['type'] != 'text'
                    or json.loads(parts[0]['text'], object_pairs_hook=_unique_object) != data
                )):
                    raise ValueError('invalid content mirror')
            elif 'structuredContent' not in result:
                # Some supported FastMCP versions serialize untyped dict tools
                # as a single text part even with json_response enabled.
                parts = result.get('content')
                if (isinstance(parts, list) and len(parts) == 1 and isinstance(parts[0], dict)
                        and parts[0].get('type') == 'text' and isinstance(parts[0].get('text'), str)):
                    data = json.loads(parts[0]['text'], object_pairs_hook=_unique_object)
            if not isinstance(data, dict):
                raise ValueError('object response required')
            if paging and 'error' in data:
                raise ValueError('invalid paging result')
            return data
        except HTTPError as error:
            error.close()
            raise AuthorityClientError('Authority HTTP request was refused.') from None
        except (OSError, HTTPException, ValueError, TypeError, KeyError, AttributeError, RecursionError):
            # Response bodies and transport errors can include memory content or credentials.
            raise AuthorityClientError('Authority operation refused or unconfirmed; inspect before retrying a write.') from None
