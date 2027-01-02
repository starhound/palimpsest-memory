"""Shared operation boundary for MCP, CLI, and Hermes."""

import hashlib
import json
import os
import time
from contextlib import nullcontext
from pathlib import Path

from contracts.operations import (
    ALIASES,
    REGISTRY,
    ContractError,
    ContractPermissionError,
    IdempotencyConflict,
    NotFoundError,
    RequestDenied,
    validate,
)

from palimpsest import lifecycle_activity
from .observability import observe_safely, safe_retrieval, stale_suppression_observer
from palimpsest.domains.storage.security import CredentialRegistry
from palimpsest.store import Store, validate_string
from .tracing import TRACED_OPERATIONS

_PACKAGE_NAME = "palimpsest-memory"


def _engine_version() -> str:
    """Return the version of the running package; never a hardcoded literal.

    A source checkout is authoritative for its own declared version (the
    release candidate under test), while an installed wheel falls back to the
    distribution metadata shipped with it.  Both paths are single-sourced, so
    the engine health response cannot drift from ``pyproject.toml`` or the
    installed distribution the way a literal did.
    """
    source = Path(__file__).resolve().parents[3] / "pyproject.toml"
    if source.is_file():
        try:
            import tomllib
        except ImportError:  # Python 3.10 declares the tomli runtime extra
            import tomli as tomllib  # type: ignore[import-not-found]
        try:
            project = tomllib.loads(source.read_text(encoding="utf-8"))["project"]
            declared = project.get("version") if project.get("name") == _PACKAGE_NAME else None
        except (OSError, KeyError, TypeError, ValueError, AttributeError):
            declared = None
        if isinstance(declared, str) and declared:
            return declared
    from importlib.metadata import PackageNotFoundError, version as distribution_version

    try:
        return distribution_version(_PACKAGE_NAME)
    except PackageNotFoundError:
        return "unknown"


class DegradedReadOnlyError(ContractError):
    """A valid write refused before it reaches a handler in degraded mode."""

    code = "degraded_read_only"
    status = 503


_RETRIEVAL_OPS = frozenset({'search', 'search_hybrid', 'search_page', 'embedding_search'})
_MUTATION_OPS = frozenset({'remember', 'correct', 'forget', 'retention_execute'})
_PROTECTED_PROPOSER_OPS = frozenset({
    'candidate_propose_batch', 'candidate_inspect', 'candidate_list', 'health'
})
_PROTECTED_REVIEWER_OPS = frozenset({
    'candidate_review_preview', 'candidate_review_approve', 'candidate_reject',
    'candidate_inspect', 'candidate_list', 'health'
})
_PROTECTED_ADMIN_OPS = frozenset({
    'credential_create', 'credential_rotate', 'credential_revoke', 'credential_list'
})


class Service:
    _ALIASES = ALIASES

    def __init__(
        self,
        store,
        require_principal=False,
        tracer=None,
        *,
        mode_path=None,
        effective_mode=None,
        mode_config=None,
        protected_review=None,
    ):
        self.require_principal = require_principal
        self.store = store
        if protected_review is None:
            raw = os.environ.get("PALIMPSEST_PROTECTED_REVIEW", "")
            protected_review = raw.strip().lower() in {"1", "true", "yes", "on"}
        self.protected_review = bool(protected_review)
        self.store._protected_review = self.protected_review
        from . import operator_mode

        configured_path = mode_path or os.environ.get("PALIMPSEST_SERVICE_MODE_FILE")
        store_path = getattr(store, "_path", None)
        self.mode_path = (
            Path(configured_path)
            if configured_path is not None
            else operator_mode.default_path(store_path)
            if store_path is not None
            else None
        )
        if self.mode_path is not None and hasattr(store, "_service_mode_path"):
            # Keep direct Store maintenance on the same durable fence used by
            # dispatch, including explicitly selected operator sidecars.
            store._service_mode_path = self.mode_path
        self._startup_mode_config = mode_config or (
            operator_mode.read(self.mode_path)
            if self.mode_path is not None
            else operator_mode.empty_state()
        )
        self.effective_mode = effective_mode or (
            operator_mode.DEGRADED_READ_ONLY
            if self._startup_mode_config["desired_mode"]
            == operator_mode.DEGRADED_READ_ONLY
            else (
                "read_only_store"
                if getattr(store, "read_only", False)
                else operator_mode.NORMAL
            )
        )
        if self._startup_mode_config[
            "desired_mode"
        ] == operator_mode.DEGRADED_READ_ONLY and not getattr(
            store, "read_only", False
        ):
            raise ValueError("degraded mode must be selected before opening the Store")
        # Retired upstream engine selectors are refused at construction so a
        # deployment still asking for HMS or CodeGraph fails loudly, not silently.
        from palimpsest.domains.lifecycle.retired import check_environment

        check_environment(os.environ)
        if callable(getattr(store, 'schema_status', None)):
            store.schema_status()
        self.security = self.improvements = self.research = self.code_index = None
        self._extension_checkpoints = callable(getattr(store, 'schema_status', None))
        if self._extension_checkpoints:
            from palimpsest import extension_migrations as migrations

            if getattr(store, "read_only", False):
                with store._connection() as db:
                    if not db.in_transaction:
                        db.execute('BEGIN')
                    migrations.validate(db)
                self.security = CredentialRegistry(store)
                from palimpsest.domains.repositories.code_index import CodeIndex

                self.code_index = CodeIndex(store, initialize=False)
            else:
                from palimpsest.domains.knowledge.improvements import MemoryImprovements
                from palimpsest.domains.knowledge.research import ResearchLayer

                with migrations.initialize(store) as migration:
                    self.security = migration.run('security', lambda existing: CredentialRegistry(store))
                    self.improvements = migration.run('improvements', lambda existing:
                        migrations.existing_improvements(store) if existing else MemoryImprovements(store))
                    self.research = migration.run('research', lambda existing: ResearchLayer(store))
                    self.code_index = migration.run('code', lambda existing: migrations.code_index(store))
        elif hasattr(store, "_connection"):
            self.security = CredentialRegistry(store)
            if not getattr(store, "read_only", False):
                from palimpsest.domains.repositories.code_index import CodeIndex
                from palimpsest.domains.knowledge.improvements import MemoryImprovements
                from palimpsest.domains.knowledge.research import ResearchLayer

                self.improvements = MemoryImprovements(store)
                self.research = ResearchLayer(store)
                self.code_index = CodeIndex(store) if hasattr(store, '_path') else None
        from .admin_settings import EngineSettings

        self.engine_settings = EngineSettings(self)
        from palimpsest.domains.knowledge.knowledge_service import KnowledgeBoundary

        self.knowledge = KnowledgeBoundary(self)
        if tracer is not None:
            self.tracer = tracer
        else:
            try:
                from .tracing import get_tracer
                self.tracer = get_tracer()
            except Exception:
                self.tracer = None

    @classmethod
    def open_database(
        cls,
        path,
        namespace="cloud-hermes/default",
        workspace="global",
        *,
        require_principal=False,
        tracer=None,
        mode_path=None,
        initialize=True,
        force_read_only=False,
        protected_review=None,
    ):
        """Select the admitted Store mode from private operator config before opening SQLite."""
        from . import operator_mode

        configured_path = mode_path or os.environ.get("PALIMPSEST_SERVICE_MODE_FILE")
        selected_path = (
            Path(configured_path)
            if configured_path is not None
            else operator_mode.default_path(path)
        )
        database_parent_missing = not Path(path).expanduser().absolute().parent.exists()
        config = operator_mode.read(
            selected_path,
            allow_missing_parent=configured_path is None and database_parent_missing,
        )
        degraded = config["desired_mode"] == operator_mode.DEGRADED_READ_ONLY
        read_only = bool(force_read_only or degraded)
        if not read_only:
            Path(path).expanduser().absolute().parent.mkdir(parents=True, exist_ok=True)
        store = Store(
            path,
            namespace=namespace,
            workspace=workspace,
            read_only=read_only,
            initialize=False if read_only else initialize,
            service_mode_path=selected_path,
        )
        effective = (
            operator_mode.DEGRADED_READ_ONLY
            if degraded
            else "read_only_store"
            if force_read_only
            else operator_mode.NORMAL
        )
        return cls(
            store,
            require_principal=require_principal,
            tracer=tracer,
            mode_path=selected_path,
            effective_mode=effective,
            mode_config=config,
            protected_review=protected_review,
        )

    def _service_metrics(self):
        try:
            self.research._check_observability_scope()
            return self.research._metrics
        except Exception:
            return None

    def authorize_request(self, principal, canonical, spec):
        """Authorize one transport dispatch before the handler is selected."""
        if self.security is None:
            raise ContractPermissionError("credential registry required")
        if not self.protected_review:
            self.security.authorize(principal, spec.permission, self.store.workspace)
            return
        if principal is None:
            from palimpsest.domains.storage.security import AuthenticationError

            raise AuthenticationError("unauthorized")
        self._authorize_protected(principal, canonical, spec)

    def _authorize_protected(self, principal, canonical, spec):
        if principal.workspace != self.store.workspace:
            raise RequestDenied("request scope not available")
        capabilities = set(getattr(principal, "capabilities", ()))
        if "proposal_submit" in capabilities and "proposal_review" in capabilities:
            raise RequestDenied("separate proposal and review principals required")
        if "proposal_submit" in capabilities:
            if canonical in _PROTECTED_PROPOSER_OPS:
                return
            raise RequestDenied("proposer capability is limited to proposals and status")
        if "proposal_review" in capabilities:
            if canonical in _PROTECTED_REVIEWER_OPS:
                return
            raise RequestDenied("reviewer capability is limited to review")
        if principal.role == "admin":
            if canonical in _PROTECTED_ADMIN_OPS or spec.permission in {"admin", "diagnostic"} or spec.permission == "read":
                return
            raise RequestDenied("generic write capability is disabled in protected review mode")
        if spec.permission == "read" or canonical == "health":
            return
        raise RequestDenied("generic write capability is disabled in protected review mode")

    def _require_current_admin(self, principal):
        """Bind mode changes to a live registry credential, not a claimed role field."""
        if principal is None or self.security is None:
            raise ContractPermissionError("administrator authentication required")
        with self.store._connection() as db:
            row = db.execute(
                """SELECT p.agent,p.deployment,p.role,p.revoked_at,pw.workspace,c.revoked_at credential_revoked
                   FROM credentials c JOIN principals p ON p.id=c.principal_id
                   JOIN principal_workspaces pw ON pw.principal_id=p.id
                   WHERE c.id=? AND p.id=? AND pw.workspace=?""",
                (principal.credential_id, principal.principal_id, principal.workspace),
            ).fetchone()
        if (
            row is None
            or row["revoked_at"] is not None
            or row["credential_revoked"] is not None
            or row["role"] != "admin"
            or row["agent"] != principal.agent
            or row["deployment"] != principal.deployment
            or row["workspace"] != principal.workspace
            or principal.workspace != self.store.workspace
        ):
            from palimpsest.domains.storage.security import RoleError

            raise RoleError("administrator authentication required")

    def _service_mode_status(self, *, state=None):
        from . import operator_mode

        current = (
            state
            if state is not None
            else (
                operator_mode.read(self.mode_path)
                if self.mode_path is not None
                else operator_mode.empty_state()
            )
        )
        restart_required = (
            self.effective_mode in operator_mode.MODES | {"read_only_store"}
            and current["desired_mode"] != self.effective_mode
        )
        admission_read_only = (
            current["desired_mode"] == operator_mode.DEGRADED_READ_ONLY
            or getattr(self.store, "read_only", False)
        )
        return {
            "schema_version": operator_mode.SCHEMA_VERSION,
            "effective_mode": self.effective_mode,
            "desired_mode": current["desired_mode"],
            "reason": current["reason"],
            "changed_at": current["changed_at"],
            "actor": current["actor"],
            "revision": current["revision"],
            "restart_required": restart_required,
            "new_writes_refused": admission_read_only,
            "database_writes_currently_admitted": not admission_read_only,
            "in_flight_write_semantics": ("mode_changes_wait_for_admitted_store_transactions" if self.mode_path is not None and operator_mode.configurable(self.mode_path) else "operator_mode_unavailable_unprotected_directory"),
            "mode_configurable": self.mode_path is not None and operator_mode.configurable(self.mode_path),
            "configuration": ("private_operator_sidecar" if self.mode_path is not None and operator_mode.configurable(self.mode_path) else "unconfigured_normal"),
            "database_writes_in_effective_mode": (
                self.effective_mode == operator_mode.NORMAL
                if self.effective_mode in operator_mode.MODES
                else not getattr(self.store, "read_only", False)
            ),
        }

    def writes_enabled(self):
        """Whether new Store writes are currently admitted by durable mode."""
        if getattr(self.store, "read_only", False):
            return False
        if self.mode_path is None:
            return True
        from . import operator_mode

        return (
            operator_mode.read(self.mode_path)["desired_mode"]
            == operator_mode.NORMAL
        )

    def service_mode_read(self, principal):
        """Admin-only inspection of the external operator configuration."""
        if self.security is None:
            raise ContractPermissionError("administrator authentication required")
        self.security.require(principal, "admin", self.store.workspace)
        self._require_current_admin(principal)
        return self._service_mode_status()

    def configure_service_mode(
        self, desired_mode, reason, expected_revision, principal
    ):
        """Admin-only CAS update to the separate startup configuration sidecar."""
        if self.security is None:
            raise ContractPermissionError("administrator authentication required")
        self.security.require(principal, "admin", self.store.workspace)
        self._require_current_admin(principal)
        from .operator_mode import configure

        if getattr(
            getattr(self.store, "_transaction_state", None), "connection", None
        ) is not None:
            raise ContractError(
                "service mode cannot change inside an active Store transaction",
                code="service_mode_conflict",
            )

        state = configure(
            self.mode_path,
            desired_mode=desired_mode,
            reason=reason,
            expected_revision=expected_revision,
            principal=principal,
        )
        return self._service_mode_status(state=state)

    def _trace(self, canonical, args, result, t0, principal, error=None):
        # Telemetry must never turn a result into a failure or replace a refusal.
        try:
            if (
                self.writes_enabled()
                and self.tracer
                and self.tracer.enabled
                and canonical in TRACED_OPERATIONS
            ):
                self.tracer.record(canonical, (time.time()-t0)*1000, result=result, error=error, args=args if isinstance(args, dict) else None)
        except Exception:
            pass

    def _mutation_result(self, observation, replayed):
        lifecycle_activity.committed(observation, replayed)
        # A caller-owned transaction has not committed at this boundary.
        if observation is not None and not observation['nested']:
            observation['commit'] = 'replayed' if replayed else 'committed_new'

    @staticmethod
    def _retrieval_response(results, as_of=None):
        supported = bool(results)
        response = {"results":results,
                "retrieval_status":"supported" if supported else "insufficient_evidence",
                "abstention_reason":None if supported else "no_eligible_evidence",
                "retrieval_metadata_version":"retrieval-v2",
                "as_of":as_of,
                **({"relationship_retrieval": results.metadata} if hasattr(results, "metadata") else {}),
                **({"typo_retrieval": results.typo_metadata} if hasattr(results, "typo_metadata") else {}),
                **({"expansion_retrieval": results.expansion_metadata} if hasattr(results, "expansion_metadata") else {})}
        if supported:
            from palimpsest.domains.retrieval.retrieval_reason_trace import attach
            trace_summary = attach(results)
            if trace_summary is not None:
                response['retrieval_reason_trace'] = trace_summary
        return response

    def _attach_evidence_references(self, response):
        """Attach reference-only evidence IDs for revisions the caller already recalled.

        Policy ``already-recalled-revision-v1``: visibility is bounded by the recall
        that produced these rows, and each reference is the attested exact revision
        binding. Bodies, sources and provenance payloads never leave the store.
        Discovery that exceeds its fixed budget returns no references at all rather
        than a partial set; SQLite cannot distinguish that from "no evidence".
        """
        edges = []
        improvements = self.improvements
        if improvements is None:
            raise ValueError('evidence references require the improvements extension')
        for row in response.get('results') or []:
            ident, content = row.get('id'), row.get('content')
            if not isinstance(ident, str) or not isinstance(content, str):
                continue
            digest = hashlib.sha256(content.encode('utf-8')).hexdigest()
            for evidence_id, relation in improvements._discover_revision_evidence(
                    ident, content_sha256=digest):
                edges.append({'record': {'id': ident, 'content_sha256': digest},
                              'evidence': {'id': evidence_id, 'relation': relation}})
        response['temporal_evidence_references'] = {
            'version': 'sqlite-temporal-evidence-references-v1',
            'policy': 'already-recalled-revision-v1', 'bodies': False,
            'edges': edges, 'truncated': False}
        return response

    def _search_hybrid_response(self, results, args, references):
        response = self._retrieval_response(results, as_of=args.get('as_of'))
        return self._attach_evidence_references(response) if references else response

    def _idempotent(self, operation, args, fn):
        request_id = args.get("request_id")
        if not request_id:
            return fn(dict(args))
        payload = {k: v for k, v in args.items() if k not in {"request_id", "principal"}}
        hash_payload = payload
        if operation in {"correct", "conflict_resolve", "provenance_repair"}:
            principal = args.get("principal")
            hash_payload = dict(payload, correction_context={
                "namespace": self.store.namespace, "workspace": self.store.workspace,
                "actor": [getattr(principal, key, None) for key in ("agent", "deployment", "workspace")]})
        if operation in {"entity_identity_link", "entity_identity_revoke"}:
            principal = args.get("principal")
            hash_payload = dict(payload, identity_context={
                "namespace": self.store.namespace, "workspace": self.store.workspace,
                "actor": [getattr(principal, key, None) for key in ("agent", "deployment", "workspace")]})
        payload_hash = hashlib.sha256(json.dumps(hash_payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        with self.store.transaction() as db:
            row = db.execute("SELECT operation,payload_hash,result_json FROM requests WHERE request_id=?", (request_id,)).fetchone()
            if row:
                if row["operation"] != operation or row["payload_hash"] != payload_hash:
                    raise IdempotencyConflict("idempotency key conflict")
                return self.store._redact_forgotten_result(db, json.loads(row["result_json"]), args.get('principal'))
            result = fn(payload)
            db.execute("INSERT INTO requests(request_id,operation,payload_hash,result_json) VALUES(?,?,?,?)", (request_id, operation, payload_hash, json.dumps(result)))
        return result

    def dispatch(self, operation, args, principal=None):
        principal_scope = getattr(self.store, 'principal_scope', None)
        with (principal_scope(principal) if callable(principal_scope) else nullcontext()):
            return self._dispatch_scoped(operation, args, principal)

    def dispatch_with_ingestion_topics(self, operation, args, principal=None):
        """Opt-in SQLite write with a separate, ephemeral, non-recallable proposal.

        Use the same authenticated principal as dispatch. Do not persist or
        return the proposal on ordinary transports. Revalidate before use.
        """
        if operation != 'remember':
            raise ContractError('ingestion topics require remember', code='unsupported_response_metadata')
        result = self.dispatch(operation, args, principal=principal)
        try:
            from palimpsest.domains.cognition.ingestion_topics import (
                derive_ingestion_topics,
            )

            proposal = derive_ingestion_topics(self.store, result, enabled=True, principal=principal)
        except Exception:
            # A failed optional derivation must not fail or retry the committed write.
            proposal = None
        return result, proposal

    def dispatch_with_search_scope(self, operation, args, principal=None):
        """Run one authorized hybrid search and return its non-PII scope receipt."""
        if operation != 'search_hybrid':
            raise ContractError(
                'effective search scope metadata is available only for search_hybrid',
                code='unsupported_response_metadata',
            )
        if not isinstance(args, dict):
            raise ContractError('search args must be an object', code='invalid_args')
        result = self.dispatch(operation, args, principal=principal)
        # A successful search has already passed Service permission checks with
        # this exact Principal. Keep the descriptor beside, not inside, its
        # ordinary result so non-opted-in transports retain their old shape.
        if principal is None or principal.workspace != self.store.workspace:
            raise ContractPermissionError('authorized search scope unavailable')
        scope = {
            'version': 'effective-search-scope-v1',
            'namespace': self.store.namespace,
            'workspace': principal.workspace,
            'workspace_coverage': [
                'authorized_workspace',
                'same_namespace_global',
            ],
            'visibility_mode': 'global_workspace_and_current_principal_owned',
        }
        return result, scope

    def _dispatch_scoped(self, operation, args, principal):
        # One validated read snapshot for the whole request (Store.read_session):
        # the explicit checks below and every read of the operation query the
        # same snapshot instead of opening and revalidating a connection each.
        # Settings CAS must serialize BEFORE acquiring any SQLite read snapshot.
        # Otherwise a waiting settings caller can retain a read lock while the
        # winner waits to commit its audit. These operations own their short
        # validation/read connections and independent mutation transaction.
        if operation in ('native_tls_inspect', 'memory_representations', 'code_repository_register', 'source_upload_preview'):
            # Bounded external handshakes, expensive exact vector encoding and
            # parser work must not pin a SQLite read snapshot across the operation.
            # Upload preview deliberately checks source authorization/generation
            # both before and after parsing using fresh short snapshots.
            return self._dispatch_in_session(operation, args, principal)
        if operation in ('engine_settings_read', 'engine_settings_update', 'freshness_policy_preview', 'freshness_policy_apply', 'retrieval_policy_compare', 'retrieval_policy_rollback_preview', 'retrieval_policy_rollback_apply'):
            with self.engine_settings.lock:
                return self._dispatch_in_session(operation, args, principal)
        read_session = getattr(self.store, 'read_session', None)
        with (read_session() if callable(read_session) else nullcontext()):
            return self._dispatch_in_session(operation, args, principal)

    def _dispatch_in_session(self, operation, args, principal):
        # Refuse incompatible startup/retained handles before provider calls,
        # extension dispatch, tracing or even failure-audit writes.
        if callable(getattr(self.store, 'schema_status', None)):
            self.store.schema_status()
        if self._extension_checkpoints:
            from palimpsest.extension_migrations import validate as validate_extensions
            with self.store._connection() as db:
                if not db.in_transaction:
                    db.execute('BEGIN')
                validate_extensions(db)
        request_id = args.get("request_id") if isinstance(args, dict) else None
        canonical = self._ALIASES.get(operation, operation)
        t0 = time.time()
        metrics = self._service_metrics() if canonical in _RETRIEVAL_OPS | _MUTATION_OPS else None
        mutation = {'nested': getattr(getattr(self.store, '_transaction_state', None), 'connection', None) is not None, 'commit': None} if (metrics is not None or lifecycle_activity.active() or os.environ.get("PALIMPSEST_ACTIVITY_STREAM") == "1") and canonical in _MUTATION_OPS else None
        scope = frozenset(((self.store.namespace, self.store.workspace), (self.store.namespace, 'global'))) if metrics is not None else None
        with stale_suppression_observer(metrics if canonical in _RETRIEVAL_OPS else None, scope):
            with safe_retrieval(metrics if canonical in _RETRIEVAL_OPS else None) as retrieval:
                return self._dispatch_observed(operation, args, principal, canonical, request_id, t0, metrics, mutation, retrieval)

    def _dispatch_observed(
        self,
        operation,
        args,
        principal,
        canonical,
        request_id,
        t0,
        metrics,
        mutation,
        retrieval,
    ):
        try:
            result = self._dispatch_contract(operation, args, principal=principal, observation=mutation)
            spec = REGISTRY[canonical]
            if spec.audit_owner == 'service_observed':
                self._audit(request_id, principal, operation, args, "ok", result=result)
            self._trace(canonical, args, result, t0, principal)
            if canonical in _RETRIEVAL_OPS:
                retrieval['outcome'] = 'supported' if result.get('results') else 'abstained'
            if mutation is not None:
                observe_safely(metrics, 'lifecycle_attempt', canonical, 'ok', mutation['commit'])
                if mutation['commit'] == 'committed_new':
                    observe_safely(metrics, 'mutation', canonical, 'ok')
            try:
                if self.writes_enabled():
                    from palimpsest.domains.knowledge.collection_stream import record

                    record(self, canonical, args, result, mutation)
            except Exception:
                pass  # Optional activity never fails/retries a completed operation.
            return result
        except Exception as exc:
            if mutation is not None:
                observe_safely(metrics, 'lifecycle_attempt', canonical, 'error', None)
                observe_safely(metrics, 'mutation', canonical, 'error')
            self._trace(canonical, args, None, t0, principal, error=exc)
            error_policy = REGISTRY[canonical].error_audit if canonical in REGISTRY else 'service'
            if error_policy == 'diagnostic':
                # Never log caller-supplied selectors, IDs, request IDs or content.
                # Denials/successes are audited by Store. Audit failures must not
                # trigger a second write outside the rolled-back transaction.
                from contracts.operations import ContractError
                if isinstance(exc, ContractError):
                    self._audit(None, principal, canonical, {}, 'invalid_request', strict=True)
            elif error_policy == 'service': self._audit(request_id, principal, operation, args if isinstance(args, dict) else {}, "error")
            raise

    def _audit(
        self, request_id, principal, operation, args, outcome, strict=False, result=None
    ):
        # A degraded read-only request must never create audit writes or retry
        # those writes after an operation refuses.
        if not self.writes_enabled():
            return
        if not hasattr(self.store, "audit_event"): return
        canonical = self._ALIASES.get(operation, operation)
        if canonical in REGISTRY and REGISTRY[canonical].redact_audit:
            request_id, principal, args = None, None, {}
        p = principal if isinstance(principal, str) else "/".join(str(getattr(principal, x, "anonymous")) for x in ("agent", "deployment")) if principal else "anonymous"
        resource = next((str(args[k]) for k in ("id","fact_id","episode_id","name","destination","path") if k in args), operation)
        details = {}
        if isinstance(result, dict) and result.get('id'):
            resource = str(result['id'])
        if isinstance(result, dict) and isinstance(result.get('content'), str):
            details = {'content_sha256': hashlib.sha256(result['content'].encode()).hexdigest()}
        try: self.store.audit_event(request_id, p, operation, resource, outcome, details=details)
        except Exception:
            if strict:
                raise

    def _dispatch_contract(self, operation, args, principal=None, observation=None):
        canonical, args, spec = validate(operation, args)
        if (
            self.protected_review
            and principal is not None
            and hasattr(principal, "role")
            and self.security is not None
        ):
            self._authorize_protected(principal, canonical, spec)
        from . import operator_mode
        degraded = self.effective_mode == operator_mode.DEGRADED_READ_ONLY
        if self.mode_path is not None:
            degraded = degraded or operator_mode.read(self.mode_path)["desired_mode"] == operator_mode.DEGRADED_READ_ONLY
        if degraded:
            # The incident fence has no writable denial audit. Normal-mode
            # authorization remains in each existing handler so its audited
            # refusal and physically read-only contracts stay intact.
            if self.require_principal and spec.principal_required and principal is None:
                raise ContractPermissionError("principal required")
            if not self.protected_review and principal is not None and hasattr(principal, 'role') and self.security is not None:
                if spec.permission == 'write': self.security.require(principal, 'read-write', self.store.workspace)
                elif spec.permission == 'admin': self.security.require(principal, 'admin', self.store.workspace)
                else: self.security.require(principal, 'agent', self.store.workspace)
            if spec.mutating or canonical in {"search_page", "retrieval_diagnostics"}:
                raise DegradedReadOnlyError("writes are disabled by the admitted read-only Store mode")
        if canonical in {'search', 'search_hybrid'}:
            explicit_policy = any(args.get(key) is not None for key in (
                'relationship_policy', 'diversity_policy', 'normalization_policy',
                'typo_policy', 'expansion_policy', 'overlap_start', 'overlap_end',
                'subject_id'))
            if not explicit_policy:
                selected = self.engine_settings.retrieval_policy_rollback.active_policy()
                if selected is not None:
                    args = dict(args, diversity_policy=selected)
        if canonical == 'code_repository_register':
            from palimpsest.domains.repositories.repository_registration import register
            return register(self.store, **args, principal=principal)
        if canonical == 'retrieval_policy_compare':
            from palimpsest.domains.retrieval.retrieval_comparison import compare
            return compare(self.store, **args, principal=principal)
        if canonical == 'retrieval_policy_rollback_preview':
            return self.engine_settings.retrieval_policy_rollback.preview(principal, **args)
        if canonical == 'retrieval_policy_rollback_apply':
            return self.engine_settings.retrieval_policy_rollback.apply(principal, **args)
        if canonical == 'freshness_policy_preview':
            return self.engine_settings.freshness.preview(principal, **args)
        if canonical == 'freshness_policy_apply':
            return self.engine_settings.freshness.apply(principal, **args)
        if canonical == 'engine_settings_read':
            return self.engine_settings.read(principal)
        if canonical == 'engine_settings_update':
            return self.engine_settings.update(principal, **args)
        if canonical == 'native_tls_inspect':
            # Explicitly enforce this even for trusted-local Services configured
            # with require_principal=False; endpoint status is admin-only.
            CredentialRegistry.require(principal, 'admin', self.store.workspace)
            from palimpsest.native_tls_inspection import inspect_configured_native_tls
            return inspect_configured_native_tls()
        if canonical == 'retrieval_diagnostics':
            # Store enforces diagnostic capability and strict transactional audit
            # even for direct callers and principal-less local Services.
            return self.store.retrieval_diagnostics(**args, principal=principal)
        if canonical == "provenance_repair":
            # MCP and CLI send defaults explicitly; HTTP may omit them. Hash
            # the same effective repair payload on every public boundary.
            for key in ("source_ref", "source_hash", "source_version"):
                args.setdefault(key, None)
            args.setdefault("user_confirmed", False)
            validate_string(args.get("request_id"), "request_id", allow_none=True)
        if self.require_principal and spec.principal_required and principal is None:
            raise ContractPermissionError("principal required")
        if canonical in {'code_repository_unregister_preview', 'code_repository_unregister'} and principal is None:
            raise ContractPermissionError("principal required")
        if not self.protected_review and principal is not None and hasattr(principal, 'role') and self.security is not None:
            if spec.permission == 'write': self.security.require(principal, 'read-write', self.store.workspace)
            elif spec.permission == 'admin': self.security.require(principal, 'admin', self.store.workspace)
            else: self.security.require(principal, 'agent', self.store.workspace)
        lifecycle_activity.accepted(canonical)
        if canonical == 'code_repository_unregister':
            # Keep removal of the index scope and its immutable Service audit
            # in one Store transaction. The preview token is one-use even if
            # the caller cannot determine whether this transaction committed.
            with self.store.transaction():
                result = self.code_index.unregister_repository(
                    args['path'], args['preview_token'], args['confirm'], principal=principal
                )
                self._audit(None, principal, canonical, args, 'ok', strict=True, result=result)
            return result
        from contracts.knowledge import ALL as knowledge_operations

        if canonical in knowledge_operations:
            return self.knowledge.dispatch(canonical, args, principal)
        if canonical in {'retention_preview', 'retention_execute', 'retention_receipt'}:
            if canonical == 'retention_execute' and observation is not None:
                with self.store.transaction() as db:
                    replayed = bool(db.execute('SELECT 1 FROM requests WHERE request_id=?', (args.get('request_id'),)).fetchone())
                    result = self.store.retention_execute(**args, principal=principal)
                self._mutation_result(observation, replayed)
            else:
                result = getattr(self.store, canonical)(**args, principal=principal)
            if canonical == 'retention_execute' and self.research is not None:
                self.research.invalidate_forgotten()
            return result
        if canonical == 'embed_current_memories':
            # The backend is not part of the Store transaction. Keep durable
            # write intents committed if upsert or final audit/replay fails.
            # Concurrent calls may redundantly enrich; fenced backend upserts
            # are idempotent and only one replay/audit is committed.
            request_id = args.get('request_id')
            payload = dict(args, namespace=self.store.namespace, workspace=self.store.workspace,
                           actor=[getattr(principal, k, None) for k in ('agent', 'deployment', 'workspace')])
            with self.store.transaction() as db:
                idem = self.store._check_idempotency(db, canonical, payload, request_id)
                if isinstance(idem, dict):
                    return idem
            result = self.research.embed_current_memories(**args, principal=principal)
            with self.store.transaction() as db:
                idem = self.store._check_idempotency(db, canonical, payload, request_id)
                if isinstance(idem, dict):
                    return idem
                self._audit(request_id, principal, canonical, args, 'ok', strict=True, result=result)
                self.store._save_idempotent_result(db, request_id, canonical, idem, result)
            return result
        if canonical == 'ingest_turn':
            # One Store-owned evidence, replay and audit transaction on all paths.
            return self.store.ingest_turn(**args, principal=principal)
        if canonical == 'correction_request':
            # Store owns confirmation, source binding, replay and atomic audit.
            # Abstention and ambiguous selection must not even append an audit.
            return self.store.correction_request(**args, principal=principal)
        if canonical == 'correction_batch':
            from palimpsest.domains.lifecycle.explicit_corrections import batch_request
            return batch_request(self.store, **args, principal=principal)
        if canonical in {'capture_consent_inspect', 'capture_consent_set', 'capture_consent_history'}:
            # Store owns the policy+audit transaction; do not append a second audit.
            return getattr(self.store, canonical)(**args, principal=principal)
        if canonical == 'candidate_approve':
            # Approval owns authorization, consent, replay, promotion and audit
            # in one Store transaction, including direct authenticated callers.
            return self.store.candidate_approve(**args, principal=principal)
        if canonical == 'candidate_review_preview':
            # Preview records the exact immutable envelope with a bounded expiry
            # inside one Store-owned transaction; no proposal mutation.
            from palimpsest.domains.review.candidate_review import preview
            return preview(self.store, **args, principal=principal)
        if canonical == 'candidate_review_approve':
            # Reviewed promotion of an explicit-batch sibling: one Store-owned
            # transaction for authorization, consent, replay, review event and audit.
            from palimpsest.domains.review.candidate_review import approve
            return approve(self.store, **args, principal=principal)
        if canonical == 'candidate_reject':
            # The Store transaction owns the pending-state transition, owner
            # check, rejection reason and replay outcome as one atomic decision.
            return self.store.candidate_reject(**args, principal=principal)
        if canonical == 'candidate_duplicate_groups':
            return self.store.candidate_duplicate_groups(**args, principal=principal)
        if canonical == 'candidate_duplicate_dismiss':
            return self.store.candidate_duplicate_dismiss(**args, principal=principal)
        if canonical in {'candidate_inspect', 'candidate_retry'}:
            from palimpsest.domains.knowledge.source_turns import candidate_authorize
            # Inspection shares the request's admitted read snapshot; mutations
            # retain their existing write-transaction authorization boundary.
            connection = self.store.read_connection if canonical == 'candidate_inspect' else self.store.transaction
            try:
                with connection() as db:
                    candidate_authorize(self.store, db, args['id'], principal)
            except (KeyError, PermissionError):
                if (
                    self.protected_review
                    and canonical == 'candidate_inspect'
                    and principal is not None
                    and getattr(principal, 'capabilities', ())
                ):
                    raise NotFoundError('candidate not found') from None
                raise
        if canonical == 'candidate_enqueue' and args.get('source_turn_id'):
            from palimpsest.domains.knowledge.source_turns import authorize
            with self.store._connection() as db:
                authorize(self.store, db, args['source_turn_id'], principal)
        if canonical in {"remember", "candidate_enqueue", "search", "search_hybrid", "inspect", "correct", "forget", "conflict_explain", "conflict_resolve", "provenance_inspect", "provenance_repair", "entity_identity_link", "entity_identity_revoke"} and principal is not None:
            args = dict(args)
            if canonical == "remember":
                args["owner_agent"] = principal.agent
                args["owner_deployment"] = principal.deployment
            elif canonical == "candidate_enqueue":
                args["agent"] = principal.agent
                args["deployment"] = principal.deployment
            else:
                args["principal"] = principal
        if canonical == 'reconsolidate' and principal is not None:
            # Keep the legacy tool field accepted, but never treat it as actor authority.
            args = dict(args, actor=json.dumps(['principal', principal.agent, principal.deployment, principal.workspace], separators=(',', ':')))
        if spec.idempotent:
            if canonical in {'bsc_put_association', 'bsc_put_sequence', 'bsc_invalidate_projection', 'bsc_purge_expired', 'bsc_rebuild_projections', 'bsc_recover_projections'}:
                # Store owns the same actor/scope-bound replay for direct and
                # adapter callers. Audit joins that transaction, once per write.
                with self.store.transaction() as db:
                    replayed = bool(db.execute('SELECT 1 FROM requests WHERE request_id=?', (args.get('request_id'),)).fetchone())
                    result = getattr(self.store, canonical)(**args, principal=principal)
                    if not replayed:
                        self._audit(args.get('request_id'), principal, canonical, args, 'ok', strict=True, result=result)
                self._mutation_result(observation, replayed)
                return result
            if canonical == 'forget':
                # One Store-owned replay ledger and immutable audit event for
                # direct callers and every transport. Never delete vectors while
                # the authoritative tombstone transaction is uncommitted.
                if observation is not None:
                    with self.store.transaction() as db:
                        replayed = bool(db.execute('SELECT 1 FROM requests WHERE request_id=?', (args.get('request_id'),)).fetchone())
                        result = self.store.forget(**args)
                    self._mutation_result(observation, replayed)
                else:
                    result = self.store.forget(**args)
                if self.research is not None:
                    self.research.invalidate_forgotten()
                return result
            # _idempotent removes the key from keyed payloads; retain it for
            # lifecycle event ledgers as well as the Service replay row.
            request_id = args.get("request_id")
            def apply(call_args):
                if canonical == "stale_revalidate" and request_id:
                    call_args = dict(call_args, request_id=request_id)
                if canonical in {"correct", "conflict_resolve"} and request_id:
                    call_args = dict(call_args, event_request_id=request_id)
                if "principal" in args:
                    call_args = dict(call_args, principal=args["principal"])
                result = self._dispatch(canonical, call_args, principal=principal)
                if spec.audit_owner != 'service_atomic':
                    raise RuntimeError('replay route lacks atomic audit ownership')
                self._audit(args.get("request_id"), principal, canonical, args, "ok", strict=True, result=result)
                return result
            # Even without a request ID, these local mutations and their audit
            # entries commit together. Retried requests do not append twice.
            with self.store.transaction() as db:
                replayed = bool(db.execute('SELECT 1 FROM requests WHERE request_id=?', (request_id,)).fetchone()) if observation is not None else False
                if canonical == 'candidate_retry':
                    from palimpsest.domains.review.capture_consent import require_id
                    require_id(self.store, db, args['id'], args.get('category'))
                if canonical == 'candidate_enqueue':
                    from palimpsest.domains.review.capture_consent import require_candidate
                    require_candidate(self.store, db, {'source_turn_id': None, 'agent': None, 'deployment': None, 'category': 'general', **args})
                if canonical in {"correct", "provenance_repair"}:
                    # Authorization must run even when a cached result is replayed.
                    self.store._get(db, args["id"], owning=True, principal=principal)
                if canonical == "conflict_resolve":
                    self.store._get(db, args["left"], owning=True, principal=principal)
                    self.store._get(db, args["right"], owning=True, principal=principal)
                result = self._idempotent(canonical, args, apply)
            self._mutation_result(observation, replayed)
            return result
        return self._dispatch(canonical, args, principal=principal)

    def _dispatch(self, operation, args, principal=None):
        if operation == "search_capabilities":
            from palimpsest.domains.retrieval.search_capabilities import capabilities
            return capabilities()
        if operation == "brain_map":
            from palimpsest.domains.cognition.brain_map import brain_map
            return brain_map(self.store, **args, principal=principal)
        if operation == "memory_representations":
            from palimpsest.domains.bsc.atlas_representations import memory_representations
            return memory_representations(self.store, **args, principal=principal)
        if operation == "temporal_normalize":
            from palimpsest.domains.retrieval.temporal import normalize
            return normalize(**args)
        if operation == "search_page":
            from palimpsest.domains.retrieval.search_pagination import search_page
            # Non-null interval filters were explicitly refused by the contract.
            args = {k: v for k, v in args.items() if k not in {'overlap_start', 'overlap_end', 'relationship_policy'}}
            return search_page(self.store, **args, principal=principal)
        if operation == "trace_status":
            return self.tracer.status() if self.tracer else {"enabled": False, "redacted_default": True, "content_free": True, "external_exporter": None}
        references = None
        if operation == 'search_hybrid' and 'include_evidence_references' in args:
            args = dict(args)
            references = args.pop('include_evidence_references')
            if type(references) is not bool:
                raise ValueError('include_evidence_references must be a boolean')
            if references:
                if all(args.get(bound) is None for bound in ('as_of', 'overlap_start', 'overlap_end')):
                    raise ValueError('include_evidence_references requires as_of, overlap_start or overlap_end')
                if any(args.get(policy) is not None for policy in (
                        'relationship_policy', 'typo_policy', 'expansion_policy',
                        'normalization_policy', 'diversity_policy', 'subject_id')):
                    raise ValueError('include_evidence_references is temporal-only')
                if self.improvements is None:
                    raise ValueError('include_evidence_references requires the improvements extension')
        if operation == "search_hybrid" and (args.get("expansion_policy") is not None or args.get("typo_policy") is not None or args.get("normalization_policy") is not None or args.get("diversity_policy") is not None or args.get("relationship_policy") is not None or args.get("overlap_start") is not None or args.get("overlap_end") is not None or args.get("subject_id") is not None):
            # Optional engines have no interval/relationship-policy contract.
            # Never widen candidates through a backend ignoring these bounds.
            results = self.store.search_hybrid(**dict(args, principal=principal))
            return self._search_hybrid_response(results, args, references)
        if operation == "search_hybrid" and self.research is not None:
            results = self.research.configured_hybrid_search(
                args["query"], args.get("limit", 5), principal=principal,
                prefetch=args.get("prefetch", False), as_of=args.get("as_of"))
            return self._search_hybrid_response(results, args, references)
        if operation == 'candidate_propose_batch':
            from palimpsest.domains.review.candidate_capture import propose_candidates
            return propose_candidates(self.store, **args, principal=principal)
        if operation == 'session_signature_verify':
            from palimpsest.domains.knowledge.handoff_signatures import verify
            return verify(**args)
        if operation == 'session_export_select':
            from palimpsest.domains.knowledge.session_export_selection import export_selected
            return export_selected(self.store, **args, principal=principal)
        if operation == 'session_export':
            from palimpsest.domains.knowledge.session_handoff import session_export
            return session_export(self.store, **args)
        if operation == 'session_import':
            from palimpsest.domains.knowledge.session_handoff import session_import
            return session_import(self.store, principal=principal, **args)
        if operation == 'session_import_preview':
            from palimpsest.domains.knowledge.session_handoff import session_import_preview
            return session_import_preview(self.store, principal=principal, **args)
        if operation == 'evaluate':
            from palimpsest.evaluation import run_evaluation
            return run_evaluation(args.get('commit'))
        if operation in {"backup", "restore", "integrity_check"}:
            from palimpsest.recovery import (
                backup_database,
                integrity_check,
                restore_database,
            )

            if operation == 'backup': return backup_database(args['source'], args['destination'])
            if operation == 'restore': return restore_database(args['backup'], args['destination'])
            return integrity_check(args['path'])
        if operation == 'credential_create':
            self.security.require(principal, 'admin', self.store.workspace)
            return self.security.provision(**args)
        if operation == 'credential_rotate':
            return self.security.rotate(args['credential_id'], actor=principal)
        if operation == 'credential_revoke':
            return self.security.revoke(args['credential_id'], actor=principal)
        if operation == 'credential_list':
            self.security.require(principal, 'admin', self.store.workspace)
            with self.store._connection() as db:
                rows=db.execute("SELECT c.id credential_id,p.id principal_id,p.agent,p.deployment,p.role,p.revoked_at FROM credentials c JOIN principals p ON p.id=c.principal_id ORDER BY c.created_at DESC").fetchall()
                return {'results':[dict(r) for r in rows]}
        if operation == 'relay_status':
            return {'mode': 'offline', 'connected': False, 'deterministic_reads': True, 'pending_work': 0}
        if operation == "health":
            try:
                from palimpsest.holographic import HolographicIndex  # noqa: F401
                retrieval = 'hybrid(fts5,bsc,entity)'
            except Exception:
                retrieval = 'fts5+entity'
            from palimpsest.domains.lifecycle.retired import RETIREMENTS
            from palimpsest.domains.bsc.native_hms import describe as native_hms_contract

            mode = self._service_mode_status()
            public_mode = {
                key: mode[key]
                for key in (
                    "schema_version",
                    "effective_mode",
                    "desired_mode",
                    "restart_required",
                    "database_writes_in_effective_mode",
                    "new_writes_refused",
                    "database_writes_currently_admitted",
                    "in_flight_write_semantics",
                    "mode_configurable",
                )
            }
            return dict(
                self.store.health(),
                engine="Palimpsest",
                version=_engine_version(),
                commit=os.environ.get("PALIMPSEST_COMMIT", "unknown"),
                retrieval=retrieval,
                native_hms=native_hms_contract(self.store),
                collection_activity_enabled=os.environ.get("PALIMPSEST_ACTIVITY_STREAM")
                == "1",
                freshness="deterministic",
                originals=["conflict_localization", "trust_backprop", "canary_facts"],
                native_engine=True,
                external_engines=[],
                retired_integrations=sorted(
                    r.integration for r in RETIREMENTS.values()
                ),
                service_mode=public_mode,
            )
        if operation == 'localize_conflict':
            from palimpsest.originals import localize_conflict
            return localize_conflict(args['content_a'], args['content_b'])
        if operation == 'code_change_analysis':
            from palimpsest.domains.repositories.coding import CodingTools
            return CodingTools(self).change_analysis(**args)
        if operation in {'code_freshness','code_refresh'}:
            from palimpsest.domains.repositories.coding import CodingTools
            return getattr(CodingTools(self), 'freshness' if operation=='code_freshness' else 'refresh')(**args)
        if operation == 'code_project_overview':
            from palimpsest.domains.repositories.coding import CodingTools
            from palimpsest.domains.repositories.project_overview import project_overview
            return project_overview(CodingTools(self), **args)
        if operation == 'code_incoming_calls':
            from palimpsest.domains.repositories.coding import CodingTools
            return CodingTools(self).incoming_calls(**args)
        if operation == 'code_outgoing_dependencies':
            from palimpsest.domains.repositories.coding import CodingTools
            return CodingTools(self).outgoing_dependencies(**args)
        if operation == 'code_task_context':
            from palimpsest.domains.repositories.coding import CodingTools
            return CodingTools(self).task_context(**args, principal=principal)
        if operation == 'session_open' and 'session_id' not in args:
            import uuid
            args = dict(args, session_id=str(uuid.uuid4()))
        spec = REGISTRY[operation]
        # Special workflows above retain security/transaction sequencing.
        if spec.owner == 'service' and operation not in {'session_open','search_hybrid'}:
            raise RuntimeError('missing special operation handler')
        owner = self.store if spec.owner == 'service' else getattr(self, spec.owner)
        if spec.principal_arg and principal is not None:
            args = dict(args, **{spec.principal_arg: principal})
        result = getattr(owner, spec.handler)(**args)
        if spec.result_key == 'retrieval':
            if operation == 'search_hybrid':
                return self._search_hybrid_response(result, args, references)
            return self._retrieval_response(result, as_of=args.get('as_of'))
        return {spec.result_key: result} if spec.result_key else result
