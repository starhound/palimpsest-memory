"""Source operations at the canonical Service boundary.

Public uploads contain actual bytes. Provider records can only enter through a
server-side account attachment; callers cannot claim cloud/Git provenance by
posting a normalized connector payload.
"""

import base64
import binascii
import hashlib
import hmac
import importlib.util
import json
import os
import re
import threading

from contracts.knowledge import ATOMIC_WRITES
from contracts.operations import (
    AuthorizationError,
    ContractError,
    ContractPermissionError,
)


class SourceDisconnectConflict(ContractError):
    code = "source_conflict"
    status = 409


class SourcePolicyConflict(ContractError):
    code = "source_conflict"
    status = 409


class KnowledgeBoundary:
    def __init__(self, service):
        self.service = service
        self.store = service.store
        self._lock = threading.RLock()
        self._knowledge = None
        self._accounts = None

    def _engine(self):
        with self._lock:
            if self._knowledge is None:
                from .knowledge_sources import KnowledgeSources

                self._knowledge = KnowledgeSources(self.store)
            return self._knowledge

    def _account_service(self):
        with self._lock:
            if self._accounts is None:
                from .knowledge_accounts import SourceAccounts

                self._accounts = SourceAccounts(
                    self.store,
                    self._engine(),
                    config_path=os.environ.get("PALIMPSEST_SOURCE_ACCOUNTS_CONFIG"),
                )
            return self._accounts

    def _initialized(self):
        with self.store._connection() as db:
            return bool(
                db.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='knowledge_schema'"
                ).fetchone()
            )

    def dispatch(self, operation, args, principal):
        if principal is None:
            raise ContractPermissionError("authenticated source principal required")
        if operation == "source_upload_preview":
            # A preview is read-only, but it handles local file bytes and must
            # remain behind the same separate management session as uploads.
            self._require_source_management(principal)
            filename, mime, content = self._decode_upload(args)
            source_id = args.get("source_id")
            expected_generation = args.get("expected_generation")
            if (source_id is None) != (expected_generation is None):
                raise ContractError(
                    "source_id and expected_generation must be provided together"
                )
            return self._engine().preview_upload(
                content=content,
                filename=filename,
                mime_type=mime,
                principal=principal,
                source_id=source_id,
                expected_generation=expected_generation,
            )
        if operation == "source_policy_preview":
            if not self._initialized():
                raise ContractError("attached source unavailable")
            with self.store._connection() as db:
                engine = self._engine()
                preview, _ = self._source_policy_snapshot(
                    db, args["source_id"], args["proposed_policy"], principal, engine
                )
                return preview
        if operation == "source_policy_apply" and not self._initialized():
            raise ContractError("attached source unavailable")
        if operation == "source_disconnect_preview":
            self._require_source_management(principal)
            if not self._initialized():
                raise ContractError("source unavailable")
            with self.store._connection() as db:
                source = self._engine()._source(
                    db, args["source_id"], principal, True, allow_inactive=True
                )
                return self._source_disconnect_impact(db, source)
        if operation == "source_account_disconnect_preview":
            self._require_source_management(principal)
            if not self._initialized():
                raise ContractError("source account unavailable")
            with self.store._connection() as db:
                preview = self._source_account_disconnect_preview(
                    db, args["account_id"], principal
                )
                engine = self._engine()
                for item in preview["sources"]:
                    engine._source(
                        db,
                        item["source_id"],
                        principal,
                        True,
                        allow_inactive=True,
                    )
                return preview
        if operation in {
            "source_accounts",
            "source_authorization",
            "source_authorize",
            "source_attach",
            "source_refresh",
            "source_browse",
        }:
            return self._account_service().dispatch(operation, args, principal)
        if operation in ATOMIC_WRITES:
            # DDL, source mutations and their content-free audit commit together.
            # A failure (including an audit failure) rolls back the entire write.
            with self.store.transaction():
                engine = self._engine()
                if not self._initialized():
                    engine.initialize()
                if operation == "source_upload":
                    result = self._upload(engine, args, principal)
                elif operation == "source_account_disconnect":
                    result = self._source_account_disconnect(args, principal, engine)
                elif operation == "source_policy_apply":
                    result = self._source_policy_apply(args, principal, engine)
                elif operation == "source_disconnect_apply":
                    generation = args.get("expected_generation")
                    expected_preview = args.get("preview_sha256")
                    if type(generation) is not int or generation < 0:
                        raise ContractError(
                            "expected_generation must be a nonnegative integer"
                        )
                    if not isinstance(expected_preview, str) or not re.fullmatch(
                        r"[0-9a-f]{64}", expected_preview
                    ):
                        raise ContractError("invalid source disconnect review token")
                    with self.store._connection() as db:
                        source = engine._source(
                            db,
                            args["source_id"],
                            principal,
                            True,
                            allow_inactive=True,
                        )
                        if source["generation"] != generation:
                            raise SourceDisconnectConflict(
                                "source changed after disconnect review"
                            )
                        current_preview = self._source_disconnect_impact(db, source)
                        if not hmac.compare_digest(
                            current_preview["preview_sha256"], expected_preview
                        ):
                            raise SourceDisconnectConflict(
                                "source changed after disconnect review"
                            )
                    result = engine.dispatch("source_disconnect", args, principal)
                else:
                    result = engine.dispatch(operation, args, principal)
                if operation in {"source_disconnect", "source_disconnect_apply"}:
                    with self.store._connection() as db:
                        if db.execute(
                            "SELECT 1 FROM sqlite_master WHERE name='source_refresh_jobs'"
                        ).fetchone():
                            db.execute(
                                "UPDATE source_refresh_jobs SET interval_seconds=0,lease_id=NULL,lease_until=NULL,last_error=NULL WHERE source_id=?",
                                (args["source_id"],),
                            )
                        if db.execute(
                            "SELECT 1 FROM sqlite_master WHERE name='source_account_bindings'"
                        ).fetchone():
                            db.execute(
                                "UPDATE source_account_bindings SET state='disconnected' WHERE source_id=?",
                                (args["source_id"],),
                            )
                self.service._audit(None, principal, operation, {}, "ok", strict=True)
                return result
        if not self._initialized():
            empty = {
                "knowledge_status": {
                    "initialized": False,
                    "sources": 0,
                    "documents": 0,
                    "chunks": 0,
                    "native_bsc": "available",
                    "embedding_provider": False,
                },
                "source_list": {"sources": []},
                "source_memory_list": {"proposals": []},
                "source_graph": {"nodes": [], "edges": [], "source_count": 0, "truncated": False},
                "source_search": {
                    "results": [],
                    "retrieval_status": "insufficient_evidence",
                    "embedding_calls": 0,
                    "native_bsc_computations": 0,
                },
            }
            if operation in empty:
                return (
                    self._status(empty[operation], principal)
                    if operation == "knowledge_status"
                    else empty[operation]
                )
            raise ContractError("source unavailable")
        result = self._engine().dispatch(operation, args, principal)
        return (
            self._status(result, principal)
            if operation == "knowledge_status"
            else self._freshness(operation, result, principal)
        )

    @staticmethod
    def _require_source_management(principal):
        if getattr(principal, "role", "") not in {"read-write", "admin"}:
            raise AuthorizationError("source management unavailable")

    @staticmethod
    def _source_disconnect_impact(db, source):
        documents = db.execute(
            "SELECT count(*) FROM knowledge_documents WHERE source_id=?",
            (source["id"],),
        ).fetchone()[0]
        reviewed = db.execute(
            "SELECT count(DISTINCT m.id) FROM knowledge_memory_support k JOIN memories m ON m.id=k.memory_id WHERE k.source_id=?",
            (source["id"],),
        ).fetchone()[0]
        impact = {
            "source_id": source["id"],
            "label": source["label"],
            "state": source["state"],
            "generation": source["generation"],
            "indexed_documents": documents,
            "reviewed_memory_records_supported": reviewed,
            "evidence_effect": "future source access is disabled; indexed history is retained",
            "memory_effect": "reviewed memories are not deleted; source-backed access may become unavailable",
            "provider_revocation": "not performed; use the provider account settings to revoke its grant",
        }
        impact["preview_sha256"] = hashlib.sha256(
            json.dumps(
                impact, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            ).encode("utf-8")
        ).hexdigest()
        return impact

    @staticmethod
    def _source_policy_owner(principal):
        values = (principal.workspace, principal.agent, principal.deployment)
        if not all(isinstance(value, str) and value for value in values):
            raise AuthorizationError("attached source owner required")
        return "\x1f".join(values)

    def _source_policy_snapshot(self, db, source_id, proposed_value, principal, engine):
        from .knowledge_sources import _allowed
        from .source_policy import (
            normalize_policy,
            policy_is_narrowing,
            policy_matches,
            public_revision,
            unpack_selection,
        )

        owner_key = self._source_policy_owner(principal)
        source = engine._source(db, source_id, principal, True)
        binding = db.execute(
            "SELECT binding_id,source_id,owner_key,account_id,selection_id,provider,selection_json,provider_cursor,indexed_revision,generation,state FROM source_account_bindings WHERE source_id=? AND owner_key=?",
            (source_id, owner_key),
        ).fetchone()
        if not binding or binding["state"] != "active":
            raise ContractError("attached source unavailable")
        if binding["generation"] != source["generation"]:
            raise SourcePolicyConflict("source changed; reload before editing indexing policy")
        selection, current_policy, pending_full = unpack_selection(binding["selection_json"])
        proposed_policy = normalize_policy(proposed_value)
        rows = db.execute(
            "SELECT d.id,d.external_id,d.path,d.revision,d.content_hash,d.acl_json FROM knowledge_documents d WHERE d.source_id=? AND d.state='active' ORDER BY d.id LIMIT 20001",
            (source_id,),
        ).fetchall()
        if len(rows) > 20000:
            raise ContractError(
                "source policy review exceeds the supported inventory bound",
                code="source_policy_review_too_large",
            )
        all_rows = []
        readable_rows = []
        withdrawal_rows = []
        for row in rows:
            item = {
                "id": row["id"],
                "external_id": row["external_id"],
                "path": row["path"],
                "revision": row["revision"],
                "content_hash": row["content_hash"],
                "acl_json": row["acl_json"],
            }
            all_rows.append(item)
            readable = _allowed(row["acl_json"], principal)
            if readable:
                readable_rows.append(row)
            path = row["path"] or row["external_id"]
            if not policy_matches(path, proposed_policy):
                withdrawal_rows.append((row, readable))
        narrowing = policy_is_narrowing(current_policy, proposed_policy)
        visible_withdrawals = [row for row, readable in withdrawal_rows if readable]
        unchanged_readable = len(readable_rows) - len(visible_withdrawals)
        samples = [
            {"path": str(row["path"] or row["external_id"])[:256]}
            for row in visible_withdrawals[:10]
        ]
        policy_changed = proposed_policy != current_policy
        full_reconciliation_required = bool(
            pending_full or (policy_changed and not narrowing)
        )
        reconciliation_timing = self._source_policy_schedule(db, source_id)
        safe_revision, revision_status = public_revision(binding["indexed_revision"], provider=binding["provider"])
        impact = {
            "readable_active_documents": len(readable_rows),
            "readable_withdrawal_count": len(visible_withdrawals),
            "readable_withdrawal_samples": samples,
            "addition_count": 0 if narrowing else None,
            "addition_status": (
                "none_proven"
                if narrowing
                else "unknown_until_explicit_refresh"
            ),
            "unchanged_readable_count": unchanged_readable,
            "full_reconciliation_required": full_reconciliation_required,
            "next_reconciliation": "next_authorized_refresh",
            "reconciliation_timing": reconciliation_timing,
            "provider_fetch_started": False,
        }
        body = {
            "policy_schema": 1,
            "source_id": source["id"],
            "generation": source["generation"],
            "indexed_revision": {"value": safe_revision, "status": revision_status},
            "current_policy": current_policy,
            "proposed_policy": proposed_policy,
            "impact": impact,
        }
        digest_material = {
            **body,
            "source_state": source["state"],
            "source_acl_json": source["acl_json"],
            "binding": {
                "binding_id": binding["binding_id"],
                "owner_key": binding["owner_key"],
                "account_id": binding["account_id"],
                "selection_id": binding["selection_id"],
                "provider": binding["provider"],
                "selection_json": binding["selection_json"],
                "provider_cursor": binding["provider_cursor"],
                "indexed_revision": binding["indexed_revision"],
                "generation": binding["generation"],
                "state": binding["state"],
            },
            "active_documents": all_rows,
        }
        digest = hashlib.sha256(
            json.dumps(
                digest_material,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        return {**body, "preview_sha256": digest}, {
            "owner_key": owner_key,
            "source": source,
            "binding": binding,
            "selection": selection,
            "current_policy": current_policy,
            "proposed_policy": proposed_policy,
            "pending_full": pending_full,
            "full_reconciliation_required": full_reconciliation_required,
            "withdrawal_rows": withdrawal_rows,
            "readable_withdrawal_count": len(visible_withdrawals),
        }

    @staticmethod
    def _source_policy_schedule(db, source_id):
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='source_refresh_jobs'"
        ).fetchone():
            return {"mode": "not_reported", "next_due": None}
        row = db.execute(
            "SELECT interval_seconds,next_due FROM source_refresh_jobs WHERE source_id=?",
            (source_id,),
        ).fetchone()
        if not row:
            return {"mode": "manual", "next_due": None}
        next_due = None
        if row["interval_seconds"] > 0 and isinstance(row["next_due"], (float, int)):
            from datetime import datetime, timezone

            next_due = datetime.fromtimestamp(row["next_due"], timezone.utc).isoformat()
        return {
            "mode": "scheduled" if row["interval_seconds"] > 0 else "manual",
            "next_due": next_due,
        }

    def _source_policy_apply(self, args, principal, engine):
        generation = args.get("expected_generation")
        expected_preview = args.get("preview_sha256")
        if type(generation) is not int or generation < 0:
            raise ContractError("expected_generation must be a nonnegative integer")
        if not isinstance(expected_preview, str) or not re.fullmatch(
            r"[0-9a-f]{64}", expected_preview
        ):
            raise ContractError("invalid source policy review token")
        source_id = args["source_id"]
        preview, context = self._source_policy_snapshot(
            self.store._transaction_state.connection,
            source_id,
            args["proposed_policy"],
            principal,
            engine,
        )
        if context["source"]["generation"] != generation:
            raise SourcePolicyConflict("source changed after indexing policy review")
        if not hmac.compare_digest(preview["preview_sha256"], expected_preview):
            raise SourcePolicyConflict("source changed after indexing policy review")
        if context["proposed_policy"] == context["current_policy"]:
            return {
                "policy_schema": 1,
                "source_id": source_id,
                "applied": False,
                "generation": generation,
                "effective_policy": context["current_policy"],
                "indexed_revision": preview["indexed_revision"],
                "readable_withdrawn_count": 0,
                "full_reconciliation_required": context["pending_full"],
            }

        from .source_policy import pack_selection, policy_matches, unpack_selection

        all_rows = self.store._transaction_state.connection.execute(
            "SELECT external_id,path FROM knowledge_documents WHERE source_id=? AND state='active' ORDER BY id LIMIT 20001",
            (source_id,),
        ).fetchall()
        if len(all_rows) > 20000:
            raise ContractError(
                "source policy review exceeds the supported inventory bound",
                code="source_policy_review_too_large",
            )
        deleted = []
        for row in all_rows:
            path = row["path"] or row["external_id"]
            if not policy_matches(path, context["proposed_policy"]):
                deleted.append(
                    {
                        "external_id": row["external_id"],
                        "revision": "policy-withdrawn-v1",
                        "deleted": True,
                    }
                )

        selection, _, _ = unpack_selection(context["binding"]["selection_json"])
        policy_json = pack_selection(
            selection,
            context["proposed_policy"],
            context["full_reconciliation_required"],
        )
        old_binding_generation = context["binding"]["generation"]
        owner_key = context["owner_key"]

        def finalize(db, source_row, result):
            changed = db.execute(
                "UPDATE source_account_bindings SET selection_json=?,generation=?,updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE source_id=? AND owner_key=? AND generation=? AND selection_json=?",
                (
                    policy_json,
                    result["generation"],
                    source_id,
                    owner_key,
                    old_binding_generation,
                    context["binding"]["selection_json"],
                ),
            ).rowcount
            if changed != 1:
                raise SourcePolicyConflict("source policy binding changed")

        if not hasattr(engine, "sync_with_finalizer"):
            raise ContractError("source policy apply is unavailable")
        result = engine.sync_with_finalizer(
            {
                "source_id": source_id,
                "expected_generation": generation,
                "items": deleted,
                "replace_missing": False,
            },
            principal,
            finalize,
            internal_deletion_limit=20000,
        )
        return {
            "policy_schema": 1,
            "source_id": source_id,
            "applied": True,
            "generation": result["generation"],
            "effective_policy": context["proposed_policy"],
            "indexed_revision": preview["indexed_revision"],
            "readable_withdrawn_count": context["readable_withdrawal_count"],
            "full_reconciliation_required": context["full_reconciliation_required"],
        }

    @classmethod
    def _source_account_disconnect_snapshot(cls, db, account_id, principal):
        owner = "\x1f".join(
            (principal.workspace, principal.agent, principal.deployment)
        )
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='source_account_profiles'"
        ).fetchone():
            raise ContractError("source account unavailable")
        profile = db.execute(
            "SELECT account_id,provider,label,external_account_id,state,method,scopes_json FROM source_account_profiles WHERE account_id=? AND owner_key=?",
            (account_id, owner),
        ).fetchone()
        if not profile:
            raise ContractError("source account unavailable")
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='source_account_bindings'"
        ).fetchone():
            raise ContractError("source account unavailable")
        orphaned = db.execute(
            "SELECT count(*) FROM source_account_bindings b LEFT JOIN knowledge_sources s ON s.id=b.source_id WHERE b.account_id=? AND b.owner_key=? AND s.id IS NULL",
            (account_id, owner),
        ).fetchone()[0]
        if orphaned:
            raise ContractError(
                "source account has an unavailable attached source; disconnect review is incomplete",
                code="source_review_incomplete",
            )
        bindings = db.execute(
            "SELECT b.source_id,b.state binding_state,s.label,s.state,s.generation FROM source_account_bindings b JOIN knowledge_sources s ON s.id=b.source_id WHERE b.account_id=? AND b.owner_key=? ORDER BY b.source_id LIMIT 5001",
            (account_id, owner),
        ).fetchall()
        if len(bindings) > 5000:
            raise ContractError(
                "source account has too many attached sources for a safe disconnect review",
                code="source_review_too_large",
            )
        sources = []
        for binding in bindings:
            impact = cls._source_disconnect_impact(
                db,
                {
                    "id": binding["source_id"],
                    "label": binding["label"],
                    "state": binding["state"],
                    "generation": binding["generation"],
                },
            )
            sources.append({**impact, "binding_state": binding["binding_state"]})
        material = {"account": dict(profile), "sources": sources}
        digest = hashlib.sha256(
            json.dumps(
                material, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            ).encode("utf-8")
        ).hexdigest()
        return {
            "account": {
                "account_id": profile["account_id"],
                "provider": profile["provider"],
                "label": profile["label"],
                "state": profile["state"],
            },
            "sources": sources,
            "attached_source_count": len(sources),
            "indexed_documents": sum(item["indexed_documents"] for item in sources),
            "reviewed_memory_records_supported": db.execute(
                "SELECT count(DISTINCT mem.id) FROM knowledge_memory_support k JOIN memories mem ON mem.id=k.memory_id JOIN source_account_bindings b ON b.source_id=k.source_id WHERE b.account_id=? AND b.owner_key=?",
                (account_id, owner),
            ).fetchone()[0],
            "evidence_effect": "future access through this account's attached sources is disabled; indexed history is retained",
            "memory_effect": "reviewed memories are not deleted; source-backed access may become unavailable",
            "provider_revocation": "not performed; use the provider account settings to revoke its grant",
            "preview_sha256": digest,
        }

    @classmethod
    def _source_account_disconnect_preview(cls, db, account_id, principal):
        return cls._source_account_disconnect_snapshot(db, account_id, principal)

    def _source_account_disconnect(self, args, principal, engine):
        account_id = args["account_id"]
        expected = args["preview_sha256"]
        if not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{64}", expected):
            raise ContractError("invalid source account review token")
        with self.store._connection() as db:
            snapshot = self._source_account_disconnect_snapshot(db, account_id, principal)
            if not hmac.compare_digest(snapshot["preview_sha256"], expected):
                raise SourceDisconnectConflict(
                    "source account changed after disconnect review"
                )
            owner = "\x1f".join(
                (principal.workspace, principal.agent, principal.deployment)
            )
            disconnected = []
            for item in snapshot["sources"]:
                row = engine._source(
                    db,
                    item["source_id"],
                    principal,
                    True,
                    allow_inactive=True,
                )
                if row["generation"] != item["generation"]:
                    raise SourceDisconnectConflict(
                        "source changed after disconnect review"
                    )
                if row["state"] != "disconnected":
                    db.execute(
                        "UPDATE knowledge_sources SET state='disconnected',generation=generation+1 WHERE id=? AND generation=?",
                        (item["source_id"], item["generation"]),
                    )
                db.execute(
                    "UPDATE source_account_bindings SET state='disconnected',updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE source_id=? AND account_id=? AND owner_key=?",
                    (item["source_id"], account_id, owner),
                )
                if db.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='source_refresh_jobs'"
                ).fetchone():
                    db.execute(
                        "UPDATE source_refresh_jobs SET interval_seconds=0,lease_id=NULL,lease_until=NULL,last_error=NULL WHERE source_id=?",
                        (item["source_id"],),
                    )
                disconnected.append(item["source_id"])
            changed = db.execute(
                "UPDATE source_account_profiles SET state='disconnected' WHERE account_id=? AND owner_key=? AND state=?",
                (account_id, owner, snapshot["account"]["state"]),
            ).rowcount
            if changed != 1:
                raise SourceDisconnectConflict(
                    "source account changed after disconnect review"
                )
        return {
            "state": "disconnected",
            "account_id": account_id,
            "disconnected_source_ids": disconnected,
            "retained_indexed_history": True,
            "reviewed_memories_deleted": False,
            "provider_revocation": "not_performed",
        }

    def _freshness(self, operation, result, principal):
        if operation not in {"source_list", "source_inspect"}:
            return result
        sources = result.get("sources", []) if operation == "source_list" else [result]
        ids = [source["source_id"] for source in sources]
        from .source_refresh import refresh_status

        with self.store._connection() as db:
            states = refresh_status(db, ids)
            bindings = {}
            if (
                ids
                and db.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='source_account_bindings'"
                ).fetchone()
            ):
                for source_id in ids:
                    row = db.execute(
                        "SELECT provider,indexed_revision,owner_key FROM source_account_bindings WHERE source_id=?",
                        (source_id,),
                    ).fetchone()
                    if row:
                        bindings[source_id] = dict(row)
            permissions = {}
            for source_id in ids:
                try:
                    row = self._engine()._source(
                        db, source_id, principal, True, allow_inactive=True
                    )
                    permissions[source_id] = row["provider"]
                except PermissionError:
                    pass
        for source in sources:
            source_id = source["source_id"]
            source["freshness"] = states.get(
                source_id, {"mode": "manual", "state": "not_scheduled"}
            )
            binding = bindings.get(source_id, {})
            state = source.get("state")
            state = state.get("state") if isinstance(state, dict) else state
            writable = source_id in permissions and not self.store.read_only
            owner_key = "\x1f".join(
                (principal.workspace, principal.agent, principal.deployment)
            )
            source["capabilities"] = {
                "can_upload": writable and permissions.get(source_id) == "local",
                "can_refresh": writable
                and binding.get("owner_key") == owner_key
                and state != "disconnected",
                "can_disconnect": writable,
            }
            if state != "active":
                source["freshness"] = dict(
                    source["freshness"], state=state, mode="disabled", next_due=None
                )
            revision = binding.get("indexed_revision")
            # Provider delta continuations remain server-side, even when a
            # connector uses a cursor as its internal revision identifier.
            if (
                binding.get("provider") in {"github", "gitlab", "local_git"}
                and isinstance(revision, str)
                and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", revision)
            ):
                source["indexed_revision"] = revision
        return result

    def _status(self, result, principal):
        writable = (
            getattr(principal, "role", None) in {"read-write", "admin"}
            and not self.store.read_only
        )
        return dict(
            result,
            capabilities={
                "can_register": writable,
                "can_register_local": writable,
                "can_upload": writable,
                "can_attach": writable,
                "can_refresh": writable,
                "can_propose": writable,
                "can_review": writable,
            },
            document_formats={
                "text": True,
                "markdown": True,
                "html": True,
                "docx": True,
                "pdf": importlib.util.find_spec("pypdf") is not None,
            },
            dashboard_upload_max_bytes=700_000,
            memory_default="review_before_saving",
        )

    @staticmethod
    def _decode_upload(args):
        filename, encoded = args["filename"], args["content_b64"]
        mime = args["mime_type"]
        if (
            not isinstance(filename, str)
            or not 0 < len(filename) <= 255
            or any(char in filename for char in "/\\\x00")
            or any(ord(char) < 32 for char in filename)
            or not isinstance(mime, str)
            or len(mime) > 200
            or not isinstance(encoded, str)
            or len(encoded) > 960_000
        ):
            raise ContractError("invalid document upload")
        try:
            content = base64.b64decode(encoded, validate=True)
        except (ValueError, binascii.Error):
            raise ContractError("invalid document bytes") from None
        if not 0 < len(content) <= 700_000:
            raise ContractError("document upload exceeds dashboard byte limit")
        return filename, mime, content

    def _upload(self, engine, args, principal):
        filename, mime, content = self._decode_upload(args)
        inspected = engine.dispatch(
            "source_inspect", {"source_id": args["source_id"]}, principal
        )
        if inspected["state"]["provider"] != "local":
            raise ContractError("uploads require a local source")
        return engine.dispatch(
            "source_sync",
            {
                "source_id": args["source_id"],
                "expected_generation": args["expected_generation"],
                "items": [
                    {
                        "external_id": filename,
                        "path": filename,
                        "title": filename,
                        "mime_type": mime,
                        "revision": hashlib.sha256(content).hexdigest(),
                        "content": content,
                    }
                ],
            },
            principal,
        )
