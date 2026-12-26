#!/usr/bin/env python3
"""Credential-authenticated MCP HTTP. Loopback/relay addresses grant no authority."""
import argparse
import ctypes
import os
import signal
import stat
import subprocess
import sys
import threading
import time
from contextvars import ContextVar
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from starlette.responses import JSONResponse

from adapters import palimpsest_mcp  # one canonical tool registry/module instance
from adapters.http_admission import (
    validate_body_limit,
    validate_body_timeout,
    validate_worker_limit,
)
from adapters.mcp_execution import validate_drain_timeout
from adapters.mcp_http_admission import (
    McpBodyAdmissionMiddleware,
    McpHttpAdmissionMiddleware,
)
from contracts.operations import validate
from palimpsest.opensearch_credentials import CredentialRegistryUnavailable
from palimpsest.security import AuthenticationError
from palimpsest.service import Service
from palimpsest.store import (
    Store,  # noqa: F401 - retained import seam for embedders/tests
)

_request_authorization = ContextVar('palimpsest_mcp_http_authorization', default=None)
_SCOPE_HEADERS = {b'x-palimpsest-' + field for field in (
    b'agent', b'deployment', b'workspace', b'namespace', b'principal')}
_SUPERVISOR_PARENT_ENV = 'PALIMPSEST_MCP_SUPERVISOR_PID'


class RequestAuthorizedService:
    """Bind every dispatch to live registry authority, never to tool arguments."""

    def dispatch(self, operation, args):
        authorization = _request_authorization.get()
        if authorization is None:
            raise AuthenticationError('unauthorized')
        service, token = authorization
        if operation in ('engine_settings_read', 'engine_settings_update'):
            # Serialize before authentication reads; never hold an outer SQLite
            # snapshot while a concurrent CAS winner commits its audit event.
            with service.engine_settings.lock:
                principal = service.security.authenticate(token, workspace=service.store.workspace)
                canonical, args, spec = validate(operation, args)
                if not service.protected_review:
                    service.security.authorize(principal, spec.permission, service.store.workspace)
                return service.dispatch(canonical, args, principal=principal)
        # Recheck even after middleware: revocation/role changes between calls
        # must not inherit a cached Principal, including multi-dispatch tools.
        # The recheck, authorization and dispatch read one validated snapshot.
        with service.store.read_session():
            principal = service.security.authenticate(token, workspace=service.store.workspace)
            canonical, args, spec = validate(operation, args)
            if not service.protected_review:
                service.security.authorize(principal, spec.permission, service.store.workspace)
            return service.dispatch(canonical, args, principal=principal)


class RegistryAuthMiddleware:
    def __init__(self, app, service, *, authenticate_async=None):
        self.app = app
        self.service = service
        self.authenticate_async = authenticate_async

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http':
            await self.app(scope, receive, send)
            return
        headers = scope.get('headers', [])
        credentials = [value for name, value in headers if name.lower() == b'authorization']
        token = None
        if len(credentials) == 1:
            scheme, separator, value = credentials[0].partition(b' ')
            if scheme.lower() == b'bearer' and separator and value and not any(
                    character in value for character in (b' ', b'\t', b'\r', b'\n')):
                try:
                    token = value.decode('ascii')
                except UnicodeDecodeError:
                    pass
        try:
            if self.authenticate_async is None:
                self.service.security.authenticate(token, workspace=self.service.store.workspace)
            else:
                await self.authenticate_async(token)
        except AuthenticationError:
            await JSONResponse({'error': 'unauthorized'}, status_code=401,
                               headers={'WWW-Authenticate': 'Bearer'})(scope, receive, send)
            return
        except CredentialRegistryUnavailable:
            await JSONResponse({'error': 'authority_unavailable'}, status_code=503)(scope, receive, send)
            return
        if any(name.lower() in _SCOPE_HEADERS for name, _ in headers):
            await JSONResponse({'error': 'scope is server-controlled'}, status_code=403)(scope, receive, send)
            return
        context_token = _request_authorization.set((self.service, token))
        try:
            await self.app(scope, receive, send)
        finally:
            _request_authorization.reset(context_token)


def create_app(service, *, max_requests=32, max_body_bytes=1048576, body_timeout=10.0,
               drain_on_exit=False, drain_timeout_ms=1000, shutdown_event=None):
    """Construct the protected ASGI entry point; no credential bootstrapping.

    Stateless requests avoid a session server task retaining the initializing
    caller's context when another bearer sends a later tools/call request.
    """
    validate_worker_limit(max_requests, "max_requests")
    validate_body_limit(max_body_bytes)
    validate_body_timeout(body_timeout)
    if type(drain_on_exit) is not bool:
        raise ValueError("invalid MCP drain option; require boolean")
    validate_drain_timeout(drain_timeout_ms)
    if service.security is None:
        raise ValueError('MCP HTTP requires a credential registry')
    palimpsest_mcp._service = RequestAuthorizedService()
    palimpsest_mcp.mcp.settings.stateless_http = True
    palimpsest_mcp.mcp.settings.json_response = True
    app = palimpsest_mcp.mcp.streamable_http_app(
        drain_on_exit=drain_on_exit, drain_timeout_ms=drain_timeout_ms)
    if not palimpsest_mcp.mcp.session_manager.stateless:
        raise RuntimeError('MCP HTTP requires a fresh stateless session manager')
    app.add_middleware(McpBodyAdmissionMiddleware, max_body_bytes=max_body_bytes,
                       body_timeout=body_timeout)
    app.add_middleware(RegistryAuthMiddleware, service=service)
    app.add_middleware(McpHttpAdmissionMiddleware, max_requests=max_requests,
                       shutdown_event=shutdown_event)
    return app


def create_uvicorn_server(app, *, host, port, shutdown_event=None,
                          drain_timeout_ms=1000, max_requests=32, authority=False):
    """Build a bounded Uvicorn server with optional signal-entry draining."""
    import asyncio

    import uvicorn

    validate_drain_timeout(drain_timeout_ms)
    validate_worker_limit(max_requests, "max_requests")

    # The protocol caps admitted sockets at max_requests + 1. Uvicorn's own
    # concurrency counter also sees the active ASGI task, so leave that
    # counter one additional slot above the socket bound. Otherwise a single
    # idle keep-alive socket plus one partial request trips Uvicorn's 503
    # before the body-deadline middleware can return its bounded 408.
    request_limit = max_requests + 1
    concurrency_limit = max_requests + 2
    config = uvicorn.Config(
        app,
        host=host,
        port=port,
        http=_bounded_http_protocol(request_limit),
        limit_concurrency=concurrency_limit,
        proxy_headers=not authority,
        timeout_graceful_shutdown=(
            drain_timeout_ms / 1000 if shutdown_event is not None else None
        ),
    )

    class DrainingUvicornServer(uvicorn.Server):
        async def serve(self, sockets=None):
            self._serve_loop = asyncio.get_running_loop()
            await super().serve(sockets=sockets)

        def handle_exit(self, sig, frame):
            if shutdown_event is not None:
                shutdown_event.set()
                if not authority:
                    loop = getattr(self, "_serve_loop", None)
                    if loop is not None and not loop.is_closed():
                        loop.call_soon_threadsafe(palimpsest_mcp.mcp.begin_execution_drain)
            super().handle_exit(sig, frame)

    return DrainingUvicornServer(config)


def _bounded_http_protocol(max_connections):
    """Drop new sockets once this listener's owned connection set is full."""
    from uvicorn.protocols.http.auto import AutoHTTPProtocol

    class BoundedHTTPProtocol(AutoHTTPProtocol):
        def connection_made(self, transport):
            if len(self.connections) >= max_connections:
                self.transport = transport
                transport.close()
                return
            super().connection_made(transport)

    return BoundedHTTPProtocol


class _SupervisorSignalState:
    """Signal callback state changed only by plain integer assignment."""

    def __init__(self):
        self.count = 0

    def request(self, _signum, _frame):
        self.count += 1


def _install_supervisor_parent_watchdog():
    """Make an orphaned supervised server child terminate itself."""
    raw_parent = os.environ.pop(_SUPERVISOR_PARENT_ENV, None)
    try:
        expected_parent = int(raw_parent)
    except (TypeError, ValueError) as exc:
        raise RuntimeError('supervised MCP child is missing its parent identity') from exc

    if sys.platform.startswith('linux'):
        try:
            libc = ctypes.CDLL(None, use_errno=True)
            libc.prctl(1, signal.SIGKILL, 0, 0, 0)
        except (AttributeError, OSError):
            # The polling watchdog below remains active if PDEATHSIG is absent.
            pass

    def watch_parent():
        while os.getppid() == expected_parent:
            time.sleep(0.05)
        os.kill(os.getpid(), signal.SIGKILL)

    if os.getppid() != expected_parent:
        os.kill(os.getpid(), signal.SIGKILL)
    threading.Thread(
        target=watch_parent, name='palimpsest-mcp-supervisor-watchdog', daemon=True,
    ).start()


def _supervise_cli_child(argv, timeout_ms):
    """Run the opted-in server in an owned process group with a total deadline."""
    if os.name != 'posix':
        raise RuntimeError('bounded MCP CLI process shutdown requires POSIX process groups')
    state = _SupervisorSignalState()
    previous_handlers = {}
    child = None
    forced = False
    second_signal_forced = False

    def signal_child_group(sig):
        if child is None or child.poll() is not None:
            return
        try:
            os.killpg(child.pid, sig)
        except ProcessLookupError:
            pass

    try:
        for signum in (signal.SIGINT, signal.SIGTERM):
            previous_handlers[signum] = signal.getsignal(signum)
            signal.signal(signum, state.request)
        env = os.environ.copy()
        env[_SUPERVISOR_PARENT_ENV] = str(os.getpid())
        command = [
            sys.executable, '-m', 'adapters.palimpsest_mcp_http',
            *argv, '--_supervised-server-child',
        ]
        child = subprocess.Popen(command, env=env, start_new_session=True)
        while child.poll() is None and state.count == 0:
            try:
                child.wait(timeout=0.05)
            except subprocess.TimeoutExpired:
                pass
        if child.poll() is not None:
            return _supervised_exit_code(child.returncode)

        signal_child_group(signal.SIGTERM)
        deadline = time.monotonic() + timeout_ms / 1000
        while child.poll() is None:
            if state.count > 1:
                forced = True
                second_signal_forced = True
                signal_child_group(signal.SIGKILL)
                break
            if time.monotonic() >= deadline:
                forced = True
                signal_child_group(signal.SIGKILL)
                break
            try:
                child.wait(timeout=min(0.05, max(0, deadline - time.monotonic())))
            except subprocess.TimeoutExpired:
                pass
        child.wait()
        if forced:
            reason = (
                'second termination signal' if second_signal_forced
                else 'total shutdown deadline'
            )
            sys.stderr.write(
                f'MCP HTTP {reason} forced server process-group termination; '
                'active mutation outcomes may be unknown; no retries were attempted\n'
            )
            sys.stderr.flush()
        return 0 if forced else _supervised_exit_code(child.returncode)
    finally:
        if child is not None and child.poll() is None:
            signal_child_group(signal.SIGKILL)
            child.wait()
        for signum, handler in previous_handlers.items():
            signal.signal(signum, handler)


def _supervised_exit_code(returncode):
    if returncode in (0, -signal.SIGINT, -signal.SIGTERM):
        return 0
    return returncode if returncode >= 0 else min(255, 128 - returncode)


class _ExplicitDatabasePath(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        setattr(namespace, self.dest, values)
        namespace.db_explicit = True


def _authority_candidates(store, index, *, evidence_key=None):
    if index is None:
        return None
    from copy import copy

    from palimpsest.native_search_backends import _index_name
    from palimpsest.opensearch_aggregate import OpenSearchAggregate
    from palimpsest.opensearch_candidates import OpenSearchCandidateService

    backend = copy(store.backend)
    backend.index = _index_name(index)
    if backend.index in (store.backend.index, store.backend.index + '-bsc'):
        raise ValueError('candidate mode requires a dedicated index distinct from authority and BSC')
    return OpenSearchCandidateService(
        OpenSearchAggregate(backend, store.namespace, store.workspace,
                            evidence_key=evidence_key))


def _credential_registry(store, index, candidates=None, evidence=None, *, protected_review=False):
    if index is None:
        return None
    from copy import copy

    from palimpsest.native_search_backends import _index_name
    from palimpsest.opensearch_credentials import OpenSearchCredentialRegistry

    backend = copy(store.backend)
    backend.index = _index_name(index)
    reserved = {store.backend.index, store.backend.index + '-bsc'}
    if candidates is not None:
        reserved.add(candidates.aggregates.backend.index)
    if evidence is not None:
        reserved.add(evidence.backend.index)
    if backend.index in reserved:
        raise ValueError('configure a distinct credential registry index')
    return OpenSearchCredentialRegistry(backend, store.namespace, store.workspace,
                                        protected_review=protected_review)


def _authority_evidence(store, index, candidates):
    if index is None:
        return None
    from copy import copy

    from palimpsest.native_search_backends import _index_name
    from palimpsest.opensearch_provenance import OpenSearchProvenanceService

    backend = copy(store.backend)
    backend.index = _index_name(index)
    reserved = {store.backend.index, store.backend.index + '-bsc'}
    if candidates is not None:
        reserved.add(candidates.aggregates.backend.index)
    if backend.index in reserved:
        raise ValueError('configure distinct authority, candidate, evidence, and BSC indexes')
    return OpenSearchProvenanceService(backend, store.namespace, store.workspace)


def _authority_audit(store, index, candidates, evidence, registry):
    if index is None:
        return None
    from copy import copy

    from palimpsest.native_search_backends import _index_name
    from palimpsest.opensearch_audit import OpenSearchAuditChain

    backend = copy(store.backend)
    backend.index = _index_name(index)
    reserved = {store.backend.index, store.backend.index + '-bsc'}
    if candidates is not None:
        reserved.add(candidates.aggregates.backend.index)
    if evidence is not None:
        reserved.add(evidence.backend.index)
    if registry is not None:
        reserved.add(registry.backend.index)
    if backend.index in reserved:
        raise ValueError('configure a distinct audit index')
    return OpenSearchAuditChain(backend, store.namespace, store.workspace)


def _authority_literal_bsc(store, index, candidates, evidence, registry, audit, *, strict_sources=False):
    if index is None:
        return None
    from copy import copy

    from palimpsest.native_search_backends import _index_name
    from palimpsest.opensearch_aggregate import OpenSearchAggregate
    from palimpsest.opensearch_literal_bsc import OpenSearchLiteralBSC

    backend = copy(store.backend)
    backend.index = _index_name(index)
    reserved = {store.backend.index, store.backend.index + '-bsc'}
    if candidates is not None:
        reserved.add(candidates.aggregates.backend.index)
    reserved.update(component.backend.index for component in (evidence, registry, audit) if component is not None)
    if backend.index in reserved:
        raise ValueError('configure a distinct literal BSC index')
    return OpenSearchLiteralBSC(OpenSearchAggregate(backend, store.namespace, store.workspace), store,
                                strict_sources=strict_sources)


def _authority_documents(store, path, candidates, evidence, registry, audit, literal_bsc, *, attribution_index=None):
    if path is None:
        return None
    import json

    from adapters.opensearch_document_runtime import OpenSearchDocumentRuntime

    def mapping(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError('duplicate document configuration key')
        return result

    try:
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
        with os.fdopen(os.open(path, flags), 'rb') as config_file:
            info = os.fstat(config_file.fileno())
            if (not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= 1_048_576
                    or info.st_uid != os.geteuid() or info.st_mode & 0o022):
                raise ValueError('document config must be a regular operator-owned file')
            data = config_file.read(1_048_577)
        if len(data) != info.st_size:
            raise ValueError('document config changed during read')
        config = json.loads(data, object_pairs_hook=mapping)
    except (OSError, ValueError, RecursionError):
        raise ValueError('invalid authority document configuration file') from None
    reserved = {component.backend.index for component in (evidence, registry, audit) if component is not None}
    if candidates is not None:
        reserved.add(candidates.aggregates.backend.index)
    if literal_bsc is not None:
        reserved.add(literal_bsc.repo.backend.index)
    if attribution_index is not None:
        reserved.add(attribution_index)
    return OpenSearchDocumentRuntime(store.backend, store.namespace, store.workspace, config,
                                    reserved_indexes=reserved)


def _read_audit_key_file(path, *, private=False):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    with os.fdopen(os.open(path, flags), 'rb') as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= 8192
                or (private and (info.st_uid != os.geteuid() or info.st_mode & 0o077))):
            raise ValueError('invalid audit key file')
        data = stream.read(8193)
        if len(data) != info.st_size:
            raise ValueError('audit key file changed during read')
        return data


def _audit_callbacks(chain):
    """Load operator-owned keys from files, never from arguments or requests."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import (
        Ed25519PrivateKey,
        Ed25519PublicKey,
    )
    try:
        private = _read_audit_key_file(os.environ['PALIMPSEST_AUDIT_SIGNING_KEY'], private=True)
        public = _read_audit_key_file(os.environ['PALIMPSEST_AUDIT_VERIFY_KEY'])
        signing = serialization.load_pem_private_key(private, password=None)
        trusted = serialization.load_pem_public_key(public)
        if not isinstance(signing, Ed25519PrivateKey) or not isinstance(trusted, Ed25519PublicKey):
            raise ValueError()
        def raw(key):
            return key.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        if raw(signing.public_key()) != raw(trusted):
            raise ValueError()
    except (KeyError, OSError, ValueError, TypeError):
        raise ValueError('audit requires matching operator-owned Ed25519 key files') from None
    return lambda: chain.checkpoint(private), lambda checkpoint: chain.verify(checkpoint, public)


def _authority_attribution(store, config):
    if config is None:
        return None
    from palimpsest.opensearch_attribution import OpenSearchRetrievalAttribution

    return OpenSearchRetrievalAttribution.for_index(store, *config)


def _authority_memory_documents(store, index, *, reserved_indexes=(), compatibility_mode=None,
                                recall_authority=None):
    """Build a separately indexed native Hermes document authority, opt-in only."""
    if index is None:
        return None
    from copy import copy
    from palimpsest.native_search_backends import NativeOpenSearchVectorStore, _index_name
    from palimpsest.opensearch_memory_documents import OpenSearchMemoryDocuments

    index = _index_name(index)
    if (type(store.backend) is not NativeOpenSearchVectorStore
            or index in (store.backend.index, store.backend.index + '-bsc', *reserved_indexes)):
        raise ValueError('memory documents require a distinct valid native OpenSearch index')
    backend = copy(store.backend)
    backend.index = index
    setattr(backend, '_lifecycle_pin', None)
    return OpenSearchMemoryDocuments(backend, store.namespace, store.workspace,
                                     recall_authority=recall_authority,
                                     compatibility_mode=compatibility_mode)


def main():
    ap = argparse.ArgumentParser(prog="palimpsest-mcp-http")
    ap.add_argument("--storage-backend", choices=('sqlite', 'opensearch'), default='sqlite',
                    help="authoritative memory backend (not the derived vector selector)")
    ap.set_defaults(db_explicit=False)
    ap.add_argument("--db", default=str(Path.home() / '.local/share/palimpsest/memory.sqlite3'),
                    action=_ExplicitDatabasePath, help="SQLite memory database; forbidden with OpenSearch authority")
    ap.add_argument("--initialize-authority", action="store_true",
                    help="explicitly create/verify the OpenSearch authority index and exit")
    ap.add_argument("--namespace", default="cloud-hermes/default")
    ap.add_argument("--workspace", default="global")
    ap.add_argument("--protected-review", action="store_true",
                    help="enable opt-in protected proposal/reviewer separation")
    ap.add_argument("--host", "--bind", dest="host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=15300)
    ap.add_argument("--max-requests", type=int, default=32,
                    help="shared MCP HTTP in-flight request ceiling (1-256; zero waiting queue)")
    ap.add_argument("--max-body-bytes", type=int, default=1048576,
                    help="encoded MCP POST body limit (1-16777216 bytes)")
    ap.add_argument("--body-timeout", type=float, default=10.0,
                    help="total authenticated MCP POST body read budget (0.05-300 seconds)")
    ap.add_argument("--drain-on-exit", action="store_true",
                    help="fence MCP admission on SIGINT/SIGTERM and drain at ASGI lifespan exit")
    ap.add_argument("--drain-timeout-ms", type=int, default=1000,
                    help="bounded Uvicorn request wait and lifespan worker drain (0-30000 ms each)")
    ap.add_argument("--shutdown-timeout-ms", type=int, default=None,
                    help="total supervised process shutdown deadline (default: twice drain timeout + 1000 ms; 0-61000)")
    ap.add_argument("--_supervised-server-child", action="store_true",
                    help=argparse.SUPPRESS)
    ap.add_argument('--authority-candidate-index',
                    help='enable writer-only candidate review against a dedicated scoped OpenSearch index')
    ap.add_argument('--authority-proposal-evidence-key-file',
                    help='operator-owned private file containing the dedicated raw 32-byte key '
                         'that authenticates protected proposal decision evidence; required for '
                         'protected review serving, never derived from storage credentials')
    ap.add_argument('--authority-evidence-index',
                    help='enable provenance tools against a dedicated scoped OpenSearch index')
    ap.add_argument('--authority-exact-revision-metadata', action='store_true',
                    help='enable exact retained audit revision metadata and correction selectors on OpenSearch MCP')
    ap.add_argument('--authority-relationship-recall', action='store_true',
                    help='allow bounded current-only relationship_policy on OpenSearch MCP search (default: off)')
    ap.add_argument('--authority-typo-recall', action='store_true',
                    help='allow bounded current-only typo_policy on OpenSearch MCP search (default: off)')
    ap.add_argument('--authority-audit-index',
                    help='opt in to a dedicated scoped OpenSearch audit index')
    ap.add_argument('--authority-literal-bsc-index',
                    help='enable literal BSC operations using a dedicated scoped index')
    ap.add_argument('--authority-literal-bsc-strict-sources', action='store_true',
                    help='require admin-attested revision-bound policy for linked literal BSC projections')
    ap.add_argument('--authority-document-config',
                    help='enable native document reads for an operator-owned JSON source configuration')
    ap.add_argument('--authority-memory-documents-index',
                    help='enable MEMORY.md and USER.md sync in a separate native OpenSearch index')
    ap.add_argument('--authority-memory-documents-compatibility',
                    choices=('sqlite-global-v1',), default=None,
                    help='opt in to SQLite-global ordinary recall for memory documents '
                         '(default: owner-private documents only)')
    ap.add_argument('--sync-authority-source',
                    help='offline: refresh a configured Git source using PALIMPSEST_DOCUMENT_SYNC_TOKEN')
    ap.add_argument('--read-authority-sync-history', metavar='SOURCE',
                    help='offline: read verified plan receipts using PALIMPSEST_DOCUMENT_SYNC_TOKEN')
    ap.add_argument('--read-authority-sync-status', metavar='SOURCE',
                    help='offline: read the active Git confirmation using PALIMPSEST_DOCUMENT_SYNC_TOKEN')
    ap.add_argument('--sync-authority-checkpoint-history', action='store_true',
                    help='opt in to versioned local checkpoints with --sync-authority-source')
    ap.add_argument('--authority-attribution-index',
                    help='enable retrieval attribution using a dedicated scoped OpenSearch receipt index')
    ap.add_argument('--authority-attribution-key-file',
                    help='operator-owned private file containing the durable raw 32-byte attribution key')
    ap.add_argument('--read-authority-attribution-receipt', metavar='HANDLE',
                    help='offline: read an owned snapshot receipt using PALIMPSEST_ATTRIBUTION_RECOVERY_TOKEN')
    ap.add_argument('--authority-attribution-feedback-id', metavar='HANDLE',
                    help='with offline attribution recovery, read this linked feedback receipt instead')
    ap.add_argument('--authority-attribution-recovery-source', nargs=3,
                    metavar=('CLUSTER_UUID', 'AUTHORITY_UUID', 'RECEIPT_INDEX'),
                    help='original authority identity and concrete receipt index from verified snapshot custody')
    ap.add_argument('--authority-attribution-recovery-target', nargs=3,
                    metavar=('CLUSTER_UUID', 'AUTHORITY_UUID', 'RECEIPT_UUID'),
                    help='expected concrete restored authority and receipt identities')
    ap.add_argument('--credential-registry-index', default=os.environ.get(
        'PALIMPSEST_OPENSEARCH_AUTHORITY_CREDENTIAL_INDEX'),
        help='opt in to native OpenSearch credentials using a dedicated registry index')
    ap.add_argument('--bootstrap-admin', action='store_true',
                    help='offline operator action: provision one scoped admin and print its token once')
    ap.add_argument('--admin-agent', help='operator identity for --bootstrap-admin')
    ap.add_argument('--admin-deployment', help='deployment identity for --bootstrap-admin')
    args = ap.parse_args()
    authority = args.storage_backend == 'opensearch'
    if authority and args.protected_review:
        if not args.credential_registry_index:
            ap.error('--protected-review on OpenSearch requires --credential-registry-index')
        if (not args.initialize_authority and not args.bootstrap_admin
                and args.sync_authority_source is None
                and args.read_authority_sync_history is None
                and args.read_authority_sync_status is None
                and args.read_authority_attribution_receipt is None
                and not args.authority_candidate_index):
            ap.error('--protected-review on OpenSearch serving requires --authority-candidate-index')
        if (not args.initialize_authority and not args.bootstrap_admin
                and args.sync_authority_source is None
                and args.read_authority_sync_history is None
                and args.read_authority_sync_status is None
                and args.read_authority_attribution_receipt is None
                and not args.authority_proposal_evidence_key_file):
            ap.error('--protected-review on OpenSearch serving requires '
                     '--authority-proposal-evidence-key-file')
    if args.authority_proposal_evidence_key_file is not None and (
            not authority or not args.authority_candidate_index or not args.protected_review):
        ap.error('--authority-proposal-evidence-key-file requires OpenSearch protected review '
                 'with --authority-candidate-index')
    read_attribution = args.read_authority_attribution_receipt is not None
    source_pin, target_pin = args.authority_attribution_recovery_source, args.authority_attribution_recovery_target
    feedback_handle = args.authority_attribution_feedback_id
    recovery_token = recovery_binding = None
    if not read_attribution and (source_pin is not None or target_pin is not None or feedback_handle is not None):
        ap.error('attribution recovery pins require --read-authority-attribution-receipt')
    if read_attribution:
        from palimpsest.opensearch_attribution import AttributionRecoveryBinding, _is_receipt_id

        if (args.initialize_authority or args.bootstrap_admin or args.drain_on_exit or args._supervised_server_child
                or args.shutdown_timeout_ms is not None or args.authority_exact_revision_metadata
                or args.authority_relationship_recall or args.authority_typo_recall
                or args.authority_literal_bsc_strict_sources or args.sync_authority_checkpoint_history
                or any(value is not None for value in (
                    args.read_authority_sync_history, args.read_authority_sync_status, args.sync_authority_source,
                    args.authority_candidate_index, args.authority_evidence_index, args.authority_audit_index,
                    args.authority_literal_bsc_index, args.authority_document_config,
                    args.admin_agent, args.admin_deployment))):
            ap.error('--read-authority-attribution-receipt cannot initialize, mutate, or serve other surfaces')
        if not authority or not args.authority_attribution_index or not args.authority_attribution_key_file:
            ap.error('attribution recovery requires OpenSearch, a dedicated receipt index, and its original key file')
        if source_pin is None or target_pin is None:
            ap.error('attribution recovery requires both explicit recovery pins')
        if not _is_receipt_id(args.read_authority_attribution_receipt) or (
                feedback_handle is not None and not _is_receipt_id(feedback_handle)):
            ap.error('invalid attribution receipt handle')
        recovery_token = os.environ.get('PALIMPSEST_ATTRIBUTION_RECOVERY_TOKEN')
        if not recovery_token:
            ap.error('attribution recovery requires PALIMPSEST_ATTRIBUTION_RECOVERY_TOKEN')
        try:
            recovery_binding = AttributionRecoveryBinding((source_pin[0], source_pin[1]), source_pin[2],
                                                          (target_pin[0], target_pin[1]),
                                                          (target_pin[0], target_pin[2]))
        except ValueError:
            ap.error('invalid attribution recovery pins')
    read_history = args.read_authority_sync_history is not None
    if args.authority_typo_recall and (
        not authority or args.initialize_authority or args.bootstrap_admin or args.sync_authority_source is not None
        or read_history or args.read_authority_sync_status is not None
    ):
        ap.error('--authority-typo-recall requires serving OpenSearch MCP HTTP')
    if read_history and (
        args.initialize_authority or args.bootstrap_admin or args.sync_authority_source is not None
        or args.drain_on_exit or args._supervised_server_child
    ):
        ap.error('--read-authority-sync-history cannot initialize, bootstrap, sync, or serve')
    if read_history and args.authority_document_config is None:
        ap.error('--read-authority-sync-history requires document config')
    read_status = args.read_authority_sync_status is not None
    if read_status:
        if not authority or args.authority_document_config is None:
            ap.error('--read-authority-sync-status requires OpenSearch and document config')
        if (read_history or args.sync_authority_source is not None or args.initialize_authority
                or args.bootstrap_admin or args.drain_on_exit or args._supervised_server_child
                or args.authority_exact_revision_metadata or args.authority_relationship_recall):
            ap.error('--read-authority-sync-status cannot read history, sync, initialize, bootstrap, or serve')
    if args.sync_authority_checkpoint_history and args.sync_authority_source is None:
        ap.error('--sync-authority-checkpoint-history requires --sync-authority-source')
    if args.authority_exact_revision_metadata and (
        not authority or args.initialize_authority or args.bootstrap_admin or args.sync_authority_source is not None
        or read_history
    ):
        ap.error('--authority-exact-revision-metadata requires serving OpenSearch MCP HTTP')
    if args.authority_relationship_recall and (
        not authority or args.initialize_authority or args.bootstrap_admin or args.sync_authority_source is not None
        or read_history
    ):
        ap.error('--authority-relationship-recall requires serving OpenSearch MCP HTTP')
    if authority and (args.db_explicit or args.host not in ('127.0.0.1', '::1')):
        ap.error('OpenSearch authority is loopback-only and does not use --db')
    if authority and args.shutdown_timeout_ms is not None and not args.drain_on_exit:
        ap.error('--shutdown-timeout-ms requires --drain-on-exit in OpenSearch authority mode')
    if authority and args.drain_on_exit and (
        args.initialize_authority or args.bootstrap_admin or args.sync_authority_source is not None
    ):
        ap.error('--drain-on-exit is only supported when serving MCP HTTP')
    if args.db == '':
        ap.error('--db must not be empty')
    if args.authority_candidate_index is not None and not authority:
        ap.error('--authority-candidate-index requires --storage-backend opensearch')
    if args.authority_evidence_index is not None and not authority:
        ap.error('--authority-evidence-index requires --storage-backend opensearch')
    if args.authority_audit_index is not None and not authority:
        ap.error('--authority-audit-index requires --storage-backend opensearch')
    if args.authority_literal_bsc_index is not None and not authority:
        ap.error('--authority-literal-bsc-index requires --storage-backend opensearch')
    if args.authority_memory_documents_compatibility is not None and args.authority_memory_documents_index is None:
        ap.error('--authority-memory-documents-compatibility requires --authority-memory-documents-index')
    if args.authority_memory_documents_index is not None and not authority:
        ap.error('--authority-memory-documents-index requires --storage-backend opensearch')
    if args.authority_memory_documents_index is not None and not args.credential_registry_index:
        ap.error('--authority-memory-documents-index requires --credential-registry-index')
    reserved_memory_indexes = {value for value in (
        args.authority_candidate_index, args.authority_evidence_index, args.authority_audit_index,
        args.authority_literal_bsc_index, args.credential_registry_index, args.authority_attribution_index,
    ) if value is not None}
    if args.authority_memory_documents_index in reserved_memory_indexes:
        ap.error('--authority-memory-documents-index must not collide with another authority index')
    if args.authority_literal_bsc_strict_sources and (
        not authority or not args.authority_literal_bsc_index or not args.credential_registry_index
    ):
        ap.error('--authority-literal-bsc-strict-sources requires OpenSearch, --authority-literal-bsc-index '
                 'and --credential-registry-index')
    if args.authority_document_config is not None:
        if not authority:
            ap.error('--authority-document-config requires --storage-backend opensearch')
        if not args.credential_registry_index:
            ap.error('--authority-document-config requires --credential-registry-index')
    if args.sync_authority_source is not None and (
        args.authority_document_config is None or args.initialize_authority or args.bootstrap_admin
    ):
        ap.error('--sync-authority-source requires document config and cannot initialize or bootstrap')
    if args.initialize_authority and not authority:
        ap.error('--initialize-authority requires --storage-backend opensearch')
    if (args.credential_registry_index is not None or args.bootstrap_admin) and not authority:
        ap.error('native credential registry options require --storage-backend opensearch')
    if args.bootstrap_admin and (not args.credential_registry_index or not args.admin_agent
                                 or not args.admin_deployment):
        ap.error('--bootstrap-admin requires registry index, --admin-agent, and --admin-deployment')
    if not args.bootstrap_admin and (args.admin_agent is not None or args.admin_deployment is not None):
        ap.error('--admin-agent and --admin-deployment require --bootstrap-admin')
    try:
        validate_worker_limit(args.max_requests, "max_requests")
        validate_body_limit(args.max_body_bytes)
        validate_body_timeout(args.body_timeout)
        validate_drain_timeout(args.drain_timeout_ms)
        if args.shutdown_timeout_ms is not None and (
            type(args.shutdown_timeout_ms) is not int
            or not 0 <= args.shutdown_timeout_ms <= 61000
        ):
            raise ValueError("invalid MCP total shutdown deadline; require integer milliseconds from 0 to 61000")
    except ValueError as exc:
        ap.error(str(exc))
    attribution_config = None
    if args.authority_attribution_index is not None or args.authority_attribution_key_file is not None:
        if not authority:
            ap.error('attribution requires --storage-backend opensearch')
        if args.authority_attribution_index is None:
            ap.error('--authority-attribution-key-file requires --authority-attribution-index')
        if args.authority_attribution_key_file is None:
            ap.error('--authority-attribution-index requires --authority-attribution-key-file')
        if not args.credential_registry_index:
            ap.error('attribution requires a native --credential-registry-index')
        from palimpsest.opensearch_attribution import load_attribution_configuration
        from palimpsest.opensearch_authority import PREFIX

        try:
            attribution_config = load_attribution_configuration(
                args.authority_attribution_index, args.authority_attribution_key_file,
                authority_index=os.environ.get(PREFIX + 'INDEX', ''),
                reserved_indexes=(args.authority_candidate_index, args.authority_evidence_index,
                                  args.credential_registry_index, args.authority_audit_index,
                                  args.authority_literal_bsc_index),
            )
        except ValueError as exc:
            ap.error(str(exc))
    evidence_key = None
    if args.authority_proposal_evidence_key_file is not None:
        from palimpsest.opensearch_aggregate import load_evidence_key_file
        try:
            evidence_key = load_evidence_key_file(args.authority_proposal_evidence_key_file)
        except ValueError as exc:
            ap.error(str(exc))
    attribution_index = attribution_config[0] if attribution_config is not None else None
    if read_attribution:
        import json

        from palimpsest.identity import Identity
        from palimpsest.opensearch_attribution import OpenSearchRetrievalAttribution
        from palimpsest.opensearch_authority import OpenSearchAuthority
        from palimpsest.security import AuthenticationError

        assert attribution_config is not None and recovery_token is not None and recovery_binding is not None
        index, key = attribution_config
        try:
            store = OpenSearchAuthority.from_environment(os.environ, args.namespace, args.workspace)
            registry = _credential_registry(store, args.credential_registry_index,
                                            protected_review=args.protected_review)
            if registry is None:
                raise ValueError('attribution recovery requires the native registry')
            principal = registry.authenticate(recovery_token, workspace=store.workspace)
            actor = Identity(principal.agent, principal.deployment, principal.workspace)
            recovery = OpenSearchRetrievalAttribution.for_recovery_index(store, index, key=key,
                                                                         binding=recovery_binding)
            handle = args.read_authority_attribution_receipt
            receipt = (recovery.attribution_receipt(handle, principal=actor) if feedback_handle is None else
                       recovery.feedback_receipt(handle, feedback_handle, principal=actor))
        except (AuthenticationError, OSError, ValueError, RuntimeError, TypeError):
            ap.error('attribution recovery read failed; verify the owner credential and snapshot identity')
        print(json.dumps(receipt, sort_keys=True))
        return 0
    if args.initialize_authority:
        from palimpsest.opensearch_authority import OpenSearchAuthority
        try:
            store = OpenSearchAuthority.from_environment(os.environ, args.namespace, args.workspace)
            candidates = _authority_candidates(store, args.authority_candidate_index,
                                               evidence_key=evidence_key)
            evidence = _authority_evidence(store, args.authority_evidence_index, candidates)
            registry = _credential_registry(store, args.credential_registry_index, candidates, evidence,
                                            protected_review=args.protected_review)
            audit = _authority_audit(store, args.authority_audit_index, candidates, evidence, registry)
            literal_bsc = _authority_literal_bsc(store, args.authority_literal_bsc_index, candidates, evidence, registry, audit,
                                                  strict_sources=args.authority_literal_bsc_strict_sources)
            documents = _authority_documents(store, args.authority_document_config, candidates, evidence,
                                              registry, audit, literal_bsc, attribution_index=attribution_index)
            reserved_doc_indexes = tuple(
                binding.authority.backend.index for binding in getattr(documents, '_sources', {}).values()
            ) if documents is not None else ()
            memory_documents = _authority_memory_documents(store, args.authority_memory_documents_index,
                reserved_indexes=(*reserved_memory_indexes, *reserved_doc_indexes),
                compatibility_mode=args.authority_memory_documents_compatibility,
                recall_authority=(store if args.authority_memory_documents_compatibility else None))
            if documents is not None:
                documents.initialize()
            if memory_documents is not None:
                memory_documents.initialize()
            if registry is not None:
                registry.initialize()
            store.initialize()
            if candidates is not None:
                candidates.aggregates.initialize()
            if evidence is not None:
                evidence.initialize()
            if audit is not None:
                audit.initialize()
            if literal_bsc is not None:
                literal_bsc.repo.initialize()
            attribution = _authority_attribution(store, attribution_config)
            if attribution is not None:
                attribution.initialize()
        except (RuntimeError, ValueError) as exc:
            ap.error(str(exc))
        print('OpenSearch authority index verified')
        return 0
    if args.bootstrap_admin:
        import json

        from palimpsest.opensearch_authority import OpenSearchAuthority
        try:
            store = OpenSearchAuthority.from_environment(os.environ, args.namespace, args.workspace)
            candidates = _authority_candidates(store, args.authority_candidate_index,
                                               evidence_key=evidence_key)
            evidence = _authority_evidence(store, args.authority_evidence_index, candidates)
            registry = _credential_registry(store, args.credential_registry_index, candidates, evidence,
                                            protected_review=args.protected_review)
            audit = _authority_audit(store, args.authority_audit_index, candidates, evidence, registry)
            literal_bsc = _authority_literal_bsc(store, args.authority_literal_bsc_index, candidates, evidence, registry, audit,
                                                  strict_sources=args.authority_literal_bsc_strict_sources)
            _authority_documents(store, args.authority_document_config, candidates, evidence,
                                 registry, audit, literal_bsc, attribution_index=attribution_index)
            registry.initialize()
            created = registry.provision(args.admin_agent, args.admin_deployment,
                                         args.workspace, role='admin')
        except (RuntimeError, ValueError) as exc:
            # Never interpolate backend response details into operator output.
            ap.error(f'admin bootstrap failed: {type(exc).__name__}')
        print(json.dumps(created, sort_keys=True))
        return 0
    if read_status or read_history or args.sync_authority_source is not None:
        import json
        from dataclasses import asdict

        from palimpsest.opensearch_authority import OpenSearchAuthority
        from palimpsest.security import AuthenticationError

        if read_status:
            action = '--read-authority-sync-status'
        else:
            action = '--read-authority-sync-history' if read_history else '--sync-authority-source'
        token = os.environ.get('PALIMPSEST_DOCUMENT_SYNC_TOKEN')
        if not token:
            ap.error(f'{action} requires PALIMPSEST_DOCUMENT_SYNC_TOKEN')
        try:
            store = OpenSearchAuthority.from_environment(os.environ, args.namespace, args.workspace)
            candidates = _authority_candidates(store, args.authority_candidate_index,
                                               evidence_key=evidence_key)
            evidence = _authority_evidence(store, args.authority_evidence_index, candidates)
            registry = _credential_registry(store, args.credential_registry_index, candidates, evidence,
                                            protected_review=args.protected_review)
            audit = _authority_audit(store, args.authority_audit_index, candidates, evidence, registry)
            literal_bsc = _authority_literal_bsc(store, args.authority_literal_bsc_index, candidates, evidence, registry, audit,
                                                  strict_sources=args.authority_literal_bsc_strict_sources)
            documents = _authority_documents(store, args.authority_document_config, candidates, evidence,
                                              registry, audit, literal_bsc, attribution_index=attribution_index)
            if registry is None or documents is None:
                raise ValueError('source sync requires the native registry and document configuration')
            principal = registry.authenticate(token, workspace=store.workspace)
            if read_status:
                receipt = documents.read_sync_status(principal, args.read_authority_sync_status,
                                                     require_existing_lock=True)
            elif read_history:
                source_id = args.read_authority_sync_history
                completed = documents.read_sync_history(principal, source_id, require_existing_lock=True)
                receipt = {'source_id': source_id, 'completed': [asdict(item) for item in completed]}
            else:
                store.verify()
                receipt = documents.sync_source(principal, args.sync_authority_source,
                                                checkpoint_history=args.sync_authority_checkpoint_history)
        except (AuthenticationError, PermissionError, RuntimeError, ValueError, OSError):
            if read_status:
                ap.error('source status read failed; verify the configured grant and checkpoint')
            if read_history:
                ap.error('source history read failed; verify the configured grant and checkpoint')
            ap.error('source sync failed or incomplete; verify the configured grant and checkpoint before retrying')
        print(json.dumps(receipt, sort_keys=True))
        return 0
    if args.drain_on_exit and os.name != 'posix':
        ap.error('bounded MCP CLI process shutdown requires POSIX process groups')
    if args.drain_on_exit and args._supervised_server_child:
        _install_supervisor_parent_watchdog()
    elif args.drain_on_exit:
        timeout_ms = args.shutdown_timeout_ms
        if timeout_ms is None:
            timeout_ms = 2 * args.drain_timeout_ms + 1000
        return _supervise_cli_child(sys.argv[1:], timeout_ms)
    service = None
    if authority:
        from adapters.opensearch_authority_mcp import (
            AuthorityCredentials,
            create_authority_app,
        )
        from palimpsest.opensearch_authority import PREFIX, OpenSearchAuthority
        try:
            store = OpenSearchAuthority.from_environment(os.environ, args.namespace, args.workspace)
            candidates = _authority_candidates(store, args.authority_candidate_index,
                                               evidence_key=evidence_key)
            evidence = _authority_evidence(store, args.authority_evidence_index, candidates)
            registry = _credential_registry(store, args.credential_registry_index, candidates, evidence,
                                            protected_review=args.protected_review)
            audit = _authority_audit(store, args.authority_audit_index, candidates, evidence, registry)
            signer, verifier = _audit_callbacks(audit) if audit is not None else (None, None)
            literal_bsc = _authority_literal_bsc(store, args.authority_literal_bsc_index, candidates, evidence, registry, audit,
                                                  strict_sources=args.authority_literal_bsc_strict_sources)
            documents = _authority_documents(store, args.authority_document_config, candidates, evidence,
                                              registry, audit, literal_bsc, attribution_index=attribution_index)
            reserved_doc_indexes = tuple(
                binding.authority.backend.index for binding in getattr(documents, '_sources', {}).values()
            ) if documents is not None else ()
            memory_documents = _authority_memory_documents(store, args.authority_memory_documents_index,
                reserved_indexes=(*reserved_memory_indexes, *reserved_doc_indexes),
                compatibility_mode=args.authority_memory_documents_compatibility,
                recall_authority=(store if args.authority_memory_documents_compatibility else None))
            store.verify()
            if documents is not None:
                documents.verify()
            if memory_documents is not None:
                memory_documents.verify()
            if literal_bsc is not None:
                literal_bsc.repo.verify()
            if candidates is not None:
                candidates.aggregates.verify()
            if evidence is not None:
                evidence.aggregates.verify()
            if audit is not None:
                audit.repository.verify()
            if registry is not None:
                registry.verify()
                from adapters.opensearch_credential_integration import (
                    OpenSearchAuthorityCredentialAdapter,
                )
                credentials = OpenSearchAuthorityCredentialAdapter(registry)
            else:
                maintenance_read = os.environ.get(PREFIX + 'MAINTENANCE_READ_TOKEN')
                maintenance_write = os.environ.get(PREFIX + 'MAINTENANCE_WRITE_TOKEN')
                credentials = AuthorityCredentials(
                    os.environ.get(PREFIX + 'READ_TOKEN'), os.environ.get(PREFIX + 'WRITE_TOKEN'),
                    store.workspace,
                    writer_label=os.environ.get(PREFIX + 'WRITER_LABEL', 'authority-writer'),
                    maintenance_read_token=maintenance_read,
                    maintenance_write_token=maintenance_write)
            attribution = _authority_attribution(store, attribution_config)
            if attribution is not None:
                attribution.verify()
        except (RuntimeError, ValueError) as exc:
            ap.error(str(exc))
        def app_factory(**kwargs):
            return create_authority_app(store, credentials, candidate_service=candidates,
                                        provenance_service=evidence, audit_chain=audit,
                                        audit_checkpoint_signer=signer,
                                        audit_checkpoint_verifier=verifier, literal_bsc=literal_bsc,
                                        attribution_service=attribution, document_runtime=documents,
                                        memory_documents=memory_documents,
                                        enable_exact_revision_metadata=args.authority_exact_revision_metadata,
                                        enable_relationship_recall=args.authority_relationship_recall,
                                        enable_native_typo_recall=args.authority_typo_recall,
                                        protected_review=args.protected_review,
                                        drain_on_exit=args.drain_on_exit, drain_timeout_ms=args.drain_timeout_ms, **kwargs)
    else:
        open_options = {"protected_review": True} if args.protected_review else {}
        service = Service.open_database(args.db, namespace=args.namespace,
                                        workspace=args.workspace,
                                        require_principal=True, **open_options)
        def app_factory(**kwargs):
            return create_app(service, drain_on_exit=args.drain_on_exit,
                              drain_timeout_ms=args.drain_timeout_ms, **kwargs)
    scheduler = None
    try:
        if service is not None and service.writes_enabled():
            from palimpsest.source_refresh import start_source_refresh
            scheduler = start_source_refresh(service)
        if args.drain_on_exit:
            from adapters.mcp_http_admission import ShutdownAdmissionFlag

            shutdown_event = ShutdownAdmissionFlag()
        else:
            shutdown_event = None
        app = app_factory(max_requests=args.max_requests, max_body_bytes=args.max_body_bytes,
                          body_timeout=args.body_timeout, shutdown_event=shutdown_event)

        if args.drain_on_exit:
            server = create_uvicorn_server(
                app,
                host=args.host,
                port=args.port,
                shutdown_event=shutdown_event,
                drain_timeout_ms=args.drain_timeout_ms,
                max_requests=args.max_requests,
                authority=authority,
            )
            server.run()
        else:
            import uvicorn

            uvicorn.run(
                app,
                host=args.host,
                port=args.port,
                http=_bounded_http_protocol(args.max_requests + 1),
                limit_concurrency=args.max_requests + 2,
                proxy_headers=not authority,
            )
    finally:
        if scheduler is not None:
            scheduler.stop()

if __name__ == "__main__":
    exit_code = main()
    if exit_code is not None:
        raise SystemExit(exit_code)
